# Installing GAIA on Databricks

> **Status:** built and tested against local Delta and mocked Databricks APIs only. It has **not** been
> deployed to a real workspace yet. Run the checklist at the end on a **dev** workspace before any
> customer install (spec 14.3).

GAIA ships as four Databricks Asset Bundles that share one config file:

| Bundle | Folder | Jobs | Other resources |
|---|---|---|---|
| Core | `platforms/databricks/core` | `gaia-core-setup`, `gaia-core-discover` (daily 02:30 UTC: discover, profile, infer), `gaia-core-infer-meanings`, `gaia-core-publish` (every 15 min, and on approval), `gaia-core-drift` (daily) | App `gaia-review` |
| Quality | `platforms/databricks/quality` | `gaia-quality-setup`, `gaia-quality-teardown`, `gaia-dq-draft`, `gaia-dq-run` (daily 06:00 UTC: run, then monitor) | |
| Mapping | `platforms/databricks/mapping` | `gaia-mapping-setup`, `gaia-mapping-teardown`, `gaia-map-propose`, `gaia-map-codegen` | |
| Semantics | `platforms/databricks/semantics` | `gaia-semantics-setup`, `gaia-semantics-teardown`, `gaia-kpi-discover` (weekly) | |

Every job runs the `gaia` wheel on serverless compute and reads `platforms/databricks/config/gaia.yaml`.

## 1. Prerequisites (platform admin)

- Unity Catalog, serverless jobs and Databricks Apps enabled on the workspace.
- System schemas `system.access` and `system.query` enabled.
- A catalog for GAIA's state (default `main`; GAIA creates schema `gaia`).
- A SQL warehouse for the review app.
- One chat and one embedding model serving endpoint that the customer has approved. The defaults are
  Databricks-hosted (section 2).
- A service principal that runs GAIA's jobs.
- The Databricks CLI (a version with bundle `apps` and `config` support) and `uv` on the machine you
  deploy from.

## 2. Configure

Edit `platforms/databricks/config/gaia.yaml`:

- `scope.include` / `scope.exclude`: what GAIA may read. The grant script needs a fixed catalog in every
  include pattern.
- `llm.chat_endpoint`, `llm.embed_endpoint`: the defaults are Databricks-hosted pay-per-token endpoints,
  `databricks-claude-sonnet-5-5` for chat and `databricks-gte-large-en` for embeddings (D-053). Check
  under **Serving** that the workspace's cloud and region offer them, and that the customer approves them.
  The bundle variables `chat_endpoint` and `embed_endpoint` override them.
- `llm.response_format`: keep `none` with Claude endpoints. The latest ones return HTTP 400 when a chat
  call sets `response_format`. GAIA validates and retries the JSON itself.
- `mapping.target_schema`: where approved mapping code may create tables.
- `semantics.metric_view_schema`: where certified KPIs are published as metric views.
- `publish.write_tags`, `publish.governed_mode`.
- `databricks.notify_webhook`: optional; a Teams or Slack webhook for review digests.
- `semantics.powerbi` / `semantics.tableau`: optional BI readers (section 7).

Secrets never go in this file. GAIA reads them from a Databricks secret scope.

## 3. Grants (an admin reviews and runs them)

GAIA never grants permissions itself. Print the script, review it and run it as a metastore or catalog
admin:

```bash
gaia --config platforms/databricks/config/gaia.yaml grants --principal <gaia-service-principal> --app-principal <app-service-principal>
```

The script covers:

1. GAIA's own schema.
2. Read access and `MODIFY` on in-scope data, so GAIA can set comments. `APPLY TAG` is added if
   `write_tags` is on.
3. Read access to the system tables.
4. The mapping target schema.
5. The metric view schema.
6. A note about permissions that aren't SQL grants: `CAN QUERY` on the model endpoints and `CAN USE` on
   the warehouse.
7. Only in governed mode: `REVOKE` statements, so that only GAIA changes comments. Add `--inspect` to
   build these from the current `SHOW GRANTS` output instead of a template.

**Query history:** `system.query.history` shows statement text as `<REDACTED>` unless the reader is an
account admin or a member of the account group `databricks_pii_access`. Without that group, GAIA still
works, but it learns nothing from past queries. That means fewer aliases for column meanings and no KPI
variants from query history (DECISIONS D-041).

## 4. Deploy

From the repo root:

```bash
make app-stage
```

This builds the wheel and copies it, with `gaia.yaml`, next to the app.

```bash
cd platforms/databricks/core
```

```bash
databricks bundle deploy -t dev --var="catalog=<cat>" --var="gaia_schema=gaia" --var="warehouse_id=<id>"
```

```bash
databricks bundle run gaia_core_setup -t dev
```

```bash
databricks bundle run gaia_app -t dev
```

The last command starts the review app. Then, for each module you want, deploy it and run its setup job.
Quality is shown; mapping and semantics work the same way.

```bash
cd ../quality
```

```bash
databricks bundle deploy -t dev --var="catalog=<cat>" --var="gaia_schema=gaia" --var="app_principal=<app SP application id>"
```

`app_principal` is the application id of the `gaia-review` app's service principal (Compute → Apps →
gaia-review → Authorization, or `databricks apps get gaia-review`). It lets the app's Run buttons start this
module's jobs.

```bash
databricks bundle run gaia_quality_setup -t dev
```

Use `-t customer` for a production install. In `dev` mode Databricks prefixes job names and pauses
schedules. The app finds its jobs through the job ids the bundle passes in (`GAIA_JOB_*`), so the
prefixes don't matter.

## 5. First run

1. Run `gaia-core-discover`. It discovers, profiles and proposes column meanings.
2. Open the `gaia-review` app. Engineers bulk-approve high-confidence items, and owners review their own.
3. Approved items are published by `gaia-core-publish`. The app triggers it within about 20 seconds;
   otherwise the 15-minute sweep picks them up.
4. Run `gaia-dq-draft`, `gaia-map-propose` or `gaia-kpi-discover` for the modules you installed.

The app uses the signed-in user's identity. Approvals are recorded under their email address, and roles
come from their workspace groups (spec 12).

## 6. Uninstall a module

```bash
databricks bundle run gaia_quality_teardown -t dev
```

This keeps the module's tables. To drop them too:

```bash
databricks bundle run gaia_quality_teardown -t dev --params purge=true
```

```bash
databricks bundle destroy -t dev
```

Core can't be uninstalled while modules use it. Purging also clears the module's migration record, so a
later setup recreates its tables.

## 7. Optional BI readers (Semantics)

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

## 8. Demo data for a dev workspace (explicit, dev only)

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

Remove it when you're done (also only if the catalog carries the marker):

```bash
databricks bundle run gaia_demo_drop -t dev --params confirm=drop-demo-data
databricks bundle destroy -t dev
```

## 9. Checklist for the first dev deploy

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
- [ ] `gaia-demo-load` (Section 8) creates the demo catalog, the CTAS tables show lineage in Catalog Explorer,
      and the replayed queries appear in `system.query.history`.
- [ ] The demo catalog acceptance checks (spec 14.1, M1–M4) pass with the real model.
