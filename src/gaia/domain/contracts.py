"""Output contracts for the module prompts (Appendix D.2 to D.5).

They live in ``gaia.domain`` so the JSON schema files in ``llm/prompts`` can be generated from one source
and every module validates model output the same way.
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field, field_validator

from gaia.domain.sql_patterns import WrittenSql, keep_escapes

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

    @field_validator("params")
    @classmethod
    def _patterns(cls, v: dict[str, Any]) -> dict[str, Any]:
        own_sql = ("row_condition", "dataset_sql")
        return {k: keep_escapes(x) if k in own_sql and isinstance(x, str) else x for k, x in v.items()}


class DraftedRule(RuleSpec):
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class DQRulesResponse(BaseModel):
    """Output of ``dq_rules``."""

    KEEP_VALID: ClassVar[str] = "rules"  # one malformed item doesn't cost the others (gateway.keep_valid)
    rules: list[DraftedRule]


class RuleFromWordsResponse(BaseModel):
    """Output of ``dq_rule_draft``: a person's sentence as one quality rule."""

    rule: DraftedRule | None = None  # None when the table can't answer it
    question: str | None = None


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
    transform_expr: WrittenSql | None = None
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)
    question_for_owner: str | None = None


class MappingsResponse(BaseModel):
    """Output of ``mappings.v1``."""

    KEEP_VALID: ClassVar[str] = "mappings"
    target_entity: str
    mappings: list[MappingDecision]


class KPIDifferencesResponse(BaseModel):
    """Output of ``kpi_differences.v1``."""

    diff_summary: str
    proposed_definition: str
    proposed_sql: WrittenSql
    proposed_dimensions: list[str] = Field(default_factory=list)
    recommended_variant: str
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class IncidentExplanation(BaseModel):
    """Output of ``dq_incident_explain.v2``."""

    summary: str
    likely_cause: str
    suggested_action: str
    proposed_rule: RuleSpec | None = None


class JobFailureExplanation(BaseModel):
    """Output of ``job_failure.v1``: why a Gaia job failed, for someone who doesn't read tracebacks."""

    cause: str = Field(max_length=300)
    next_step: str = Field(max_length=300)
    try_again: bool = False  # running the job again unchanged may work


class KPIFormulaResponse(BaseModel):
    """Output of ``kpi_formula.v1``: a BI measure formula as one Spark SQL aggregate, or ``supported=false``."""

    supported: bool
    sql_expression: str | None = None
    filters: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    note: str | None = None


class HelpAnswerResponse(BaseModel):
    """Output of ``help_answer.v1``: a question about Gaia, answered from passages of the written help (D-282)."""

    found: bool
    answer: str = Field(default="", max_length=2000)
    used: list[str] = Field(default_factory=list)


class KPIDraftResponse(BaseModel):
    """Output of ``kpi_draft.v2``: a person's words as one KPI on one table, or a question."""

    expression_sql: WrittenSql | None = None  # None when the table can't answer it
    definition: str = ""
    unit: str | None = None  # what the number is counted in
    dimensions: list[str] = Field(default_factory=list)
    question: str | None = None


class KPIFixResponse(BaseModel):
    """Output of ``kpi_fix.v1``: a certified KPI rewritten so it can be published, or a question."""

    fixable: bool
    expression_sql: WrittenSql | None = None
    dimensions: list[str] = Field(default_factory=list)
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)
    question_for_owner: str | None = None


class DraftedRuleInput(BaseModel):
    name: str
    term: str | None = None
    column: str | None = None


class DraftedBusinessRule(BaseModel):
    name: str
    statement: str
    rule_type: Literal["derivation", "classification", "filter", "precedence", "code_map", "validation"]
    about_table: str | None = None  # the table with one row for each thing the rule is about
    expression_sql: WrittenSql | None = None
    inputs: list[DraftedRuleInput] = Field(default_factory=list)
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)
    source_excerpt: str | None = None


class BusinessRulesResponse(BaseModel):
    """Output of ``business_rules``."""

    KEEP_VALID: ClassVar[str] = "rules"
    rules: list[DraftedBusinessRule]
    left_out: list[str] = Field(default_factory=list)  # what the columns can't answer, a sentence each


class RuleSecondLookResponse(BaseModel):
    """Output of ``rule_second_look``: whether the formula of a business rule counts what its words say."""

    verdict: Literal["agree", "disagree", "unsure"]
    counts_too: str = ""  # what the formula counts that the words don't say
    leaves_out: str = ""  # what the words say that the formula doesn't
    question: str = ""
    answer: str = ""  # what Gaia recommends
    expression_sql: WrittenSql | None = None  # the formula that goes with that answer
    inputs: list[DraftedRuleInput] = Field(default_factory=list)


class GrainResponse(BaseModel):
    """Output of ``grain.v1``: what one row of each source and of the target means, in plain English."""

    class SourceGrain(BaseModel):
        asset_id: str
        statement: str
        keys: list[str] = Field(default_factory=list)

    sources: list[SourceGrain] = Field(default_factory=list)
    target_statement: str
    fits: bool
    explanation: str
    confidence: float = Field(ge=0.0, le=1.0)


class ProposedRowFilter(BaseModel):
    asset_id: str
    filter_sql: WrittenSql  # rows to keep, e.g. "COALESCE(IS_TEST, 'N') <> 'Y'"
    description: str
    kind: Literal["test_records", "soft_deletes", "status", "date_range", "other"]
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class RowFiltersResponse(BaseModel):
    """Output of ``row_filters.v2``: which source rows are in scope for a target."""

    KEEP_VALID: ClassVar[str] = "filters"
    filters: list[ProposedRowFilter] = Field(default_factory=list)


class PurposeCondition(BaseModel):
    words: str  # the person's own words
    covered_by: str | None = None  # the id of a filter that leaves these rows out already
    asset_id: str | None = None
    filter_sql: WrittenSql | None = None  # rows to keep; None when no column can answer it
    description: str = ""
    reason: str = ""
    confidence: float = Field(ge=0.0, le=1.0)


class PurposeConditionsResponse(BaseModel):
    """Output of ``purpose_conditions.v1``: which rows count, as the purpose of a table says it."""

    KEEP_VALID: ClassVar[str] = "conditions"
    conditions: list[PurposeCondition] = Field(default_factory=list)


class RowFilterDraftResponse(BaseModel):
    """Output of ``row_filter_draft.v1``: a person's plain words as one row filter."""

    filter_sql: WrittenSql | None = None  # rows to keep; None when no column can answer it
    description: str = ""
    rationale: str = ""
    question: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)


class JoinFixResponse(BaseModel):
    """Output of ``join_fix.v1``: how to stop one join multiplying rows."""

    choice: Literal["option", "filter", "none"]
    option_id: str | None = None  # choice "option": an id from the measured options
    filter_sql: WrittenSql | None = None  # choice "filter": right-table rows to join
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class MappingDecisionV2(BaseModel):
    target_column: str
    source_refs: list[str] = Field(default_factory=list)
    transform_type: TransformType
    transform_expr: WrittenSql | None = None
    ref_table: str | None = None  # code_map: the reference table named in CODE_MAP('<ref_table>', col)
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)
    question_for_owner: str | None = None


class MappingsResponseV2(BaseModel):
    """Output of ``mappings.v2``: adds conditional, standardize, convert, parse and code_map."""

    KEEP_VALID: ClassVar[str] = "mappings"
    target_entity: str
    mappings: list[MappingDecisionV2]


class CrosswalkValue(BaseModel):
    source_code: str
    target_value: str | None  # None: no target value fits; rows with this code get the default
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class CrosswalkResponse(BaseModel):
    """Output of ``crosswalks.v1``: a code translation proposed from observed values."""

    KEEP_VALID: ClassVar[str] = "values"  # a code left out shows as having no translation
    description: str
    default_value: str
    values: list[CrosswalkValue] = Field(default_factory=list)
