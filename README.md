# GAIA

**AI-first data modernization accelerator for Databricks.** Insight Global Data Solutions.

GAIA installs into a customer's own Databricks workspace and does the slow, manual parts of data
modernization with AI, while people stay in control: **AI drafts, people approve.** Nothing is published
and no data changes until a named person says yes, and approved rules run as plain code with no AI in
the execution path.

| Part | What it does | Status |
|---|---|---|
| **Core** | Reads catalog, lineage and query history; infers what every column means with confidence and evidence; one review and approval flow; writes approved meanings back to Unity Catalog; catches drift | Built |
| **Data Quality** | Drafts rules, runs approved rules deterministically, scores, explains anomalies, drafts corrections a person approves; DQX export | Built |
| **Data Mapping** | Proposes source-to-target mappings and joins, writes and validates the transform code | Built |
| **Pipelines** | Turns approved mappings into Lakeflow Spark Declarative Pipelines with quality checks on every load; dev deploy, promotion through your Git and CI/CD, run harvest, drift and cost alerts ([spec](docs/GAIA_Pipelines_Module_Spec.md)) | Built (local simulator); not yet deployed to the test workspace |
| **Semantic Definitions** | Finds KPI variants across queries, AI/BI dashboards, Power BI and Tableau; gets one approved; publishes a metric view | Built |
| **Governance** | Finds sensitive columns anyone can read, groups that are too broad and tables with the wrong owner; proposes masks, row filters, group access, owners and policy tags; a security approver decides on the exact SQL; catches changes made outside GAIA. Off until an admin turns it on | Built (local stand-in); not yet run on a workspace |
| **Databricks platform** | Delta state, Unity Catalog and system-table adapters, model serving, six asset bundles, the `gaia-review` app | Deployed end to end on a test workspace; one-command customer install with `make install` ([install guide](docs/INSTALL_DATABRICKS.md), [plain-English install](docs/INSTALL_QUICKSTART.md), [user guide](docs/USER_GUIDE.md)) |

To show GAIA to a customer, follow the [demo script](docs/DEMO_SCRIPT.md): every feature in order, with
setup, timings and recovery steps.

The full brief is [`docs/GAIA_PRD_and_Build_Spec.md`](docs/GAIA_PRD_and_Build_Spec.md); the build
plan is [`docs/BUILD_PLAN.md`](docs/BUILD_PLAN.md); deviations from the spec are in
[`docs/DECISIONS.md`](docs/DECISIONS.md).

## Quick start (local, no workspace needed)

Needs Python 3.11+ and Java 17+ (for local Spark).

```bash
make venv          # .venv with gaia[local,dev,databricks,app]
make jars          # optional: Delta jars, so the Databricks state store is also tested on real Delta tables
make check         # ruff, mypy, pytest (unit, contract, e2e)
make demo-local    # generate "Crunchy Fit" demo data, run all four parts end to end, score against golden files
make practice COMPANY=insurer   # or retailer, manufacturer: other messy companies (demo/companies/README.md)
make demo-delta    # the same with GAIA's state in Delta through the Databricks state store (slow)
```

Step by step with the CLI:

```bash
make demo-data
G="gaia --config demo/gaia.local.yaml --data-dir demo/data --state .gaia/state.db"
$G setup && $G discover && $G profile && $G infer
$G queue                                   # everything waiting for review
$G queue --role owner                      # questions for business owners
$G approve <item_id> --as you@x --groups data-engineers@crunchyfit.example
$G drift
$G setup quality && $G dq-draft            # baseline + AI rules, each with a dry run
$G queue --module quality
$G approve <rule_id> --type dq_rule --as you@x --groups data-engineers@crunchyfit.example
$G dq-run && $G dq-monitor && $G dq-scores && $G dq-incidents
$G dq-check gaia_demo.pos.txn_hdr          # what a pipeline sees; exit code 2 when an error rule fails
$G dq-export gaia_demo.pos.txn_hdr --as you@x --groups data-engineers@crunchyfit.example > rules.yaml
   # Appendix C format; dq-import rules.yaml --as you@x. Exports that carry values need data_viewer,
   # engineer, owner or admin and are logged in gaia_export_log (D-124, D-125)
$G setup mapping && $G map-create crunchy_order --target demo/targets/order.yaml \
   --source gaia_demo.pos.txn_hdr --source gaia_demo.erp.loc --as you@x
$G map-propose && $G map-show crunchy_order       # joins with match rates, mappings with confidence
$G approve <mapping_id> --type mapping --as you@x # likewise map_join; then:
$G map-codegen && $G map-show crunchy_order --code --as you@x --groups data-engineers@crunchyfit.example  # validated code; approve the map_artifact
$G setup semantics && $G kpi-discover && $G kpi-show  # KPI variants found in query history, with differences
$G kpi-show gaia_demo.pos.txn_hdr:revenue          # variants side by side with usage counts
$G kpi-certify gaia_demo.pos.txn_hdr:revenue --kpi "Gross revenue=v1" --kpi "Net revenue=v2" \
   --as you@x --groups finance-stewards@crunchyfit.example   # owner decision; publishes the metric view
$G kpi-list && $G glossary                          # glossary-import terms.csv --as you@x
$G dq-export-dqx gaia_demo.pos.txn_hdr --as you@x --groups data-engineers@crunchyfit.example  # approved rules as DQX checks
$G app                                              # the review app (Streamlit) on http://localhost:8501
```

On Databricks: copy `platforms/databricks/config/install.example.yaml`, fill it in, then
`make install-check ANSWERS=<file>` and `make install ANSWERS=<file>` (it pauses once for the customer's
admin to run the grant file). It deploys Core, the app and every module, and runs Core setup. **Everything after
install is in the app**: turning modules on, applying updates, secret values, job schedules, grants and the audit
checks. The only command-line steps left are rare admin ones: deploying new code (`git pull && make upgrade`, then Settings → Updates), moving jobs to a service principal, removing the bundles entirely, deleting an archive after 6 years, sealing without checking (expert use) and checking an archive kept outside a volume. The
[install guide](docs/INSTALL_DATABRICKS.md) has the decision checklist, what the admin runs, upgrades and
troubleshooting.

## How it fits together

```
src/gaia/
  domain/        pydantic models, review contract, config. No platform code.
  services/      profiling, context packets, meaning inference, review, publish, drift. No platform code.
  readers/       query history parsing (sqlglot)
  llm/           gateway (validation, retry, budgets, call log), prompt templates + JSON schemas, backends
  adapters/      base protocols; local (SQLite + local Spark + simulated catalog); databricks (M1)
  migrations/    additive DDL per dialect and module
  jobs/          job entry points used by the Databricks bundles
demo/            synthetic messy data generator, golden files, demo runner
tests/           unit, contract (same suite for every adapter), e2e (local, fake LLM)
```

Everything platform-specific sits behind `adapters/base.py` (`StateStore`, `Engine`, `ContextCollector`,
`Publisher`, `Runtime`), so shared logic never imports Databricks or Spark, and a second platform can
be added later without touching it. A test enforces this.

## Data and model calls

- GAIA runs inside the customer's workspace; model calls go only to the model serving endpoints set at install
  (`llm.chat_endpoint`, `llm.embed_endpoint`; an admin can change them in Settings → Models and budget, audited). Customers list those endpoints and where they
  are hosted for their security review.
- Before any model call, values in PII-tagged or personal-looking columns (names, addresses, emails,
  phones, ZIP, city) and values that look like emails, phones, SSNs or card numbers are replaced by their
  pattern shape (`aaaa@aaaa.aaa`). At most 20 values per column, 200 characters each.
  `privacy.send_samples: false` sends only stats and pattern shapes.
- Every model call is logged in `gaia_llm_calls` with tokens, latency and estimated cost, and a hash of
  the prompt, never the prompt itself.

## Local fake model

Tests and the local demo use `llm/backends/fake.py`: canned responses where they exist (recorded from
a real dev run with `RecordingBackend`), otherwise a deterministic heuristic that reads only the prompt's
context block. Its accuracy on the demo says the context carries the right evidence.

## Real-model bench

`make bench ENDPOINT=<chat endpoint>` (with `DATABRICKS_HOST` and a sign-in the Databricks SDK finds) asks a
real model one saved example of each prompt (`demo/bench_cases/`) and checks each answer: valid for the
schema, says what a good answer must, names nothing that isn't in the context, and for quality rules,
compiles. `WHAT=flow BENCH_ARGS="--stages semantics"` runs the Crunchy Fit demo end to end on that model
and scores it against `demo/golden`.

Model usage is scarce, so every real answer is saved under the exact prompt that produced it
(`.gaia/bench/cache`, or `--cache`): a second run costs nothing, and after a prompt is rewritten only its
own calls are asked again. `MAX_NEW` (default 25) is a hard stop on new calls and `--offline` makes none.
`report.md` and `report.json` hold every answer, so reading them and rewriting a weak prompt needs no
further calls. A prompt rewrite gets a new version (`<purpose>.v<N+1>.md` and the registry in
`llm/templates.py`); add or change a case when the context a prompt receives changes.
