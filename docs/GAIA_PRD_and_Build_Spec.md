# GAIA: Product Requirements and Build Spec

**AI-first data modernization accelerator for Databricks**
Version 0.3 · December 18, 2026 · Scope: Databricks only · Owner: Rahil, Director of Data Solutions, Insight Global
Status: draft for a build agent to implement and test

> **For the build agent.** This document is the whole brief. Read Sections 1 to 5 for intent and principles, then build in the order of Section 14. **v1 targets Databricks only; do not build anything for Microsoft Fabric.** Keep platform code behind the adapter interfaces in Section 6 so another platform can be added later without touching the shared logic. Every module has acceptance criteria. Where this spec names a platform API, command or syntax, treat it as the intended approach and **check it against the current platform documentation before you code against it**: Databricks and Fabric change often, and several features named here are in preview. When the docs disagree with this spec, follow the docs and note the change in `docs/DECISIONS.md`. Stop and ask a human at the points listed in Section 14.3.

---

## Contents

1. Summary
2. Problem and opportunity
3. Goals, non-goals and success metrics
4. Users and roles
5. Product principles
6. Architecture
7. Repository layout
8. GAIA Core
9. Module: Data Quality
10. Module: Data Mapping
11. Module: Semantic Definitions (KPI library and column definitions)
12. Module: Pipelines, in its own file: [`GAIA_Pipelines_Module_Spec.md`](GAIA_Pipelines_Module_Spec.md) ("12.x" references mean that file; the sections below keep their numbers)
12. User interface
13. Security, privacy and cost controls
14. Build plan, milestones and acceptance tests
15. Test data and local development
16. Open questions
17. Appendices: config, DDL, rule format, prompt contracts, examples

---

## 1. Summary

GAIA is an installable accelerator that Insight Global's Data Solutions team drops into a customer's own Databricks workspace to do the slow, manual parts of data modernization with AI, while people stay in control.

It has one **Core** and three **modules**. Customers install the Core plus only the modules they need.

| Part | What it does | Where it sits in our 15 steps |
|---|---|---|
| **Core** | Reads the catalog, lineage and query history, figures out what every column means, runs the review and approval flow, writes approved meanings back to the catalog, and catches drift | Step 3 (source profiling), step 12 (catalog and lineage) |
| **Data Quality** | Profiles tables, drafts quality rules, runs the approved rules on every load, flags anomalies and explains them in plain English | Step 7 (quality rules), step 10 (test against the source) |
| **Data Mapping** | Proposes source-to-target mappings, explains them, and writes the transform code once approved | Steps 4 and 5 (data model, source the data) |
| **Semantic Definitions** | Finds every version of each KPI across existing queries and reports, shows how they differ, gets one approved, and publishes it as a governed metric | Steps 13 and 14 (shared business terms, every metric defined once) |

The operating rule everywhere: **AI drafts, people approve.** No rule goes live, no definition is published and no data changes until a named person says yes. Approved rules run as plain code, with no AI in the execution path.

The name: Gaia is the earth, the ground everything stands on. It pairs with IG Labs' **Helios** (the sun up top). Gaia builds the trusted foundation, and Helios powers and governs the AI on top of it.

## 2. Problem and opportunity

Data modernization stalls on the same manual work at every customer:

- **Profiling and understanding sources.** An engineer queries table after table to work out what `C_O_D` or `MBR_STS_CD` means, then chases business people for answers. It takes days to weeks.
- **Quality rules.** Engineers hand-write hundreds of checks in SQL or Python, wire them into pipelines, and rewrite them when sources change.
- **Mappings.** Field-to-field mapping lives in spreadsheets, then gets hand-coded. It's tedious and error-prone.
- **Metric definitions.** "Revenue" is defined ten ways across thousands of reports (Lurie Children's has about 3,500 reports across 300+ workspaces). Nobody can say which one is right, and AI agents built on top inherit the confusion.

Our 2027 vision is "Data Solutions turns every data investment into the trusted foundation for growth and AI." The Tech Solutions group's 2027 priority is to lead every engagement and delivery with AI. GAIA turns both into a tool the team can install, demo and reuse.

**Business outcomes we want:**
- Cut the time for profiling, quality rules, mapping and metric definition on a use case by at least half.
- A visible quality score that rises as we modernize, which feeds the AI Data Readiness Scorecard.
- Governed metrics and column definitions that Genie and the IG Labs Ontology Builder can stand on.
- A reusable accelerator that differentiates our Data Modernization offer and shortens time to first value.

## 3. Goals, non-goals and success metrics

### 3.1 Goals (v1)

1. Install the Core and any mix of modules into a customer's Databricks workspace with one command per module, creating every table it needs.
2. Keep all logic in a shared Python package with platform code behind adapters, so a second platform could be added later without a rewrite.
3. Infer the business meaning of every in-scope column, with a confidence score and the evidence behind it, from the data, the catalog, lineage and query history, with no up-front labelling.
4. Give engineers and business owners one review screen where they approve, edit, reject or reassign every AI proposal.
5. Write approved meanings, rules and KPIs back to the platform's native catalog and semantic objects automatically.
6. Detect drift when someone changes a published definition outside GAIA, and route it back through approval.
7. Keep data inside the customer's platform: AI calls go only to model serving endpoints in the customer's Databricks workspace.

### 3.2 Non-goals (v1)

- **Microsoft Fabric.** Not in v1. The adapter interfaces leave room for it later, but build and test nothing for Fabric now.
- A standalone multi-cloud SaaS. GAIA runs **inside the customer's Databricks workspace** (decision made Dec 16, 2026). A standalone app in the customer's cloud may come later.
- Snowflake, BigQuery or other platforms.
- Code conversion for platform migration (for example, legacy SQL or ETL to Databricks). That's a separate offer.
- Changing data without a person, or changing source data at all. GAIA drafts corrections; a person approves each one, and it shows in a corrected view, never in the source or the loaded table (D-209).
- Entity resolution or master data matching at scale. That's a v2 extension of the Mapping module.
- Replacing a full data catalog product. GAIA writes into the platform's catalog; it isn't one.

### 3.3 Success metrics (measured in pilots)

| Metric | Target |
|---|---|
| Columns with a correct AI meaning, accepted with no edit | ≥ 70% |
| Columns routed to the right reviewer (engineer or business owner) | ≥ 90% |
| Reviewer time per column (median) | < 20 seconds for high-confidence items |
| Proposed quality rules accepted (as-is or edited) | ≥ 60% |
| Mappings accepted with no edit | ≥ 60% |
| KPI variants found vs. a hand audit of the same sample | ≥ 85% recall |
| Install time on a prepared workspace, Core plus one module | < 30 minutes |
| AI cost per 100 profiled tables | Logged and reported; budget set per engagement |

## 4. Users and roles

| Role | Who | What they do in GAIA |
|---|---|---|
| **GAIA Admin** | IG data engineer or architect | Installs, configures scope, models and thresholds, runs jobs, manages roles |
| **Engineer reviewer** | IG or customer data engineer | Approves or edits technical items: meanings with high confidence, quality rules, mappings |
| **Business owner** (data steward) | Customer business SME | Decides ambiguous meanings and KPI definitions: "Is this order date or ship date?" "Does revenue include returns?" |
| **Viewer** | Anyone with access | Reads definitions, scores and incidents |
| **Platform admin** | Customer Databricks workspace or account admin | Grants the service principal its permissions, enables system tables or admin APIs |

Roles are stored in GAIA (`gaia_roles`), scoped by catalog, schema or table pattern. Platform permissions stay the source of truth for data access; GAIA roles only control who can approve what.

## 5. Product principles

1. **AI drafts, people approve.** Every AI output is a proposal with a confidence score, evidence and a status. Nothing reaches production or the catalog without an approval by a named person, and every approval is audited.
2. **Deterministic in production.** Approved quality rules, mappings and metrics run as plain code (SQL or PySpark). The model is used for drafting, explaining and summarizing only.
3. **Data stays home.** GAIA runs as jobs, apps and functions inside the customer's workspace. AI calls go to model serving endpoints in the customer's workspace. Sample values sent to a model are minimized and masked (Section 13.2).
4. **Platform-native output.** Approved work lands where people already look: Unity Catalog column comments, tags and metric views.
5. **Modular.** Core plus independent modules. Each module installs, upgrades and uninstalls on its own. Modules share Core's meanings, so each module added makes the others smarter.
6. **Write once, wrap twice.** All logic lives in one Python package (`gaia`). Databricks specifics sit behind adapters, so the shared logic never imports platform code.
7. **Idempotent and re-runnable.** Every install, setup and job can run again safely. Schema changes go through versioned migrations.
8. **Explain everything.** Every proposal shows *why* (the evidence), and every incident says what broke and the likely cause in plain English.
9. **Measure the AI.** Every model call is logged with tokens, latency and estimated cost, so spend stays visible and governable.

## 6. Architecture

### 6.1 Logical view

```mermaid
flowchart LR
  subgraph Platform["Customer Databricks workspace"]
    direction LR
    subgraph Sources["Customer data"]
      T[(Tables)]
      CAT[Catalog / lineage / query history]
      RPT[Reports and dashboards]
    end
    subgraph GAIA["GAIA (installed)"]
      direction TB
      CORE["Core: context collector, meaning inference, review service, publisher, drift"]
      DQ["Quality module"]
      MAP["Mapping module"]
      SEM["Semantics module"]
      STATE[(GAIA state store)]
      LLM["LLM gateway"]
      UI["Review UI"]
    end
    EP["Model serving endpoint"]
  end
  T --> CORE
  CAT --> CORE
  RPT --> SEM
  CORE <--> STATE
  DQ <--> STATE
  MAP <--> STATE
  SEM <--> STATE
  CORE --> LLM
  DQ --> LLM
  MAP --> LLM
  SEM --> LLM
  LLM --> EP
  UI <--> STATE
  CORE -- "approved meanings" --> CAT
  SEM -- "approved KPIs" --> CAT
  DQ -- "approved rules run on" --> T
```

### 6.2 Layers

| Layer | Responsibility | Shared or platform-specific |
|---|---|---|
| `gaia.domain` | Data models (pydantic), statuses, review contract, rule and mapping formats | Shared |
| `gaia.services` | Profiling logic, meaning inference, rule drafting, rule compilation, anomaly detection, mapping, KPI discovery, drift comparison | Shared |
| `gaia.llm` | LLM gateway interface, prompt templates, JSON schema validation, retries, call logging | Shared interface; Databricks backend |
| `gaia.adapters.databricks` | State store, context collector, publisher, job runtime helpers | Databricks |
| `gaia.readers` | Report and query readers (query history, AI/BI, Power BI, Tableau) | Mostly shared |
| UI shell | Review screens | Databricks App |
| Installer | Declarative Automation Bundles, one per module | Databricks |

### 6.3 Databricks building blocks

| Concern | Databricks |
|---|---|
| Compute for jobs | Jobs on serverless or job compute, running notebooks or Python wheel tasks |
| State store | Delta tables in a Unity Catalog schema (default `<catalog>.gaia`) |
| Schema and column metadata | `information_schema` (catalog-level and `system.information_schema`) |
| Lineage | `system.access.table_lineage`, `system.access.column_lineage` |
| Query history | `system.query.history` (statement text) |
| LLM | Model serving endpoints (OpenAI-compatible client via the Databricks SDK), or `ai_query` in SQL for batches |
| Embeddings | Embedding model serving endpoint |
| Write-back of column meanings | `ALTER TABLE … ALTER COLUMN … COMMENT` (and `COMMENT ON TABLE`) in Unity Catalog |
| Governed metrics | Unity Catalog metric views (`CREATE VIEW … WITH METRICS LANGUAGE YAML`) |
| Review UI | Databricks App (Python, Streamlit for v1) |
| Install | Declarative Automation Bundles (formerly Databricks Asset Bundles): `databricks bundle deploy` per module |
| Identity | Service principal for jobs and the app; app forwards the signed-in user's identity for attribution |

## 7. Repository layout

```
gaia/
├── README.md
├── pyproject.toml                  # builds the `gaia` wheel (Python 3.11+)
├── docs/
│   ├── DECISIONS.md                # every deviation from this spec, with reason
│   ├── INSTALL_DATABRICKS.md
│   └── RUNBOOK.md
├── src/gaia/
│   ├── domain/                     # pydantic models, enums, review contract
│   ├── services/
│   │   ├── profiling.py
│   │   ├── meanings.py
│   │   ├── review.py
│   │   ├── publish.py
│   │   ├── drift.py
│   │   ├── quality/                # drafting, compiler, executor, anomalies, scoring
│   │   ├── mapping/                # candidates, proposals, codegen, validation
│   │   └── semantics/              # discovery, parsing, clustering, definitions, publish
│   ├── llm/
│   │   ├── gateway.py              # interface + call logging + validation
│   │   ├── backends/               # databricks.py, fake.py
│   │   └── prompts/                # versioned templates (*.md) + JSON schemas
│   ├── readers/                    # query_history.py, aibi.py, powerbi.py, tableau.py
│   ├── adapters/
│   │   ├── base.py                 # StateStore, ContextCollector, Publisher, Runtime protocols
│   │   ├── databricks/
│   │   └── local/                  # SQLite + local Spark, for tests and demos
│   └── migrations/                 # ordered DDL per store dialect
├── platforms/
│   ├── databricks/
│   │   ├── core/                   # bundle: databricks.yml, jobs, app/
│   │   ├── quality/                # bundle
│   │   ├── mapping/                # bundle
│   │   └── semantics/              # bundle
├── demo/
│   ├── generate_demo_data.py       # synthetic messy data (Section 15)
│   └── golden/                     # expected meanings, issues, KPI variants
└── tests/
    ├── unit/
    ├── contract/                   # adapter conformance tests (same suite for every adapter)
    └── e2e/                        # local end-to-end with FakeLLM
```

**Engineering standards:** Python 3.11+, type hints everywhere, pydantic v2 for models, `ruff` and `mypy`, `pytest`. No platform import inside `gaia.domain` or `gaia.services`; platform code lives only under `adapters`, `llm/backends` and `platforms`. `sqlglot` for SQL parsing (dialects `databricks` and `tsql`). Every service is testable locally with `adapters/local` and `llm/backends/fake.py`.

## 8. GAIA Core

### 8.1 Responsibilities

1. Configuration and module registry.
2. State store (tables, migrations, audit).
3. Context collector: schema, stats, lineage, query usage, existing comments.
4. LLM gateway.
5. Column meaning inference.
6. Review service (the review contract every module follows).
7. Publisher: writes approved items to the platform.
8. Drift detector.
9. Review UI shell and roles.

### 8.2 Configuration

One file, `gaia.yaml`, versioned with the install (full example in Appendix A). Key settings:

- `platform`: `databricks` (the only value in v1)
- `state`: where GAIA's tables live (catalog and schema)
- `scope`: include and exclude patterns for catalogs, schemas and tables
- `llm`: backend, model or endpoint names for chat and embeddings, token budget per run, max concurrency
- `privacy`: sample size, masking rules, PII tags to honor, `send_samples: true|false`
- `review`: confidence thresholds, who reviews what, bulk-approve allowed above a threshold
- `publish`: `mode: auto_on_approve | manual`, `governed_mode: true|false` (Section 8.9)
- `modules`: which modules are installed (written by each module's installer)

### 8.3 State store

GAIA keeps its own record of every proposal, decision and run. Tables are Delta tables in a Unity Catalog schema. Full DDL is in Appendix B. JSON is stored as text.

**Core tables**

| Table | Purpose |
|---|---|
| `gaia_install` | Installed modules, versions, config snapshot, installed by and when |
| `gaia_roles` | Principal (user or group), role (`admin`, `engineer`, `owner`, `viewer`), scope pattern |
| `gaia_assets` | Tables in scope: identity, owner, row count estimate, `schema_hash`, last profiled |
| `gaia_profiles` | Latest column profile per asset (stats as JSON) |
| `gaia_column_meanings` | AI-proposed and approved meaning per column (follows the review contract) |
| `gaia_runs` | Every job run: module, job, status, stats |
| `gaia_llm_calls` | Every model call: purpose, model, prompt version, tokens, latency, estimated cost, status |
| `gaia_audit_log` | Every state change: actor, actor type (`user`, `service`, `ai`), entity, before, after |
| `gaia_drift_events` | Mismatches between the platform and GAIA's published values |

**Migrations.** `src/gaia/migrations/<dialect>/NNNN_description.sql`. The setup job applies pending migrations in order and records them in `gaia_install`. Migrations must be additive in v1 (no destructive changes).

### 8.4 The review contract

Every reviewable item in every module (column meanings, quality rules, mappings, KPI definitions) carries the same columns and follows the same lifecycle, so one review queue can show them all.

**Standard review columns:** `status`, `confidence` (0 to 1), `evidence_json`, `rationale`, `proposed_by` (model and prompt version, or a user), `proposed_at`, `assigned_role`, `assigned_to`, `reviewer`, `reviewed_at`, `review_note`, `version`, `is_current`, `published_at`, `published_hash`.

**Lifecycle**

```mermaid
stateDiagram-v2
  [*] --> proposed: AI or human drafts
  proposed --> needs_owner: low confidence or business question
  proposed --> approved: engineer approves (may edit)
  needs_owner --> approved: business owner decides
  proposed --> rejected
  needs_owner --> rejected
  approved --> published: publisher writes to platform
  published --> drifted: platform value changed outside GAIA
  drifted --> proposed: drift becomes a new proposal
  published --> superseded: newer version approved
  rejected --> [*]
  superseded --> [*]
```

**Rules**
- An edit by a reviewer creates a new `version` of the item; the AI's original stays in history.
- Approving requires the reviewer's role to cover the item's scope (`gaia_roles`).
- Bulk approve is allowed only for items at or above `review.bulk_approve_min_confidence` (default 0.9) and only for engineers.
- `gaia_v_review_queue` is a view that unions the pending items of every installed module with a common shape: `module`, `item_type`, `item_id`, `asset`, `title`, `summary`, `confidence`, `status`, `assigned_role`, `assigned_to`, `proposed_at`.

### 8.5 Context collector

Builds a **context packet** per table that every module reuses. Interface (`adapters/base.py`):

```python
class ContextCollector(Protocol):
    def list_assets(self, scope: Scope) -> list[AssetRef]: ...
    def describe(
        self, asset: AssetRef
    ) -> TableSchema: ...  # columns, types, nullability, existing comments, tags
    def profile(self, asset: AssetRef, cfg: ProfileConfig) -> TableProfile: ...
    def lineage(self, asset: AssetRef) -> Lineage: ...  # upstream/downstream tables and column-level edges
    def query_usage(
        self, asset: AssetRef, days: int
    ) -> QueryUsage: ...  # joins, filters, aliases, group-bys seen in queries
    def neighbors(self, asset: AssetRef) -> list[AssetRef]: ...  # same schema + lineage neighbors
```

**Profiling (`services/profiling.py`, runs as a Spark job):** row count; per column: null %, distinct count (approximate for large tables), min and max, top-k values (k ≤ 20), length stats for strings, pattern shapes (for example `AAA-9999`, `9999-99-99`), share of values matching common types (date, email, phone, ZIP, currency). Sample with `TABLESAMPLE` or row limits above `profile.max_rows` (default 5 million). Store in `gaia_profiles`.

**Query usage (`readers/query_history.py`):** pull statements that reference the asset from query history (last N days, default 90), parse with `sqlglot`, and extract: join keys and partner tables, filter predicates per column, column aliases (`C_O_D AS order_date` is gold), aggregations and group-bys. Keep counts, not full statements, in the packet.

**Lineage:** table and column edges upstream and downstream one hop by default (`context.lineage_hops`).

### 8.6 LLM gateway

```python
class LLMGateway(Protocol):
    def complete_json(
        self, purpose: str, prompt: str, schema: type[BaseModel], *, max_tokens: int | None = None
    ) -> BaseModel: ...
    def embed(self, texts: list[str]) -> list[list[float]]: ...
```

- **Backends:** `databricks` (model serving endpoint via the Databricks SDK's OpenAI-compatible client, or `ai_query` for SQL batches; endpoint names from config, so the customer can choose Claude, Llama or their own model) and `fake` (deterministic, reads canned responses for tests).
- **Structured output:** request JSON matching the pydantic schema where the backend supports it; always validate; on failure retry once with the validation error appended, then mark the item `ai_failed` and continue.
- **Prompts** live in `llm/prompts/<purpose>.v<N>.md` with a sibling JSON schema. The prompt version is stored on every item it produces.
- **Budget:** stop a run when `llm.max_tokens_per_run` is reached; record the remainder as `pending_ai`.
- **Logging:** every call writes to `gaia_llm_calls`. Never log raw sample values; log a hash of the prompt.
- **Batching:** group columns of one table into one call (default up to 60 columns per call); split wide tables.
- **Caching:** skip re-inference when the table's `schema_hash` and profile signature haven't changed, unless forced.

### 8.7 Column meaning inference

**Job:** `gaia-core-infer-meanings` (on demand, and on schedule for new or changed assets).

**Input per table:** the context packet from 8.5, plus already-approved meanings for related columns (same column name elsewhere, upstream columns via lineage) as known facts, plus the customer glossary if one was imported.

**Output per column (prompt contract in Appendix D.1):** `business_name`, `description` (one or two plain sentences), `semantic_type` (enum: identifier, foreign_key, date, timestamp, amount, quantity, percentage, code, category, flag, name, address, email, phone, free_text, other), `unit` (if any), `pii` (none, possible, likely), `confidence` (0 to 1), `evidence` (two to five short strings naming the clue, for example "values are dates 2019–2026", "aliased as order_date in 41 queries", "lineage: from ORDERS.ORDER_DT in source CRM"), `alternatives` (other plausible meanings with confidences), `question_for_owner` (filled when ambiguous).

**Routing** (thresholds configurable):
- confidence ≥ 0.85 and no close alternative → `proposed`, assigned to `engineer`, bulk-approvable at ≥ 0.9
- 0.5 to 0.85 → `proposed`, assigned to `engineer`
- < 0.5, or the top two alternatives within 0.15 of each other, or `question_for_owner` set → `needs_owner`, assigned to the table's business owner (from `gaia_assets.owner`, else the admin)

**Deterministic pre-pass (before the model):** exact matches against already-approved meanings (same table and column across environments, or a column fed 1:1 by an approved upstream column) are proposed with confidence 0.95 and evidence "inherited from …", with no model call.

**Acceptance (Core inference):** on the demo dataset (Section 15), ≥ 70% of columns match the golden meaning, every proposal has at least two evidence strings, and every golden "ambiguous" column lands in `needs_owner`.

### 8.8 Publisher

When an item becomes `approved` and `publish.mode = auto_on_approve`, the publisher writes it to the platform and sets `published_at` and `published_hash` (hash of the exact text written).

- Column meaning → `ALTER TABLE <cat>.<sch>.<tbl> ALTER COLUMN <col> COMMENT '<business_name>: <description>'`. The comment format is configurable (`publish.comment_template`).
- Table summary (optional) → `COMMENT ON TABLE <cat>.<sch>.<tbl> IS '<summary>'`.
- Optional Unity Catalog tags for `semantic_type` and `pii` (`ALTER TABLE … ALTER COLUMN … SET TAGS (…)`), behind `publish.write_tags`.
- KPIs → metric views (Section 11.6).

**Rules:** escape quotes; write in small batches; on failure set status back to `approved` with `publish_error` and retry next run; never overwrite a platform value that differs from GAIA's last `published_hash` without going through drift (8.9).

### 8.9 Drift detector

**Job:** `gaia-core-drift` (daily by default).

1. For each published item, read the current platform value (column comment, tags, metric view definition).
2. Compare its hash with `published_hash`.
3. On mismatch, write `gaia_drift_events`, set the item to `drifted`, and create a new `proposed` version holding the platform's value, assigned to the item's owner: "Someone changed this outside GAIA. Keep their change or restore the approved one?"
4. Look up who changed it in `system.access.audit` where available and attach it as evidence.

**Governed mode (optional):** the install script can output (not execute) the grants that make GAIA's service principal the only writer of comments on governed tables. A platform admin applies them. Default off.

### 8.10 Core jobs

| Job | Trigger | What it does |
|---|---|---|
| `gaia-core-setup` | Install and upgrade | Creates the schema, applies migrations, seeds roles from config, registers Core |
| `gaia-core-discover` | Daily and on demand | Lists in-scope assets, detects new and changed tables (`schema_hash`) |
| `gaia-core-profile` | After discover | Profiles new or changed assets |
| `gaia-core-infer-meanings` | After profile | Proposes meanings for unmeaning'd or changed columns |
| `gaia-core-publish` | On approval (UI calls it) and every 15 minutes as a sweep | Writes approved items to the platform |
| `gaia-core-drift` | Daily | Section 8.9 |

## 9. Module: Data Quality

### 9.1 What it does

Proposes quality rules for each in-scope table from its profile and its approved column meanings, lets people approve them, runs the approved rules deterministically on every load, scores each table, flags anomalies over time, and explains failures in plain English.

### 9.2 Flow

```mermaid
sequenceDiagram
  participant J as Draft job
  participant L as LLM
  participant S as State store
  participant R as Reviewer
  participant E as Executor (every load)
  participant A as Anomaly + explain job
  J->>S: read profile + approved meanings
  J->>J: baseline rules (code)
  J->>L: business rules (with evidence)
  J->>J: dry-run each rule on current data (fail rate)
  J->>S: write proposed rules
  R->>S: approve / edit / reject
  E->>S: read approved rules
  E->>E: run as Spark SQL, no AI
  E->>S: write results + scores
  A->>S: compare with history
  A->>L: explain incidents
  A->>S: write incidents (plain English)
```

### 9.3 Rule drafting

**Baseline rules (deterministic code, no model):**
- `not_null` when null % is 0 and the meaning's semantic type is an identifier, a key or a required date
- `unique` when distinct count equals row count for identifiers
- `accepted_values` for codes and categories with ≤ 50 distinct values (the observed set)
- `range` for amounts and quantities (observed p0.1 to p99.9, widened by a margin)
- `pattern` when ≥ 99% of values share one pattern shape
- `freshness` on the table's latest timestamp column, from load cadence

**Business rules (model):** given the meanings, the profile and the baseline rules, the model proposes rules a person would expect, each with a rationale. Examples: "order date not in the future", "ship date on or after order date", "state code is a valid US state", "member ID exists in the members table" (referential, using lineage and query joins), "refund amount ≤ original amount".

**Dry run:** every proposed rule runs once on current data before review, and the reviewer sees "this rule would fail 2.3% of rows today (1,204 rows)", with a few masked example failures. A proposed rule that would fail more than `quality.max_dryrun_fail_rate` (default 20%) is labelled "likely data issue or wrong rule" so the reviewer decides which.

### 9.4 Rule format

Rules are stored as rows in `gaia_dq_rules`, and can be exported or imported as YAML. The format is GAIA's own, plain and portable (Appendix C).

Supported `rule_type` values (v1): `not_null`, `unique`, `unique_combination`, `accepted_values`, `range`, `pattern`, `max_length`, `not_future`, `column_comparison` (for example `ship_date >= order_date`), `referential` (value exists in another table's column), `freshness`, `row_count_change` (vs previous load, percentage), `custom_sql` (a boolean SQL expression per row, or a dataset-level SQL returning a pass flag; human-authored or approved only).

Each rule has `severity`: `warn` or `error`.

### 9.5 Execution

- `gaia.quality.compiler` turns each approved rule into a Spark SQL boolean expression (row rules) or an aggregate query (dataset rules).
- Job `gaia-dq-run`: for each asset with approved rules, one pass computes all row-rule failures with conditional aggregates, then dataset rules. Writes `gaia_dq_results` (rows checked, rows failed, fail rate, pass flag, up to five masked failure samples).
- **Pipeline hook:** `gaia.quality.check(table_or_df, fail_on="error") -> DQReport` for use inside customer pipelines. With `fail_on="error"`, it raises when an error-severity rule fails, so a pipeline can stop before bad data spreads.
- **Optional on Databricks:** an adapter that exports approved GAIA rules to Databricks Labs DQX format, for teams already standardized on DQX. GAIA's own executor stays the default.

### 9.6 Scores (feeds the AI Data Readiness Scorecard)

Per asset per run: `completeness` (share of not-null rules passing, weighted by rows), `validity` (accepted values, range, pattern, comparisons), `uniqueness`, `consistency` (referential), `timeliness` (freshness), and `overall` (weighted mean; weights in config). Stored in `gaia_dq_scores`. The trend over time is the "quality going up as we modernize" proof.

### 9.7 Anomalies and explanations

Job `gaia-dq-monitor` (after each run):
1. **Detect (statistical, no model):** for each rule and each column's key stats (null %, distinct count, row count), compare the latest value with the trailing window (default 14 runs) using a robust z-score (median and MAD). Flag when |z| ≥ 4 or a rule flips from pass to fail. Also flag schema changes (new, dropped or retyped columns from `schema_hash`).
2. **Explain (model):** for each incident, send the incident, recent history, recent schema changes, upstream tables that changed (lineage plus their last-update times) and the column meaning. The model returns a plain-English `summary` ("Blanks in ZIP code jumped from 1% to 20% after last night's load"), `likely_cause`, `suggested_action` and optionally a proposed new or changed rule (which enters review as a normal proposal).
3. Write `gaia_dq_incidents` (status `open`, `acknowledged`, `resolved`, `dismissed`).
4. Notifications: email or Teams or Slack webhook from config (v1: one webhook URL).

### 9.8 Module tables

`gaia_dq_rules` (review contract), `gaia_dq_results`, `gaia_dq_scores`, `gaia_dq_incidents`, `gaia_dq_fixes`, `gaia_dq_corrections` (review contract), `gaia_dq_corrected`, `gaia_dq_origins`. DDL for the first four in Appendix B; for the rest see `migrations/databricks/quality`.

### 9.9 Acceptance criteria (Quality)

1. On the demo data, drafting proposes rules that would catch at least 8 of the 10 planted issues (Section 15), each with a dry-run fail rate.
2. Approved rules run with no model calls (verified by `gaia_llm_calls` showing zero calls from `gaia-dq-run`).
3. The executor checks a 10-million-row table with 30 rules in one pass (one scan per asset for row rules).
4. Injecting a new issue into the demo data (raise ZIP blanks from 1% to 20%) produces one incident with a correct plain-English summary within the next monitor run.
5. `gaia.quality.check(..., fail_on="error")` stops a demo pipeline when an error rule fails.
6. Scores are written per asset per run and render in the UI trend chart.
7. A correction never changes the source or the loaded table, needs a person's approval, keeps the loaded value beside the corrected one and can be taken back. When the data doesn't show the right value, GAIA says so and drafts nothing (D-209).

## 10. Module: Data Mapping

### 10.1 What it does

Given messy sources and a target model (for example a clean `customer` or `order` table), GAIA proposes how each target column is filled from the sources, explains why, gets each mapping approved, then writes and tests the transform code.

### 10.2 Inputs

- **Target model:** a YAML file (Appendix E.1) or an existing table to treat as the target. Each target column has a name, type, description, `required` flag and optional business key flag.
- **Sources:** one or more in-scope assets.
- **Mapping project:** groups a target model with its sources (`gaia_map_projects`).

### 10.3 Proposal steps

1. **Ensure meanings.** Sources must have meanings (Core). If missing, run inference first; proposals improve a lot with approved meanings.
2. **Candidate retrieval (no model):** for each target column, score every source column by a weighted mix of: embedding similarity of business name and description, name token similarity, semantic type match, data type compatibility, and value overlap for keys and codes. Keep the top 5.
3. **Join planning:** propose how the sources join, using approved foreign-key meanings, query-history joins (8.5) and key overlap profiling (share of keys that match). Output a join graph with join type and expected match rate.
4. **Mapping decision (model):** per target entity, send the target columns, their top candidates with evidence and the join plan. The model returns, per target column: `source_refs`, `transform_type` (`direct`, `cast`, `rename`, `concat`, `split`, `lookup`, `derive`, `constant`, `default`, `unmapped`), `transform_expr` (Spark SQL expression), `rationale`, `confidence`, and any question for the owner (Appendix D.3).
5. **Validate each proposal** on a sample: does the expression compile, what's the null rate, does the type fit, and for lookups what share matches.
6. Write to `gaia_mappings` with the review contract. Unmapped required target columns are flagged as blockers.

### 10.4 Code generation (after approval)

- When all required columns of a target entity are approved, `gaia-map-codegen` generates a Spark SQL `SELECT` (joins, transforms, column comments from the target model) and a thin PySpark wrapper notebook that writes the target table (`mode` from config: create view, create or replace table, or merge on business key).
- **Validation before anything is created:** `EXPLAIN` compiles; run on a sample and on full data into a temp location; check row count vs the driving source within tolerance, type conformance, required columns not null; and if the Quality module is installed, run the target's approved rules.
- Store the code and the validation report in `gaia_map_artifacts` (review contract). Creating or replacing the target object in the customer's schema requires an approval of the artifact itself.
- Approved mappings and target meanings flow back into Core as meanings of the new target columns, with lineage evidence.

### 10.5 Module tables

`gaia_map_projects`, `gaia_map_target_columns`, `gaia_map_joins` (review contract), `gaia_mappings` (review contract), `gaia_map_artifacts` (review contract).

### 10.6 Out of scope for v1 (planned v2)

dbt model output. Entity resolution (matching the same thing across sources, with key crosswalks) was planned here and is built (D-211, 10.12). Survivorship moved into v1.1 as precedence rules (10.8 #6). Incremental loads, SCD history and deletes are built by the planned Pipelines module from what the mapping records (10.8 #10).

### 10.7 Acceptance criteria (Mapping)

1. On the demo data (three sources to a `customer` and an `order` target), ≥ 60% of mappings are accepted without edit against the golden mapping, and every required target column is either mapped or flagged.
2. The join plan finds the golden join keys with expected match rates within 5 points of actual.
3. Generated SQL compiles and passes validation; the created target table passes its approved quality rules (when Quality is installed).
4. No object is created in a customer schema before the artifact is approved.

### 10.8 Mapping v1.1: everything a complete table mapping needs

A real table mapping is more than matching columns. Standard source-to-target mapping practice has **table-level rules** (how the whole target is assembled) and **column-level rules** (how each field is filled), plus checks and sign-off. v1 covers the core path: many source tables joined into one target, column transforms, dedupe on the business key, validation and approval. v1.1 fills in the rest. Each item keeps the review contract: AI proposes, people approve, nothing is created before approval.

**Table-level**

| # | Capability | What GAIA does | v1 today |
|---|---|---|---|
| 1 | **Target from an existing table** | Import columns, types, comments and declared keys from a Unity Catalog table as the target model. Write modes `merge` and `append` load into it in place. | Target defined in the app form or YAML only |
| 2 | **Grain, declared and checked** | Every source and the target state what one row means ("one row per order line"). AI proposes it from keys and profiling; people confirm. GAIA blocks a mapping whose grain doesn't fit and proposes a filter, an aggregation or a dedupe. | Implicit: target grain = driving table |
| 3 | **Composite and conditional joins** | Multi-column keys (`company_code` + `customer_no`), inner or left chosen per join with the row impact shown, join filters (only the primary address), and a **fan-out guard**: if a join multiplies rows, it's blocked until someone picks a filter, aggregation or dedupe. | Single-column equality, left joins only |
| 4 | **Row filters** | Which source rows are in scope: test records, soft deletes, statuses, date ranges. AI proposes from profiling ("3% of rows look like test customers"); people approve. | None, except dropping null business keys |
| 5 | **Combining systems (union)** | Several systems feed one target (two ERPs both hold customers): one branch per source system, each with its own column mappings and joins, stacked with a `_source_system` column. Key collisions are handled by prefixing keys with the system code or by a crosswalk table. | Not supported |
| 6 | **Precedence (survivorship)** | When the same entity comes from several systems, which value wins, per column: system of record, most recent, most complete. The business owner approves the precedence rules. | Latest row within one source only |
| 7 | **Aggregation** | When the target is coarser than the sources (daily sales by club from transaction lines): group-by keys and aggregate expressions, proposed when the grains differ. | Not supported |
| 8 | **Keys** | Business key (exists), plus surrogate key generation (hash of business key and source system, or an identity column). Key crosswalks for entity resolution stay in v2. | Business key only |
| 9 | **Audit columns** | A standard, configurable set on every target: `_source_system`, `_source_tables`, `_loaded_at`, `_batch_id`, `_record_hash` (for change detection). | None |
| 10 | **Load pattern and history (declared here, built by the planned Pipelines module)** | The mapping records full or incremental load, the watermark column, SCD type 1 or 2, and delete handling. The Pipelines module turns that into Lakeflow declarative pipeline code (AUTO CDC for SCD 1 and 2). Check current Databricks docs before building. | Full rebuild only |

**Column-level**

| # | Capability | What GAIA does | v1 today |
|---|---|---|---|
| 11 | **More transform types** | Add `conditional` (CASE on other columns), `standardize` (trim, case, date formats to ISO), `convert` (units, currency via a rate table), `parse` (from JSON or delimited strings), `code_map` (via a reference table, item 12). All still compile to Spark SQL. | direct, cast, rename, concat, split, lookup, derive, constant, default |
| 12 | **Reference (code) mapping tables** | Code translations live in governed reference tables (source system, source code, target value, effective dates), not inline CASE statements, so one change fixes every mapping that uses it. AI proposes the crosswalk from observed values. Every code map has an explicit default for unknown codes and a Quality rule that alerts when an unmapped code shows up. | Inline CASE in the column expression |
| 13 | **Null and default policy** | Explicit per column: keep null, use a default, or reject the row. Required columns must choose. | Defaults only |
| 14 | **Type, length and precision checks** | Flag truncation (source longer than target), precision loss and time zone handling for timestamps before approval. | Type check only |

**Checks, sign-off and change**

| # | Capability | What GAIA does | v1 today |
|---|---|---|---|
| 15 | **Reconciliation** | Beyond row counts: sums of key amounts source vs target by period, distinct key counts, and a row-by-row comparison of a sample of keys. Results go in the validation report; out of tolerance blocks approval. | Row count vs driving source |
| 16 | **Mapping document export** | A standard source-to-target mapping spec (XLSX and markdown): one row per target column with source tables and columns, types, the transform in plain English and SQL, business rules applied, default, null policy, owner and approval status, plus sheets for joins, filters, precedence and business rules. For customer sign-off and audits. | None |
| 17 | **Change impact** | When a source schema changes (Core's `schema_hash`), list the affected mappings and re-propose them. Generated code isn't redeployed until it's approved again. | None |

### 10.9 Business rules: where they live

Mapping logic carries two kinds of rules:
- **Transformation rules:** how a value is decided. "Net revenue is amount minus refunds." "Members with status A or F count as active." "If two systems disagree on the address, the CRM wins."
- **Validation rules:** what the data must satisfy. "Ship date can't be before order date." These already live in the Quality module (`gaia_dq_rules`).

In v1, transformation logic lives inside each column mapping (`transform_expr` plus its rationale). That works, but when the same rule is written into five mappings it drifts. v1.1 makes business rules first-class.

**The business rules library** (`gaia_business_rules`, review contract):
- `rule_id`, `name`, `statement` (plain English, in the business owner's words), `rule_type` (`derivation`, `classification`, `filter`, `precedence`, `code_map`, `validation`), `expression_sql` with named inputs, `inputs` (business terms and the columns that carry them), `owner` (the business owner), `effective_from` and `effective_to`, `origin` (existing code, query history, workshop notes, AI-proposed, or typed by a person), and `version`.
- **Two approvals:** the business owner approves the statement; an engineer approves the SQL.
- **Used by reference, not copied:** mappings, row filters, precedence rules and code maps point to rules by id (`gaia_rule_usage`). Codegen expands the rule's SQL. Change a rule once and GAIA lists every mapping, KPI and quality check that uses it, routes them for re-approval, and regenerates the code.
- **One library for the whole accelerator:** the Semantic Definitions module uses the same rules for KPI filters ("active member"), and validation-type rules compile into `gaia_dq_rules` for the Quality module. One definition, used everywhere.
- **Where rules come from:** AI drafts them from existing code the customer points at (legacy SQL, stored procedures, ETL jobs), from patterns in query history (the same CASE or filter written many times), and from workshop notes and transcripts. People approve every one.
- **Where people see them:** the mapping document export has a Business rules sheet, the review queue shows each rule with everywhere it's used, and generated table and column comments name the rules that shaped them.

### 10.10 New module tables (v1.1)

`gaia_map_branches` (one per source system in a union), `gaia_map_filters`, `gaia_map_precedence`, `gaia_map_aggregations`, `gaia_ref_tables` and `gaia_ref_values`, `gaia_business_rules`, `gaia_rule_usage`. All reviewable rows follow the review contract (8.4). Migrations are additive.

### 10.11 Acceptance criteria (Mapping v1.1)

1. **Two ERPs, one customer table:** on a second demo ERP with overlapping customers and a composite key, GAIA proposes a union with `_source_system`, a precedence rule per conflicting column, and composite joins; the result has no duplicate business keys and reconciles to the sources.
2. **Fan-out caught:** a demo join that would multiply rows is blocked with a proposed fix.
3. **Grain mismatch caught:** mapping order lines into an order-header target is flagged, and an aggregation is proposed.
4. **Existing target:** pointing at an existing table imports its schema and loads with `merge` after approval.
5. **Reference table:** member status codes come from a reference table; a new unmapped code triggers the Quality alert and the default value.
6. **One rule, many uses:** changing the "active member" rule lists every mapping, KPI and quality check that uses it and regenerates them only after re-approval.
7. **Export:** the mapping document export opens in Excel with one row per target column and sheets for joins, filters, precedence and business rules.
8. **Reconciliation:** the validation report shows row counts, amount sums by month and a sample row comparison, and blocks approval when out of tolerance.

### 10.12 Match records across systems (D-211)

- **Any data.** No entity, column name, industry or language is assumed. A record is one distinct key in one table, so a thing can live in a master list, in transactions, or inside a struct or an array.
- **Flow (`gaia-map-match`).** Prompt `match_things.v1` says, table by table, which columns identify what. Gaia groups the tables. For each thing in more than one table it counts shared values, and `match_plan.v1` drafts keys, shared fields and rules. Gaia checks the draft against the real schema, counts it on the data, and drops a rule whose pairs disagree on everything else.
- **Rules.** `same` joins and must be exact. `ask` proposes a pair to a person. A person's answer wins over every rule.
- **Review contract.** `gaia_match_sets` holds the rules (item type `match_set`). It takes a role on every source table, is never bulk-approved, and can't be approved before it is counted. Nothing is written before approval.
- **Output.** One table per set: `match_id`, `source_system`, `source_table`, `source_key`, `records_matched`, `matched_by`, `record_id`, `updated_at`.
- **Tables.** `gaia_match_things`, `gaia_match_sets`, `gaia_match_pairs`. No customer value is stored in them or sent to the model.

## 11. Module: Semantic Definitions (KPI library and column definitions)

### 11.1 What it does

Finds every version of each business metric in the customer's existing queries and reports, groups them, shows exactly how they differ, gets a business owner to approve one definition, and publishes it as a governed, reusable metric with a plain-English definition. Column definitions come from Core's approved meanings and are published the same way.

### 11.2 Sources ("readers"), in build order

| Reader | Platform | What it yields | v1? |
|---|---|---|---|
| Query history | Databricks `system.query.history` | SQL statements with aggregates; works even for BI tools GAIA can't read directly, because their queries still hit the warehouse | Yes, first |
| Existing metric views | Unity Catalog metric views | Already-defined measures to reconcile | Yes |
| Databricks AI/BI dashboards | Lakeview dashboards API (dataset queries) | Dashboard dataset SQL and friendly names | Yes |
| Power BI (reports on top of Databricks) | Power BI REST and admin scanner API (dataset expressions) | DAX measures with names and descriptions; read only, to find KPI variants | v1.1 |
| Tableau | Tableau Metadata API (GraphQL: calculated fields and formulas) | Calculated field names and formulas | v1.1 |

### 11.3 Discovery pipeline

1. **Collect observations** into `gaia_kpi_observations`: source type and reference, raw name (alias, measure or field name), raw expression, base tables and columns, filters, grain (group-bys), first and last seen, usage count, and for DAX or Tableau formulas, the native expression.
2. **Normalize (no model):** parse SQL with `sqlglot`; extract each aggregate expression with its alias, the tables and columns it reads, and its `WHERE` filters; canonicalize (lowercase identifiers, sort commutative terms, resolve aliases to base columns). For DAX and Tableau formulas, the model produces an equivalent normalized description (inputs, aggregation, filters) for comparison; GAIA never executes them.
3. **Group (cluster):** group observations into KPI candidates by name similarity (embeddings plus synonyms such as revenue, sales, net sales), shared base columns and aggregation, then split each group into **variants** by distinct logic (different filters, columns or aggregation).
4. **Explain the differences (model):** for each candidate, the model writes a short `diff_summary` ("6 reports include refunds, 4 exclude them; 2 use order date, 8 use invoice date"), proposes a canonical definition (plain English), a canonical SQL expression over governed tables, the dimensions it's usually sliced by, and which variant it recommends and why (Appendix D.4). Usage counts are shown so owners see which version most people actually use.
5. Write `gaia_kpi_candidates` with status `needs_owner` (KPI definitions always go to a business owner).

### 11.4 Owner decision

The owner sees every variant side by side with usage counts, example reports or queries, and the AI's recommendation. They pick a variant, edit the definition, or split it into two named KPIs (for example "Gross revenue" and "Net revenue"). The approved result is written to `gaia_kpis` with owner, certified date and version.

### 11.5 Column definitions and glossary

Core's approved column meanings are the column definitions. This module adds:
- A **glossary view** (`gaia_v_glossary`): business term, definition, where it's used (columns, KPIs), owner.
- Optional **import** of an existing glossary (CSV), used as known facts by inference.

### 11.6 Publishing KPIs

One Unity Catalog metric view per subject area (configurable grouping, default one per fact table), created with `CREATE OR REPLACE VIEW <cat>.<sch>.<name> WITH METRICS LANGUAGE YAML AS $$ … $$`. Measures carry their approved names, SQL expressions and plain-English `comment`s; dimensions come from approved usage. Example in Appendix E.2. Check the current YAML specification version and runtime requirements in the docs before generating.

After publishing, the publisher records the platform object reference and `published_hash` so drift detection (8.9) covers KPIs too.

### 11.7 Module tables

`gaia_kpi_observations`, `gaia_kpi_candidates` (review contract), `gaia_kpis` (review contract), `gaia_kpi_publications` (platform object, hash, published at).

### 11.8 Acceptance criteria (Semantics)

1. On the demo query log (Section 15), discovery finds the planted KPI variants with ≥ 85% recall (for example the four "revenue" variants and two "active members" variants).
2. Each candidate's `diff_summary` correctly states the planted differences (checked against golden text by a reviewer rubric).
3. An approved KPI publishes as a metric view on Databricks that returns the same value as the approved SQL on the demo data.
4. Editing the metric view outside GAIA creates a drift event and a new proposal within one drift run.

## 12. User interface

### 12.1 Screens

| Screen | Purpose | Key elements |
|---|---|---|
| **Home** | Where things stand | Assets in scope; % columns with approved meanings; pending reviews by module; quality score trend; open incidents; AI spend this month |
| **Review queue** | Do the work | Filters (module, role, confidence, asset, assigned to me); bulk approve above threshold (engineers); sort by confidence |
| **Review item** | Decide one item | Proposal; confidence; evidence list; alternatives; sample values (masked); dry-run results for rules; diff for drift; actions: Approve, Edit and approve, Reject (reason required), Send to owner, Ask a question (note) |
| **Asset view** | One table | Columns with meanings and status; rules; latest scores; incidents; lineage neighbors |
| **Quality** | Results | Scores per asset over time; rule results; incidents with plain-English summaries; acknowledge and resolve |
| **Mapping workbench** | Build a mapping | Target columns with proposed source and transform; join plan; validation report; generate code; approve artifact |
| **KPI library** | Definitions | Certified KPIs; candidates awaiting owners with variants side by side; publish status |
| **Settings** | Admin | Scope, roles, thresholds, model endpoints, budgets, installed modules and versions; Privacy holds the masking-off window (D-150) |
| **Audit** | Admins and auditors | Changes, data views, exports, AI calls, runs, refusals, approval exceptions, app logs and integrity, filtered and downloadable, values withheld (13.4) |

Module screens appear only when that module is registered in `gaia_install`. An auditor (D-144) sees Audit, Review item (status and history, no values, plus the evidence pack) and Help, and can change nothing. Every time on screen is UTC and says so (D-149).

### 12.2 Databricks UI

- A **Databricks App** in the Core bundle (Python, **Streamlit** for v1 for build speed; FastAPI plus React later if needed).
- Reads and writes GAIA's tables through a SQL warehouse (Databricks SQL connector) using the app's service principal.
- Attributes every decision to the signed-in user from the `X-Forwarded-Email` header the Apps proxy forwards (lower-cased; a request without it is refused, D-149), and checks `gaia_roles` before allowing an action.
- Triggers jobs (for example publish now, re-run inference for a table) through the Jobs API.

## 13. Security, privacy and cost controls

### 13.1 Identity and least privilege

**Databricks service principal (jobs and app):**
- `USE CATALOG`, `USE SCHEMA`, `SELECT` on in-scope schemas (read data for profiling and validation).
- `USE CATALOG system`, `USE SCHEMA` and `SELECT` on `system.access` and `system.query` (lineage, query history, audit). A metastore and account admin must grant these, and system schemas must be enabled.
- All privileges on the GAIA schema.
- Permission to set comments (and tags, if enabled) on in-scope tables. Confirm the exact privilege needed (ownership or `MODIFY`) in the pilot; the installer outputs the grant script for an admin.
- `CAN QUERY` on the model serving endpoints in config; `CAN USE` on the SQL warehouse; `CAN MANAGE RUN` on GAIA jobs (for the app).
- For corrected tables: `USE SCHEMA`, `CREATE TABLE` and `SELECT` on `quality.corrected_schema`; for the app,
  `USE SCHEMA` and `SELECT` (D-218).
- For metric views: `CREATE TABLE` and `USE SCHEMA` on the semantics target schema, `SELECT` on sources.

The installer never grants permissions itself outside the GAIA schema. It generates a reviewed script for the customer's admin.

**GAIA's own tables are a PHI store (D-126).** They hold masked profiles, masked failing-row samples, code lists of non-sensitive columns, reference codes, query text with masked literals, and the access and export logs; quarantine tables in the pipeline schemas hold whole failing rows. The grant script restricts reads of GAIA's schema to GAIA's job and app principals, `audit.admin_group` and `privacy.data_viewer_group` (section 1c; `gaia grants --inspect` writes REVOKEs for anyone else), grants SELECT on each quarantine table, in dev and prod, to the data viewer group and tags it `gaia_sensitive` (section 8; Unity Catalog grants only add access, so anyone who reads the pipeline schema also reads its quarantine tables: keep that schema's readers to people cleared for PHI), and gives the job principal `APPLY TAG` on target schemas so it can tag quarantine columns. The access and export logs keep 6 years, append-only, sealed and under legal hold; quarantines keep `pipelines.quarantine_retention_days` (default 30).

**Who may see values (D-125).** Admin, engineer, owner (and domain stewards on their tables) and the optional `data_viewer` role, checked per table in the model layer. Others review items without sample values and get a note; each withheld item writes one `denied:view_values` row per session. Exports that carry values need the same capability.

**Auditors (D-144).** The `auditor` role is read-only, covers every table, is never held with another role and never sees values. Auditors have no direct table access (raw evidence rows hold values): they use the app, whose principal reads, redacts and writes the access and export log rows. Grant script section 1d revokes any schema SELECT held by `audit.auditor_group`; on a workspace `gaia audit export`/`pack` are run by an audit admin.

### 13.2 Privacy

- `privacy.send_samples` (default `true` with masking) controls whether any values go to the model. When `false`, only stats and pattern shapes are sent.
- **One sensitivity check (D-118).** A column is sensitive if any source says so (nothing clears a hit): platform tags (`privacy.honor_platform_pii_tags`, default `pii`, `sensitive`, `phi`; any `class.*` data-classification tag; `gaia_pii`), the column meaning (approved semantic type name, address, email or phone, approved pii possible/likely, or a business name that matches; a proposal only with pii likely), HIPAA identifier name patterns (names, MRN, patient, member and subscriber ids, beneficiary ids, claim numbers, SSN/TIN, phone, fax, email, address, city, county, zip, geo, birth and service dates, account and customer numbers, licence, vehicle and device ids, IP addresses, URLs, biometrics, photos), or the flag stored with the column's profile.
- Masking before any model call: values in sensitive columns, or values detected as email, phone, SSN, card number, IP address or URL, are replaced by their pattern shape (`aaaa@aaaa.aaa`, `999-99-9999`). Min/max and quantiles of sensitive columns (dates included) are not sent.
- **Masking off is a time-limited window (D-150).** Masking is on unless an admin opens a window with a reason (Settings → Privacy, at most `privacy.masking_off_max_hours`); a banner shows on every page while it is open, access rows and run fingerprints carry its id, and it ends by itself. `mask_pii` in gaia.yaml is no longer read for this; `privacy.allow_masking_off: false` forbids windows.
- **Masked when stored (D-119).** With masking on, profiles, failing-row samples, precedence examples and filter evidence are masked as they are written, with per-column flags. Values needed to work (a code column's accepted values, a join-fix literal) are kept only for non-sensitive columns: a sensitive column gets no accepted-values rule, crosswalk or join-fix filter.
- **Query history (D-120).** Literals compared with sensitive columns, literals that look identifying, and numbers of 9+ digits are masked before query text is stored or sent to the model, whatever `mask_pii` says.
- **Errors and audit rows (D-121, D-122).** Error text is stripped of quoted values and identifying patterns where it is stored or shown; audit rows carry no samples.
- **Access and export logs (D-123, D-124).** `gaia_access_log` records each person who was shown customer values (once per item per session: columns, masked or not, rows); `gaia_export_log` records every download and CLI export with the sha256 of the bytes.
- Max 20 distinct sample values per column, max 200 characters each.
- No data or prompts leave the platform except to the configured model endpoint. The README states which endpoints were used and where they're hosted, so the customer's security team can approve it.

### 13.3 Cost controls

- Token budget per run and per month; runs stop cleanly at the budget.
- Caching by `schema_hash` and profile signature.
- Batching columns per table; no model calls in rule execution.
- `gaia_llm_calls` powers a cost panel on Home. This lines up with IG Labs' Helios governance and tokenomics story; a later integration can push GAIA's usage into Helios.

### 13.4 Audit and identity evidence

What an auditor can ask GAIA for, and where it comes from. Every table named here is kept 6 years and covered by legal hold (D-102..D-108). All are append-only, row-hashed and sealed into the hash chain except `gaia_runs` and `gaia_drift_events`, which are status boards GAIA updates: their history is in `gaia_run_events` and the audit log. The approval exceptions view reads `gaia_audit_log`; it holds nothing of its own.

| Question | Evidence | Where |
|---|---|---|
| Who changed what, when, why, under which role and through which channel? | `gaia_audit_log`: actor, channel, auth method, roles, session, request, run and correlation ids, reason, before and after, attempt and outcome rows for platform writes (D-111, D-128) | Audit → Changes; `gaia audit export --source changes` |
| Who saw customer values? | `gaia_access_log`: person, item, purpose, columns, masked or not, masking window (D-123, D-150) | Audit → Data views |
| What left the system? | `gaia_export_log`: person, what, format, sha256 and size of the bytes, item versions, whether values were included (D-124) | Audit → Exports |
| Which AI call produced an item, and what did it see? | `gaia_llm_calls`: prompt and response fingerprints, prompt version, manifest of tables, columns, sample counts, masked columns and privacy settings; no prompt text (D-132, D-133) | Audit → AI calls; the item's evidence pack |
| What ran, for whom, with which settings? | `gaia_runs` and `gaia_run_events`: requester, parameters, platform run id, config fingerprint (D-112, D-149) | Audit → Runs |
| What was refused? | `denied:<action>` rows (D-113) | Audit → Refusals |
| Who approved their own or someone else's work? | Approval exceptions view (D-134, D-135) | Audit → Approval exceptions |
| What did the application log? | `gaia_app_logs`: JSON log records with run, actor, session and request ids (D-148) | Audit → App logs |
| Was masking ever off? | `gaia_masking_windows` and `masking_off`/`masking_on` audit rows (D-150) | Audit → Integrity |
| Is the log intact? | Seals, nightly verify findings and acknowledgements, unconfirmed changes (D-104, D-108) | Audit → Integrity |
| Is there a second copy outside the tables? | Daily archive files in a volume (in the same workspace unless `audit.archive_path` points elsewhere), manifests with sha256 chained to the previous manifest, `gaia_archive_log` (D-151) | `gaia audit archive-verify PATH` |
| Everything about one item | Evidence pack: versions, events, platform writes, AI calls, fingerprints, drift, access and exports, row hashes and their seals, manifest (D-147) | Review item → Evidence pack; `gaia audit pack` |

**Rules.** Only admins and auditors see the Audit screen and run `gaia audit`; every view is logged (one access row per distinct view per session) and every download is logged as an export. Customer values are withheld from every audit view and file, for admins too (D-145). Identity: the app trusts only the Apps proxy's email header; the CLI on Databricks acts as the signed-in principal and refuses `--as` (local and demo only, D-110). Times are stored and shown in UTC.

**How to verify.** `gaia audit-verify` (also nightly) re-hashes every evidence row, checks the seal chain, platform history and table properties, and lists open findings (Audit → Integrity shows the latest). An export's `manifest.json` lists the sha256 of each file, and the export log row holds the same sha256. An evidence pack's `manifest.json` lists the sha256 of every file in the zip, `gaia audit pack` prints the sha256 of the zip and of `manifest.json`, and `verify/row_hashes.json` shows the stored and recomputed hash of each row and the seal covering it. `gaia audit archive-verify` checks archive files against their manifests, the manifest chain, `gaia_archive_log` and the seals.

**PHI store.** GAIA's schema is a PHI store (D-126): masked profiles, failing-row samples, code lists and the access and export logs. Only GAIA's principals, the audit admin group and the data viewer group read it (grant script section 1c). Audit views, downloads, exports and evidence packs withhold values for everyone, and auditors get no direct table access at all: they read through the app.

**Needs a workspace to confirm.** Local tests cover the logic; these depend on Databricks and are checked on a real workspace (AUDIT_READINESS section 5): `DESCRIBE HISTORY` reads for write versions and drift attribution; the staging metric view; Lakeflow quarantine table properties, tags and deletes; the `gaia_archive` volume, its grants and the archive job writing to it; `SET TIME ZONE 'UTC'` on the warehouse connection; the Apps proxy email header; that section 1d leaves the auditor group with no read and that an audit admin can write the export log from the CLI; delivery of the last app-log records when a job task ends.

## 14. Build plan, milestones and acceptance tests

### 14.1 Order

Build on Databricks only, in this order: Core, then Quality, then Mapping, then Semantics. Keep platform code behind the adapter interfaces; implement `adapters/local` first so everything runs and tests locally.

| Milestone | Scope | Done when |
|---|---|---|
| **M0 Foundations** | Repo, `gaia.domain`, review contract, local adapter (SQLite plus local PySpark), FakeLLM, prompt and schema files, demo data generator and golden files, CI | `pytest` passes locally; the e2e test runs Core inference on demo data with FakeLLM and fills the review queue |
| **M1 Core on Databricks** | Core bundle (setup, discover, profile, infer, publish, drift jobs), Databricks adapter (state, context, publisher), Databricks LLM backend, Streamlit app (Home, Review queue, Review item, Asset, Settings) | Fresh workspace: `databricks bundle deploy` + `bundle run` setup creates all tables; inference runs on demo data with a real model; approving in the app writes the column comment in Unity Catalog; editing a comment by hand creates a drift proposal; acceptance in 8.7 met |
| **M2 Quality on Databricks** | Quality bundle, drafting, dry run, compiler, executor, pipeline hook, scores, monitor and explanations, Quality screen | Section 9.9 criteria met; installing Quality on a workspace without Mapping or Semantics works |
| **M3 Mapping on Databricks** | Mapping bundle, candidates, join plan, proposals, validation, codegen, workbench screen | Section 10.7 criteria met |
| **M4 Semantics on Databricks** | Semantics bundle, query-history reader, AI/BI reader, parsing, clustering, diff explanations, KPI library screen, metric view publishing, KPI drift | Section 11.8 criteria met |
| **M5 Hardening** | Readers for Power BI and Tableau, governed mode, notifications, docs, runbook | Install guides tested by someone who didn't build it |

### 14.2 Module install (Databricks)

Each folder under `platforms/databricks/` is its own bundle with its own `databricks.yml`, sharing the `gaia` wheel as an artifact. Example `platforms/databricks/core/databricks.yml` (verify keys against the current bundle reference):

```yaml
bundle:
  name: gaia-core

variables:
  catalog:      { description: "Catalog for GAIA state", default: "main" }
  gaia_schema:  { description: "Schema for GAIA state", default: "gaia" }
  warehouse_id: { description: "SQL warehouse for the app" }
  chat_endpoint:  { description: "Model serving endpoint for chat" }
  embed_endpoint: { description: "Model serving endpoint for embeddings" }

artifacts:
  gaia_wheel:
    type: whl
    path: ../../..            # builds src/gaia into a wheel

resources:
  jobs:
    gaia_core_setup:
      name: gaia-core-setup
      tasks:
        - task_key: setup
          python_wheel_task: { package_name: gaia, entry_point: core_setup,
                               parameters: ["--catalog", "${var.catalog}", "--schema", "${var.gaia_schema}"] }
          environment_key: default
      environments:
        - environment_key: default
          spec: { client: "2", dependencies: ["../../../dist/*.whl"] }
    gaia_core_infer:
      name: gaia-core-infer-meanings
      # discover -> profile -> infer as three tasks with depends_on
  apps:
    gaia_app:
      name: gaia-review
      source_code_path: ./app
      description: "GAIA review and approval"

targets:
  dev:  { default: true, mode: development }
  customer: { mode: production }
```

Install sequence for a customer: `databricks bundle deploy -t customer --var=...` for `core`, then `databricks bundle run gaia_core_setup -t customer`, then the same for each chosen module (each module's own setup job creates its tables and registers itself in `gaia_install`). Uninstalling a module removes its jobs and marks it uninstalled; its tables are kept unless `--purge` is passed to its teardown job.

### 14.3 Stop and ask a human

- Before running anything against a workspace that isn't the dev target.
- Before writing any object outside the GAIA schema (comments, tags, metric views, target tables) anywhere other than the demo catalog.
- Before choosing or changing the model endpoint, or when a needed endpoint, system table or admin setting isn't available.
- When a platform feature named here doesn't exist or behaves differently. Propose an alternative and record it in `DECISIONS.md`.
- Before adding any dependency with a non-permissive license.

### 14.4 Definition of done (every milestone)

Unit and contract tests pass; the e2e scenario for the milestone passes; `ruff` and `mypy` clean; install doc updated and followed once from scratch; `DECISIONS.md` updated; no secrets in the repo; every model call logged.

## 15. Test data and local development

### 15.1 Demo dataset ("Crunchy Fit", a fictional gym franchise)

`demo/generate_demo_data.py` creates deterministic, messy data (seeded), as Delta tables in a `gaia_demo` catalog or schema on Databricks, or as local Parquet:

| Source | Tables | Deliberately messy names (examples) |
|---|---|---|
| CRM | `crm.mbr_mstr` (members), `crm.mbr_addr` | `MBR_ID`, `MBR_STS_CD`, `JN_DT`, `C_EML`, `ST_CD`, `ZIP5` |
| POS | `pos.txn_hdr`, `pos.txn_dtl` | `TXN_ID`, `C_O_D` (customer order date), `SHP_DT`, `AMT`, `RFND_AMT`, `LOC_NO` |
| ERP | `erp.cust`, `erp.loc` | `CUST_NO`, `CUST_NM`, `REGION`, `OPEN_DT` |

**Planted quality issues (10):** nulls in `MBR_ID` (0.5%), duplicate `TXN_ID`s, `C_O_D` dates in the future, `SHP_DT` before `C_O_D`, invalid `ST_CD` values, negative `AMT`, `RFND_AMT` greater than `AMT`, orphan `LOC_NO` not in `erp.loc`, ZIP codes with 4 digits, a stale table (no load for 10 days).

**Planted ambiguity:** `DT1` and `DT2` on `pos.txn_hdr` (order vs ship date, distinguishable only through query aliases); `STATUS` codes A, I, F, P with no lookup table.

**Planted query log** (`demo/queries.sql`, replayed through the SQL warehouse so it lands in query history; locally loaded as a fake history): about 200 queries including **four "revenue" variants** (gross; net of refunds; excluding tax; by invoice date instead of order date) and **two "active members" variants** (status A only; status A or F), with aliases that reveal meanings (`C_O_D AS order_date`).

**Golden files** in `demo/golden/`: expected meanings per column (with an `ambiguous` flag), the 10 issues and which rule types should catch them, the golden mapping to `customer` and `order` targets, and the KPI variants with their differences.

### 15.2 Local mode

- `adapters/local`: SQLite state store, local PySpark session reading the demo Parquet, a fake query history and lineage loaded from JSON.
- `llm/backends/fake.py`: returns canned JSON per prompt purpose and table, so e2e tests are deterministic. A `record` mode captures real model responses from a dev run to refresh the canned set.
- `make demo-local` runs Core, Quality, Mapping and Semantics end to end and prints a summary against the golden files.

### 15.3 Environments

- **Databricks dev workspace:** Unity Catalog enabled, serverless jobs, Databricks Apps enabled, system tables `access` and `query` enabled, at least one chat and one embedding model serving endpoint, a SQL warehouse.

## 16. Open questions

1. **Name check.** Confirm "GAIA" doesn't clash with an existing Insight Global product or a trademark in our market. ("Atlas" was ruled out: it sounds the same as the internal ATLIS system.)
2. **Default models.** Which model serving endpoints do we standardize on, and what do customers typically allow?
3. **Comment format** written to the catalog: business name plus description, or description only?
4. **Ownership.** Where do we read business owners from (platform table owners, a customer list, or set in GAIA)?
5. **Licensing and IP.** GAIA stays Insight Global IP installed under the engagement; confirm the license terms customers get at handover.
6. **Fabric later.** When should we add a Fabric adapter, and which customers would pull it forward?
7. **Helios link.** Should GAIA report its model usage into Helios from day one?

---

## Appendix A. Example `gaia.yaml`

```yaml
platform: databricks            # only value in v1
state:
  catalog: main
  schema: gaia
scope:
  include: ["sales_prod.crm.*", "sales_prod.pos.*", "sales_prod.erp.*"]
  exclude: ["*.tmp_*", "*._*"]
context:
  query_history_days: 90
  lineage_hops: 1
profile:
  max_rows: 5000000
  top_k_values: 20
llm:
  backend: databricks           # databricks | fake
  chat_endpoint: "<serving-endpoint-name>"
  embed_endpoint: "<embedding-endpoint-name>"
  max_columns_per_call: 60
  max_tokens_per_run: 2000000
  max_tokens_per_month: 20000000
  concurrency: 4
privacy:
  send_samples: true
  max_sample_values: 20
  mask_pii: true
  honor_platform_pii_tags: ["pii", "sensitive"]
review:
  high_confidence: 0.85
  owner_threshold: 0.5
  close_alternative_gap: 0.15
  bulk_approve_min_confidence: 0.9
publish:
  mode: auto_on_approve         # auto_on_approve | manual
  comment_template: "{business_name}: {description}"
  write_tags: false
  governed_mode: false
quality:
  max_dryrun_fail_rate: 0.20
  anomaly_window_runs: 14
  anomaly_z: 4.0
  score_weights: { completeness: 0.25, validity: 0.25, uniqueness: 0.2, consistency: 0.15, timeliness: 0.15 }
  notify_webhook: ""
  draft_corrections: true
  corrected_schema: "sales_prod.corrected"   # views with approved corrections; empty = none can be approved
semantics:
  metric_view_schema: "sales_prod.metrics"
  group_by: fact_table          # fact_table | subject_area
roles:
  - { principal: "data-engineers@customer.com", role: engineer, scope: "*" }
  - { principal: "finance-stewards@customer.com", role: owner, scope: "sales_prod.pos.*" }
```

## Appendix B. Databricks DDL

```sql
-- Core
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_install (
  module STRING, version STRING, status STRING, config_json STRING,
  installed_by STRING, installed_at TIMESTAMP, migration_version INT);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_roles (
  principal STRING, principal_type STRING, role STRING, scope_pattern STRING,
  created_by STRING, created_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_assets (
  asset_id STRING, catalog_name STRING, schema_name STRING, table_name STRING,
  owner STRING, in_scope BOOLEAN, row_count_est BIGINT, schema_hash STRING,
  last_profiled_at TIMESTAMP, last_seen_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_profiles (
  asset_id STRING, column_name STRING, data_type STRING, profile_json STRING,
  profiled_at TIMESTAMP, run_id STRING);

-- Review contract columns appear on every reviewable table:
--   status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
--   proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
--   reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
--   version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_column_meanings (
  meaning_id STRING, asset_id STRING, column_name STRING, data_type STRING,
  business_name STRING, description STRING, semantic_type STRING, unit STRING, pii STRING,
  alternatives_json STRING, question_for_owner STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_runs (
  run_id STRING, module STRING, job STRING, status STRING,
  started_at TIMESTAMP, ended_at TIMESTAMP, stats_json STRING, error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_llm_calls (
  call_id STRING, run_id STRING, module STRING, purpose STRING, backend STRING, model STRING,
  prompt_template STRING, prompt_version STRING, prompt_hash STRING,
  input_tokens INT, output_tokens INT, latency_ms INT, est_cost DOUBLE,
  status STRING, error STRING, called_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_audit_log (
  event_id STRING, event_at TIMESTAMP, actor STRING, actor_type STRING,
  entity_type STRING, entity_id STRING, action STRING, before_json STRING, after_json STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_drift_events (
  drift_id STRING, entity_type STRING, entity_id STRING, platform_value STRING,
  gaia_value STRING, changed_by STRING, detected_at TIMESTAMP, status STRING);

-- Quality
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_rules (
  rule_id STRING, asset_id STRING, column_name STRING, rule_type STRING, params_json STRING,
  severity STRING, description STRING, origin STRING,
  dryrun_rows_checked BIGINT, dryrun_rows_failed BIGINT, dryrun_fail_rate DOUBLE, dryrun_samples_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_results (
  run_id STRING, rule_id STRING, rule_version INT, asset_id STRING, evaluated_at TIMESTAMP,
  rows_checked BIGINT, rows_failed BIGINT, fail_rate DOUBLE, passed BOOLEAN,
  metric_value DOUBLE, samples_json STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_scores (
  run_id STRING, asset_id STRING, scored_at TIMESTAMP,
  completeness DOUBLE, validity DOUBLE, uniqueness DOUBLE, consistency DOUBLE,
  timeliness DOUBLE, overall DOUBLE);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_incidents (
  incident_id STRING, run_id STRING, asset_id STRING, rule_id STRING, kind STRING,
  detected_value DOUBLE, baseline_value DOUBLE, z_score DOUBLE,
  summary STRING, likely_cause STRING, suggested_action STRING,
  status STRING, assignee STRING, opened_at TIMESTAMP, closed_at TIMESTAMP);

-- Mapping
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_projects (
  project_id STRING, name STRING, target_model_yaml STRING, sources_json STRING,
  created_by STRING, created_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_target_columns (
  project_id STRING, target_entity STRING, target_column STRING, data_type STRING,
  description STRING, required BOOLEAN, is_business_key BOOLEAN);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_joins (
  join_id STRING, project_id STRING, target_entity STRING, left_asset STRING, right_asset STRING,
  join_type STRING, condition_sql STRING, expected_match_rate DOUBLE,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_mappings (
  mapping_id STRING, project_id STRING, target_entity STRING, target_column STRING,
  source_refs_json STRING, transform_type STRING, transform_expr STRING, question_for_owner STRING,
  sample_null_rate DOUBLE, sample_type_ok BOOLEAN, validation_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_artifacts (
  artifact_id STRING, project_id STRING, target_entity STRING, language STRING, code STRING,
  write_mode STRING, target_object STRING, validation_status STRING, validation_report_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

-- Semantics
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_observations (
  obs_id STRING, source_type STRING, source_ref STRING, raw_name STRING, raw_expression STRING,
  normalized_json STRING, base_columns_json STRING, filters_json STRING, grain_json STRING,
  usage_count BIGINT, first_seen TIMESTAMP, last_seen TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_candidates (
  candidate_id STRING, kpi_name STRING, variants_json STRING, diff_summary STRING,
  proposed_definition STRING, proposed_sql STRING, proposed_dimensions_json STRING,
  recommended_variant STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpis (
  kpi_id STRING, name STRING, business_definition STRING, expression_sql STRING,
  expression_dax STRING, source_asset STRING, dimensions_json STRING, owner STRING,
  certified_at TIMESTAMP,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_publications (
  kpi_id STRING, kpi_version INT, platform STRING, object_type STRING, object_ref STRING,
  published_hash STRING, published_at TIMESTAMP);
```

The review queue view `gaia_v_review_queue` unions `gaia_column_meanings`, `gaia_dq_rules`, `gaia_map_joins`, `gaia_mappings`, `gaia_map_artifacts`, `gaia_kpi_candidates` and `gaia_kpis` where `is_current` and status is `proposed`, `needs_owner` or `drifted`. Each module's setup job recreates the view to include only installed modules.

## Appendix C. Quality rule YAML (import and export format)

```yaml
asset: sales_prod.pos.txn_hdr
rules:
  - id: txn_id_unique
    type: unique
    column: TXN_ID
    severity: error
    description: "Each transaction ID appears once."
  - id: order_date_not_future
    type: not_future
    column: C_O_D
    severity: error
    description: "Customer order date can't be in the future."
  - id: ship_after_order
    type: column_comparison
    params: { left: SHP_DT, op: ">=", right: C_O_D, allow_null: true }
    severity: warn
    description: "Ship date is on or after the order date."
  - id: loc_exists
    type: referential
    column: LOC_NO
    params: { ref_asset: sales_prod.erp.loc, ref_column: LOC_NO }
    severity: warn
    description: "Location exists in the ERP location list."
  - id: amount_range
    type: range
    column: AMT
    params: { min: 0, max: 5000 }
    severity: warn
  - id: refund_not_more_than_amount
    type: custom_sql
    params: { row_condition: "RFND_AMT IS NULL OR RFND_AMT <= AMT" }
    severity: error
  - id: fresh_daily
    type: freshness
    params: { timestamp_column: LOAD_TS, max_age_hours: 30 }
    severity: error
```

## Appendix D. Prompt contracts (outputs are validated JSON)

Prompts live in `src/gaia/llm/prompts/`. Each prompt has a system section (role, rules, output schema), the context packet, and few-shot examples from approved items when available. Every prompt includes: "Use only the evidence provided. If you are unsure, lower your confidence and ask a question for the owner. Do not invent tables or columns."

### D.1 `column_meanings.v1`

Input: table identity, columns with type, stats, masked top values, pattern shapes, existing comments, lineage edges, query usage (aliases, joins, filters), known approved meanings.

Output schema:

```json
{
  "table_summary": "string",
  "columns": [
    {
      "column_name": "string",
      "business_name": "string",
      "description": "string",
      "semantic_type": "identifier|foreign_key|date|timestamp|amount|quantity|percentage|code|category|flag|name|address|email|phone|free_text|other",
      "unit": "string|null",
      "pii": "none|possible|likely",
      "confidence": 0.0,
      "evidence": ["string"],
      "alternatives": [{ "business_name": "string", "confidence": 0.0 }],
      "question_for_owner": "string|null"
    }
  ]
}
```

### D.2 `dq_rules.v1`

Input: table summary, approved meanings, profile, baseline rules already proposed, related tables (lineage, joins).
Output: list of rules in the Appendix C shape plus `rationale` and `confidence` per rule. Must not repeat baseline rules.

### D.3 `mappings.v1`

Input: target entity columns, top candidates per target column with scores and evidence, the join plan.
Output per target column: `source_refs`, `transform_type`, `transform_expr` (Spark SQL), `rationale`, `confidence`, `question_for_owner`.

### D.4 `kpi_differences.v1`

Input: KPI candidate name, variants (normalized logic, filters, base columns, usage counts, example source names).
Output: `diff_summary` (plain English, one to three sentences), `proposed_definition` (plain English), `proposed_sql`, `proposed_dimensions`, `recommended_variant` with `rationale`, `confidence`.

### D.5 `dq_incident_explain.v1`

Input: incident (metric, value, baseline, z-score), recent run history, schema changes, upstream changes from lineage, column meaning.
Output: `summary` (one sentence, plain English, numbers included), `likely_cause`, `suggested_action`, optional `proposed_rule`.

## Appendix E. Examples

### E.1 Mapping target model (YAML)

```yaml
target: customer
description: "One row per customer across CRM, POS and ERP."
columns:
  - { name: customer_id,   type: string,  required: true, business_key: true, description: "Enterprise customer ID" }
  - { name: first_name,    type: string,  required: true }
  - { name: last_name,     type: string,  required: true }
  - { name: email,         type: string }
  - { name: state_code,    type: string,  description: "Two-letter US state" }
  - { name: member_since,  type: date }
  - { name: member_status, type: string,  description: "active, inactive, frozen, pending" }
```

### E.2 Databricks metric view (generated after a KPI is approved)

```sql
CREATE OR REPLACE VIEW sales_prod.metrics.pos_sales_metrics
WITH METRICS
LANGUAGE YAML
AS $$
version: 1.1
comment: "Sales KPIs certified in GAIA. Owner: Finance."
source: sales_prod.pos.txn_hdr
dimensions:
  - name: order_date
    expr: C_O_D
    comment: "Customer order date"
  - name: location
    expr: LOC_NO
measures:
  - name: net_revenue
    expr: SUM(AMT - COALESCE(RFND_AMT, 0))
    comment: "Net revenue: transaction amount minus refunds, by order date. Certified 2027-01-15."
  - name: gross_revenue
    expr: SUM(AMT)
    comment: "Gross revenue before refunds, by order date."
$$;
```

Verify the YAML specification version, field names and minimum runtime against the current Databricks metric view reference before generating; keep the generator's template in one file so it's easy to update.

---

*End of spec. Questions or changes: record them in `docs/DECISIONS.md` and flag them to Rahil.*
