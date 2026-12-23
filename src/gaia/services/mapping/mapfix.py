"""Gaia repairs a column mapping whose SQL doesn't run before a person sees it (D-163).

The failing expressions and their errors go back to the model together, one call per round. Each answer runs on
the same sample as any other mapping; what still fails goes into the next round. A person approves the result,
and is asked only about a column no attempt could fill."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.contracts import MappingDecisionV2, MappingsResponseV2
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services.mapping.reads import canonical

log = logging.getLogger(__name__)
PURPOSE = "mapping_fix"
MAX_ROUNDS = 3
MAX_CONFIDENCE = 0.85  # a repaired expression is read by a person: never in "approve all confident"


@dataclass
class Attempt:
    """One target column's decision and what running it gave."""

    decision: MappingDecisionV2
    val: dict[str, Any]
    proposed_by: str
    call: Any = None  # the AI call that repaired it (lineage)
    tried: list[dict[str, str]] = field(default_factory=list)
    gave_up: str | None = None  # the model's question when it found no way

    @property
    def broken(self) -> bool:
        d = self.decision
        return d.transform_type != "unmapped" and bool(d.source_refs) and not self.val.get("compiled")


def _error(val: dict[str, Any]) -> str | None:
    if not val.get("compiled"):
        return str(val.get("error") or "it doesn't run")
    if val.get("sample_rows") and val.get("null_rate") == 1.0:
        return "it is NULL for every sampled row"
    return None


def repair(
    gateway: Gateway,
    backend: str,
    attempts: dict[str, Attempt],
    context: Callable[[list[str]], tuple[dict[str, Any], dict[str, Any]]],
    known_refs: set[str],
    run: Callable[[str, MappingDecisionV2], tuple[MappingDecisionV2, dict[str, Any]]],
    stats: Any,
) -> None:
    """Repair the broken ``attempts`` (keyed by target column) in place. ``context`` builds the prompt context
    and manifest for some columns; ``run`` checks a decision on the sample."""
    todo = {k: a for k, a in attempts.items() if a.broken}
    for a in todo.values():
        a.tried.append({"transform_expr": a.decision.transform_expr or "", "error": str(_error(a.val))})
    for _ in range(MAX_ROUNDS):
        if not todo:
            return
        ctx, manifest = context(list(todo))
        ctx["failed"] = [
            {
                "target_column": a.decision.target_column,
                "source_refs": a.decision.source_refs,
                "transform_type": a.decision.transform_type,
                "ref_table": a.decision.ref_table,
                "tried": a.tried,
            }
            for a in todo.values()
        ]
        try:
            resp = gateway.complete_json(
                PURPOSE, render(PURPOSE, ctx, manifest_extra=manifest), MappingsResponseV2
            )
        except (AIFailed, BudgetExceeded) as ex:
            log.info("mapping repair stopped: %s", scrub_error(str(ex)))
            return
        stats.llm_calls += 1
        answers = {d.target_column.lower(): d for d in resp.mappings}
        for k, a in list(todo.items()):
            d = answers.get(k)
            if d is None:
                continue
            if d.transform_type == "unmapped":
                a.gave_up = d.question_for_owner or d.rationale
                del todo[k]
                continue
            expr = d.transform_expr or ""
            refs, unknown = canonical(d.source_refs, known_refs)
            d = d.model_copy(update={"source_refs": refs}) if not unknown else d
            if unknown or not d.source_refs:
                a.tried.append({"transform_expr": expr, "error": f"unknown source columns {unknown}"})
                continue
            if d.transform_type == "code_map" and a.decision.transform_type != "code_map":
                a.tried.append({"transform_expr": expr, "error": "code_map wasn't used before; don't add it"})
                continue
            d, val = run(k, d)
            if err := _error(val):
                a.tried.append({"transform_expr": d.transform_expr or "", "error": err})
                continue
            a.decision = d.model_copy(update={"confidence": min(d.confidence, MAX_CONFIDENCE)})
            a.val = {**val, "repaired_from": a.tried[0]}
            a.proposed_by = f"ai:{backend}:{versioned(PURPOSE)}"
            a.call = getattr(gateway, "last_call", None)
            stats.repaired += 1
            del todo[k]
