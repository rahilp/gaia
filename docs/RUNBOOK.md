# GAIA runbook

## Core jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-core-setup` | Install and upgrade | Safe to re-run; migrations are additive and tracked per module in `gaia_install`. |
| `gaia-core-discover` | Daily / on demand | Check scope patterns in `gaia.yaml` and the service principal's `USE`/`SELECT` grants. |
| `gaia-core-profile` | After discover | Per-table errors are in `gaia_runs.stats_json.errors`; other tables continue. |
| `gaia-core-infer-meanings` | After profile | Columns the model couldn't answer are `ai_failed`; columns past the token budget are `pending_ai`. Both are retried on the next run. It then drafts one description per table that has none (`descriptions_drafted`, `description_calls` in the run stats); a table the model didn't answer is drafted on the next run. |
| `gaia-core-publish` | On approval and every 15 minutes | Failed writes keep the item `approved` with `publish_error` and retry next sweep. Approved table descriptions are written with `COMMENT ON TABLE` (needs `MODIFY` or ownership; the grant script gives `MODIFY` on in-scope schemas). A table whose comment someone else wrote keeps it: the description stays `approved` with a "kept the existing comment" `publish_error` and `kept_existing` in the stats, unless `descriptions.overwrite_existing` is on. Every write is in `gaia_audit_log` (`entity_type = table_description`) with the comment before and after. |
| `gaia-core-drift` | Daily | Each drift creates a proposal for the owner: keep the change (approve) or restore (reject). |

## Quality jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-dq-draft` | After Core inference, and when tables change | Tables whose model call failed or ran out of budget still get baseline rules; see `gaia_runs.stats_json.errors`. AI rules that don't compile (unknown column, unsafe SQL) are dropped and listed there. |
| `gaia-dq-run` | After each load | Never calls a model. A rule that can't run (dropped column, bad params) gets a result with `passed = false` and the error in `samples_json`; the other rules still run. |
| `gaia-dq-monitor` | After each `gaia-dq-run` | Needs 3 runs of history before it flags anything. If the model can't explain an incident, it is still opened with a plain fallback summary. |

Pipeline hook: `gaia.quality.check(df, gaia=g, asset_id="cat.schema.table")` raises `DQCheckFailed` when an
error-severity rule fails. Incidents: `gaia dq-incidents`, then `gaia dq-incident <id> acknowledged|resolved|dismissed --as you@x`.

## Mapping jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-map-propose` | After a project is created or its target model or sources change | Sources with no meanings are profiled and inferred first. If the model call fails, every column is marked `ai_failed` (or `pending_ai` when the budget ran out) and the next run retries. An expression that doesn't run on the sample is kept with confidence 0.4 and a question for the owner. |
| `gaia-map-codegen` | After mappings and joins are approved | Waits (listed under `waiting`) until every required column and the join path are approved. Unchanged inputs are skipped. A failed validation is saved as `needs_owner` with the report; nothing is written. |

The target is written only when a person approves the artifact (never in bulk). Set `mapping.target_schema` first.
Projects: `gaia map-create NAME --target model.yaml --source cat.sch.tbl ... --as you@x`, then `gaia map-show NAME --code`.

## Semantics jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-kpi-discover` | Weekly, or after new dashboards and reports | Statements that don't parse are skipped. KPIs used fewer than `semantics.min_usage` times are listed under `below_min_usage`. If the model fails, the candidate is still written (`ai_failed`, or `pending_ai` when the budget ran out) with its variants, and the next run retries. Certified candidates are kept unless new variants appear. |

KPIs publish when an owner certifies them (`gaia kpi-certify`), through the same publish step as comments. A publish
that fails (no `semantics.metric_view_schema`, the view returns a different value from the certified SQL, or an
outside edit on the same view is waiting for review) leaves the KPI approved with `publish_error` set.
Outside edits to a metric view are caught by `gaia-core-drift` and go to the KPI's owner.

## Module install and uninstall

| Job | When | If it fails |
|---|---|---|
| `gaia-<module>-setup` | After deploying a module's bundle | Installs Core first if it's missing. Safe to re-run. |
| `gaia-<module>-teardown` | To remove a module | Marks it uninstalled and hides its screens and review items; its tables stay. With `purge=true` the tables and the module's migration record are dropped. Core can't be torn down. |

## Review app

- Engineers and admins start any job from the app's **Run** screen (or the buttons on Quality, Mapping and
  KPI library). Each start is in the audit log. "Couldn't start" means the job isn't deployed, or the module
  bundle was deployed without `app_principal`.

- The app runs as the signed-in user (`X-Forwarded-Email`, user token for reads). If everyone shows as
  `unknown`, check that user authorization is on for the app and `user_api_scopes` includes `sql`.
- Approvals trigger `gaia-core-publish` after a 20-second pause, so several approvals publish together. If
  comments don't appear, look at that job's runs, then `publish_error` on the item. The 15-minute sweep
  retries.
- Review digests go to `databricks.notify_webhook` after each proposing job. A failed send is logged and
  never fails the job.

## Goal box browser check (after each app deploy)

1. On Home, type `@` in the goal box: the list opens, grouped by kind. Type part of a table name: it filters.
2. Arrow keys move, Enter picks, Esc closes. The pick shows as `@schema.table`.
3. Type `/` at the start: goal types list. Pick one.
4. Press Enter: *Gaia understood* and *The plan* appear; the tags you picked are listed.
5. Save as team goal, then Focus on this: the Review queue shows the blue focus line; Show everything works.
6. If the box doesn't appear or errors, set `GAIA_MENTION_INPUT=off` on the app and restart it: the plain box
   comes back with everything else unchanged.

## Where to look

- `gaia_runs`: every job run, its stats and error.
- `gaia_llm_calls`: every model call, status (`ok`, `ok_after_retry`, `invalid`, `error`), tokens, cost.
- `gaia_audit_log`: every state change, with actor and before/after.
- `gaia_drift_events`: changes made outside GAIA.
- `gaia_dq_results`, `gaia_dq_scores`, `gaia_dq_incidents`: rule results (plus `stat:*` monitor rows), scores per asset per run, incidents.
- `gaia_v_review_queue`: everything waiting for a person.
- Missing KPI variants from query history: check that statement text isn't `<REDACTED>` (D-041).

## Budgets

`llm.max_tokens_per_run` and `llm.max_tokens_per_month` stop runs cleanly. Raise them in `gaia.yaml`
and re-run inference; `pending_ai` columns pick up where they stopped.
