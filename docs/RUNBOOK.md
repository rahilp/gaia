# GAIA runbook

## Core jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-core-setup` | Install and upgrade | Safe to re-run; migrations are additive and tracked per module in `gaia_install`. |
| `gaia-core-discover` | Daily / on demand | Check scope patterns in `gaia.yaml` and the service principal's `USE`/`SELECT` grants. |
| `gaia-core-profile` | After discover | Per-table errors are in `gaia_runs.stats_json.errors`; other tables continue. |
| `gaia-core-infer-meanings` | After profile | Columns the model couldn't answer are `ai_failed`; columns past the token budget are `pending_ai`. Both are retried on the next run. |
| `gaia-core-publish` | On approval and every 15 minutes | Failed writes keep the item `approved` with `publish_error` and retry next sweep. |
| `gaia-core-drift` | Daily | Each drift creates a proposal for the owner: keep the change (approve) or restore (reject). |
| `gaia-core-audit-verify` | Nightly 05:30 UTC | Run `gaia audit-verify` for the findings; each names the table and what changed. Find the cause first (platform audit log, `DESCRIBE HISTORY`). An admin then runs `gaia audit-ack <id> --reason ... --as you@x --groups <admin group>`. Nothing new is sealed until every finding is fixed or acknowledged. |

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
| `gaia-<module>-teardown` | To remove a module | Marks it uninstalled and hides its screens and review items; its tables stay. With `purge=true` (plus `reason` and `requested_by`) each table is archived first, then the tables and the module's migration record are dropped. Refused under a legal hold; a refusal shows as a failed run. Core can't be torn down. |

## Audit evidence, legal hold and archives

- **Retention.** Audit, AI-call, run, run-event, settings, seal and drift tables keep 6 years of Delta history
  (D-106). For longer, an admin runs `ALTER TABLE ... SET TBLPROPERTIES ('delta.logRetentionDuration' = 'interval
  <n> days', 'delta.deletedFileRetentionDuration' = 'interval <n> days')`.
- **Tamper check.** `gaia audit-verify [--no-seal]` checks every seal, platform history, table properties and
  archives (D-103, D-104); `gaia audit-seal` seals without checking. Keep the latest seal hash from the job output
  or webhook. For an outside copy GAIA checks itself, set `audit.anchor_path` to a file in an admin-owned volume
  that GAIA's job can append to (the first seal writes the whole chain).
- **Findings.** Only an admin can accept one: `gaia audit-ack <id> --reason ... --as you@x --groups <admin group>`.
  Accepted findings stay listed, with who accepted them, in every check; each new acceptance goes to the webhook
  once. Check those notices: an acceptance you don't recognise is itself a sign of tampering. `seal_race` means
  two sealers ran at once (e.g. `gaia audit-seal` during the nightly job); accept it once.
- **Legal hold.** Settings → Privacy & audit (admins, note required), or `audit.legal_hold: true` in gaia.yaml
  (can't be lifted in the app). While on: no module purge, no demo reset, no archive deletion. If the settings can't be
  read, the hold counts as on.
- **Purge.** App: Settings → Modules → Remove, tick "Also delete", give a reason. CLI:
  `gaia teardown <m> --purge --reason "..." --confirm "purge <m>" --as you@x`. Job: `purge=true reason=...
  requested_by=you@x`. Tables are copied to `<table>__archived_<UTC>` first and checked row for row.
  `gaia audit-drop-archive <name> --reason ... --confirm "drop <name>" --as you@x` works only after 6 years and
  without a hold. The CLI trusts `--as` for now (report gap 7); the runtime principal is recorded with it.
- **Separate audit schema (D-105).** For an existing install: stop the app and jobs; run grant script section 1b
  (`audit.audit_schema` and `audit.admin_group` set in gaia.yaml); `CREATE TABLE <audit>.<t> DEEP CLONE <gaia>.<t>`
  for `gaia_audit_log`, `gaia_llm_calls`, `gaia_settings`, `gaia_run_events`, `gaia_audit_seals`; redeploy; run
  `gaia-core-setup` (it hands the tables to the admin group); keep the old tables. The next check reports each
  moved table as re-created (`table_recreated`); an admin accepts each once. If setup reports it couldn't hand
  a table over (`secure_failed` in the audit log), an admin runs `ALTER TABLE ... OWNER TO <admin group>`. Later
  migrations that change audit tables must be run by a member of the admin group.
- **Demo reset.** `tools/demo_reset.py` refuses unless GAIA's schema is marked dev and no hold is on (D-108).
  Mark an existing demo schema once: ``ALTER SCHEMA `<catalog>`.`<schema>` SET DBPROPERTIES ('gaia.env' = 'dev')``.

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
- `gaia_run_events`: every run status change (start, finish, failure, cancel); `gaia_audit_seals`: the seal chain.
- `gaia_drift_events`: changes made outside GAIA.
- `gaia_dq_results`, `gaia_dq_scores`, `gaia_dq_incidents`: rule results (plus `stat:*` monitor rows), scores per asset per run, incidents.
- `gaia_v_review_queue`: everything waiting for a person.
- Missing KPI variants from query history: check that statement text isn't `<REDACTED>` (D-041).

## Budgets

`llm.max_tokens_per_run` and `llm.max_tokens_per_month` stop runs cleanly. Raise them in `gaia.yaml`
and re-run inference; `pending_ai` columns pick up where they stopped.
