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
| `gaia-core-audit-verify` | Nightly 05:30 UTC | Run `gaia audit-verify` for the findings; each names the table and what changed. Find the cause first (platform audit log, `DESCRIBE HISTORY`). An admin then runs `gaia audit-ack <id> --reason ... --as you@x --groups <admin group>`. Nothing new is sealed until every finding is fixed or acknowledged. |

## Quality jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-dq-draft` | After Core inference, and when tables change | Tables whose model call failed or ran out of budget still get baseline rules; see `gaia_runs.stats_json.errors`. AI rules that don't compile (unknown column, unsafe SQL) are dropped and listed there. |
| `gaia-dq-run` | After each load | Never calls a model. A rule that can't run (dropped column, bad params) gets a result with `passed = false` and the error in `samples_json`; the other rules still run. |
| `gaia-dq-monitor` | After each `gaia-dq-run` | Needs 3 runs of history before it flags anything. If the model can't explain an incident, it is still opened with a plain fallback summary. |

Pipeline hook: `gaia.quality.check(df, gaia=g, asset_id="cat.schema.table")` raises `DQCheckFailed` when an
error-severity rule fails. Incidents: `gaia dq-incidents`, then `gaia dq-incident <id> acknowledged|resolved|dismissed --as you@x` (resolving or dismissing needs `--reason "..."`).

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

- **Retention.** Audit, AI-call, run, run-event, settings, seal, drift, profile-history, KPI-observation-history and
  mapping-project-version tables keep 6 years of Delta history (D-106, D-138). For longer, an admin runs `ALTER TABLE ... SET TBLPROPERTIES ('delta.logRetentionDuration' = 'interval
  <n> days', 'delta.deletedFileRetentionDuration' = 'interval <n> days')`.
- **Tamper check.** `gaia audit-verify [--no-seal]` checks every seal, platform history, table properties and
  archives (D-103, D-104); `gaia audit-seal` seals without checking. Keep the latest seal hash from the job output
  or webhook. For an outside copy GAIA checks itself, set `audit.anchor_path` to a file in an admin-owned volume
  that GAIA's job can append to (the first seal writes the whole chain).
- **Findings.** Only an admin can accept one: `gaia audit-ack <id> --reason ...` (locally also `--as you@x
  --groups <admin group>`; on Databricks your signed-in identity and groups count).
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
  without a hold. On Databricks the CLI acts as the signed-in identity; `--as` works only locally and is
  recorded as unverified (D-110).
- **Separate audit schema (D-105).** For an existing install: stop the app and jobs; run grant script section 1b
  (`audit.audit_schema` and `audit.admin_group` set in gaia.yaml); `CREATE TABLE <audit>.<t> DEEP CLONE <gaia>.<t>`
  for `gaia_audit_log`, `gaia_llm_calls`, `gaia_settings`, `gaia_run_events`, `gaia_audit_seals`; redeploy; run
  `gaia-core-setup` (it hands the tables to the admin group); keep the old tables. The next check reports each
  moved table as re-created (`table_recreated`); an admin accepts each once. If setup reports it couldn't hand
  a table over (`secure_failed` in the audit log), an admin runs `ALTER TABLE ... OWNER TO <admin group>`. Later
  migrations that change audit tables must be run by a member of the admin group.
- **Context and correlation.** Everything one click or command caused shares a correlation id:
  `SELECT * FROM gaia_audit_log WHERE correlation_id = '...'`, plus `gaia_runs` and `gaia_run_events` with the
  same id. `channel` and `auth_method` say where it came from and how the person was identified (D-110, D-111).
  Refusals are rows with action `denied:<action>` (D-114).
- **Reconciliation findings.** `item_unaudited` (an item version with no audit row) and `audit_without_item` (an
  audit row whose version never landed). Find the cause, then `gaia audit-ack`. To skip rows from before a known
  clean point, set `audit.reconcile_since` (D-116).
- **Platform cross-check.** `unknown_writer` (Delta history), `platform_run_unrecorded`, `run_not_on_platform`
  and `platform_unknown_writer` (`system.access.audit`). List admins who legitimately write to GAIA's tables in
  `audit.known_principals`. "skipped" in the check output means the system tables can't be read (grant script
  section 3); the check doesn't fail then. The first run is a baseline (D-117).
- **Stuck runs.** A run still running after `audit.run_timeout_hours` is listed as a notice; cancel it on the
  Run screen (only that run is cancelled).
- **Roles.** Grant and revoke need a reason; who held which role when is in `gaia_role_history` (D-115).
- **Demo reset.** `tools/demo_reset.py` refuses unless GAIA's schema is marked dev and no hold is on (D-108).
  Mark an existing demo schema once: ``ALTER SCHEMA `<catalog>`.`<schema>` SET DBPROPERTIES ('gaia.env' = 'dev')``.

## Upgrading to slice 4 (platform writes, AI lineage, separation of duties)

1. **Order.** Deploy the new code, then run `gaia-core-setup` before the app takes traffic, then the setup job of
   each installed module (`gaia-<module>-setup`). Core migration 0012 adds approval and lineage columns to
   `gaia_audit_log`, the manifest columns to `gaia_llm_calls`, attribution columns to `gaia_drift_events`,
   `gaia_profile_history`, and `published_tags_json` on meanings. Module migrations: mapping 0005 (project
   versions), pipelines 0003 (update id, approval ref and attempt on deployments), quality 0002 (incident close
   reason), semantics 0003 (KPI-observation history with the translating AI call, `certified_by`). Audit tables in a separate audit schema
   must be migrated by a member of `audit.admin_group` (D-105). Until setup has run, the app and jobs write
   without the new columns.
2. **Baselines (once, automatic).** Core setup turns current profiles into one `baseline` snapshot each and
   creates `gaia_v_approval_exceptions`; mapping setup gives each existing project a `baseline` version 1.
3. **Retention.** `audit.history_retention_days` (default 2190, 6 years) for profile and KPI-observation history;
   the nightly `gaia-core-audit-verify` job purges older rows (never the latest per column or observation, never
   under a legal hold). Core setup also masks any history snapshot still unmasked.
4. **New verify findings.** `platform_write_unconfirmed`: GAIA started a write to the platform and recorded no
   outcome; check the named object, then `gaia audit-ack`. `history_protection_off`: a full refresh couldn't
   re-protect a pipeline's history tables; redeploy the approved code at once (Pipelines → Deploy; a successful
   redeploy or re-protect to that pipeline and environment clears it).
5. **Incidents.** Resolving or dismissing an incident now needs a reason (`gaia dq-incident <id> resolved
   --reason "..."`).
6. **Separation of duties.** The same person can't give both halves of a business rule, breaking pipeline
   change or full refresh, can't promote a pipeline whose code they approved, can't certify a KPI they wrote
   by hand, and an admin can't grant a role to themselves or a group they are in. Teams of one need a second
   approver (roles in the install file still apply on setup). A one-engineer team that must promote its own
   changes can turn off `pipelines.promotion_second_person` (Settings → Pipelines); each self-promotion is
   then flagged. Admin overrides, on-behalf approvals, self-promotions and refused same-person attempts are listed in
   Settings → Privacy & audit → Approval exceptions, or `SELECT * FROM gaia_v_approval_exceptions`.
7. **Lineage queries.** Which AI call drafted an item version:
   `SELECT ai_call_id, prompt_template, derived_from FROM gaia_audit_log WHERE entity_type = '<type>' AND
   entity_id = '<id>'`, then `SELECT * FROM gaia_llm_calls WHERE call_id = '<ai_call_id>'` for its manifest. No
   prompt or response text is stored, only their sha256. Platform writes: `SELECT * FROM gaia_audit_log WHERE
   action LIKE 'platform:%' ORDER BY event_at`.
8. **To verify on a workspace.** The `DESCRIBE HISTORY` reads behind mapping write versions and drift attribution
   (D-130, D-137), and that the staging metric view `<view>__gaia_check` can be created next to the live one.

## GAIA's tables hold PHI

GAIA's own tables are treated as a PHI store (D-126), even with masking on.

- **What.** Profiles (masked, with per-column `sensitive` and `values_masked` flags); failing-row samples
  (`gaia_dq_rules.dryrun_samples_json`, `gaia_dq_results.samples_json`, sensitive columns masked); accepted values
  of non-sensitive code columns; reference codes (`gaia_ref_values`); KPI observations and candidates (query text
  with literals masked); precedence and filter evidence (masked); the access and export logs; and quarantine tables
  (whole failing rows, unmasked, in the pipeline schemas). Generated code (mapping code, pipeline files) holds
  code lists; people without the data-viewer capability see it with its quoted values redacted.
- **Where.** GAIA's schema (`state.catalog`.`state.schema`), the audit schema if set, and the pipeline schemas.
- **Who can read.** GAIA's job and app principals, `audit.admin_group` and `privacy.data_viewer_group`. Grant
  script section 1c covers GAIA's schema (`gaia grants --inspect` writes the REVOKEs for anyone else); section 8
  covers quarantine tables in dev and prod, but grants only add access: anyone who can read a pipeline schema
  also reads its quarantine tables, so keep those schemas' readers to people cleared for PHI. In the app and CLI, values are shown only to admin, engineer, owner (and stewards on
  their domain) and `data_viewer` role holders; others see the item without values, and a `denied:view_values`
  row is logged.
- **Who saw what.** `gaia_access_log` (one row per person, item and purpose per session; columns shown and whether
  they were masked) and `gaia_export_log` (every download and CLI export, with the sha256 of the bytes). To check a
  file someone holds: `sha256sum file` and look the hash up in `gaia_export_log`.
- **Retention.** Access and export logs: 6 years, append-only, sealed, under legal hold like the other evidence
  tables. Quarantine tables: `pipelines.quarantine_retention_days` (default 30) of Delta history; rows older than
  that are deleted from streaming quarantines after each pipeline update.
- **Upgrade steps.**
  1. Run `gaia-core-setup` before deploying the new app: it adds migration 0011 and re-masks stored profiles.
     Until then the app hides sample values ("finish setup").
  2. Set `privacy.data_viewer_group` and re-run the grant script (sections 1c and 8; the job principal now needs
     APPLY TAG on target schemas).
  3. Re-draft pipelines that have quarantine rules, review and approve the new code version (it adds retention
     properties and `governance/quarantine.sql`), and redeploy.
  4. Give business reviewers the `data_viewer` role if they need to see sample values.
- **Masking off.** `privacy.mask_pii: false` stores and shows raw values to data viewers. A required reason and a
  visible banner come in slice 5; until then, turn it off only with the privacy officer's written approval.

## Review app

- Engineers and admins start any job from the app's **Run** screen (or the buttons on Quality, Mapping and
  KPI library). Each start is in the audit log. "Couldn't start" means the job isn't deployed, or the module
  bundle was deployed without `app_principal`.

- The app records who did what from `X-Forwarded-Email` (auth method `databricks_headers`) but reads GAIA's
  tables and customer data as its own service principal; the user's token is used only to list their groups.
  Databricks' own logs therefore show the app, not the person, for data the app reads. GAIA's access log
  (slice 3) will record who viewed sample data. If the app says there is no signed-in user, open it through its
  Databricks App URL; each such refusal is logged once per session.
- Deploy every module bundle together with the app: the app passes `requested_by` and `correlation_id` to each
  job, and a job deployed before D-112 doesn't define them (the app then starts it without them).
- Cancel on the Run screen stops only that run's Databricks run. A record without one (CLI runs, older records)
  is only marked cancelled: stop the run under Jobs & Pipelines. "Requested by" on a job run comes from job
  parameters; the nightly check confirms it against the app or CLI action (`run_requester_unconfirmed`).
- The app trusts sign-in headers only as a Databricks App; `gaia app` runs the local demo only.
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

## Jobs as a service principal

By default jobs run as whoever deployed the bundles. To run them as a service principal (D-113):

1. Run the grant script with `--principal <sp application id>` (section 0 explains the rest).
2. Give the deploying user the Service Principal User role on that service principal.
3. For an existing install, transfer ownership of GAIA's tables to the service principal (or grant it MANAGE).
4. For an existing install, retire the `customer` deployment first, or every job exists twice (one copy still
   running as the deployer). Keep the app (and its service principal and grants) by moving it:
   `databricks bundle deployment unbind gaia_app -t customer`, then
   `databricks bundle deployment bind gaia_app gaia-review -t customer_sp`, then
   `databricks bundle destroy -t customer` in every bundle. Try this in a sandbox workspace first.
5. Deploy every bundle with `databricks bundle deploy -t customer_sp --var job_principal=<application id>`
   (core also `--var app_principal=<the app's application id>`), then run `gaia-core-setup`. Run
   `databricks bundle validate -t customer_sp` first; core sets `run_as` per job because the app can't take one.

The app reads each job's `run_as` to know the job principal; audit rows written by jobs carry it as the actor.

The nightly check treats only these as GAIA's own writers: the job principal (the identity verify runs as),
the app's service principal (core variable `app_principal`, or the app named exactly `gaia-review` if the job
principal can see it) and `audit.known_principals`. Set `app_principal` on core, or add the app's application
id to `audit.known_principals`; otherwise every write by the app shows as `unknown_writer`. Module bundles
deployed by someone else than core: add that deployer too. Once the check has read `system.access.audit`, losing
that access is a `platform_check_unavailable` finding.

## Where to look

- `gaia_runs`: every job run, its stats and error, plus `requested_by`, `channel`, `correlation_id`,
  `parameters_json`, `platform_run_id` (the Databricks run) and `config_hash` (D-112).
- `gaia_role_history`: every role grant and revoke, with valid-from and valid-to times.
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
