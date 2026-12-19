"""``gaia.yaml`` (spec 8.2 and Appendix A)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from gaia.domain.assets import Scope


class StateConfig(BaseModel):
    catalog: str = "main"
    schema_: str = Field(default="gaia", alias="schema")
    model_config = {"populate_by_name": True}


class ContextConfig(BaseModel):
    query_history_days: int = 90
    lineage_hops: int = 1
    # Read query history from this table instead of system.query.history (D-055). Test workspaces only:
    # Free Edition has no system.query.history, so the demo loader writes a stand-in with the same columns.
    query_history_table: str = ""

    @field_validator("query_history_table")
    @classmethod
    def _three_part(cls, v: str) -> str:
        if v and len(v.split(".")) != 3:
            raise ValueError("context.query_history_table must be catalog.schema.table")
        return v


class ProfileConfig(BaseModel):
    max_rows: int = 5_000_000
    top_k_values: int = Field(default=20, le=20)
    # Below this many rows use exact COUNT(DISTINCT); above it, approx_count_distinct (spec 8.5).
    exact_distinct_max_rows: int = 1_000_000


class LLMConfig(BaseModel):
    backend: Literal["databricks", "fake"] = "databricks"
    chat_endpoint: str = ""
    embed_endpoint: str = ""
    max_columns_per_call: int = 60
    max_tokens_per_run: int = 2_000_000
    max_tokens_per_month: int = 20_000_000
    concurrency: int = 4
    # Not in Appendix A: USD per 1k tokens, used for the estimated cost in gaia_llm_calls (DECISIONS D-005).
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    fake_responses_dir: str | None = None
    # Ask the endpoint for JSON output: none (prompt only), json_object or json_schema (DECISIONS D-044).
    response_format: Literal["none", "json_object", "json_schema"] = "none"


class PrivacyConfig(BaseModel):
    send_samples: bool = True
    max_sample_values: int = Field(default=20, le=20)
    max_value_chars: int = 200
    mask_pii: bool = True
    honor_platform_pii_tags: list[str] = Field(default_factory=lambda: ["pii", "sensitive"])


class ReviewConfig(BaseModel):
    high_confidence: float = 0.85
    owner_threshold: float = 0.5
    close_alternative_gap: float = 0.15
    bulk_approve_min_confidence: float = 0.9


class PublishConfig(BaseModel):
    mode: Literal["auto_on_approve", "manual"] = "auto_on_approve"
    comment_template: str = "{business_name}: {description}"
    write_tags: bool = False
    governed_mode: bool = False
    batch_size: int = 50


class QualityConfig(BaseModel):
    max_dryrun_fail_rate: float = 0.20
    anomaly_window_runs: int = 14
    anomaly_z: float = 4.0
    score_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "completeness": 0.25,
            "validity": 0.25,
            "uniqueness": 0.2,
            "consistency": 0.15,
            "timeliness": 0.15,
        }
    )
    notify_webhook: str = ""
    # Freshness rule default when load cadence is unknown (spec 9.3).
    default_freshness_hours: float = 30.0
    # Runs of history needed before the monitor flags a metric (robust z-scores need a baseline).
    monitor_min_history: int = 3
    sample_rows: int = Field(default=5, le=5)


class MappingConfig(BaseModel):
    # Where approved targets are created (``catalog.schema``); required before code generation.
    target_schema: str = ""
    write_mode: Literal["view", "table", "merge", "append"] = "table"
    sample_rows: int = 1000
    candidates_top_k: int = 5
    min_candidate_score: float = 0.35
    # Validation: target row count vs the driving source (after removing rows with no business key).
    row_count_tolerance: float = 0.05
    # Reconciliation (spec 10.8 #15): amount sums by month may differ by this share; rows compared by key.
    reconcile_tolerance: float = 0.001
    reconcile_sample: int = 25
    candidate_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "embedding": 0.3,
            "name": 0.3,
            "semantic_type": 0.2,
            "data_type": 0.1,
            "values": 0.1,
        }
    )


class PowerBIConfig(BaseModel):
    """Not in Appendix A (DECISIONS D-047). Scanner API with a service principal, or an exported scan file."""

    enabled: bool = False
    workspace_ids: list[str] = Field(default_factory=list)
    tenant_id: str = ""
    client_id: str = ""
    secret_scope: str = ""  # Databricks secret scope / key holding the client secret
    secret_key: str = ""
    scan_file: str = ""  # a scanner result exported by an admin, instead of calling the API


class TableauConfig(BaseModel):
    enabled: bool = False
    server: str = ""
    site: str = ""
    pat_name: str = ""
    secret_scope: str = ""  # Databricks secret scope / key holding the personal access token secret
    secret_key: str = ""
    metadata_file: str = ""  # a Metadata API response saved to a file, instead of calling the API


class SemanticsConfig(BaseModel):
    metric_view_schema: str = ""
    group_by: Literal["fact_table", "subject_area"] = "fact_table"
    # one metric view per source table: <metric_view_schema>.<view_name_template>
    view_name_template: str = "{table}_metrics"
    # a KPI needs this many uses (queries, dashboards, metric views) before it becomes a candidate
    min_usage: int = 3
    # names that mean the same KPI; keys and values are single words
    synonyms: dict[str, str] = Field(
        default_factory=lambda: {
            "sales": "revenue",
            "income": "revenue",
            "turnover": "revenue",
            "takings": "revenue",
        }
    )
    # words that describe a variant rather than name the KPI (net revenue and revenue are one KPI)
    modifiers: list[str] = Field(
        default_factory=lambda: [
            "net",
            "gross",
            "total",
            "sum",
            "count",
            "num",
            "number",
            "avg",
            "average",
            "ex",
            "excl",
            "excluding",
            "incl",
            "including",
            "adjusted",
            "adj",
            "all",
            "by",
            "of",
            "per",
        ]
    )
    # two names whose embeddings are this close (same table and aggregation) are one KPI
    embedding_merge: float = 0.92
    # BI sources (spec 11.3). AI/BI dashboards are read on Databricks whenever this is on.
    aibi_dashboards: bool = True
    powerbi: PowerBIConfig = Field(default_factory=PowerBIConfig)
    tableau: TableauConfig = Field(default_factory=TableauConfig)
    # BI table or datasource name -> catalog.schema.table, when names differ
    bi_table_map: dict[str, str] = Field(default_factory=dict)


class DatabricksConfig(BaseModel):
    """Not in Appendix A (DECISIONS D-043). Jobs use their own Spark; the app and CLI use a SQL warehouse."""

    warehouse_id: str = ""
    # notification webhook for review assignments (incidents use quality.notify_webhook)
    notify_webhook: str = ""
    app_url: str = ""


class Domain(BaseModel):
    """A business data domain (D-074): who is accountable for its tables, and who decides in Gaia for them."""

    name: str = Field(min_length=1)
    tables: list[str] = Field(min_length=1)
    owner: str = Field(min_length=1)
    owner_email: str | None = None
    stewards: list[str] = Field(min_length=1)


class OwnershipConfig(BaseModel):
    domains: list[Domain] = Field(default_factory=list)


class RoleGrant(BaseModel):
    principal: str
    role: Literal["admin", "engineer", "owner", "viewer"]
    scope: str = "*"


class GaiaConfig(BaseModel):
    platform: Literal["databricks"] = "databricks"
    # Which adapter set to use. "local" = SQLite + local Spark, for tests and demos (DECISIONS D-003).
    adapter: Literal["databricks", "local"] = "databricks"
    state: StateConfig = Field(default_factory=StateConfig)
    scope: Scope = Field(default_factory=Scope)
    context: ContextConfig = Field(default_factory=ContextConfig)
    profile: ProfileConfig = Field(default_factory=ProfileConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    publish: PublishConfig = Field(default_factory=PublishConfig)
    quality: QualityConfig = Field(default_factory=QualityConfig)
    mapping: MappingConfig = Field(default_factory=MappingConfig)
    semantics: SemanticsConfig = Field(default_factory=SemanticsConfig)
    databricks: DatabricksConfig = Field(default_factory=DatabricksConfig)
    ownership: OwnershipConfig = Field(default_factory=OwnershipConfig)
    roles: list[RoleGrant] = Field(default_factory=list)
    modules: list[str] = Field(default_factory=list)


def load_config(path: str | Path) -> GaiaConfig:
    with open(path) as fh:
        raw = yaml.safe_load(fh) or {}
    return GaiaConfig.model_validate(raw)


# -- Settings changed in the app (D-059, D-071) ---------------------------------------------------------

# section -> fields an admin may change in the app (None: every field of the section). ``state``,
# ``platform`` and ``adapter`` are deploy-time only: the app needs them to find its own tables.
EDITABLE: dict[str, set[str] | None] = {
    "scope": None,
    "context": {"query_history_days", "lineage_hops", "query_history_table"},
    "llm": {
        "chat_endpoint",
        "embed_endpoint",
        "max_tokens_per_run",
        "max_tokens_per_month",
        "concurrency",
        "response_format",
        "cost_per_1k_input",
        "cost_per_1k_output",
    },
    "privacy": {"send_samples", "mask_pii", "max_sample_values", "honor_platform_pii_tags"},
    "review": None,
    "ownership": None,
    "publish": {"mode", "comment_template", "write_tags", "governed_mode"},
    "quality": {
        "max_dryrun_fail_rate",
        "anomaly_window_runs",
        "anomaly_z",
        "notify_webhook",
        "default_freshness_hours",
        "monitor_min_history",
        "score_weights",
    },
    "mapping": {
        "target_schema",
        "write_mode",
        "sample_rows",
        "row_count_tolerance",
        "reconcile_tolerance",
        "reconcile_sample",
        "candidate_weights",
    },
    "semantics": {
        "metric_view_schema",
        "group_by",
        "view_name_template",
        "min_usage",
        "aibi_dashboards",
        "powerbi",
        "tableau",
        "bi_table_map",
    },
    "databricks": {"notify_webhook", "app_url"},
}
# Fields that hold a secret: only a reference like {{secrets/scope/key}} may be saved in the app.
SECRET_FIELDS = {("databricks", "notify_webhook"), ("quality", "notify_webhook")}


def with_overrides(cfg: GaiaConfig, overrides: dict[str, dict[str, object]]) -> GaiaConfig:
    """``cfg`` (gaia.yaml) with the app's saved overrides on top. Every job, the CLI and the app use this."""
    raw = cfg.model_dump(by_alias=True)
    for section, values in overrides.items():
        allowed = EDITABLE.get(section, set())
        if allowed is not None and not allowed:
            continue
        for k, v in values.items():
            if allowed is None or k in allowed:
                raw.setdefault(section, {})[k] = v
    return GaiaConfig.model_validate(raw)


def load_effective_config(
    path: str | Path, overrides: dict[str, dict[str, object]] | None = None
) -> GaiaConfig:
    return with_overrides(load_config(path), overrides or {})
