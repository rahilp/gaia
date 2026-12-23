# GAIA Module: Pipelines (design and build spec)

Version 0.3 · December 18, 2026 · Scope: Databricks only · Owner: Rahil, Director of Data Solutions, Insight Global
Status: decisions settled (12.19); ready to build. This is Section 12 of `docs/GAIA_PRD_and_Build_Spec.md`, kept in its own file.

> **For the build agent.** Read `docs/GAIA_PRD_and_Build_Spec.md` (especially 8.4 review contract, 9 Quality, 10 Mapping and 10.8 Mapping v1.1) and `docs/DECISIONS.md` first. This module turns approved mappings into production pipelines. It never writes connectors, never runs a model in the data path, and never deploys, refreshes or deletes anything without an approval. Verify every Databricks API and syntax named here against current docs before coding; record differences in `DECISIONS.md`.

---

## 12.1 What it does, in one line

**Mapping is the blueprint; Pipelines builds it.** Once a mapping is approved, GAIA drafts the production pipeline that lands the source data, applies the mapping, enforces the approved quality rules on every load, keeps history where asked, runs on a schedule, and reports how every run went. An engineer reviews the code and approves it before it's deployed.

It covers steps 8 (build pipelines), 9 (summary tables) and part of 11 (automated releases and monitoring) of our 15 steps.

## 12.2 Goals and non-goals

**Goals (v1)**
1. Generate a Lakeflow Spark Declarative Pipeline (SDP) from one or more approved mapping projects: landing (bronze), conformed target (silver) and optional summary tables (gold).
2. Pick and draft the ingestion for each source. **v1:** sources already in Unity Catalog, and file drops through Auto Loader. **v1.1 (D-208):** Lakeflow Connect managed connectors, drafted under Systems to connect. Never build a connector.
3. Turn approved Quality rules into pipeline expectations, with a per-rule action (warn, quarantine, drop, fail) that a person approves.
4. Implement the load pattern the mapping recorded (10.8 #10): full, incremental append, or change data capture with SCD type 1 or 2 via AUTO CDC.
5. Package the pipeline, its job and its schedule as a deployable bundle. GAIA always deploys to dev after code approval, to validate it. **Production follows the customer's setup** (decision 1): with Git, approval sends the code to their repo as a pull request and their CI/CD releases it on their schedule; without Git, GAIA deploys to prod after a separate promotion approval by an engineer. The bundle files always live in the customer's workspace (decision 5).
6. Harvest every run's results (status, rows, expectation pass and fail counts, duration, cost) into GAIA so Quality scores, monitoring and incidents work unchanged.
7. Detect drift and source schema changes, show the impact, and regenerate only after approval. Guard against destructive full refreshes.
8. Track cost per pipeline against a monthly soft cap that alerts, never stops (decision 6).

**Non-goals (v1)**
- Building or maintaining connectors. In v1, a source that isn't in Unity Catalog or a file drop is flagged for an engineer with the landing table GAIA expects.
- (v1.1, now built: drafting Lakeflow Connect ingestion, D-208. Still later: querying a source in place through Lakehouse Federation.)
- Replacing the customer's orchestrator (Azure Data Factory, Airflow and so on). GAIA's job can be triggered by them.
- Converting legacy ETL code (Informatica, SSIS, stored procedures) into pipelines. That's a migration offer. GAIA can still mine the business rules from it (10.9).
- Continuous (always-on streaming) pipelines. v1 is triggered on a schedule; continuous is a config flag for later.
- dbt output (v2).
- Microsoft Fabric.

## 12.3 How it fits the code that exists

| Existing GAIA piece | How Pipelines uses it |
|---|---|
| `gaia_map_artifacts` and `codegen.Plan` (`portable_sql`, `target_object`, `business_keys`, `columns`) | The approved mapping SELECT becomes the body of the silver dataset. Column comments and the table comment come from `Plan.columns` and the target model. |
| `codegen.write_statements` modes (`view`, `table`, `merge`) | Map to pipeline datasets: `view` → temporary view; `table` (full rebuild) → materialized view; `merge` → AUTO CDC SCD type 1; new `scd2` → AUTO CDC SCD type 2; new `append` → streaming table. |
| Mapping v1.1 metadata (10.8): grain, filters, union branches, precedence, aggregation, audit columns, load pattern, watermark, SCD type, delete handling | Drives the pipeline shape: one staging view per source branch, append flows for unions into one target, gold materialized views for aggregations, AUTO CDC keys and sequencing. |
| `quality.compiler.compile_rule` (row rules return a failure expression) | Each approved row rule becomes an expectation `NOT (<failure expression>)`. Dataset rules (unique, freshness, row count change, referential, custom dataset SQL) become validation datasets or a post-run task, following the DQX export precedent (D-051). |
| `gaia-dq-run`, `gaia_dq_results`, `gaia_dq_scores`, `gaia-dq-monitor`, `gaia_dq_incidents` | Expectation metrics from each pipeline update are written to `gaia_dq_results` with run ids `pipe:<update_id>` (like `check:` in D-018), so scores, anomaly detection and plain-English incident explanations work as they do today. |
| Core: assets, `schema_hash`, lineage, meanings, drift (`gaia_drift_events`) | Source schema changes are caught before a run; pipeline definitions edited outside GAIA create drift events; new targets are registered as assets and their meanings flow back (D-027). |
| Review contract (8.4), roles, domains (D-074), revisit decisions (D-075) | Every draft, expectation action, deployment and promotion is a reviewable item with versions and audit. |
| `Engine` adapter protocol | Extended with pipeline operations (12.11); the local adapter simulates them so the whole module is testable without a workspace. |
| Module bundles under `platforms/databricks/` | A new `pipelines` bundle with setup and teardown jobs, same pattern and `app_principal` permissions as `mapping`. |

## 12.4 The flow (happy path)

Example: Crunchy Fit `customer` (from two ERPs, history needed) and `order` (append-only transactions).

1. **Start from approved mappings.** In the app, the engineer picks one or more approved mapping projects and clicks **Build pipeline**. GAIA groups the targets into **one pipeline per subject area** (decision 3), for example Customers or Orders, taken from the business domain of the targets (D-074).
2. **Ingestion advice per source** (12.5). GAIA sees `crm.*`, `pos.*`, `erp.*` and `erp2.*` already in Unity Catalog, so no ingestion is needed; the partner feed arrives as CSV files in a volume, so it drafts an Auto Loader bronze table.
3. **Load pattern and history.** From the mapping: `customer` is SCD type 2, keyed on `customer_id`, sequenced by the source's `updated_at`; deletes arrive as a `deleted_flag`. `order` is incremental append on `_loaded_at`. GAIA checks the profile: is `updated_at` populated and increasing? If not, it proposes snapshot-based change capture instead (12.6).
4. **Draft the pipeline.** Staging views per source branch (filters, transforms, reference-table joins), append flows to stack the two ERPs, AUTO CDC into `customer`, a streaming table for `order`, a gold materialized view for daily sales by club, audit columns, comments, and a quarantine table.
5. **Draft the expectations.** Every approved rule for these targets becomes an expectation with a proposed action: error-severity rules → quarantine (rows kept aside with the reason), warn rules → warn (kept and counted). Key uniqueness and freshness become validation checks. The technical owner approves the actions.
6. **Validate before anything is deployed.** Compile the SQL, run the pipeline in validate-only mode in dev, then run it once in dev against a sample, reconcile with the mapping's validation report (row counts, sums by month, sample rows), and show the cost estimate for the chosen schedule.
7. **Review.** The engineer sees the code (as a diff when it's a change), the expectation table, the schedule, the run-as identity, the cost estimate and the dev run results. Approve → deploy to dev and run.
8. **Promote.** An engineer's separate approval promotes it. **With Git:** GAIA commits the bundle to a branch in the customer's repo and opens a pull request; their review and CI/CD deploy it to prod on their release schedule (for example at the end of a sprint). GAIA never deploys to prod itself in this mode. **Without Git:** GAIA deploys to prod (different catalog and schedule through bundle targets).
9. **Run and watch.** Every update's results flow into GAIA: Quality scores move, anomalies become incidents with a plain-English explanation, failures notify the owner.
10. **Change.** When a mapping, rule or source schema changes, GAIA shows the impact, regenerates the code, labels the change compatible or breaking, and redeploys only after approval.

## 12.5 Ingestion advisor (bronze)

For each source asset in the mapping projects, GAIA proposes one ingestion path with reasons. It never writes connector code.

| Situation GAIA detects | Proposed path | Notes |
|---|---|---|
| Source is already a Unity Catalog table (landed by any tool) | **None:** read it directly; staging views start here | Most common. Record the upstream tool from lineage if known. |
| Database or SaaS source supported by Lakeflow Connect (for example SQL Server, PostgreSQL, MySQL, Salesforce, Workday, ServiceNow) | **v1:** flag it, record the expected landing table, and plan around it. **v1.1:** draft a Lakeflow Connect managed ingestion pipeline as a bundle resource | Credentials stay in a Unity Catalog connection the customer creates; GAIA never sees them. Check connector release state and limits (schema-change handling differs by connector). |
| Files land in cloud storage (CSV, JSON, Parquet exports) | **Auto Loader** into a bronze streaming table | Schema inference with rescued data column; schema evolution policy approved by a person. |
| Small reference or lookup data in an external database, read rarely | **v1:** flag it. **v1.1:** Lakehouse Federation (query in place) or a periodic snapshot | Not for heavy production loads. |
| Anything else (custom APIs, mainframe files, unsupported apps) | **Flag for an engineer**: GAIA records the gap and the expected landing table, and plans around it | The pipeline starts from the landing table once it exists. |

**Systems to connect (v1.1, D-208).** A person names a system and the tables to copy. `services/pipelines/connect.py` matches it against `connectors.yaml` (Databricks' ready-made connectors, with the day the list was checked) and drafts a bundle, the steps for each person and the grants. An engineer approves it, the customer signs in to the Unity Catalog connection in Databricks, and a second engineer has `gaia-pipe-act` create it. Where the match isn't certain Gaia asks. A system without a connector gets a handoff for the data team instead. There is no field for a login, and text that looks like one is refused.

## 12.6 Load patterns and history (silver)

| Mapping says | Pipeline dataset | Requirements GAIA checks |
|---|---|---|
| Full rebuild, small or slowly changing | Materialized view (refreshed incrementally where Databricks can) | None |
| Append-only events (transactions, logs) | Streaming table; dedupe on the business key within a bounded window | An ingestion timestamp or increasing id; late-arrival tolerance |
| Current state of an entity (SCD type 1) | AUTO CDC into a streaming table, keyed on the business key, sequenced by a change column | A reliable sequence column (timestamp or version); delete signal if deletes matter |
| Full history (SCD type 2) | AUTO CDC stored as SCD type 2 (start and end columns) | Same, plus the history columns the target exposes; protection against full refresh (12.9) |
| No change column at all | AUTO CDC from snapshot (compare successive snapshots) | A stable key; snapshot cadence |
| Coarser grain (aggregation in 10.8 #7) | Gold materialized view on top of silver | Grain declared |
| Two or more systems into one target (10.8 #5) | One staging view per branch, append flows into one target, precedence applied before AUTO CDC | Key collision strategy approved |

## 12.7 Quality in the pipeline

- **Row rules** (`not_null`, `accepted_values`, `range`, `pattern`, `max_length`, `not_future`, `column_comparison`, `custom_sql` row condition) → expectations: `CONSTRAINT <rule_id> EXPECT (NOT (<failure expression>))` with the approved action.
- **Actions:**
  - `warn`: keep the row, count it (default for warn severity).
  - `quarantine`: route failing rows to `<target>_quarantine` with the rule ids and the run id, keep good rows flowing. **Default for error severity** (decision 2). GAIA shows quarantined counts and lets an engineer replay fixed rows.
  - `drop`: drop and count. Allowed only when a person explicitly picks it, because dropped rows are gone.
  - `fail`: stop the flow and roll back that update. Only for rules where bad data must never land (for example a broken business key). Note: failed flows don't record expectation metrics, so GAIA logs the failure as an incident.
- **Dataset rules** (unique, unique combination, freshness, row count change, referential) can't be row expectations. GAIA generates validation datasets (for example a key-count view with an expectation that each key appears once) and also runs them as a post-update task with `gaia-dq-run`, so results land in `gaia_dq_results`.
- **One source of truth:** rules are edited in GAIA's Quality module, never in the pipeline code. A rule change regenerates the expectations and goes through approval like any code change.

## 12.8 Packaging, deployment and environments

- **Execution styles:**
  - `sdp` (default): a Lakeflow Spark Declarative Pipeline, serverless, Unity Catalog, generated as SQL files (one per dataset) so reviewers read plain SQL. Python (`pyspark.pipelines`) only where SQL can't express it (for example a quarantine split driven by a rule dictionary).
  - `sql_job`: for targets that must stay ordinary Delta tables (an **existing target table** from 10.8 #1, which a pipeline can't take over, or a customer whose standard is jobs): a Lakeflow job with SQL tasks running the mapping's MERGE, with GAIA's quality check task before the write. Same review and monitoring.
- **Bundle output** per pipeline: `databricks.yml` with the pipeline resource (serverless, catalog, schema, libraries), a job with the pipeline task, post-run tasks (`gaia-dq-run` for dataset rules, `gaia-pipe-harvest`) and the schedule, plus `targets` for dev and prod with different catalogs and variables.
- **Deploy (decision 1), set by `pipelines.prod_deploy`:**
  - `git` (default whenever a Git remote is configured): GAIA deploys to **dev** itself to validate. On promotion approval it commits the bundle to a branch (`gaia/<subject_area>/<version>`) in the customer's repo and opens a pull request with the approval record, the validation report, the change class and the cost estimate in the description. The customer's review and CI/CD deploy to prod on their own schedule. GAIA never deploys to prod and never pushes to a protected branch.
  - `git_then_gaia` (Git but no CI/CD): same pull request; once it's merged to the release branch, GAIA deploys that merged commit to prod and records it. Nothing reaches prod that wasn't both approved in GAIA and merged in the repo.
  - `gaia` (customers without Git): GAIA deploys to prod as its service principal after the promotion approval.
- **Closing the loop with CI/CD:** the harvest and drift jobs watch prod. When the pipeline appears or changes there, GAIA compares the deployed code hash with the approved version and marks the release **released** (match), **pending** (PR not merged yet, shown with its age) or **drifted** (prod runs code GAIA didn't approve, for example a change made in the repo). Repo changes become proposals in GAIA so the review trail and the mapping stay in sync.
- **Where the code lives (decision 5):** the bundle files are written to the customer's workspace (`/Workspace/Shared/gaia/pipelines/<subject_area>/`, configurable) and deployed to dev from there, so a customer without Git needs no extra tools. With Git, the repo is the source of truth for prod. A downloadable archive is always available.
- **Run-as identity:** a pipeline service principal per environment, owning the pipeline so it can read the event log. Grants are generated as a script for the admin, never self-granted.
- **Ownership rule:** a table is written by exactly one pipeline. GAIA refuses to generate a second pipeline that writes a table another pipeline owns.

## 12.9 Change, drift and safety

- **Impact first:** a change to a mapping, business rule, quality rule or source schema lists affected pipelines, datasets and downstream consumers (lineage: metric views, dashboards) before anything regenerates.
- **Change classes:**
  - *Compatible:* new column, new expectation, comment change, schedule change → regenerate, approve, redeploy.
  - *Breaking:* business key change, grain change, SCD type change, sequence column change, column type narrowing, removed column used downstream → requires a migration plan: backfill or full refresh, its cost, and the history impact. Explicit approval by the technical owner and the business owner.
- **Full refresh guard:** GAIA never triggers a full refresh on its own. SCD type 2 tables and tables whose sources no longer hold full history are marked non-resettable (verify the current table property for this) and the UI warns that a full refresh loses history.
- **Source schema change:** Core's `schema_hash` check runs before each scheduled update (pre-task). A dropped or renamed column used by a mapping pauses the GAIA-managed job, raises an incident, and proposes a remap. An added column is reported and optionally proposed for mapping. Lakeflow Connect sources follow the connector's own schema-change rules (some require a full refresh of that table).
- **Drift:** the deployed pipeline spec and code hash are stored; `gaia-pipe-drift` compares them daily. Hand edits in the workspace create a drift event and a proposal: keep the edit (it becomes GAIA's version after review) or restore GAIA's version.
- **Idempotency and retries:** pipeline updates are restartable; job tasks retry with backoff; the harvest task is idempotent by update id.

## 12.10 Monitoring

- `gaia-pipe-harvest` (after each update and on a schedule) reads the pipeline event log, through the `pipeline_events` system table where available (in Beta when checked) or `event_log(<pipeline_id>)`, and writes:
  - `gaia_pipeline_runs`: update id, state, start and end, rows upserted and deleted per dataset, expectation-dropped and quarantined rows, duration and estimated cost (from `system.billing.usage`).
  - `gaia_dq_results`: expectation pass and fail counts per rule, run id `pipe:<update_id>`.
- `gaia-dq-monitor` then works unchanged: anomalies (rows dropped jump, null rates, row count change, freshness) become incidents with plain-English explanations (`dq_incident_explain`), plus new incident kinds `pipeline_failed` and `schema_change_blocked`.
- The app's Pipelines screen shows status, last run, freshness against target, rows, quarantined rows, cost trend, and links to incidents.

## 12.10b Cost guardrail (decision 6)

- Each pipeline has a **monthly soft cap** (`pipelines.monthly_cost_alert`, set per pipeline in the app; default from config). The harvest sums estimated cost from `system.billing.usage` for the pipeline and its job.
- At 80% and 100% of the cap GAIA raises a `cost_cap` incident with the trend, the top cost drivers (schedule frequency, full refreshes, heavy datasets) and a recommendation. **It never stops or slows a pipeline.**
- Before a schedule change is approved, the review shows the estimated monthly cost against the cap.
- Cost per pipeline feeds the Cost review accelerator and the Home screen's spend panel.

## 12.11 Adapter additions (`Engine` and a new `PipelineOps` protocol)

```python
class PipelineOps(Protocol):
    def deploy(self, spec: PipelineSpec, files: dict[str, str], env: str) -> DeployedRef: ...
    def validate(self, ref: DeployedRef) -> ValidationResult: ...  # validate-only update
    def start_update(self, ref: DeployedRef, full_refresh: list[str] | None = None) -> str: ...
    def update_status(self, ref: DeployedRef, update_id: str) -> UpdateStatus: ...
    def events(self, ref: DeployedRef, since: datetime) -> list[PipelineEvent]: ...
    def current_spec(self, ref: DeployedRef) -> PipelineSpec: ...  # for drift
    def delete(self, ref: DeployedRef) -> None: ...  # teardown, approved only
```

- `adapters/databricks`: Databricks SDK (Pipelines and Jobs APIs) or `databricks bundle` via the CLI; verify which is supported from a job.
- `adapters/local`: simulates a pipeline by executing the generated SQL in dependency order on local Spark, evaluating expectations, writing quarantine tables, and emitting synthetic events, so unit and end-to-end tests run without a workspace.

## 12.12 Data model (additive; review contract on reviewable rows)

| Table | Purpose |
|---|---|
| `gaia_pipelines` (review) | pipeline id, name, mapping project ids, style (`sdp`, `sql_job`), environments, schedule, run-as, deploy mode, spec json, code hash, deployed ids per environment |
| `gaia_pipeline_sources` (review) | per source: ingestion path, connector type, landing table, reasons, gaps |
| `gaia_pipeline_datasets` | per dataset: layer, type (temporary view, materialized view, streaming table, AUTO CDC target), keys, sequence column, SCD type, upstreams |
| `gaia_pipeline_expectations` (review) | rule id and version, dataset, expectation SQL, action (`warn`, `quarantine`, `drop`, `fail`) |
| `gaia_pipeline_artifacts` (review) | generated files, diff vs deployed, validation report, cost estimate, change class |
| `gaia_pipeline_deployments` | environment, version, deployed by, approved by, time, result |
| `gaia_pipeline_runs` | harvested update results |

## 12.13 Jobs

| Job | Trigger | What it does |
|---|---|---|
| `gaia-pipe-setup` | install | migrations, register the module |
| `gaia-pipe-draft` | on demand from the app | ingestion advice, load-pattern checks, code and expectation drafts |
| `gaia-pipe-validate` | after draft | compile, validate-only update in dev, sample run, reconciliation, cost estimate |
| `gaia-pipe-deploy` | on approval | deploy to the approved environment, first run |
| `gaia-pipe-harvest` | after updates and scheduled | event log → runs and quality results |
| `gaia-pipe-drift` | daily | spec and code drift, source schema pre-checks |
| `gaia-pipe-teardown` | approved | remove pipelines and jobs; keep tables unless purged with a second approval |

## 12.14 Approvals (who approves what)

| Item | Approver |
|---|---|
| Ingestion path per source | Engineer (technical owner of the target) |
| Expectation actions (especially `drop` and `fail`) | Technical owner; business owner informed for `drop` |
| Pipeline code (first version and every change) | Engineer |
| Promotion to prod | Technical owner. With Git, this opens the pull request; the customer's own review and CI/CD approve the actual release. |
| Breaking change with backfill or full refresh | Technical owner and business owner |
| Teardown and purge | Admin |

## 12.15 Use cases covered

1. **ERP tables already in Unity Catalog into a clean target** (most common): materialized view or AUTO CDC, daily.
2. **A database not yet in Databricks:** v1 flags it and builds from the landing table once it exists; v1.1 drafts the Lakeflow Connect ingestion.
3. **File exports** (point of sale, partner feeds): Auto Loader bronze into silver.
4. **Two systems into one target:** append flows and precedence before AUTO CDC.
5. **Event and transaction facts:** incremental append with late-arrival handling and dedupe.
6. **Summary tables:** gold materialized views from aggregation mappings, ready for the Semantics module's metric views.
7. **Existing target tables or a jobs-first customer:** the `sql_job` style with MERGE and pre-write quality checks.
8. **Customer already runs pipelines elsewhere:** export the silver SQL and expectations only, or monitor their tables with Quality; no forced rewrite.

## 12.16 Edge cases and how GAIA handles them

| Edge case | Handling |
|---|---|
| No reliable change column | Propose snapshot-based change capture or a full-rebuild materialized view; explain the trade-off. |
| Hard deletes in the source | Need a change feed (connector change tracking) or snapshot compare; otherwise flag that deletes won't flow. Soft-delete flags map to the delete condition. |
| Late or out-of-order changes | Sequence by the change column (with a tie-breaker); late-arrival window for append facts. |
| Duplicates in one batch | AUTO CDC keeps the latest by sequence; append facts dedupe on key within the window. |
| Null business keys | Quarantine with reason; never silently drop. |
| Fact arrives before its dimension | Optional "unknown member" row and a later fix-up, approved per target. |
| Join fans out after a source change | The mapping's fan-out guard (10.8 #3) re-runs in validation; the deploy is blocked. |
| Source column dropped or renamed | Pre-run schema check pauses the job and raises an incident with a proposed remap. |
| Connector needs a full refresh after a schema change | Surface it as a breaking change with cost and history impact; never auto-run. |
| Full refresh would erase SCD type 2 history | Table marked non-resettable; UI warning; two approvals. |
| Very large first load | Initial load sized and estimated; run off-hours; incremental from then on. |
| Expectation set to `fail` blocks downstream | Shown before approval; incident on failure with the failing rule and sample (masked). |
| Event log not readable | Pipeline owned by the run-as principal; grants script includes access; harvest reports "not measured" instead of zero. |
| A table already written by another pipeline | Refuse to generate; propose reading from it instead. |
| Hand edits in the workspace | Drift event and proposal to keep or restore. |
| Customer rotates credentials or connection breaks (v1.1 connectors) | Connector failure becomes an incident; GAIA never stores credentials. |
| Downstream metric views or dashboards depend on a changed column | Impact list from lineage before redeploy; Semantics module notified. |
| Cost spike (schedule too frequent, inefficient refresh) | Cost per run tracked; soft-cap and anomaly incidents; schedule recommendation; never a hard stop. |
| PII columns | Column masks and row filters on targets are preserved; quarantine tables get the same masks; samples in incidents are masked (13.2). |

## 12.17 Acceptance criteria (demo data, dev workspace)

1. From the approved Crunchy Fit mappings, GAIA drafts one pipeline with staging views, AUTO CDC SCD type 2 `customer` (two ERPs via append flows), append `order`, a gold daily-sales view, audit columns and comments; it validates in dev with no manual edits.
2. Every approved row rule appears as an expectation with the approved action; key uniqueness and freshness run as validation checks; results land in `gaia_dq_results` with `pipe:` run ids and move the Quality scores.
3. Injecting bad rows (null keys, future dates) quarantines them with reasons; good rows still load; an incident explains it in plain English.
4. Updating a customer's address in the source creates a new SCD type 2 version; a soft delete closes the current version.
5. Dropping a mapped source column pauses the next run and raises an incident with a proposed remap before the pipeline fails.
6. Editing the deployed pipeline by hand creates a drift event within one drift run.
7. Changing a business rule (10.9) regenerates the affected pipeline code as a compatible change; changing the business key is classed as breaking and requires two approvals and a backfill plan.
8. Nothing is deployed, refreshed or deleted without an approval recorded in the audit log; a full refresh of the SCD type 2 table is refused unless explicitly approved.
9. With Git configured, promotion opens a pull request with the approval record and validation report, and GAIA makes no prod deployment; once the customer's CI deploys it, GAIA marks the release released, and a prod change made outside the approved version shows as drifted. Without Git, GAIA deploys to prod only after the promotion approval. In both modes the same bundle deploys with `databricks bundle deploy` to a second target with a different catalog.
10. Setting a low monthly cap on the demo pipeline raises a `cost_cap` incident at 80% and 100% and the pipeline keeps running.
11. A source that's neither in Unity Catalog nor a file drop is flagged with its expected landing table, and the rest of the pipeline is still generated.
12. The local adapter runs criteria 1 to 7, 10 and 11 end to end in CI without a workspace.

## 12.18 Build order (one PR per slice)

1. Data model, `PipelineOps` protocol, local simulator, demo extensions (second ERP as a changing source, file drop folder, soft deletes, late rows).
2. Code generator for silver from approved mappings (materialized view and streaming table), expectations from row rules, comments, audit columns.
3. AUTO CDC (SCD type 1 and 2, snapshots, deletes, sequencing), unions via append flows, gold aggregations.
4. Quarantine, validation datasets for dataset rules, post-run `gaia-dq-run`.
5. Ingestion advisor (existing tables, Auto Loader, flagged gaps). Lakeflow Connect drafts and Federation are v1.1. Lakeflow Connect drafts were built later (D-208).
6. Bundle packaging, validate-only runs, dev deploy, promotion, export, cost estimate.
7. Harvest from the event log into runs and quality results; new incident kinds; cost soft cap.
8. Drift, source schema pre-checks, change classes, full refresh guard, `sql_job` style.
9. App screens: Build pipeline, review (code diff, expectations, schedule, cost), runs, incidents.

## 12.19 Decisions (settled December 18, 2026)

| # | Decision | Choice | Why |
|---|---|---|---|
| 1 | Does GAIA deploy to production? | **It depends on the customer's setup.** With Git (default when configured): approval opens a pull request and the customer's CI/CD releases to prod on their schedule; GAIA only deploys to dev. Without Git: GAIA deploys to prod after an engineer approves the promotion. | Teams with Git already have a release process, often tied to sprints; GAIA fits it instead of going around it. Teams without one still get speed with an approval. |
| 2 | Default for error-severity rules | **Quarantine.** `fail` and `drop` only when a person picks them. | Data keeps flowing and nothing bad slips through quietly. |
| 3 | Pipeline grouping | **One pipeline per subject area** (Customers, Orders), from the targets' business domain. | Easier to run, cheaper, and matches how owners think. |
| 4 | Managed connectors in v1 | **No.** v1 covers sources already in Unity Catalog and file drops (Auto Loader). Lakeflow Connect and Federation in v1.1. | Smaller first release; most customers' data already lands in Databricks. |
| 5 | Where the code lives without Git | **In the customer's workspace**, in the bundle folder GAIA deploys from. Git export when they have it. | No extra tools for the customer. |
| 6 | Cost cap | **Monthly soft cap per pipeline that alerts at 80% and 100%**, never stops the pipeline. | Fits the cost optimization story without breaking loads. |

## 12.20 Module order and dependencies

GAIA is Core plus four modules: Quality, Mapping, Pipelines and Semantic Definitions (KPIs).

**Recommended order on an engagement:** Core → Mapping → Quality → Pipelines → Semantic Definitions.

| Module | Needs | Why this position |
|---|---|---|
| Core | Nothing | Profiles tables and drafts column meanings; every module uses them. |
| Mapping | Core (meanings) and a target model | Designs the target tables the rest of the work points at. |
| Quality | Core | Rules for the mapped targets (D-026 proposes them from the target model) become the pipeline's checks. A quick pass on the raw sources early is fine for the readiness readout. |
| Pipelines | **Mapping (approved artifacts) is required.** Quality is optional; without it, only the target model's implied rules become checks. | Builds and runs what Mapping designed, with Quality's rules on every load. |
| Semantic Definitions | Core; works best after Pipelines | Can run early to find conflicting KPI versions in existing reports, but publishes metrics on the clean gold tables once they exist. |

**The only hard dependency:** no pipeline without approved mappings. The installer refuses to install Pipelines without Mapping.
