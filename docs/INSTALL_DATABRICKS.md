# Installing GAIA on Databricks

This guide takes you from nothing to a working GAIA in about an hour. You need a Databricks admin for
steps 1 and 4. Everything after step 6 is done in the GAIA app.

> **Status:** deployed and run end to end on a Databricks Free Edition test workspace (December 2026). Not
> yet installed at a customer. Do a dev install first (spec 14.3).

## What gets installed

GAIA ships as five Databricks Asset Bundles that share one config file. Install Core first, then the
modules you want.

| Bundle | Folder | What it adds |
|---|---|---|
| Core | `platforms/databricks/core` | The `gaia-review` app, and jobs to find, describe and publish tables (`gaia-core-*`). |
| Quality | `platforms/databricks/quality` | Quality rules, scores and incidents (`gaia-dq-*`). |
| Mapping | `platforms/databricks/mapping` | Source-to-target mappings and generated code (`gaia-map-*`). |
| Semantics | `platforms/databricks/semantics` | KPI discovery and metric views (`gaia-kpi-*`). |
| Pipelines | `platforms/databricks/pipelines` | Lakeflow pipelines built from approved mappings (`gaia-pipe-*`). Needs Mapping. |

Every job runs the `gaia` Python wheel on serverless compute.

## Step 1. Check the workspace (Databricks admin)

- [ ] Unity Catalog, serverless jobs and Databricks Apps are enabled.
- [ ] System schemas `system.access` and `system.query` are enabled.
- [ ] A catalog for GAIA's own tables exists (default `main`; GAIA creates the schema `gaia` in it).
- [ ] A SQL warehouse exists for the app. Note its id (SQL Warehouses → the warehouse → Overview).
- [ ] A chat and an embedding model endpoint are listed under **Serving**, and the customer approves them.
      The defaults are `databricks-claude-sonnet-5-5` and `databricks-gte-large-en` (D-053).

## Step 2. Set up your machine

On the computer you install from:

- [ ] The [Databricks CLI](https://docs.databricks.com/dev-tools/cli/install.html), signed in to the
      workspace: `databricks auth login --host https://<workspace-url>`.
- [ ] Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).
- [ ] This repository: `git clone https://github.com/rahilp/gaia && cd gaia`.
- [ ] GAIA's command-line tool: `make venv`, then use it as `.venv/bin/gaia`.

## Step 3. Set the install defaults

Open `platforms/databricks/config/gaia.yaml` and set the few things GAIA needs before the app exists:

```yaml
state: { catalog: main, schema: gaia }          # where GAIA keeps its own tables
scope:
  include: ["sales.*.*"]                        # the tables GAIA may read (needs a fixed catalog)
roles:
  - { principal: "data-platform-admins", role: admin, scope: "*" }   # a group or user who will run GAIA
```

Everything else (thresholds, budgets, notifications, more roles, scope changes) is set later on the app's
**Settings** page. Secrets never go in this file; GAIA reads them from a Databricks secret scope.

## Step 4. Grant access (Databricks admin)

GAIA never grants permissions itself. Print the grant script, review it, and have a metastore or catalog
admin run it:

```bash
.venv/bin/gaia --config platforms/databricks/config/gaia.yaml grants --principal <user or service principal that runs the jobs>
```

It covers GAIA's own schema, read access and `MODIFY` on in-scope tables (so GAIA can set comments), the
system tables, and the mapping and metric view schemas. It also lists the two permissions that aren't SQL
grants: **Can Query** on the model endpoints and **Can Use** on the warehouse. After step 5 you rerun it
with `--app-principal` to cover the app.

**Query history:** `system.query.history` shows query text as `<REDACTED>` unless the reader is an account
admin or in the account group `databricks_pii_access`. Without it, GAIA still works but learns nothing from
past queries (D-041).

## Step 5. Deploy Core and the app

From the repository root:

```bash
make app-stage
```

```bash
cd platforms/databricks/core
```

```bash
databricks bundle deploy -t customer --var="catalog=<catalog>" --var="gaia_schema=gaia" --var="warehouse_id=<warehouse id>"
```

```bash
databricks bundle run gaia_core_setup -t customer --var="catalog=<catalog>" --var="gaia_schema=gaia" --var="warehouse_id=<warehouse id>"
```

```bash
databricks bundle run gaia_app -t customer --var="catalog=<catalog>" --var="gaia_schema=gaia" --var="warehouse_id=<warehouse id>"
```

Pass `bundle run` the same `--var`s as `bundle deploy`. The last command prints the app's URL. Add `--var="chat_endpoint=<name>"` (and `embed_endpoint`) to deploy
with different models; you can also change them later in the app.

Now find the app's service principal (Compute → Apps → gaia-review → Authorization, or
`databricks apps get gaia-review`). Note its **application id**, then print the grant script again with
`--app-principal <application id>` and have the admin run the new lines. They give the app read access to
in-scope tables and to GAIA's schema.

Use `-t dev` instead of `-t customer` for a trial: Databricks then prefixes job names and pauses schedules.

## Step 6. Deploy the modules

For each module you want (Quality shown; Mapping, Semantics and Pipelines are the same; install Mapping
before Pipelines):

```bash
cd ../quality
```

```bash
databricks bundle deploy -t customer --var="catalog=<catalog>" --var="gaia_schema=gaia" --var="app_principal=<app application id>"
```

```bash
databricks bundle run gaia_quality_setup -t customer --var="catalog=<catalog>" --var="gaia_schema=gaia" --var="app_principal=<app application id>"
```

`app_principal` lets the app's Run buttons start the module's jobs. The module's screens appear in the app
once its setup job has run.

**How the app finds module jobs.** Core's jobs are resources of the app, so their ids reach it through
`value_from` (`GAIA_JOB_GAIA_CORE_*`). Module jobs live in their own bundles, which install after Core, and
`value_from` only sees resources of the same bundle. So the app finds them by name instead, including the
`[dev <user>]` prefix of `-t dev`. If you prefer a fixed id, deploy Core with
`--var="map_propose_job_id=<job id>"`; the app then sets `GAIA_JOB_GAIA_MAP_PROPOSE` and skips the lookup
(D-046, D-063).

**Pipelines from the app.** The Pipelines screen records approvals (promotion, full refresh, restore or keep
after drift, resume) in `gaia_pipeline_requests` and starts `gaia-pipe-act` with the pipeline's id; the job,
running as GAIA's service principal, carries them out. The app itself never deploys, refreshes or opens a pull
request, so it needs no rights on pipelines or on your Git host. Its Test, Deploy and Check buttons start
`gaia-pipe-validate`, `gaia-pipe-deploy` and `gaia-pipe-release` the same way (D-093).

**Mapping projects from the app.** Engineers and admins create mapping projects on **Mapping → Describe the
target**: pick source tables, build the target's columns (or paste or upload the same YAML that
`gaia map-create` reads), and check where the table will be created (`mapping.target_schema`, which must be
set first). Creating a project only writes GAIA's own tables. It then starts `gaia-map-propose` for that
project (the job's `project` parameter), and the page shows the run as it goes: queued, running, done or
failed with the error. Nothing is created in your schemas until someone approves the generated code.

## Step 7. Finish in the app

Open the app URL from step 5. Then:

1. **Settings**: check scope, models and budgets, and **Test connection** on the model endpoints. Add your
   engineers and table owners under **People & roles**. For notifications, store each webhook URL in a
   Databricks secret scope, give the job principal READ on it, and enter the reference
   (`{{secrets/<scope>/<key>}}`) under **Notifications**. All later setting changes happen here, versioned,
   with no redeploy; `gaia.yaml` stays the install default.
2. **Run → Find and describe tables**: the first discovery. It also runs every night at 02:30 UTC.
3. **Review queue**: engineers approve the confident drafts, owners answer their own. Approved column
   meanings appear in Catalog Explorer within minutes.

The [user guide](USER_GUIDE.md) (also on the app's **Help** page) covers day-to-day use.

## Updating GAIA

Pull the new version, run `make app-stage`, then run each `bundle deploy` again with the same `--var`s and
`databricks bundle run gaia_app -t customer`. Setup jobs are safe to rerun; they only add what's missing.
Rerun the setup job of each module whose release notes add a migration (for example `gaia_core_setup` in
Core, `gaia_mapping_setup` in Mapping), or use **Settings → Modules → Install** in the app.
Settings changed in the app are kept.

Upgrading to the release with the Home goal box: rerun `gaia_core_setup` once so the `gaia_goals` table
exists. Until then the box still plans, but goals can't be saved, and the app says so. The `@` autocomplete
needs Streamlit 1.51 or newer, which `make app-stage` pins; to use the plain text box instead, set the app
environment variable `GAIA_MENTION_INPUT=off`.

## Uninstalling a module

Admins can do this on **Settings → Modules** (keep or delete the module's tables). From the command line:

```bash
databricks bundle run gaia_quality_teardown -t customer
```

This keeps the module's tables. To drop them too, add `--params purge=true`. Then remove the jobs:

```bash
databricks bundle destroy -t customer
```

Core can't be uninstalled while modules use it.

## Troubleshooting

| What you see | What to do |
|---|---|
| The app says PERMISSION_DENIED | Rerun the grant script with `--app-principal` (step 5) and have the admin run it. |
| "Couldn't start" on a Run button | The module was deployed without `app_principal` (step 6). Deploy it again with it. |
| "Project saved, but GAIA couldn't start proposing" | The Mapping bundle isn't deployed, or was deployed without `app_principal` (step 6). |
| The mapping form says GAIA doesn't know where to create tables | Set **Settings → Mapping & KPIs → Target schema** (`catalog.schema`). |
| No column meanings after discovery | Check the job's run on the app's Run page, then **Settings → Scope**. |
| GAIA learns nothing from past queries | Query history is redacted for GAIA's principal (step 4). |
| Comments don't show up in Catalog Explorer | Look at Home → Recent jobs for a failed publish job. |

**Free Edition** has no `system.query.history` and no account console. For a test there, load the demo data
(below) and set **Settings → Scope → Query history table** to `gaia_demo.raw.query_history`. The app can't
read `system.access` lineage on Free Edition, so lineage shows an error on the table page there.

## Optional: BI readers (Semantics)

KPI discovery also reads measures from BI tools:

- **AI/BI dashboards** (`semantics.aibi_dashboards: true`): read through the workspace API. No extra setup.
- **Power BI:** set `semantics.powerbi.enabled`, `tenant_id`, `client_id`, `workspace_ids`, and put the
  client secret in `secret_scope` / `secret_key`. The app registration needs Power BI admin API read
  access (the scanner APIs).
- **Tableau:** set `semantics.tableau.enabled`, `server`, `site` and `pat_name`, and put the personal
  access token secret in `secret_scope` / `secret_key`. The Metadata API must be enabled.
- **Offline files** (`powerbi.scan_file`, `tableau.metadata_file`): read instead of calling the APIs.

`semantics.bi_table_map` maps BI table names to Unity Catalog tables when the names differ. GAIA
translates simple DAX and Tableau formulas directly. For anything else it asks the model (prompt
`kpi_formula`), and the result goes through owner review like every KPI.

## Optional: demo data for a dev workspace

A new dev or trial workspace has no tables, lineage or query history for GAIA to work on. The **Crunchy
Fit** demo fixes that, and it only ever arrives when you ask for it (D-054):

- It is **not** part of any install. The core, quality, mapping and semantics bundles never create it.
- It lives in its own bundle, `platforms/databricks/demo`, which has **only a `dev` target and no
  schedule**, so it can't be deployed with `-t customer`.
- Its jobs **refuse to run** without a confirmation parameter, and only ever write into their own catalog
  (default `gaia_demo`), recognized by a marker comment. A catalog without the marker is never touched.

```bash
make wheel
cd platforms/databricks/demo
databricks bundle deploy -t dev --var="warehouse_id=<your warehouse id>"
databricks bundle run gaia_demo_load -t dev --params confirm=load-demo-data
```

What you get: `gaia_demo.crm`, `.pos` and `.erp` tables with the planted quality issues, `gaia_demo.raw`
extracts that `crm.mbr_mstr` and `erp.loc` are built from (so lineage is real), one existing column
comment, a PII tag, steward tags on each schema, and 200 planted analyst queries (the KPI variants and
join paths). The queries are replayed on the warehouse so they appear in `system.query.history`, and also
written to `gaia_demo.raw.query_history`, a table with the same columns. Query history can take a while
to show up; run GAIA's discovery after it does.

**Free Edition has no `system.query.history`.** There, point GAIA at the stand-in (D-055):

```yaml
context: { query_history_days: 90, lineage_hops: 1, query_history_table: gaia_demo.raw.query_history }
```

Leave `query_history_table` empty on every real install. GAIA skips that table when it lists tables, so
the query log is never described or reviewed as data.

Then add the demo to GAIA's scope in `platforms/databricks/config/gaia.yaml`, for example
`scope.include: ["gaia_demo.crm.*", "gaia_demo.pos.*", "gaia_demo.erp.*"]`, and run the grant script
for that catalog.

### App listing image

After the first deploy, set the image shown on the app's page (needs CAN MANAGE on the app):

```bash
python3 -c "import base64,json;print(json.dumps({'app_thumbnail':{'thumbnail':base64.b64encode(open('platforms/databricks/core/app-thumbnail.png','rb').read()).decode()}}))" > /tmp/thumb.json
databricks apps update-app-thumbnail gaia-review --json @/tmp/thumb.json
```

## Resetting a demo workspace to a fresh install

To start a demo from the beginning, `tools/demo_reset.py` removes everything GAIA and the demo put in the
workspace and installs both again, the way a customer install goes (D-066):

1. **Teardown:** destroys the semantics, mapping, quality and core bundles (the review app and every GAIA
   job), drops GAIA's schema (only if every table in it is a `gaia_*` table, including `gaia_install`), and
   drops the demo catalog (only if it carries the demo marker). Nothing else is touched.
2. **Install:** loads the demo, deploys Core and runs its setup, runs the grant script for you and for the
   new app's service principal, deploys and sets up the three modules, and starts the app.

```bash
export DATABRICKS_HOST=https://<workspace> DATABRICKS_TOKEN=<token>
make demo-reset-dev WAREHOUSE_ID=<warehouse id> CONFIRM=reset-demo
```

It refuses to run without `CONFIRM=reset-demo`. Use `--teardown-only` or `--skip-teardown` (calling the
script directly) to do just one half. Your `platforms/databricks/config/gaia.yaml` is kept, so scope and
the query-history stand-in carry over. All review history, approvals and settings changed in the app are
deleted. Takes about 20 to 30 minutes on Free Edition, mostly serverless job start-up. **Dev and demo
workspaces only.**

Remove it when you're done (also only if the catalog carries the marker):

```bash
databricks bundle run gaia_demo_drop -t dev --params confirm=drop-demo-data
databricks bundle destroy -t dev
```

## Appendix: first-deploy checklist

Each of these was built from Databricks documentation and tested with mocks or local Delta, but not
against a real workspace:

- [ ] `databricks bundle validate` passes for all four bundles. Check the `x-` YAML anchors, the inline app
      `config`, `value_from` on app env entries, and `sync.paths` with `../config`.
- [ ] `gaia-core-setup` creates every table and view in `<catalog>.gaia`.
- [ ] `system.information_schema.tables`, `system.access.table_lineage` / `column_lineage` and
      `system.query.history` are readable, and statement text isn't redacted.
- [ ] `DESCRIBE TABLE EXTENDED ... AS JSON` returns `view_text` for metric views.
- [ ] `CREATE OR REPLACE VIEW ... WITH METRICS LANGUAGE YAML` accepts GAIA's YAML (version 1.1,
      `dimensions`), and `SELECT MEASURE(...)` matches the certified SQL.
- [ ] The model endpoints answer with `response_format: none`. Also check whether they're reached by
      endpoint name or only as `system.ai.*` model services through the Unity Gateway.
- [ ] The app receives `X-Forwarded-Email` and `X-Forwarded-Access-Token`, and the user's groups map to
      GAIA roles.
- [ ] An approval in the app triggers `gaia-core-publish`, and the comment shows up in Catalog Explorer.
- [ ] `ALTER TABLE ... ALTER COLUMN ... COMMENT` and `SET TAGS` work with the granted privileges.
- [ ] `DESCRIBE HISTORY` / `system.access.audit` name who changed a comment outside GAIA.
- [ ] Power BI scanner and Tableau Metadata API calls work, if they are configured.
- [ ] `gaia-demo-load` (demo data section) creates the demo catalog, the CTAS tables show lineage in Catalog Explorer,
      and the replayed queries appear in `system.query.history`.
- [ ] The demo catalog acceptance checks (spec 14.1, M1–M4) pass with the real model.
