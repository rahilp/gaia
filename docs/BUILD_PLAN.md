# GAIA build plan (v1, Databricks only)

Source: `GAIA_PRD_and_Build_Spec.md` v0.2 (Dec 17, 2026). This plan follows the spec's order (Section 14) with one change of sequencing, explained below.

## 1. Where we're building and what that means

| Fact | Effect on the plan |
|---|---|
| This is a cloud container with no repo, no Databricks CLI and no workspace credentials | Everything that can run locally gets built and tested here first. Databricks work waits for a workspace + token. |
| The container is ephemeral | We need a GitHub repo (`gaia`) before real code lands, so nothing is lost. |
| Network allows PyPI, GitHub, `*.amazonaws.com`, `*.googleapis.com`, but not `*.azuredatabricks.net` or `*.cloud.databricks.com` | Reaching a Databricks workspace needs its host added to the environment allowlist plus a saved token. |
| Python 3.13 and Java are installed | Local PySpark is viable (target Python 3.11+ per spec). |

**Sequencing change (recommended):** the spec builds Core → Quality → Mapping → Semantics, each finished on Databricks before the next. Because `gaia.services` must not import platform code, all four modules' shared logic can be built and proven locally (SQLite + local Spark + FakeLLM) against the golden files *before* we have a workspace. Then the Databricks adapters, bundles and app go on top. Same scope, less waiting, and the e2e suite is the safety net for the platform work. I'll record this in `docs/DECISIONS.md`.

## 2. Phases

### Phase A: Foundations (M0) — fully local
1. **Repo skeleton** per Section 7: `pyproject.toml` (hatch build, Python ≥3.11), `ruff`, `mypy --strict` on `domain`/`services`, `pytest`, `Makefile` (`test`, `lint`, `demo-local`), GitHub Actions CI, `docs/DECISIONS.md`, `INSTALL_DATABRICKS.md`, `RUNBOOK.md` stubs.
2. **`gaia.domain`**: pydantic v2 models: `Scope`, `AssetRef`, `TableSchema`, `ColumnProfile`, `TableProfile`, `Lineage`, `QueryUsage`, `ContextPacket`; review contract (`ReviewFields`, `Status` enum, lifecycle transition table + guard function); `ColumnMeaning`; config model for `gaia.yaml` (Appendix A).
3. **`adapters/base.py`**: `StateStore`, `ContextCollector`, `Publisher`, `Runtime` protocols.
4. **Migrations**: `migrations/sqlite/` and `migrations/databricks/` from Appendix B, a runner that applies pending ones in order and records `migration_version`.
5. **`adapters/local`**: SQLite state store, local Spark reading demo Parquet, fake query history + lineage from JSON, local publisher (writes "comments" to a SQLite table so publish/drift can be tested).
6. **LLM gateway**: `complete_json` with schema validation, one retry with the error appended, `ai_failed` fallback, token budget → `pending_ai`, prompt-hash logging to `gaia_llm_calls`, batching (≤60 cols/call), cache by `schema_hash` + profile signature. `backends/fake.py` with canned responses + `record` mode. Prompt files `prompts/<purpose>.v1.md` + JSON schemas for D.1–D.5.
7. **Demo data** (Section 15): seeded generator for CRM/POS/ERP "Crunchy Fit" with the 10 planted issues, `DT1`/`DT2` and `STATUS` ambiguity, ~200-query log with 4 revenue + 2 active-member variants, and `demo/golden/` files.
8. **Core services**: profiling (stats, top-k, pattern shapes, type-match shares), query usage parsing with `sqlglot` (joins, filters, aliases, group-bys), meaning inference (deterministic inherit pre-pass → LLM → routing thresholds), review service (approve/edit→new version/reject/send-to-owner/bulk-approve ≥0.9, role-scope checks, audit log), publisher (comment template, escaping, `published_hash`), drift detector, `gaia_v_review_queue`.
9. **Privacy masking** (13.2) applied before every model call, with tests.
10. **Contract tests**: one suite every adapter must pass (local now, Databricks later).

**Done when:** `pytest` green, ruff/mypy clean, e2e runs Core inference on demo data with FakeLLM and fills the review queue; approving publishes a local comment; editing it out of band creates a drift proposal.

### Phase B: Module logic, local (shared code for M2–M4)
- **Quality**: baseline rule drafter, LLM business-rule drafter, dry run with masked failure samples, rule compiler → Spark SQL (all 13 rule types), single-pass executor, `gaia.quality.check(fail_on=...)`, scores, robust z-score anomaly detection + schema-change incidents, incident explainer, YAML import/export (Appendix C), webhook notifier. Tests for 9.9 #1, #2, #4, #5.
- **Mapping**: target model YAML, candidate retrieval (embeddings + tokens + type + value overlap), join planner with match rates, LLM mapping decisions, sample validation, codegen (SELECT + PySpark wrapper; view / replace / merge), validation report, artifact approval gate, feed-back of target meanings. Tests for 10.7 #1, #2, #4.
- **Semantics**: query-history + metric-view readers, sqlglot normalization/canonicalization, clustering into candidates and variants, LLM diff explanations, owner decision (pick/edit/split), metric-view YAML generator, glossary view + CSV import. Tests for 11.8 #1, #2.
- `make demo-local` runs all four end to end and prints a scorecard vs. golden files.

### Phase C: Core on Databricks (M1) — needs workspace
Databricks adapter (state via Delta/SQL connector, context via `information_schema`, `system.access.*`, `system.query.history`), Databricks LLM backend (serving endpoints via SDK OpenAI client), Core bundle (setup/discover/profile/infer/publish/drift jobs), Streamlit Databricks App (Home, Review queue, Review item, Asset, Settings) with forwarded-user attribution and role checks, grant-script generator. Verify every named API/syntax against current docs first (Context7 + docs), log deviations.
**Done when:** M1 criteria in 14.1 pass on the dev workspace.

### Phase D: Quality, Mapping, Semantics on Databricks (M2–M4)
One bundle per module with its own setup/teardown job and registration in `gaia_install`; Quality, Mapping workbench and KPI library screens; DQX export (optional); AI/BI dashboards reader; metric-view publishing + KPI drift; the 10M-row/30-rule single-scan perf test. Each module must install alone on top of Core.

### Phase E: Hardening (M5)
Power BI and Tableau readers (v1.1), governed-mode grant output, notifications, finished install guide and runbook, install tested by someone who didn't build it.

## 3. What I need from you

| When | Need |
|---|---|
| Before Phase A code | A GitHub repo for GAIA (I can open the create-repo form) |
| Before Phase C | A **dev** Databricks workspace: host URL (to allow on the network) and a PAT or service-principal token saved as a network secret; UC enabled, serverless jobs, Apps, system schemas `access` and `query`, a SQL warehouse; demo catalog name |
| Before Phase C | Chat and embedding serving endpoint names (spec 14.3: I must ask before choosing a model) |
| Anytime | Answers to open questions 3 (comment format) and 4 (where owners come from). Until then I'll default to `"{business_name}: {description}"` and `gaia_assets.owner` → admin fallback |

I will stop and ask before: touching any workspace other than dev, writing anything outside the GAIA schema outside the demo catalog, picking/changing a model endpoint, or adding a non-permissively licensed dependency.

## 4. Risks to check early
- Metric views (`WITH METRICS LANGUAGE YAML`) and Apps user-identity forwarding: preview-era features, syntax may have changed. Check docs before Phase C/D.
- Privilege needed to set column comments (ownership vs `MODIFY`): confirm in pilot.
- `system.query.history` retention and enablement vary by account.
- Local PySpark on Python 3.13: pin a compatible PySpark; fall back to a 3.11/3.12 venv if needed.

## Status

| Phase | State | Notes |
|---|---|---|
| A. Foundations (M0) | **Done** (2026-12-17) | 60 tests (unit, contract, e2e) pass; ruff and mypy clean; `make demo-local` meets 8.7 acceptance with the fake model (97.8% golden match, every proposal ≥ 2 evidence, both ambiguous columns to owners). |
| B. Module logic, local | **Done** (2026-12-17): Quality, Mapping and Semantics | Quality: D-013..D-019; 9.9 #1, #2, #4, #5, #6 in the demo, #3 in ~5s locally. Mapping: D-020..D-028; 10.7 #1-#4 (15/15 mappings, 2/2 joins). Semantics: D-029..D-040; KPI discovery from query history and existing metric views, owner certification with split, metric view publishing checked against the certified SQL, KPI drift, glossary and glossary import, CLI; 11.8 #1-#4 in the demo (6/6 planted variants, both diff summaries name the planted differences). All of this ran with the stand-in model; the Databricks adapters, review app screens and the AI/BI dashboard reader come in Phases C/D. |
| C–E. Databricks platform | **Built, not yet run on a workspace** (2026-12-17) | Databricks adapters (Delta state store, engine, catalog/lineage/query-history collector, publisher with metric views, runtime, model-serving backend), four bundles with jobs and the `gaia-review` app (Streamlit; every screen), grant script with governed mode, module teardown, review digests, DQX export, AI/BI, Power BI and Tableau readers. D-041..D-052. Tested on local Delta (`make demo-delta` passes all four acceptance blocks with state in Delta) and mocked APIs. The first dev-workspace run follows the checklist in `INSTALL_DATABRICKS.md`. |
