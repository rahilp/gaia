"""Versioned prompt templates (``prompts/<purpose>.v<N>.md``) with sibling JSON schemas.

A template has a ``## system`` and a ``## user`` section. ``{{schema}}`` is replaced by the output JSON
schema and ``{{context}}`` by the context JSON, wrapped in ``<context>`` tags so every backend (and the
fake one) sees exactly the same input.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from gaia.domain.contracts import (
    BusinessRulesResponse,
    CrosswalkResponse,
    DQRulesResponse,
    GrainResponse,
    HelpAnswerResponse,
    IncidentExplanation,
    JobFailureExplanation,
    JoinFixResponse,
    KPIDifferencesResponse,
    KPIDraftResponse,
    KPIFixResponse,
    KPIFormulaResponse,
    MappingsResponseV2,
    PurposeConditionsResponse,
    RowFilterDraftResponse,
    RowFiltersResponse,
    RuleFromWordsResponse,
    RuleSecondLookResponse,
)
from gaia.domain.intent import IntentResponse
from gaia.domain.mapping import TargetDraftResponse
from gaia.domain.matching import MatchPlanResponse, MatchThingsResponse
from gaia.domain.meanings import ColumnMeaningsResponse, SecondOpinionResponse, TableDescriptionResponse

PROMPTS_DIR = Path(__file__).parent / "prompts"

# purpose -> (current version, output model)
REGISTRY: dict[str, tuple[int, type[BaseModel]]] = {
    "column_meanings": (5, ColumnMeaningsResponse),
    "second_opinion": (3, SecondOpinionResponse),
    "table_description": (2, TableDescriptionResponse),
    "dq_rules": (4, DQRulesResponse),
    "dq_rule_draft": (4, RuleFromWordsResponse),
    "mappings": (2, MappingsResponseV2),
    "kpi_differences": (2, KPIDifferencesResponse),
    "kpi_formula": (1, KPIFormulaResponse),
    "kpi_draft": (2, KPIDraftResponse),
    "kpi_fix": (1, KPIFixResponse),
    "dq_incident_explain": (2, IncidentExplanation),
    "business_rules": (4, BusinessRulesResponse),
    "rule_second_look": (1, RuleSecondLookResponse),
    "grain": (1, GrainResponse),
    "row_filters": (3, RowFiltersResponse),
    "purpose_conditions": (2, PurposeConditionsResponse),
    "row_filter_draft": (2, RowFilterDraftResponse),
    "mapping_fix": (1, MappingsResponseV2),
    "code_fix": (1, MappingsResponseV2),
    "join_fix": (1, JoinFixResponse),
    "crosswalks": (1, CrosswalkResponse),
    "intent": (2, IntentResponse),
    "target_draft": (2, TargetDraftResponse),
    "job_failure": (1, JobFailureExplanation),
    "help_answer": (1, HelpAnswerResponse),
    "match_things": (1, MatchThingsResponse),
    "match_plan": (1, MatchPlanResponse),
}


def versioned(purpose: str) -> str:
    """``purpose.vN`` with the template's declared version, for ``proposed_by`` and AI actor names (D-149)."""
    return f"{purpose}.v{REGISTRY[purpose][0]}"


GUARDRAIL = (
    "Use only the evidence provided. If you are unsure, lower your confidence and ask a question for the "
    "owner. Do not invent tables or columns."
)

_SECTION = re.compile(r"^## (system|user)\s*$", re.MULTILINE)
_CONTEXT = re.compile(r"<context>\s*(.*?)\s*</context>", re.DOTALL)


@dataclass(frozen=True)
class RenderedPrompt:
    purpose: str
    version: int
    system: str
    user: str
    # Names and counts of what the prompt sends (D-133); not part of equality or the hash.
    manifest: dict[str, Any] = field(default_factory=dict, compare=False, hash=False, repr=False)

    @property
    def template(self) -> str:
        return f"{self.purpose}.v{self.version}"

    @property
    def hash(self) -> str:
        return hashlib.sha256((self.system + "\x00" + self.user).encode()).hexdigest()


def schema_for(purpose: str) -> dict[str, Any]:
    _, model = REGISTRY[purpose]
    return model.model_json_schema()


@cache
def load_template(purpose: str, version: int) -> tuple[str, str]:
    text = (PROMPTS_DIR / f"{purpose}.v{version}.md").read_text()
    parts = _SECTION.split(text)
    sections = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    if set(sections) != {"system", "user"}:
        raise ValueError(f"prompt {purpose}.v{version} needs '## system' and '## user' sections")
    if GUARDRAIL not in sections["system"]:
        raise ValueError(f"prompt {purpose}.v{version} is missing the guardrail sentence")
    return sections["system"], sections["user"]


def render(
    purpose: str,
    context: dict[str, Any],
    version: int | None = None,
    *,
    manifest_extra: dict[str, Any] | None = None,
) -> RenderedPrompt:
    from gaia.llm.manifest import manifest_of, merge

    ver = version or REGISTRY[purpose][0]
    system, user = load_template(purpose, ver)
    schema = json.dumps(schema_for(purpose), indent=1)
    ctx = "<context>\n" + json.dumps(context, indent=1, default=str, sort_keys=True) + "\n</context>"
    return RenderedPrompt(
        purpose=purpose,
        version=ver,
        system=system.replace("{{schema}}", schema),
        user=user.replace("{{context}}", ctx),
        manifest=merge(manifest_of(context), manifest_extra),
    )


def extract_context(user_prompt: str) -> dict[str, Any]:
    m = _CONTEXT.search(user_prompt)
    if not m:
        raise ValueError("prompt has no <context> block")
    data: dict[str, Any] = json.loads(m.group(1))
    return data
