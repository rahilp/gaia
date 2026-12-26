"""``gaia.yaml`` (spec 8.2 and Appendix A)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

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
    exact_distinct_max_rows: int = 1_000_000  # no longer used: counts are always exact (D-214)


class LLMConfig(BaseModel):
    backend: Literal["databricks", "fake"] = "databricks"
    chat_endpoint: str = ""
    embed_endpoint: str = ""
    # The model that checks drafts (D-187). Blank = the model that writes; another model is a more
    # independent check.
    review_endpoint: str = ""
    max_columns_per_call: int = 60
    max_tokens_per_run: int = 2_000_000
    max_tokens_per_month: int = 20_000_000
    # The share of the month's budget kept for drafting (D-187): once the rest is used, Gaia stops asking for
    # second opinions and for explanations of failed jobs, so what is left goes to the drafts themselves.
    reserve_for_drafts: float = Field(default=0.2, ge=0.0, le=0.9)
    concurrency: int = 4
    # Not in Appendix A: USD per 1k tokens, used for the estimated cost in gaia_llm_calls (DECISIONS D-005).
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    fake_responses_dir: str | None = None
    # Ask the endpoint for JSON output: none (prompt only), json_object or json_schema (DECISIONS D-044).
    response_format: Literal["none", "json_object", "json_schema"] = "none"
    # The customer approved these endpoints (D-053, D-157). An install writes false until an admin approves them
    # in the app (Home, Get started); until then GAIA sends nothing to a model. A gaia.yaml written before
    # this setting existed was approved at install, so a missing key means approved.
    models_approved: bool = True
    # The help chat may ask the model (D-282). Off, it answers from the written help only.
    help_chat: bool = True


class PrivacyConfig(BaseModel):
    send_samples: bool = True
    max_sample_values: int = Field(default=20, le=20)
    max_value_chars: int = 200
    # The baseline only: masking is on unless an admin turns it off for a time-limited window with a reason
    # (D-150); mask_pii: false here or in saved settings is ignored.
    mask_pii: bool = True
    masking_off_max_hours: int = Field(default=24, ge=1, le=168)
    allow_masking_off: bool = True  # deploy-time only: false blocks turning masking off at all
    # Tag keys or values that mark a column sensitive; class.* and gaia_pii are always honored (D-118).
    honor_platform_pii_tags: list[str] = Field(default_factory=lambda: ["pii", "sensitive", "phi"])
    # Group that may read GAIA's PHI copies (quarantine tables, GAIA's schema): grant script sections 1c, 8.
    data_viewer_group: str = ""
    # The customer agreed that GAIA's schema holds copies of sensitive data (D-126, D-157). False until an admin
    # agrees in the app; until then GAIA keeps no samples. Missing (older gaia.yaml) = agreed at install.
    phi_store_acknowledged: bool = True

    @field_validator("data_viewer_group")
    @classmethod
    def _no_backticks(cls, v: str) -> str:
        if "`" in v:
            raise ValueError("privacy.data_viewer_group can't contain backticks")
        return v.strip()


class ReviewConfig(BaseModel):
    high_confidence: float = 0.85
    owner_threshold: float = 0.5
    close_alternative_gap: float = 0.15
    bulk_approve_min_confidence: float = 0.9
    # A second model checks each column meaning Gaia is sure about, one call per table (D-187).
    second_opinion: bool = True
    # Approve a column meaning without a person when Gaia is sure, the second model agrees and the column
    # holds nothing personal (D-187). Off unless an admin turns it on; every approval is in the audit log and
    # anyone who may approve can undo it.
    auto_approve: bool = False
    # Off: an admin can do every step alone, both halves of a two-person approval too, and each one is flagged in
    # the audit log. On: the same rules for admins as for everyone else (D-255).
    two_people: bool = False


class PublishConfig(BaseModel):
    mode: Literal["auto_on_approve", "manual"] = "auto_on_approve"
    comment_template: str = "{business_name}: {description}"
    write_tags: bool = False
    governed_mode: bool = False
    batch_size: int = 50
    overwrite_existing_column_comments: bool = False  # replace a column comment someone else wrote (D-142)
    # What Gaia makes stays in the catalog its data comes from; see GaiaConfig.home (D-264)
    beside_sources: bool = True


class DescriptionsConfig(BaseModel):
    """Table descriptions (D-140): AI drafts, people approve, Gaia writes the table comment."""

    draft: bool = True  # draft a description for each table with its column meanings
    write_to_catalog: bool = True  # write approved descriptions as the Unity Catalog table comment
    overwrite_existing: bool = False  # replace a table comment someone else wrote


class KeysConfig(BaseModel):
    """Primary keys and relationships (D-166): Gaia proposes, people approve, Unity Catalog gets the constraint."""

    propose: bool = True  # work out keys and relationships after the column meanings
    write_to_catalog: bool = True  # declare approved ones as (not enforced) constraints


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
    # After a check, work out a tested suggestion for each failing rule (D-189). No model call.
    suggest_fixes: bool = True
    # Draft corrections for the bad values and trace where they started (D-209). Nothing changes until a person
    # approves one; then the corrected data is a view in ``corrected_schema`` ("catalog.schema", empty = not set).
    draft_corrections: bool = True
    corrected_schema: str = ""

    @field_validator("corrected_schema")
    @classmethod
    def _corrected_schema(cls, v: str) -> str:
        v = v.strip()
        if v and (v.count(".") != 1 or not all(p.strip() for p in v.split("."))):
            raise ValueError("write it as catalog.schema")
        return v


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
    # Matching records across systems (D-211). A value more records than this share (or that repeats this often
    # inside one table) identifies nothing: a placeholder, a switchboard number.
    match_max_shared: int = Field(50, ge=2, le=1000)
    match_max_repeated: int = Field(5, ge=1, le=100)
    match_max_group: int = Field(
        200, ge=2
    )  # rules that join more records than this into one can't be approved
    match_max_unclear: int = Field(500, ge=1, le=5000)  # unclear pairs kept for people, the likeliest first
    match_max_drafts: int = Field(10, ge=0)  # rules drafted in one run; the rest are drafted when asked
    candidate_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "embedding": 0.3,
            "name": 0.3,
            "semantic_type": 0.2,
            "data_type": 0.1,
            "values": 0.1,
        }
    )


class ExternalSource(BaseModel):
    """A source that is neither in Unity Catalog nor a file drop (spec 12.5): flagged, never connected."""

    name: str
    system: str = ""  # e.g. "Mindbody API"
    landing_table: str  # catalog.schema.table GAIA expects once someone lands it
    feeds: list[str] = Field(default_factory=list)  # target names that need it
    note: str = ""


class FileDrop(BaseModel):
    """Files landing in a volume (spec 12.5): ingested with Auto Loader into a bronze table."""

    name: str  # bronze table name
    path: str  # /Volumes/<catalog>/<schema>/<volume>/<folder>
    format: Literal["csv", "json", "parquet"] = "csv"
    feeds: list[str] = Field(default_factory=list)


class PipelinesConfig(BaseModel):
    """Spec 12 (Pipelines). Settled decisions in 12.19."""

    # Decision 1. None = "git" when a Git remote is configured, else "gaia".
    prod_deploy: Literal["git", "git_then_gaia", "gaia"] | None = None
    git_remote: str = ""  # e.g. https://github.com/acme/data-pipelines
    release_branch: str = "main"
    # A reference only, never a value: {{secrets/<scope>/<key>}} holding a token that may open pull requests.
    git_token_secret: str = ""
    # Decision 5: bundle files live in the customer's workspace.
    workspace_path: str = "/Workspace/Shared/gaia/pipelines"
    dev_schema: str = ""  # catalog.schema targets land in for dev; see GaiaConfig.pipeline_dev_schema
    prod_schema: str = ""
    schedule: str = "0 0 5 * * ?"  # Quartz cron, daily 05:00
    timezone: str = "UTC"
    run_as_dev: str = ""  # service principal application ids
    run_as_prod: str = ""
    # Decision 6: monthly soft cap per pipeline (alerts at 80% and 100%, never stops).
    monthly_cost_alert: float = 500.0
    dbu_price: float = 0.7  # estimate only; billing data wins when it is readable
    error_action: Literal["quarantine", "drop", "fail", "warn"] = "quarantine"  # decision 2
    # sql_job: every target loads through SQL job tasks (a jobs-first customer). Existing tables always do.
    style: Literal["sdp", "sql_job"] = "sdp"
    # Quarantine tables hold whole failing rows (PHI): Delta retention and purge after this many days (D-126).
    quarantine_retention_days: int = Field(default=30, ge=1, le=2190)
    # On: the engineer who approved the code can't promote it (refused). Off is an admin exception for a
    # single-engineer team: self-promotion is then flagged and listed (D-135).
    promotion_second_person: bool = True
    external_sources: list[ExternalSource] = Field(default_factory=list)
    file_drops: list[FileDrop] = Field(default_factory=list)

    def deploy_mode(self) -> str:
        return self.prod_deploy or ("git" if self.git_remote else "gaia")

    @field_validator("git_token_secret")
    @classmethod
    def _secret_ref(cls, v: str) -> str:
        if v and not re.fullmatch(r"\{\{secrets/[^/{}]+/[^/{}]+\}\}", v.strip()):
            raise ValueError(
                "git_token_secret must be a secret reference like {{secrets/scope/key}}, not a token"
            )
        return v.strip()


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


class OwnerRule(BaseModel):
    """Tables that a group should own (Governance)."""

    tables: str = Field(min_length=1)  # a pattern like cat.schema.*
    group: str = Field(min_length=1)

    @field_validator("group")
    @classmethod
    def _group(cls, v: str) -> str:
        return check_group(v)


def is_group(name: str) -> bool:
    try:
        return bool(check_group(name))
    except ValueError:
        return False


def check_group(name: str) -> str:
    """A group's name, never one person or a service principal: access is given to groups (D-172)."""
    v = str(name or "").strip()
    if not v or "`" in v or "\n" in v:
        raise ValueError("Give a group name, without backticks.")
    if "@" in v or re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", v):
        raise ValueError("Choose groups only. Gaia doesn't give access to one person or a service principal.")
    return v


def check_viewer(name: str) -> str:
    """Who sees real values under a mask: a group, or one person by email (D-272). A workspace may have no group a
    mask can check, and its admin still has to see the values. Service principals are left out by their own setting."""
    v = str(name or "").strip()
    if re.fullmatch(r"[^\s`'\"\\@]+@[^\s`'\"\\@]+", v):
        return v.lower()
    return check_group(v)


class GovernanceConfig(BaseModel):
    """Governance module (D-170): who may see data. Nothing here changes a table; each change is a proposal
    that someone with the security role approves."""

    # catalog.schema that holds the mask and filter functions. Not GAIA's own schema: dropping a function a
    # table still uses makes the table unreadable.
    policy_schema: str = ""
    # Groups, or people by email, that see real values in masked columns. Empty = privacy.data_viewer_group.
    clear_groups: list[str] = Field(default_factory=list)
    # masks: GAIA attaches a mask to each column. policy_tags: the customer already runs tag-based (ABAC)
    # policies, so GAIA only proposes the tag those policies look for.
    protect_with: Literal["masks", "policy_tags"] = "masks"
    policy_tag_key: str = ""
    policy_tag_value: str = ""  # "" = the kind of data, like email or ssn
    # Groups that are too broad to read sensitive tables; GAIA proposes removing their table access.
    broad_groups: list[str] = Field(default_factory=lambda: ["account users"])
    owner_groups: list[OwnerRule] = Field(default_factory=list)
    # Kind of data (email, phone, birth_date) -> what people without access see, for new proposals. A kind that
    # isn't here gets GAIA's default.
    mask_styles: dict[str, str] = Field(default_factory=dict)
    # GAIA's jobs and pipelines keep seeing real values; otherwise profiles, rules and loads read masked ones.
    exempt_gaia_jobs: bool = True

    @field_validator("mask_styles")
    @classmethod
    def _known_styles(cls, v: dict[str, str]) -> dict[str, str]:
        known = {"redact", "last4", "email_domain", "hash", "year", "null"}
        bad = sorted({s for s in v.values() if s not in known})
        if bad:
            raise ValueError(f"unknown way to mask: {', '.join(bad)}")
        return v

    @field_validator("policy_schema")
    @classmethod
    def _two_part(cls, v: str) -> str:
        v = v.strip()
        if v and (len(v.split(".")) != 2 or not all(v.split(".")) or "`" in v):
            raise ValueError("governance.policy_schema must be catalog.schema")
        return v

    @field_validator("clear_groups")
    @classmethod
    def _viewers(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(check_viewer(x) for x in v if str(x).strip()))

    @field_validator("broad_groups")
    @classmethod
    def _groups(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(check_group(x) for x in v if str(x).strip()))

    @field_validator("policy_tag_key")
    @classmethod
    def _tag_key(cls, v: str) -> str:
        v = v.strip()
        if v.lower().startswith("gaia_"):
            raise ValueError(
                "Tags starting with gaia_ describe data. Use the tag your access policies look for."
            )
        return v


class DatabricksConfig(BaseModel):
    """Not in Appendix A (DECISIONS D-043). Jobs use their own Spark; the app and CLI use a SQL warehouse."""

    warehouse_id: str = ""
    # notification webhook for review assignments (incidents use quality.notify_webhook)
    notify_webhook: str = ""
    app_url: str = ""


class AuditConfig(BaseModel):
    """Audit evidence (D-102..D-106)."""

    legal_hold: bool = False  # blocks module purges, the demo reset and archive deletion
    audit_schema: str = ""  # catalog.schema for the append-only evidence tables; "" = GAIA's own schema
    admin_group: str = ""  # owns the audit schema and its tables; needed with audit_schema
    seal_lag_hours: int = Field(default=6, ge=1, le=48)  # newer rows aren't sealed yet (commit delay, skew)
    # A file outside GAIA's tables (e.g. an admin-owned /Volumes path) that each seal hash is appended to and
    # verify reads back (D-104). "" = none: then only the job output and webhook keep a copy.
    anchor_path: str = ""
    run_timeout_hours: int = Field(default=24, ge=1, le=168)  # a run 'running' longer is reported (D-112)
    known_principals: list[str] = Field(default_factory=list)  # may write evidence tables directly (D-117)
    platform_check: bool = True  # cross-check with Databricks table history and system.access.audit
    platform_lookback_days: int = Field(default=90, ge=1, le=365)
    reconcile_since: str = ""  # ISO time: item / audit reconciliation starts here; "" = everything (D-116)
    # Profile and KPI-observation history (not evidence): kept this long, the latest snapshot always (D-138).
    history_retention_days: int = Field(default=2190, ge=30, le=3650)
    # Daily archive (D-151): "" = the gaia_archive volume in the audit (or GAIA's) schema on Databricks,
    # .gaia/archive next to the state file locally.
    archive_path: str = ""
    archive_grace_hours: int = Field(default=1, ge=0, le=48)  # history tables: archived up to now minus this
    auditor_group: str = ""  # read-only auditor group for the grant script, section 1d (D-144)

    @field_validator("audit_schema")
    @classmethod
    def _two_part(cls, v: str) -> str:
        v = v.strip()
        if v and (len(v.split(".")) != 2 or not all(v.split("."))):
            raise ValueError("audit.audit_schema must be catalog.schema")
        return v

    @model_validator(mode="after")
    def _owner(self) -> AuditConfig:
        if self.audit_schema and not self.admin_group.strip():
            raise ValueError(
                "audit.admin_group is needed with audit.audit_schema: name the admin group that owns the audit tables."
            )
        if "`" in self.admin_group:
            raise ValueError("audit.admin_group can't contain backticks")
        if "`" in self.auditor_group:
            raise ValueError("audit.auditor_group can't contain backticks")
        return self


LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class LogsConfig(BaseModel):
    """Structured app logs (D-148): JSON lines on stderr and shipped to gaia_app_logs."""

    level: LogLevel = "INFO"  # shipped to gaia_app_logs
    console_level: LogLevel = "WARNING"  # stderr; GAIA_LOG_LEVEL overrides
    ship: bool = True
    batch_size: int = Field(default=100, ge=1, le=1000)
    flush_seconds: float = Field(default=5.0, ge=0.5, le=60)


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
    role: Literal["admin", "engineer", "owner", "viewer", "data_viewer", "security", "auditor"]
    scope: str = "*"


QUARTZ = re.compile(
    r"^\S+(\s+\S+){5,6}$"
)  # 6 or 7 fields: sec min hour day-of-month month day-of-week [year]


class JobSchedule(BaseModel):
    """A schedule saved in the app for one of GAIA's own jobs (D-155). The job principal applies it."""

    paused: bool = False
    cron: str | None = None  # Quartz cron, for jobs on a schedule
    timezone: str = "UTC"
    every_minutes: int | None = Field(default=None, ge=5, le=1440)  # periodic jobs (publish)

    @field_validator("cron")
    @classmethod
    def _quartz(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v and not QUARTZ.match(v):
            raise ValueError("cron must be a Quartz expression with 6 or 7 fields, like 0 30 2 * * ?")
        return v


class AutopilotConfig(BaseModel):
    """What Gaia does without being asked (D-181, D-182). Drafts and checks only: nothing here approves,
    builds, deploys or publishes."""

    enabled: bool = True  # start each drafting step as soon as its inputs are ready
    retry_failed_jobs: bool = True  # run a failed drafting or checking job again before asking a person
    max_retries_per_day: int = Field(default=2, ge=0, le=5)  # per job
    explain_failures: bool = True  # ask the model to say an unrecognised failure in plain words


class SqlConfig(BaseModel):
    """What SQL that a model wrote or a person typed may call (D-194). Set in gaia.yaml only."""

    # Functions allowed besides the built-in ones Gaia lists (services/sql_builtins.py): a built-in by its
    # name, or a function of your own by its full name, catalog.schema.function. A function someone created
    # can run any code as the app or the job, so name only ones whose owner you trust.
    extra_functions: list[str] = Field(default_factory=list)

    @field_validator("extra_functions")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        out = [str(x).replace("`", "").strip().lower() for x in v if x and str(x).strip()]
        bad = [x for x in out if not re.fullmatch(r"[a-z_]\w*|[^\s.]+\.[^\s.]+\.[a-z_]\w*", x)]
        if bad:
            raise ValueError(
                "sql.extra_functions takes a built-in function's name or catalog.schema.function, not "
                + ", ".join(bad)
            )
        return out


class GenieConfig(BaseModel):
    """A Genie space kept in step with approved work (D-188). Gaia writes it from what people approved, with
    no model call of its own, and asks Genie the certified KPIs as benchmark questions to score it."""

    enabled: bool = True  # nothing is created until some work is approved
    title: str = "Gaia: approved data"
    parent_path: str = ""  # workspace folder for the space; blank = the home folder of whoever runs the job
    max_tables: int = Field(default=25, ge=1, le=30)  # Genie answers best over a few well-described tables
    # A space per schema as well as the one for everything: when that one can't hold every approved table
    # (auto), whenever there is more than one schema (always), or not at all (never). D-192.
    per_schema: Literal["auto", "always", "never"] = "auto"
    # Groups that may ask the space questions. Empty = only whoever runs Gaia's jobs, and workspace admins.
    # It gives no access to data: Genie answers each person from the tables they can already read.
    share_with: list[str] = Field(default_factory=list)
    check: bool = True  # ask Genie the benchmark questions after the space changed
    max_benchmarks: int = Field(default=10, ge=0, le=100)  # each one is a question Genie answers
    check_hours: int = Field(default=24, ge=1)  # at least this long between two checks

    @field_validator("share_with")
    @classmethod
    def _groups(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(check_group(x) for x in v if str(x).strip()))


class NotificationsConfig(BaseModel):
    """Job failure emails (D-155): set on every GAIA job when schedules are applied."""

    failure_emails: list[str] = Field(default_factory=list)

    @field_validator("failure_emails")
    @classmethod
    def _emails(cls, v: list[str]) -> list[str]:
        out = [x.strip() for x in v if x and x.strip()]
        bad = [x for x in out if not re.fullmatch(r"[^@\s,]+@[^@\s,]+", x)]
        if bad:
            one = len(bad) == 1
            raise ValueError(
                f"{' and '.join(f'“{x}”' for x in bad)} {'is not an email address' if one else 'are not email addresses'}. "
                "One looks like name@company.com."
            )
        return out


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
    descriptions: DescriptionsConfig = Field(default_factory=DescriptionsConfig)
    keys: KeysConfig = Field(default_factory=KeysConfig)
    quality: QualityConfig = Field(default_factory=QualityConfig)
    mapping: MappingConfig = Field(default_factory=MappingConfig)
    semantics: SemanticsConfig = Field(default_factory=SemanticsConfig)
    pipelines: PipelinesConfig = Field(default_factory=PipelinesConfig)
    governance: GovernanceConfig = Field(default_factory=GovernanceConfig)
    databricks: DatabricksConfig = Field(default_factory=DatabricksConfig)
    ownership: OwnershipConfig = Field(default_factory=OwnershipConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    logs: LogsConfig = Field(default_factory=LogsConfig)
    schedules: dict[str, JobSchedule] = Field(default_factory=dict)  # job name -> saved schedule (D-155)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    autopilot: AutopilotConfig = Field(default_factory=AutopilotConfig)
    sql: SqlConfig = Field(default_factory=SqlConfig)
    genie: GenieConfig = Field(default_factory=GenieConfig)
    roles: list[RoleGrant] = Field(default_factory=list)
    modules: list[str] = Field(default_factory=list)

    def home(self, place: str, sources: Iterable[str]) -> str:
        """Where something made from ``sources`` goes when the setting says ``place`` (catalog.schema): there, or
        in the same schema of the catalog all the sources are in, when ``place`` is in a catalog Gaia reads other
        data from. One company's tables don't end up among another's (D-264). A catalog Gaia reads nothing from
        is a place people chose for everything, and stays."""
        own, _, schema = place.partition(".")
        froms = {str(s).split(".")[0].lower() for s in sources}
        if not (self.publish.beside_sources and schema and len(froms) == 1) or own.lower() in froms:
            return place
        if own.lower() not in self.catalogs_read():
            return place
        return f"{froms.pop()}.{schema}"

    def catalogs_read(self) -> list[str]:
        """The catalogs named in the scope. A pattern such as * names none."""
        cats = (p.split(".")[0].lower() for p in self.scope.include)
        return list(dict.fromkeys(c for c in cats if c and not set(c) & set("*?[")))

    def homes(self, place: str) -> list[str]:
        """Every schema that things with this setting can go to, the setting's own first."""
        return list(
            dict.fromkeys(
                [place, *(self.home(place, [f"{c}.x.y"]) for c in self.catalogs_read())] if place else []
            )
        )

    def pipeline_prod_schema(self, dev_catalog: str) -> str:
        """The schema a pipeline's production tables go to. ``home`` applies when dev and production share a
        catalog; when each has its own, the catalog says which one it is and not whose data it holds."""
        prod = self.pipelines.prod_schema
        dev = (self.pipelines.dev_schema or self.mapping.target_schema).split(".")[0].lower()
        if not prod or prod.split(".")[0].lower() != dev or dev_catalog.lower() == dev:
            return prod
        return self.home(prod, [f"{dev_catalog}.x.y"])

    def prod_schemas(self) -> list[str]:
        """Every schema that production tables can go to."""
        prod = self.pipelines.prod_schema
        return list(
            dict.fromkeys([prod, *map(self.pipeline_prod_schema, self.catalogs_read())] if prod else [])
        )

    def pipeline_dev_schema(self, built_in: str = "") -> str:
        """The schema a pipeline's dev tables go to. Mapping builds its approved tables in ``built_in``, and a
        pipeline can't replace a table it didn't make, so dev never shares that schema (D-229)."""
        dev = self.pipelines.dev_schema
        if built_in:
            dev = self.home(dev, [built_in])
        built_in = built_in or self.mapping.target_schema
        if dev and dev.lower() != built_in.lower():
            return dev
        return f"{built_in}_dev" if built_in else ""

    @model_validator(mode="after")
    def _policy_schema_apart(self) -> GaiaConfig:
        own = {f"{self.state.catalog}.{self.state.schema_}".lower(), self.audit.audit_schema.lower()}
        if self.governance.policy_schema and self.governance.policy_schema.lower() in own:
            raise ValueError(
                "governance.policy_schema can't be Gaia's own schema: removing Gaia would make masked tables unreadable"
            )
        return self


def load_config(path: str | Path) -> GaiaConfig:
    with open(path) as fh:
        raw = yaml.safe_load(fh) or {}
    return GaiaConfig.model_validate(raw)


# -- Settings changed in the app (D-059, D-071) ---------------------------------------------------------

# section -> fields an admin may change in the app (None: every field of the section). ``state``,
# ``platform`` and ``adapter`` are deploy-time only: the app needs them to find its own tables. So is ``sql``:
# which functions unreviewed SQL may call is not a choice to make from inside the app (D-194).
EDITABLE: dict[str, set[str] | None] = {
    "scope": None,
    "context": {"query_history_days", "lineage_hops", "query_history_table"},
    "llm": {
        "chat_endpoint",
        "embed_endpoint",
        "review_endpoint",
        "reserve_for_drafts",
        "max_tokens_per_run",
        "max_tokens_per_month",
        "concurrency",
        "response_format",
        "max_columns_per_call",
        "cost_per_1k_input",
        "cost_per_1k_output",
        "models_approved",
        "help_chat",
    },
    # mask_pii is not here: masking goes off only through a time-limited window with a reason (D-150)
    "privacy": {
        "send_samples",
        "masking_off_max_hours",
        "max_sample_values",
        "honor_platform_pii_tags",
        "data_viewer_group",
        "phi_store_acknowledged",
    },
    "review": None,
    "ownership": None,
    "publish": {
        "mode",
        "beside_sources",
        "comment_template",
        "write_tags",
        "governed_mode",
        "overwrite_existing_column_comments",
        "batch_size",
    },
    "profile": None,
    "descriptions": None,
    "keys": None,
    "quality": {
        "max_dryrun_fail_rate",
        "anomaly_window_runs",
        "anomaly_z",
        "notify_webhook",
        "default_freshness_hours",
        "monitor_min_history",
        "score_weights",
        "suggest_fixes",
        "draft_corrections",
        "corrected_schema",
    },
    "pipelines": {
        "prod_deploy",
        "git_remote",
        "release_branch",
        "git_token_secret",
        "workspace_path",
        "dev_schema",
        "prod_schema",
        "schedule",
        "timezone",
        "run_as_dev",
        "run_as_prod",
        "monthly_cost_alert",
        "dbu_price",
        "error_action",
        "external_sources",
        "file_drops",
        "style",
        "promotion_second_person",
        "quarantine_retention_days",
    },
    "mapping": {
        "target_schema",
        "write_mode",
        "sample_rows",
        "row_count_tolerance",
        "reconcile_tolerance",
        "reconcile_sample",
        "match_max_shared",
        "match_max_repeated",
        "match_max_group",
        "match_max_unclear",
        "match_max_drafts",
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
    "governance": None,
    "databricks": {"notify_webhook", "app_url"},
    # audit_schema, admin_group, seal_lag_hours and anchor_path are deploy-time only (D-105). known_principals
    # and reconcile_since clear findings, so a change needs a note and sends a notice (D-155).
    "audit": {
        "legal_hold",
        "history_retention_days",
        "run_timeout_hours",
        "auditor_group",
        "known_principals",
        "reconcile_since",
    },
    "logs": {"level", "console_level"},
    "schedules": None,
    "notifications": {"failure_emails"},
    "autopilot": None,
    "genie": None,
}
# Audit keys that change what the nightly check reports: each change is announced (D-155).
SENSITIVE_AUDIT_KEYS = ("known_principals", "reconcile_since")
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
