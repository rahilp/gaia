# GAIA runbook

After the install, operators do everything in the app (D-155). The `gaia ...` commands below are for the local
demo and for the few admin exceptions that stay on the command line: deploying new code (`make upgrade`), moving
jobs to a service principal, sealing without checking (`gaia audit-seal`, expert use), deleting an archive after
6 years (`gaia audit-drop-archive`), checking an archive kept outside a volume (`gaia audit archive-verify`), and
removing the bundles entirely.

## Core jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-core-setup` | Install and upgrade | Safe to re-run; migrations are additive and tracked per module in `gaia_install`. |
| `gaia-core-discover` | Daily / on demand | Check the scope in Settings → Tables and the job principal's `USE`/`SELECT` grants (Settings → Grants). The review app reads tables as its own service principal: when it lacks access to a schema the job found, Home and Settings → Tables say so, with the script to run (D-226). |
| `gaia-core-profile` | After discover | Per-table errors are in `gaia_runs.stats_json.errors`; other tables continue. |
| `gaia-core-infer-meanings` | After profile | Columns the model couldn't answer are `ai_failed`; columns past the token budget are `pending_ai`. Both are retried on the next run. It then drafts one description per table that has none (`descriptions_drafted`, `description_calls` in the run stats); a table the model didn't answer is drafted on the next run. |
| `gaia-core-publish` | On approval and every 15 minutes | Failed writes keep the item `approved` with `publish_error` and retry next sweep. Approved table descriptions are written with `COMMENT ON TABLE` (needs `MODIFY` or ownership; the grant script gives `MODIFY` on in-scope schemas). A table whose comment someone else wrote keeps it: the description stays `approved` with a "kept the existing comment" `publish_error` and `kept_existing` in the stats, unless `descriptions.overwrite_existing` is on. Every write is in `gaia_audit_log` (`entity_type = table_description`) with the comment before and after. After publishing, the same run starts any drafting step whose inputs are ready and runs failed drafting or checking jobs again (D-181, D-182), recorded as `gaia-core-autopilot` in `gaia_runs` only when it did something, with `auto_start`, `auto_retry` and `auto_gave_up` rows in `gaia_audit_log`. Pausing this job stops that too; the app then does it when an engineer or admin opens Home. Settings → Schedules turns it off. |
| `gaia-core-drift` | Daily | Each drift creates a proposal for the owner: keep the change (approve) or restore (reject). |
| `gaia-core-audit-archive` | Daily 06:30 UTC | Writes newly sealed rows, the seals and profile/KPI history to the archive (D-151) and ends any expired masking window. `count_mismatch` means a sealed table holds a different number of rows than its seals counted: open Audit → Is the log intact? (or **Check the log now**), find the cause, then **Archive now**. A write error names the path: check the volume (or `audit.archive_path`) exists and the job principal can write it. Nothing is purged until it is archived. |
| `gaia-core-audit-verify` | Nightly 05:30 UTC | Audit → Is the log intact? lists the findings; each names the table and what changed. Find the cause first (platform audit log, `DESCRIBE HISTORY`). An admin then presses **Accept…** on the finding with a reason (Gaia checks again first). Nothing new is sealed until every finding is fixed or accepted. **Check the log now** runs it at once. |
| `gaia-core-schedules` | After schedules are saved in the app | Applies Settings → Schedules as the job principal. A job it can't change is a failed `platform:job_schedule` row (customer_sp: the job principal needs CAN MANAGE on the job; `make upgrade` grants it). Core and module setup apply schedules too. |

## Quality jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-dq-draft` | After Core inference, and when tables change | Tables whose model call failed or ran out of budget still get baseline rules; see `gaia_runs.stats_json.errors`. AI rules that don't compile (unknown column, unsafe SQL) are dropped and listed there. |
| `gaia-dq-run` | After each load | Never calls a model. A rule that can't run (dropped column, bad params) gets a result with `passed = false` and the error in `samples_json`; the other rules still run. First it tries waiting rules again whose table was loaded since Gaia last tried them (`stats_json.tried_again`). |
| `gaia-dq-monitor` | After each `gaia-dq-run` | Needs 3 runs of history before it flags anything. If the model can't explain an incident, it is still opened with a plain fallback summary. |
| `gaia-dq-corrections` | When someone approves a correction or takes one back | Short, and separate from `gaia-core-publish`, so it never waits for a long publish run. Until it has run, Fix what fails says what the corrected table still holds and who reads it. If it fails, the next `gaia-core-publish` run does the same work first. Until the quality bundle with this job is deployed, `gaia-core-publish` does it. |

Pipeline hook: `gaia.quality.check(df, gaia=g, asset_id="cat.schema.table")` raises `DQCheckFailed` when an
error-severity rule fails. Incidents: on the Data quality screen (acknowledge, resolve or dismiss; resolving or dismissing needs a reason).

## Mapping jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-map-propose` | After a project is created or its target model or sources change | Sources with no meanings are profiled and inferred first. If the model call fails, every column is marked `ai_failed` (or `pending_ai` when the budget ran out) and the next run retries. An expression that doesn't run on the sample goes back to the model with its error, up to three times; if none runs it is kept with confidence 0.4 and a question for the owner. |
| `gaia-map-codegen` | After mappings and joins are approved | Waits (listed under `waiting`) until every required column and the join path are approved. Unchanged inputs are skipped. A failed validation goes to the model first: if changed mappings pass more checks they wait for approval (`repaired`, D-165) and the next run writes the code. Otherwise it is saved as `needs_owner` with the report; nothing is written. |
| `gaia-map-match` | Daily (04:00 UTC), and from Match records | Finds what several tables list, drafts and counts matching rules, and updates the match tables of approved rules (D-211). One set that fails doesn't stop the others: its reason is on the page, and its table stays as it was. Tables are asked about again only when a table or column comes or goes. `--project <set or thing id>` does one; `--force-flag true` looks at everything again. |

The target is written only when a person approves the artifact (never in bulk). Set Settings → Modules → Mapping →
Write mapped tables to first. Projects are created and reviewed on the Mapping screen.

## Semantics jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-kpi-discover` | Weekly, or after new dashboards and reports | Statements that don't parse are skipped. KPIs used fewer than `semantics.min_usage` times are listed under `below_min_usage`. If the model fails, the candidate is still written (`ai_failed`, or `pending_ai` when the budget ran out) with its variants, and the next run retries. Certified candidates are kept unless new variants appear. |

KPIs publish when an owner certifies them (KPI library), through the same publish step as comments. A publish
that fails (no `semantics.metric_view_schema`, the view returns a different value from the certified SQL, or an
outside edit on the same view is waiting for review) leaves the KPI approved with `publish_error` set.
Outside edits to a metric view are caught by `gaia-core-drift` and go to the KPI's owner.

## Governance jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-gov-scan` | Daily, or **Check who can see data** | Changes nothing. Tables it can't read are in the run's `errors`, never counted as unprotected; usually `MANAGE` or `SELECT` is missing (Settings → Grants, section 9). |
| `gaia-gov-apply` | Started by a request or an approval; runs queue | A change that fails stays approved with `publish_error` set, and is tried again on the next run (**Apply now**). A table that changed since approval sends the change back to review. |

Every statement is in the audit log as `platform:governance_<kind>`, with the state before, the approver and the
version approved. If a table reports a missing mask function, someone dropped it: recreate it from
`statements_json` in `gaia_gov_controls`, or run `ALTER TABLE ... ALTER COLUMN ... DROP MASK` as the table's owner.

## Module install and uninstall

The installer deploys every module bundle; an admin turns a module on or off in Settings → Modules, which runs
its setup or teardown job (D-155). Removing a module pauses its scheduled jobs; a run that still happens records
a succeeded run marked `skipped`. Full removal of the bundles (`bundle destroy`) is a command-line step.

| Job | When | If it fails |
|---|---|---|
| `gaia-<module>-setup` | Turning a module on, or Settings → Updates → Apply update | Installs Core first if it's missing. Unpauses the module's schedules. Safe to re-run (**Run setup again**). |
| `gaia-<module>-teardown` | To remove a module | Marks it uninstalled and hides its screens and review items; its tables stay. With `purge=true` (plus `reason` and `requested_by`) each table is archived first, then the tables and the module's migration record are dropped. Refused under a legal hold; a refusal shows as a failed run. Core can't be torn down. |

## Audit evidence, legal hold and archives

- **Retention.** Every evidence table keeps 6 years of Delta history (D-106, D-138): the append-only ones
  (`gaia_audit_log`, `gaia_llm_calls`, `gaia_settings`, `gaia_run_events`, `gaia_role_history`, `gaia_access_log`,
  `gaia_export_log`, `gaia_app_logs`, `gaia_archive_log`, `gaia_masking_windows`, `gaia_audit_seals`), the status
  boards `gaia_runs` and `gaia_drift_events`, and the profile-history, KPI-observation-history and
  mapping-project-version tables. For longer, copy the SQL from Settings → Audit and logs → Keep Delta history
  longer and run it as the tables' owner.
- **Tamper check.** The nightly job (or Audit → Is the log intact? → **Check the log now**) checks every seal, platform
  history, table properties and archives (D-103, D-104); `gaia audit-seal` seals without checking (expert use). Keep the latest seal hash from the job output
  or webhook. For an outside copy GAIA checks itself, set `audit.anchor_path` to a file in an admin-owned volume
  that GAIA's job can append to (the first seal writes the whole chain).
- **Findings.** Only an admin can accept one: Audit → Is the log intact? → **Accept a finding**, with a reason. Gaia
  looks for it again first; a finding that doesn't show up again isn't accepted. An accepted finding leaves the open
  list at once, and accepting the last one starts `gaia-core-audit-verify`, which seals the entries that are due if it passes (D-225).
  Accepted findings stay listed, with who accepted them, in every check; each new acceptance goes to the webhook
  once. Check those notices: an acceptance you don't recognise is itself a sign of tampering. `seal_race` means
  two sealers ran at once (e.g. `gaia audit-seal` during the nightly job); accept it once.
- **Legal hold.** Settings → Audit and logs (admins, note required), or `audit.legal_hold: true` in gaia.yaml
  (can't be lifted in the app). While on: no module purge, no demo reset, no archive deletion. If the settings can't be
  read, the hold counts as on.
- **Purge.** Settings → Modules → turn it off, tick "Also delete", give a reason. Tables are copied to
  `<table>__archived_<UTC>` first and checked row for row. Deleting an archive copy is the one admin exception on
  the command line (the app's principal can't drop tables):
  `gaia audit-drop-archive <name> --reason ... --confirm "drop <name>" --as you@x` works only after 6 years and
  without a hold. On Databricks the CLI acts as the signed-in identity; `--as` works only locally and is
  recorded as unverified (D-110).
- **Separate audit schema (D-105).** For an existing install: stop the app and jobs; run grant script section 1b
  (`audit.audit_schema` and `audit.admin_group` set in gaia.yaml); `CREATE TABLE <audit>.<t> DEEP CLONE <gaia>.<t>`
  for every append-only table that exists (`gaia_audit_log`, `gaia_llm_calls`, `gaia_settings`, `gaia_run_events`,
  `gaia_role_history`, `gaia_access_log`, `gaia_export_log`, `gaia_app_logs`, `gaia_archive_log`,
  `gaia_masking_windows`, `gaia_audit_seals`: the list is `evidence.APPEND_ONLY_TABLES`); redeploy; run
  `gaia-core-setup` (it hands the tables to the admin group); keep the old tables. The next check reports each
  moved table as re-created (`table_recreated`); an admin accepts each once. If setup reports it couldn't hand
  a table over (`secure_failed` in the audit log), an admin runs `ALTER TABLE ... OWNER TO <admin group>`. Later
  migrations that change audit tables must be run by a member of the admin group.
- **Context and correlation.** Everything one click or command caused shares a correlation id:
  `SELECT * FROM gaia_audit_log WHERE correlation_id = '...'`, plus `gaia_runs` and `gaia_run_events` with the
  same id. `channel` and `auth_method` say where it came from and how the person was identified (D-110, D-111).
  Refusals are rows with action `denied:<action>` (D-114).
- **Reconciliation findings.** `item_unaudited` (an item version with no audit row) and `audit_without_item` (an
  audit row whose version never landed). Find the cause, then **Accept…** in Audit → Is the log intact?. To skip rows from
  before a known clean point, set Settings → Audit and logs → "Check items against the audit log from" (D-116;
  needs a note, is announced on the webhook and listed in the next check).
- **A change with no recorded outcome (D-116, D-292).** On Databricks every change is an `attempt` row, the
  change, then a `done` or `failed` row. A job that is cancelled, times out or reaches a workspace limit in
  between leaves an attempt with neither, and after an hour the nightly check looks at what became of it.
  Where the item itself shows it, the check passes and says so in a notice, every night for a week:
  `change_settled` ("It landed: version 1 holds what it wrote", "It didn't land: version 2 isn't in
  gaia_dq_rules, and version 1 is still the current one") or `platform_write_settled` (the same comment was
  written again and recorded). Nothing needs doing: a job that didn't finish does the rest on its next run.
  Where the item doesn't show it, the finding is `change_unconfirmed` or `platform_write_unconfirmed` and the
  check fails: look at the item it names (Audit → Changes, filter by the item's id) or at the object on the
  platform, then **Accept…** with a reason. One case needs more than that. `change_unconfirmed` together with
  `audit_without_item` for the same item means half of a save landed: the version before it was ended and the
  new one never went in, so the item has no current version and the app doesn't list it. As an admin, make
  the earlier version the current one again, `UPDATE <catalog>.<schema>.<item table> SET is_current = true
  WHERE <id column> = '<id>' AND version = <the earlier version>`. The statement shows in the table's Delta
  history, and the next check settles both findings by itself.
- **Items changed behind the log (D-196).** `item_changed` is a notice: an item version's row no longer holds
  what its audit rows recorded for the columns it names (a status, a formula, who reviewed it). It doesn't fail
  the check. Either someone wrote the item table directly, or a change didn't leave its audit row. Look at the
  item's history in Audit → Changes (filter by the item's id) and at the table's Delta history
  (`DESCRIBE HISTORY <catalog>.<schema>.<table>`) for the write and who made it. To make the item match the
  log again, change it in the app, so the change is reviewed and logged; don't edit the table. The notice names
  columns and never values. Not compared: times, scores, the review note, and what the list in D-196 names.
  The list shows 50 versions. With more, the ones in force come first (approved or published in their table),
  and a last line counts the rest and how many of those are in force (D-298). One case needs nothing done: a
  draft with status `paused` or `paused_owner` that was put on hold before D-298, when that left no audit row.
  It is listed for `status` until Gaia reads its table again.
- **An item version that is there twice (D-242).** The same notice, worded "... version 1 is in gaia_dq_rules 2
  times, and one version is one row", with the saves the log recorded for it. Until D-242 two writers that saved
  the same new item at the same moment both got in: for example the job that builds a mapping's table and the
  rule drafting that autopilot started for that table. Gaia treats the two rows as one item: a decision changes
  both, and the next change makes both history. Nothing needs doing, and the notice stays while both rows are
  there. Since D-242 the second save is refused, so a version that turns up twice after the upgrade was written
  outside Gaia: look at the table's Delta history as above.
- **A version marked published after it was replaced (D-283).** Not a finding. Someone retired, changed or undid
  the item while a job was writing it to Databricks, and Gaia recorded what it had written on the version it
  wrote. Audit → Changes shows the reason. See "Upgrading to writes that are always recorded".
- **Platform cross-check.** `unknown_writer` (Delta history), `platform_run_unrecorded`, `run_not_on_platform`
  and `platform_unknown_writer` (`system.access.audit`). List admins who legitimately write to GAIA's tables in
  Settings → Audit and logs → "Principals allowed to write audit tables directly" (needs a note). "skipped" in the check output means the system tables can't be read (grant script
  section 3); the check doesn't fail then. The first run is a baseline (D-117).
- **Databricks' own table maintenance (D-200, D-224).** Predictive optimization keeps managed tables tidy by itself
  (ANALYZE, OPTIMIZE, VACUUM) and runs as a service principal Databricks creates in each account ("Predictive
  Optimization Service Principal"), so it shows in `system.access.audit` asking for write credentials on
  GAIA's tables every few hours. The check doesn't take a principal's word for it. A
  `generateTemporaryTableCredential` or `updateTables` by a principal that isn't a person is passed over only
  when Databricks' own record, `system.storage.predictive_optimization_operations_history`, lists maintenance
  that keeps every row (never DELETE or PURGE) on that table at that time, give or take 30 seconds. The check
  output then says "N writes matched Databricks' own table maintenance". The record arrives hours after the
  write. Until 36 hours have passed, a write it doesn't list waits in the notice `platform_writer_pending`
  (Audit → Is the log intact? → Notices from the last check; one line per principal, naming the tables); after
  that it is a `platform_unknown_writer` finding whose text says the record lists none. A person is never
  passed over, nor is anyone who creates, drops or alters a table or changes its permissions.
  The same pass also leaves commits in the table's own history (`DESCRIBE HISTORY`): a vacuum writes
  `VACUUM START` and `VACUUM END`, a compaction writes `OPTIMIZE`, an ANALYZE writes none. Such a commit by a
  principal that isn't a person is judged the same way (D-224), with one rule more: only an operation that
  writes that commit explains it, a `VACUUM` in the record for the two vacuum commits and a `COMPACTION` or
  `CLUSTERING` for an `OPTIMIZE`. An ANALYZE on that table at that time explains the pass's entries in
  `system.access.audit` but no vacuum. The check output then says "N commits matched Databricks' own table
  maintenance". A commit the record doesn't list yet waits in the same notice as the pass's writes, which
  then also says how many commits the tables' own histories show; after 36 hours it is an `unknown_writer`
  finding whose text says the record lists none. Any other commit by that principal (DELETE, WRITE, MERGE,
  RESTORE) and a person's vacuum are findings at once. A vacuum or compaction commit is judged on the days
  the check reads (`audit.platform_lookback_days`) and not after, because the record isn't read further back;
  a commit that changes rows is reported for as long as the history keeps it. What to do:
  - *"maintenance record not readable" in the check output:* GAIA's job principal can't read the record, so
    every such write is a finding. Run the optional line in section 3 of the grant script (`GRANT USE SCHEMA,
    SELECT ON SCHEMA system.storage`; an account or metastore admin enables the `system.storage` schema), or
    add the maintenance principal's application id to "Principals allowed to write audit tables directly".
  - *A finding that says the record lists none:* treat it as a real unknown writer. Look the principal up
    among the workspace's and the account's service principals before you accept anything. One exception: on
    a new workspace Databricks can take longer than a day to start delivering the record, and such a finding
    then goes away by itself at the first check after the record lists the operation.
  - *`audit.platform_lookback_days` under 3:* a write from the oldest day the check reads can't wait for the
    record: if the record doesn't list it yet, it is reported at once. Keep the default (90) unless there is
    a reason.
  - *`unknown_writer` naming an OPTIMIZE or VACUUM commit by a service principal:* Databricks' record listed
    no vacuum or compaction on that table at that time within 36 hours, or the record can't be read; the text
    says which. Handle it like the two findings above. If the principal is Databricks' own (next point) and
    the record never lists its vacuums on your workspace, add it to the allowed principals. First seen on the
    test workspace on 2026-12-24: predictive optimization vacuumed 13 of GAIA's tables within two minutes,
    about 20 hours after they were created, and until D-224 each of the 26 commits was reported at once.
    The record listed all of those vacuums within three hours, each with 0 files deleted, and every commit
    lay inside the operation the record lists for its table.
  - *Is this principal really Databricks' own?* Before you add a principal to the allowed list as Databricks'
    maintenance, compare its id with the one Databricks itself names. Its billing records carry "the
    Databricks-owned service principal that runs predictive optimization operations" (Databricks' words) in
    `identity_metadata.run_as`: `SELECT DISTINCT identity_metadata.run_as FROM system.billing.usage WHERE
    billing_origin_product = 'PREDICTIVE_OPTIMIZATION'`. A display name proves nothing: anyone can give a
    service principal that name. (The query is from Databricks' documentation. On the test workspace it
    returned one principal, the one that wrote the vacuum commits D-224 was made for.)
- **Where the run comparison starts (D-223).** `platform_run_unrecorded` compares Databricks' list of job runs
  with GAIA's run records from where those records begin: the first run record or the first audit row,
  whichever is earlier. A run Databricks ended before that has no record to be compared with. It isn't a
  finding, and all such runs are counted in one notice, `platform_runs_before_records` (Audit → Is the log
  intact? → Notices from the last check), which stays for as long as the check still reads those days
  (`audit.platform_lookback_days`). What to do:
  - *The notice after a first install:* expected when the setup job failed before it worked; the notice names
    the jobs.
  - *The notice after a demo reset:* expected, and it says "The demo was started over". A reset clears GAIA's
    records and stops its other jobs, so the comparison starts where the reset closed. The check takes a
    reset's word only on evidence: its closing row in the audit log must name a run record of
    `gaia-demo-reset` that succeeded, Databricks' own audit log must list that run as succeeded, and GAIA's
    schema must be marked dev. If one of these is missing, the comparison starts at the first record as
    usual, and a job that failed or was stopped during the reset is a finding to look at and accept. The
    start is never later than the time Databricks gives for the end of the reset's run. And GAIA's records
    must begin with that reset: if any run record or audit row is more than four hours older than the end of
    the reset's run, nothing was cleared, and the reset doesn't count.
  - *The notice on an install nobody set up again:* GAIA's own tables were replaced, or its oldest records
    removed. The notice gives the time the records now begin and when the earlier runs ended. Look in
    `system.access.audit` for who dropped or created GAIA's tables then (`service_name = 'unityCatalog'`,
    `action_name IN ('deleteTable', 'createTable')`), and compare the log with the seal anchor and the
    archive if they are kept outside GAIA's schema (`audit.anchor_path`, `audit.audit_schema`).
- **Stuck runs.** A run still running after `audit.run_timeout_hours` is listed as a notice; cancel it on the
  Jobs screen (only that run is cancelled).
- **Roles.** Grant and revoke need a reason; who held which role when is in `gaia_role_history` (D-115).
- **Demo reset.** `tools/demo_reset.py` refuses unless GAIA's schema is marked dev and no hold is on (D-108).
  Mark an existing demo schema once: ``ALTER SCHEMA `<catalog>`.`<schema>` SET DBPROPERTIES ('gaia.env' = 'dev')``.
- **Demo reset from the app (dev only, D-195).** Settings → Demo starts `gaia-demo-reset`. It refuses, and deletes
  nothing, unless an admin asked for it in the app in the last two hours, `gaia_demo` carries the demo marker, GAIA's
  schema is marked dev, every table GAIA is set to read, has read or has written is the demo's, no legal hold is on
  and no audit evidence is kept outside GAIA's schema. If it fails while clearing the demo, fix the cause and start it
  again. While it replaces GAIA's own tables, the app says the demo is being reset, follows the job and opens by itself when
  it is done (D-205). If the job fails there, that page says why and gives admins **Continue the reset**. The audit log is cleared; the new one opens with the request and a
  `demo_reset` row (who, when, rows in the old log, its last seal, what was left alone).
- **Demo prep (dev only, D-153).** `make demo-prep-dev` (job `gaia-demo-prep`) and `gaia demo-prep` script
  DEMO_SCRIPT 2.3 and 2.4. They refuse unless `confirm=prep-demo`, GAIA's schema is marked dev, the demo catalog
  carries the GAIA demo marker and no legal hold is on; on Databricks a refusal is recorded as a failed
  `gaia-demo-prep` run, so audit verify finds no unrecorded platform run. Decisions are made as the stand-ins
  `demo-prep-admin@gaia.demo` and `demo-prep-engineer@gaia.demo`, stamped auth `demo_prep` (unverified) with
  reasons "Demo prep (DEMO_SCRIPT ...)". Never run it on a customer install. Re-run after a failure with
  `FROM=<step>`; a destructive step that failed (the ZIP anomaly, the dev deploy) needs `RETRY=<step>` too.
  `RELEASE=1` (`--release-stand-ins`) revokes the stand-ins' roles.

## Upgrading

`git pull && make upgrade` (D-154) is the one routine command-line step after install. It does the order below
for every release: deploy every bundle, Core setup, the setup of each module that is on, then
`bundle run gaia_app` (the app on the new code), a smoke check and a report. It pauses only if the grant script has new lines (the after-setup archive volume grants are not re-asked). It renders gaia.yaml from the committed template and the saved answers, and keeps a legal hold, `allow_masking_off: false`, extra roles and `sql.extra_functions` set there by hand. Before `git pull`, run `git checkout -- platforms/databricks/config/gaia.yaml`. The
release notes below say what each upgrade changes and what to check. Afterwards, Settings → Updates shows whether
anything is still pending (for example if the upgrade couldn't read which modules are on); **Apply update** runs the
setup jobs from the app.

## Upgrading to slice 4 (platform writes, AI lineage, separation of duties)

1. **Order.** Deploy the new code, then run `gaia-core-setup` before the app takes traffic, then the setup job of
   each installed module (`gaia-<module>-setup`). Core migration 0012 adds approval and lineage columns to
   `gaia_audit_log`, the manifest columns to `gaia_llm_calls`, attribution columns to `gaia_drift_events`,
   `gaia_profile_history`, and `published_tags_json` on meanings. Module migrations: mapping 0005 (project
   versions), pipelines 0003 (update id, approval ref and attempt on deployments) and 0004 (`gaia_source_systems`), quality 0002 (incident close
   reason), semantics 0003 (KPI-observation history with the translating AI call, `certified_by`). Audit tables in a separate audit schema
   must be migrated by a member of `audit.admin_group` (D-105). Until setup has run, the app and jobs write
   without the new columns.
2. **Baselines (once, automatic).** Core setup turns current profiles into one `baseline` snapshot each and
   creates `gaia_v_approval_exceptions`; mapping setup gives each existing project a `baseline` version 1.
3. **Retention.** `audit.history_retention_days` (default 2190, 6 years) for profile and KPI-observation history;
   the nightly `gaia-core-audit-verify` job purges older rows (never the latest per column or observation, never
   under a legal hold). Core setup also masks any history snapshot still unmasked.
4. **New verify findings.** `platform_write_unconfirmed`: GAIA started a write to the platform and recorded no
   outcome; check the named object, then accept it in Audit → Is the log intact? (**Accept…**), with a reason
   (a comment that was written again is settled by the check itself, D-292). `history_protection_off`: a full refresh couldn't
   re-protect a pipeline's history tables; redeploy the approved code at once (Pipelines → Deploy; a successful
   redeploy or re-protect to that pipeline and environment clears it).
5. **Incidents.** Resolving or dismissing an incident now needs a reason (Quality → the incident → Resolve or
   Dismiss).
6. **Separation of duties.** The same person can't give both halves of a business rule, breaking pipeline
   change or full refresh, can't promote a pipeline whose code they approved, can't certify a KPI they wrote
   by hand, and an admin can't grant a role to themselves or a group they are in. Teams of one need a second
   approver (roles in the install file still apply on setup). A one-engineer team that must promote its own
   changes can turn off `pipelines.promotion_second_person` (Settings → Modules → Pipelines); each self-promotion is
   then flagged. Admin overrides, on-behalf approvals, self-promotions and refused same-person attempts are listed in
   Settings → Audit and logs → Approval exceptions, or `SELECT * FROM gaia_v_approval_exceptions`.
7. **Lineage queries.** Which AI call drafted an item version:
   `SELECT ai_call_id, prompt_template, derived_from FROM gaia_audit_log WHERE entity_type = '<type>' AND
   entity_id = '<id>'`, then `SELECT * FROM gaia_llm_calls WHERE call_id = '<ai_call_id>'` for its manifest. No
   prompt or response text is stored, only their sha256. Platform writes: `SELECT * FROM gaia_audit_log WHERE
   action LIKE 'platform:%' ORDER BY event_at`.
8. **To verify on a workspace.** The `DESCRIBE HISTORY` reads behind mapping write versions and drift attribution
   (D-130, D-137), and that the staging metric view `<view>__gaia_check` can be created next to the live one.

## Upgrading to the SQL check (D-194)

Deploy the new code. There is no migration. From then on, SQL that a model drafted or a person typed (a mapping
expression, a row filter, a join condition, a quality rule's condition or query, a KPI's formula, a target
column's default) passes only if it is one expression made of Spark's built-in functions; D-194 lists what is
refused. Gaia says why in plain words wherever it refuses something.

- **Your own functions.** A function someone created can run any code as the app or the job, so none is
  allowed until you name it. In `gaia.yaml`:
  `sql: { extra_functions: [main.shared.fiscal_week] }` (its full name), then deploy. A built-in that a newer
  runtime adds is allowed the same way, by its short name. The list is kept by `make upgrade`, can't be changed
  in the app, and can't allow a function Gaia refuses for what it does (`secret`, `ai_query`, `read_files` ...).
- **Work approved before the upgrade** is not changed, and is checked when it is next used:
  - a mapping expression, filter or join condition that no longer passes stops its project's code from being
    generated, with the reason; change the item (it is reviewed again) or allow the function;
  - a quality rule that no longer passes is reported as a rule that couldn't run, and the table's other rules
    still run;
  - a KPI formula that no longer passes stops its metric view from being published (`publish_error` on the KPI
    says which formula) and is left out of the Genie space.
- **`${`** in any SQL text is refused, because Spark would put a setting's value there. Write `'$' || '{'` for
  the two characters. On compute where Gaia can't turn that off, a statement that holds `${` is not run and the
  error says so.
- **Generated code** can no longer be edited while approving. Change what it is built from and Gaia writes it
  again.
- **Roles given for some tables** (`roles` with a scope) now count for those tables only. Someone who used the
  audit pages or another page that covers every table through such a role needs the role without a scope.

## Upgrading to typed SQL kept as typed (D-196)

Deploy the new code. There is no migration.

- **Generated code is written again, once.** Every generated statement changes: each `ORDER BY` that keeps one
  row per key now ends with every column, and an expression is written in the words it was typed with. The next
  `gaia-map-codegen` writes each project's code again and it waits for approval. Until then what is published
  stays as it is, and a pipeline built on a mapping says "the mapping changed after its code was approved:
  approve the new code first". A row count or a total can differ from the last run where two source rows tied
  for a key: the old code kept either one.
- **SQL that was stored before** is checked when it is next used, as after D-194. A text Gaia can't keep word
  for word is refused with how it reads it ("Gaia reads it as: (a = b) IS NULL. Write it that way if that is
  what you mean"). Change the item; it is reviewed again.
- **A metric view** is written again on the next publish, because a formula now goes into it as typed
  (`DATE_TRUNC('month', d)` stays lower case). Its numbers don't change, apart from a formula the old writer
  had translated: `to_char(d, 'yyyyMMdd')` now gives `20240105`, as typed, where it gave `2024-01-05`.
- **Items that differ from the audit log.** The nightly check now lists, as notices, every item version whose
  row no longer holds what its audit rows recorded (`item_changed`). On the first run after the upgrade, look
  at each one: Audit → Is the log intact? → Notices from the last check. See "Items changed behind the log"
  above for what to do with one.
- **`sqlglot`** is pinned to one version (`pyproject.toml`). With another version installed Gaia refuses every
  SQL text and says why, so upgrade it only together with Gaia.
- **A masking lookup that fails** now stops the page or the job's table with the error, instead of treating the
  columns as not personal. Run the job again when the warehouse answers.

## Upgrading to join types that are kept and KPI formulas that take two people (D-198)

Deploy the new code. There is no migration.

- **Generated code changes for some projects, once.** A project with a row filter on a joined table, or with
  an approved inner join, gets new code on the next `gaia-map-codegen`: the filter moves from the `WHERE` into
  the join, and the inner join is written even when no target column reads its table. That code waits for
  approval. Until then what is published stays as it is. A project with neither keeps its code word for word.
  Row counts can change where a filter used to undo a left join: rows of the main table that were left out come
  back, with blanks in the columns from the joined table.
- **A join stored as right or full** was written as an inner join. Its project's code now stops with "Gaia
  builds left and inner joins: open the join and choose one". In the mapping workbench use **Change the join**
  on that join, or **Change it** on its review page, and pick left or inner. To list them:
  `SELECT join_id, join_type FROM gaia_map_joins WHERE is_current AND lower(join_type) NOT IN ('left', 'inner')`.
- **An approved inner join no longer fails the row-count check** for the rows it leaves out. The check's report
  has `main_rows`, `left_out_by_joins` and `left_out_by`, and the comparison on the Build page has a line
  "Left out by the inner join to ...", marked **As approved**.
- **A KPI formula that a person writes or changes waits for someone else**, wherever it is changed: Edit and
  approve, Change, Edit in the KPI library, Change it yourself after a failed publish, and
  `gaia kpi-certify NAME=SQL`. The certified formula stays in the metric view and in the library (**Change
  waiting**) until the change is decided. Certified KPIs are not touched by the upgrade. A workspace needs two
  people who may approve on a table (its owner role, or admin) before a formula on it can change.
- **Who answers "Keep their change"** on a measure that was edited in the metric view: anyone who may approve
  the KPI except the person the question names as having made the edit.

## Upgrading to rows without a business key that each reach the key check (D-199)

Deploy the new code. There is no migration.

- **Pipeline code changes, once, for some targets.** The next `gaia-pipe-draft` (Draft pipelines) writes a new
  staging SELECT for every target that keeps one row per business key from a table (not from a stream) and for
  every target built from several systems. The new version waits for approval like any other; the deployed
  pipeline runs the approved one until then. What changes when it runs: every row without a business key now
  reaches the key check. With the default action they all land in the quarantine table, where only one of
  them did, so a quarantine table can grow. Rows that have a key load exactly as before.
- **Reviewed mapping code doesn't change**, so nothing in Mapping needs approving again.
- **A key made of two source columns, in a target built from several systems.** Gaia now proposes
  `concat(a, '-', b)`, which is empty when a part is, where it proposed `concat_ws('-', a, b)`, which gave such
  rows a short key they all shared. A key that is already approved keeps its expression. To list them:
  `SELECT mapping_id, transform_expr FROM gaia_mappings WHERE is_current AND lower(transform_expr) LIKE '%concat_ws(%'`.
  For each, open the mapping of that key column and use **Change it** to write `concat(...)` instead; it is
  reviewed again, and the project's code after it. Until then rows without one part of the key load under the
  short key, as they did.
- **A KPI whose definition, formula or dimension holds `$$`** no longer stops its table's metric view. If one
  failed with "metric view YAML cannot contain $$", it publishes on the next `gaia-core-publish`; nothing needs
  changing in the KPI.

## Upgrading to one row for each item version (D-242)

Deploy the new code. There is no migration, and no table or setting changes.

- **"Someone else just changed this one, so nothing was saved."** A save that finds its version already in the
  table is refused: someone else saved it between this save's read and its write. Their row stays, nothing of
  the refused save is kept, and the audit log has the attempt with `outcome = 'failed'`. In the app the person
  opens the item again. Rule drafting (the drafting job, a mapping build, an import) goes by the row that is
  there and carries on. Any other job stops with this message: run it again, as autopilot does by itself, and it
  finds the item.
- **A job that ends with `DELTA_CONCURRENT_APPEND`, `DELTA_CONCURRENT_DELETE_READ` or a similar error.** Gaia
  runs a statement again when Delta refuses it because another writer's commit came first, up to 12 times over
  about a quarter of a minute. A job that still ends with one of these errors was writing the same Gaia table as
  another job for all that time. Run it again.
- **Versions that are already there twice** are named by the nightly check and left as they are. See "An item
  version that is there twice" under Audit evidence.

## Upgrading to writes that are always recorded (D-283)

Deploy the new code. There is no migration, and no table or setting changes.

- **What changed.** A publish job reads its list once and can reach an item minutes later. It used to write the
  item to Databricks and mark it published last, and that last step is refused when someone retired, changed or
  undid the item in between (D-275). The write was then in Databricks with nothing on the item to say so. Now the
  job looks at the item again right before it writes, and writes nothing when the item is no longer as the job
  read it. What it does write is always recorded.
- **How it reads in Audit → Changes.** For an item someone changed in the second or two while Gaia wrote it:
  the refused step (`status:published` with `outcome = 'failed'`, "Someone else just changed this one, so
  nothing was saved."), and right after it either "Published ..." on the version that is now history, or
  "Recorded what Gaia had already written for ..." (`written_before_change`) when a job had marked that version
  as replaced. Both carry the reason "Gaia had already written this version when the item was changed, so it is
  recorded as written." Nothing needs doing. What the person decided stays as they left it.
- **What happens to the write.** The same run takes a description, key or KPI that was retired or undone out of
  the catalog again, and gives back the table's own comment and the columns Gaia had made required. A new draft
  that is approved later is written over Gaia's own text. An access change that was replaced by a new request
  while Gaia ran it stays on the table and is recorded as in force, until the new request is decided. A mapped
  table that was built while its code was replaced is recorded as built by Gaia, so the next approved code can
  replace it.
- **Job runs** no longer count this case as failed with "Someone else just changed this one", and no publish
  error is put on the item for it.
- **KPIs.** A measure in the metric view that already says what the version being published says is no longer
  reported as changed outside Gaia, also after a run that stopped between the write and its record. A question
  about an outside edit by "unknown" that Gaia asked before the upgrade, right after someone retired or changed
  that KPI, may have been about Gaia's own write. It is answered like any other.

## Upgrading to fix suggestions (D-189)

Deploy the new code and run `gaia-quality-setup` (quality migration 0003 adds `gaia_dq_fixes`). Until it has
run, checks work as before and suggest nothing. After it, each `gaia-dq-run` works out a suggestion for the
failing accepted-values, max-length and numeric range rules: one or two small queries per failing rule, no
model call. Nothing is applied without a person. To turn it off: Settings → Modules → Data quality → "Suggest a
fix for each failing rule" (`quality.suggest_fixes`). What people did with them:
`SELECT rule_id, kind, status, decided_by, decided_at, summary FROM gaia_dq_fixes ORDER BY created_at DESC`.

## Upgrading to corrections for bad data (D-209)

1. Deploy the new code and run `gaia-quality-setup` (quality migration 0004 adds `gaia_dq_corrections`,
   `gaia_dq_corrected` and `gaia_dq_origins`). Until it has run, checks work as before and draft nothing.
2. Settings → Modules → Data quality → "Put corrected tables in" (`quality.corrected_schema`). Use a schema of its
   own: Gaia owns these views, so whoever may read the schema reads the corrected data without access to the
   original table. Row filters and column masks on the original still apply to the person who asks. Until a
   schema is set, Gaia drafts corrections and nobody can approve them.
3. Have an admin run the new section 5b of `gaia grants`. **Run it again when you upgrade to D-218** if you already
   use corrected tables: the app now reads that schema too, to show each KPI before and after a switch. Without the
   grant the dialog says it couldn't calculate the number, and nobody can switch those KPIs.
4. Turning Data quality off is refused while a mapping or KPI reads corrected data (D-218). The message names them;
   choose "Use the loaded data" for each on the Quality page first.

What it costs: a few more queries per failing rule in `gaia-dq-run`, no model call. `gaia-dq-monitor` may ask the
model about values that fit no accepted one, within the AI budget and only when sample values may be sent. To
turn it off: "Draft corrections for bad data" (`quality.draft_corrections`). Corrections already approved stay in
use until someone takes them back.

When a table's columns change, Gaia writes its corrected view again on the next publish. If the view fails, the
Fix step says so beside the correction. What is in use:
`SELECT asset_id, target_object, written_at FROM gaia_dq_corrected`.

## How much compute Gaia's background job uses (D-197)

`gaia-core-publish` runs when someone approves something and, unasked, every `sweep_minutes` (Core bundle
variable, default 15). Each run starts serverless job compute for a minute or two even when there is nothing to
do, so the default is 96 runs a day. On a workspace with a small allowance (Databricks Free Edition stops all
compute for the day once its allowance is used) deploy Core with `--var=sweep_minutes=60`, or
`BUNDLE_VAR_sweep_minutes=60`. Approvals still publish at once; autopilot, retries of failed jobs and the Genie
space wait up to that long. The app is told the same number and words its messages to match.

Signs the allowance is gone: the SQL warehouse won't start ("you have hit your free daily limit"), the app
can't load data, and creating a job is refused with "Organization ... has been cancelled or is not active yet".
Nothing is lost; it works again when the allowance resets. To see what used it:
`databricks api get "/api/2.2/jobs/runs/list?limit=25&start_time_from=<ms>"` and count by `run_name`.

## Upgrading to the Genie space (D-188)

Deploy the new code and run `gaia-core-setup` (core migration 0016 adds `gaia_genie_spaces`). Until it has run,
no space is made. After it, the 15-minute publish job writes one Genie space once something is approved, and
rewrites it when approved work changes. It makes no model call of Gaia's own.

- **What the job's principal needs.** To create a Genie space: the Databricks SQL entitlement, CAN USE on the
  warehouse in `databricks.warehouse_id`, and SELECT on the tables in the space. Without them the write is
  refused; the publish step shows the error and "Try again".
- **"databricks.warehouse_id is not set".** The config names no SQL warehouse. The installer writes it; a
  hand-written `gaia.yaml` can leave it out. From this version the Core bundle also passes its `warehouse_id`
  variable to every Core job, which fills it in, so redeploying Core fixes it. Then press "Try again".
- **Who can ask it.** Only the job's principal and workspace admins, until groups are named in Settings →
  Schedules → "Groups that can ask it" (`genie.share_with`). It gives no access to data.
- **Scoring.** At most once a day Gaia asks Genie each certified KPI (up to 10 questions) and keeps how many it
  got right. Turn it off with "Score it with the certified KPIs" (`genie.check`).
- **To have no space.** Turn off "Keep a Genie space written from approved work" before running setup. A space
  that already exists stays as it is: delete it in Databricks. Gaia doesn't make another after a deletion until
  someone presses "Make it again".
- **What it did.** `SELECT * FROM gaia_audit_log WHERE action LIKE 'platform:genie%' OR action = 'genie_check'
  ORDER BY event_at`, and the row in `gaia_genie_spaces`.

## Upgrading to a Genie space per schema (D-192)

Deploy the new code and run `gaia-core-setup` (core migration 0017 adds `gaia_genie_spaces.left_out`). Until it
has run, Gaia keeps the one space as before. After it, nothing changes while every approved table fits in the one
space (25 tables). Past that, the next 15-minute pass also writes one space per schema; no model call, and only
the space for everything is scored. To keep the one space only: Settings → Schedules, "With more than one
schema", "One space only". Spaces Gaia keeps: `SELECT space_key, title, url, tables, left_out, error FROM
gaia_genie_spaces`. Gaia never deletes a space: delete one in Databricks and it stays deleted.

**Sharing (D-193).** The same migration adds the share columns. Share on the "Ask in Genie" box asks for a
group or a person to get "can view and ask" on every space Gaia keeps; the publish job does it within a minute or
two (the app starts it), as whoever runs Gaia's jobs, who can manage the spaces as the one who made them. It
reads no table and grants nothing on one. Who asked and who was added: `SELECT * FROM gaia_audit_log WHERE action
IN ('genie_share', 'platform:genie_share') ORDER BY event_at`. Gaia never removes a share.

## Upgrading to second opinions (D-187)

Deploy the new code and run `gaia-core-setup` (core migration 0015 adds `gaia_second_opinions`). Until it has run,
no second opinion is asked for and nothing is approved without a person; nothing else changes. After it, the
next 15-minute pass starts `gaia-core-infer-meanings` once to check the drafts already waiting: one model call per
table that has a draft at or above "sure". To skip that, turn off "Have a second model check what Gaia is sure
about" in Settings → Schedules before running setup. `review.auto_approve` stays off until an admin turns it on.
What Gaia approved by itself: `SELECT * FROM gaia_audit_log WHERE action = 'auto_approve' ORDER BY event_at`.

**A newer check (D-190).** Deploying a new version of the check needs no setup job. The next 15-minute pass starts
`gaia-core-infer-meanings` once and asks again only about the drafts the older version doubted: one call per table
that has one. Drafts it agreed with are not read again.

## Upgrading to keys and relationships (D-166)

1. **Order.** Deploy the new code and run `gaia-core-setup` before the app takes traffic (core migration 0014 adds
   `gaia_table_keys` and `gaia_assets.keys_signature`). Until it has run, nothing is proposed.
2. **Permission.** Adding a key needs ownership of the table or `MANAGE` on it; `MODIFY` isn't enough. The grant
   script lists `GRANT MANAGE` lines commented out, because MANAGE also allows granting and dropping. Uncomment
   them for the schemas where Gaia should declare keys. Without it an approved key stays `approved` with a
   `publish_error` and is retried. To keep keys in Gaia only, turn off `keys.write_to_catalog`.
3. **Loads.** A published primary key makes its columns NOT NULL. A load that writes a blank key then fails;
   retire the key in Gaia to undo it.
4. **Someone else's keys** are never replaced. A key removed or changed outside Gaia is reported by the drift job.

## Upgrading to slice 5 (auditor tooling, app logs, masking windows, daily archive)

1. **Order.** Deploy the new code, run `gaia-core-setup` before the app takes traffic (core migration 0013 adds
   `gaia_app_logs`, `gaia_archive_log`, `gaia_masking_windows` and two access-log columns; audit tables in a
   separate audit schema must be migrated by a member of `audit.admin_group`), then the module setup jobs. Until
   setup has run, logs go to stderr only, masking can't be turned off, and the archive job does nothing.
2. **Masking.** `privacy.mask_pii` is no longer a switch: masking is on. If gaia.yaml or a saved setting had it
   off, setup records that it is ignored; an admin who needs values unmasked opens a masking-off window (above).
3. **Archive.** On Databricks core setup creates the volume `gaia_archive` in the audit schema (or GAIA's). Re-run
   the grant script (section 1b): the job principal gets read and write on it, the admin group read. To archive
   elsewhere set `audit.archive_path` and give the job principal write access there. Deploy core to get the
   `gaia-core-audit-archive` job. History purge now deletes only archived rows, so run the archive once before the
   next nightly verify if you expect a purge.
4. **Auditors.** Grant the `auditor` role (Settings → Users and roles, scope `*`, reason required) to each auditor; they
   must hold no other role. Auditors work in the app (Audit screen, downloads, evidence packs): the app's
   principal reads the tables, withholds values and writes the access and export log rows. Auditors get no
   direct SELECT: raw evidence rows hold values (rule parameters, code lists, drift values). If an earlier
   setup gave `audit.auditor_group` SELECT, grant script section 1d (and 1c) revokes it. Exports are in the app:
   Audit → **Download everything**, and Review item → **Evidence pack**.
5. **Identity.** Principals with `@` are now stored in lower case. Roles in gaia.yaml match case-insensitively;
   history rows written before keep their original case.
6. **Logs.** `logs.level` (default INFO) is what is shipped to `gaia_app_logs`; `logs.console_level` (default
   WARNING) is what goes to stderr; set `GAIA_LOG_LEVEL=DEBUG` on a job or the app to see more for one run.

## Auditors

- **Give access.** Settings → Users and roles → add `auditor` with scope `*` and a reason. The person sees Audit, Review item
  (status, history and the evidence pack, no values) and Help, and can change nothing.
- **Lock out an auditor.** Settings → Users and roles → revoke `auditor` with a reason (they have no table grants of
  their own; section 1d revokes any old `audit.auditor_group` read). The revoke is in
  `gaia_role_history`; their views stay in `gaia_access_log`.
- **Export.** Auditors: Audit screen → CSV or JSON on each tab, or **Download everything** (every source and
  the integrity report for the dates in the filter, with `manifest.json`; every download is in the export log).
  The same export from the command line (local demo, or an audit admin):
  `gaia audit export --out DIR [--source changes|access|exports|ai_calls|runs|denials|exceptions|app_logs|integrity]
  [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--actor ...] [--action approve|platform:*] [--item TYPE:ID]
  [--format jsonl|csv|json]`. `DIR/manifest.json` lists each file's sha256; the export log records every file.
- **Evidence pack.** Review item → Evidence pack (locally also `gaia audit pack <item_type> <item_id> --out pack.zip`).
  `manifest.json` in the zip lists each file's sha256; `verify/row_hashes.json` shows GAIA's stored and
  recomputed hash for every row it draws on and the seal covering it.

## Sending logs to a SIEM

The SIEM copy is the table `gaia_app_logs` (one row per record at `logs.level` and above, default INFO;
append-only, kept 6 years). Pull it with a scheduled query from the SIEM (by `logged_at`, which is UTC), or
forward the daily archive's `gaia_app_logs/date=.../*.jsonl` files from the archive volume. GAIA's jobs run on
serverless compute and the app is a Databricks App: neither has cluster log delivery, so don't plan on
forwarding stderr. Stderr carries JSON lines (`ts` in UTC, `level`, `logger`, `message`, `run_id`, `actor`,
`session_id`, `request_id`, `correlation_id`, `channel`, `process`) at `logs.console_level` and above only
(default WARNING), visible in the run and app logs; lines marked `"shipped": false` are records that couldn't
be written to the table. Cluster log delivery applies only if you move a job to a classic job cluster. The
audit log itself is best pulled from the daily archive files or with Audit → Download everything.

## Restoring and checking the archive

- **Check.** Audit → Is the log intact? → Daily archive → **Check files** (auditors and admins; one day at a time; the app
  reads the `gaia_archive` volume with READ VOLUME, not a custom `audit.archive_path`). Locally or for a custom path:
  `gaia audit archive-verify <archive root or a manifest>`. Either re-hashes every file against its manifest and
  the manifest against its `.sha256`, recomputes each line's `row_hash`, checks the manifests chain together, and
  (with access to GAIA's tables) that each manifest is in `gaia_archive_log` and its seal in `gaia_audit_seals`.
  Exit code 1 means a problem; each is named. Locally: `.gaia/archive` next to the state file.
- **Layout.** `<root>/<table>/date=YYYY-MM-DD/<batch>.jsonl` (one stored row per line, as GAIA hashed it) and
  `<root>/_manifests/<batch>.json` plus `.sha256`.
- **Restore.** Verify first. Then load the files into a new table, never into the live one:
  `CREATE TABLE <cat>.<sch>.<table>__restored AS SELECT * FROM read_files('<root>/<table>/', format => 'json')`,
  and compare row counts with the manifests. Time columns are UTC ISO text. The archive is evidence; GAIA itself
  never reads it back.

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
  script section 1c covers GAIA's schema (Settings → Grants writes them for anyone else); section 8
  covers quarantine tables in dev and prod, but grants only add access: anyone who can read a pipeline schema
  also reads its quarantine tables, so keep those schemas' readers to people cleared for PHI. In the app and CLI, values are shown only to admin, engineer, owner (and stewards on
  their domain) and `data_viewer` role holders; others see the item without values, and a `denied:view_values`
  row is logged.
- **Who saw what.** `gaia_access_log` (one row per person, item and purpose per session; columns shown and whether
  they were masked) and `gaia_export_log` (every download and CLI export, with the sha256 of the bytes). To check a
  file someone holds: `sha256sum file` and look the hash up in `gaia_export_log`.
- **Retention.** Access and export logs: 6 years, append-only, sealed, under legal hold like the other evidence
  tables. Quarantine tables: `pipelines.quarantine_retention_days` (default 30) of Delta history. Rows in a streaming
  quarantine stay until an engineer or admin looks at them and agrees to delete them (Pipelines → Checks → **Delete old
  failing rows**, audit action `approve:delete_quarantined`); the next governance run after a pipeline update deletes the
  rows before the agreed date. Before D-254 Gaia deleted them by itself after the retention days.
- **Upgrade steps.**
  1. Run `gaia-core-setup` before deploying the new app: it adds migration 0011 and re-masks stored profiles.
     Until then the app hides sample values ("finish setup").
  2. Set `privacy.data_viewer_group` and re-run the grant script (sections 1c and 8; the job principal now needs
     APPLY TAG on target schemas).
  3. Re-draft pipelines that have quarantine rules, review and approve the new code version (it adds retention
     properties and `governance/quarantine.sql`), and redeploy.
  4. Give business reviewers the `data_viewer` role if they need to see sample values.
- **Masking off (D-150).** Only an admin, in Settings → Privacy, with a reason, who approved it and a length (default 24
  hours, at most `privacy.masking_off_max_hours`). While it is off, every page shows a banner with the end time,
  raw values are stored and shown to data viewers, and access rows and runs carry the window's id. It turns back
  on by itself at the end time, or when an admin turns it on. `mask_pii: false` in gaia.yaml is ignored (core setup
  audits it once as `masking_override_ignored`). To forbid it for a healthcare customer, set
  `privacy.allow_masking_off: false` in gaia.yaml and redeploy. Who turned it off and why:
  `SELECT * FROM gaia_masking_windows ORDER BY recorded_at`, or Audit → Is the log intact?. Get the privacy officer's
  written approval before turning it off in production. Gaia keeps the name the admin gives and lists the window under
  Audit → Exceptions, but doesn't ask that person.

## Review app

- Engineers and admins start any job from the app's **Jobs** screen (or the buttons on Quality, Mapping and
  KPI library). Each start is in the audit log. "Couldn't start" means the job isn't deployed, or the module
  bundle was deployed without `app_principal`.

- The app records who did what from `X-Forwarded-Email` (auth method `databricks_headers`) but reads GAIA's
  tables and customer data as its own service principal; the user's token is used only to list their groups.
  Databricks' own logs therefore show the app, not the person, for data the app reads; GAIA's access log
  (`gaia_access_log`) records who was shown sample data. The app needs `X-Forwarded-Email` (D-149): a request
  without it is refused ("open it through its Databricks App URL"), and each such refusal is logged once per
  session. Names are stored in lower case.
- Deploy every module bundle together with the app: the app passes `requested_by` and `correlation_id` to each
  job, and a job deployed before D-112 doesn't define them (the app then starts it without them).
- Whether a job is queued or running comes from the Databricks Jobs API (`runs/list`, active runs only; no compute), read
  at most every 4 seconds for the whole app. The app sees only jobs it has permission on. If the call fails, the app
  goes by `gaia_runs`, which has no queued runs. Starting a job that is queued or running is refused (D-202); a
  publish or apply after an approval uses the queued run, or queues one more behind a running one.
- Cancel on the Jobs screen stops only that run's Databricks run. A record without one (CLI runs, older records)
  is only marked cancelled: stop the run under Jobs & Pipelines. "Requested by" on a job run comes from job
  parameters; the nightly check confirms it against the app or CLI action (`run_requester_unconfirmed`). A run
  that one of GAIA's own jobs started (autopilot, a retry, the pipeline precheck) is confirmed against that
  job's audit row instead, which names the Databricks run it started. A job that starts a job with nobody
  behind it passes no `requested_by`: the run shows as asked for by Gaia, not by the job principal (D-200).
- The app trusts sign-in headers only as a Databricks App; `gaia app` runs the local demo only.
- Approvals trigger `gaia-core-publish` after a 20-second pause, so several approvals publish together. If
  comments don't appear, look at that job's runs, then `publish_error` on the item. The 15-minute sweep
  retries.
- Review digests go to `databricks.notify_webhook` after each proposing job. A failed send is logged and
  never fails the job.

## When the app is slow to open (D-204)

Home needs about 50 small reads of Gaia's own tables. They run side by side, so with the warehouse awake Home takes
a few seconds. In this order:

1. **The warehouse had stopped.** The first statement waits for it to start. **SQL Warehouses → Monitoring** shows
   starts. A longer auto stop keeps it awake between visits and costs compute for as long as it is awake.
2. **The app had stopped or was just deployed.** The first person to open it also waits for it to connect. It then
   asks for its settings, the menu and Home at the same time (D-206).
3. **Statements queue.** In **Query History**, filter on the app's service principal. The app sends up to 8 at once
   and the smallest warehouse runs 10, so a warehouse shared with heavy work needs a larger size or its own.

## Goal box browser check (after each app deploy)

1. On Home, type `@` in the goal box: the list opens, grouped by kind. Type part of a table name: it filters.
2. Arrow keys move, Enter picks, Esc closes. The pick shows as `@schema.table`.
3. Type `/` at the start: goal types list. Pick one.
4. Press Enter: the plan opens; the tags you picked are listed under *How Gaia read your goal*.
5. Save as team goal, then Focus on this: To review shows the blue focus line; Show everything works.
6. If the box doesn't appear or errors, set `GAIA_MENTION_INPUT=off` on the app and restart it: the plain box
   comes back with everything else unchanged.

## Jobs as a service principal

A service principal is the recommended way to run the jobs. Without one they run as whoever deployed the bundles. To
run them as a service principal (D-113):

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

For a new install the installer does steps 1, 2 (as an admin to-do) and 5: answer `jobs.run_as:
service_principal` (`make install`, D-154). It refuses to move an existing install from one target to the
other (preflight W12): steps 3 and 4 stay manual.

The app reads each job's `run_as` to know the job principal; audit rows written by jobs carry it as the actor.

The nightly check treats only these as GAIA's own writers: the job principal (the identity verify runs as),
the app's service principal (core variable `app_principal`, or the app named exactly `gaia-review` if the job
principal can see it) and `audit.known_principals`. Set `app_principal` on core, or add the app's application
id to `audit.known_principals`; otherwise every write by the app shows as `unknown_writer`. Module bundles
deployed by someone else than core: add that deployer too. Once the check has read `system.access.audit`, losing
that access is a `platform_check_unavailable` finding. Databricks' own table maintenance is not on this list
and needs no entry: the check matches it against Databricks' record of that maintenance (D-200 and D-224,
under "Platform cross-check" above).

## Where to look

- **Audit screen** (admins and auditors): every source below, filtered and downloadable, values withheld.
- `gaia_app_logs`: the app's, CLI's and jobs' log records (JSON fields as columns), 6 years (D-148).
- `gaia_masking_windows`: every masking-off window; `gaia_archive_log`: every archive batch per table.

- `gaia_runs`: every job run, its stats and error, plus `requested_by`, `channel`, `correlation_id`,
  `parameters_json`, `platform_run_id` (the Databricks run) and `config_hash` (D-112).
- `gaia_role_history`: every role grant and revoke, with valid-from and valid-to times.
- `gaia_llm_calls`: every model call, status (`ok`, `ok_after_retry`, `invalid`, `error`), tokens, cost.
- `gaia_audit_log`: every state change, with actor and before/after.
- `gaia_run_events`: every run status change (start, finish, failure, cancel); `gaia_audit_seals`: the seal chain.
- `gaia_drift_events`: changes made outside GAIA.
- `gaia_gov_controls`: every access change with its SQL, state before, approver and versions.
- `gaia_dq_results`, `gaia_dq_scores`, `gaia_dq_incidents`: rule results (plus `stat:*` monitor rows), scores per asset per run, incidents.
- `gaia_v_review_queue`: everything waiting for a person.
- Missing KPI variants from query history: check that statement text isn't `<REDACTED>` (D-041).

## Budgets

`llm.max_tokens_per_run` and `llm.max_tokens_per_month` stop runs cleanly. Raise them in Settings → Models and budget
(a note is required) and re-run inference; `pending_ai` columns pick up where they stopped.

## Upgrading to matching records (D-211)

Deploy Core and Mapping, then run `gaia-mapping-setup` (mapping migration 0006 adds `gaia_match_things`,
`gaia_match_sets` and `gaia_match_pairs`). The first look starts by itself once tables are described: one model call
per 60 tables, then one for each thing in more than one table, at most `mapping.match_max_drafts` (10) in a run. The
rest wait on the page with a **Draft rules** button. Nothing is written before a person approves the rules, and
then only to the table named on the page, in `mapping.target_schema`.

- **Cost.** Counting compares only records that share a value, in the warehouse or job compute. A daily run counts
  every approved set again.
- **Too many or too few matches.** `mapping.match_max_shared` (50) is how many records may share a value before it
  says nothing. `match_max_repeated` (5) is the same inside one table. `match_max_group` (200) stops the update when one
  match grows larger, because a wrong rule chains records together.
- **When the model can't answer.** Gaia tries tables it gave no answer for on three runs, then waits for **Look now**.
  They are listed on the page, and `gaia_match_things.tries` counts the attempts. A larger model on the serving
  endpoint finds more things by name; the rules are checked on the data either way.
- **Who writes the tables.** Only `gaia-map-match`, one run at a time. `gaia-core-publish` leaves them alone.
- **Keys and personal data.** The table holds each record's own key. `record_id` is a hash of the table and that key,
  so someone who can guess keys can check a guess. Both are marked as personal when the key is.
- **What people decided:** `SELECT * FROM gaia_match_pairs WHERE decided_by IS NOT NULL ORDER BY decided_at DESC`.
- **To stop:** retire the rules on the page. The table stays as it is and isn't updated.
