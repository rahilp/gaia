"""Output contracts for the module prompts (Appendix D.2 to D.5).

They live in ``gaia.domain`` so the JSON schema files in ``llm/prompts`` can be generated from one source
and every module validates model output the same way.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

RuleType = Literal[
    "not_null",
    "unique",
    "unique_combination",
    "accepted_values",
    "range",
    "pattern",
    "max_length",
    "not_future",
    "column_comparison",
    "referential",
    "freshness",
    "row_count_change",
    "custom_sql",
]
Severity = Literal["warn", "error"]


class RuleSpec(BaseModel):
    """A quality rule in the Appendix C shape."""

    id: str
    type: RuleType
    column: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    severity: Severity = "warn"
    description: str | None = None


class DraftedRule(RuleSpec):
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class DQRulesResponse(BaseModel):
    """Output of ``dq_rules.v1``."""

    rules: list[DraftedRule]


TransformTypeV1 = Literal[
    "direct", "cast", "rename", "concat", "split", "lookup", "derive", "constant", "default", "unmapped"
]
# v1.1 #11 adds five types; ``mappings.v1`` keeps the v1 list so its prompt and schema don't change.
TransformType = Literal[
    "direct",
    "cast",
    "rename",
    "concat",
    "split",
    "lookup",
    "derive",
    "constant",
    "default",
    "conditional",
    "standardize",
    "convert",
    "parse",
    "code_map",
    "unmapped",
]


class MappingDecision(BaseModel):
    target_column: str
    source_refs: list[str] = Field(default_factory=list)
    transform_type: TransformTypeV1
    transform_expr: str | None = None
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)
    question_for_owner: str | None = None


class MappingsResponse(BaseModel):
    """Output of ``mappings.v1``."""

    target_entity: str
    mappings: list[MappingDecision]


class KPIDifferencesResponse(BaseModel):
    """Output of ``kpi_differences.v1``."""

    diff_summary: str
    proposed_definition: str
    proposed_sql: str
    proposed_dimensions: list[str] = Field(default_factory=list)
    recommended_variant: str
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class IncidentExplanation(BaseModel):
    """Output of ``dq_incident_explain.v1``."""

    summary: str
    likely_cause: str
    suggested_action: str
    proposed_rule: RuleSpec | None = None


class KPIFormulaResponse(BaseModel):
    """Output of ``kpi_formula.v1``: a BI measure formula as one Spark SQL aggregate, or ``supported=false``."""

    supported: bool
    sql_expression: str | None = None
    filters: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    note: str | None = None


class DraftedRuleInput(BaseModel):
    name: str
    term: str | None = None
    column: str | None = None


class DraftedBusinessRule(BaseModel):
    name: str
    statement: str
    rule_type: Literal["derivation", "classification", "filter", "precedence", "code_map", "validation"]
    expression_sql: str | None = None
    inputs: list[DraftedRuleInput] = Field(default_factory=list)
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)
    source_excerpt: str | None = None


class BusinessRulesResponse(BaseModel):
    """Output of ``business_rules.v1``."""

    rules: list[DraftedBusinessRule]
