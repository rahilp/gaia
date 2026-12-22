# GAIA audit readiness: what we record, what's missing, and what to build

All file:line references are under `/home/user/gaia`. I checked a sample of the citations against the code myself, including the audit table schema and the `audit()` helper. Every gap the five audit sweeps raised was confirmed real by their own verification passes, so none were dropped. Three needed small corrections, which are folded in below. One gap, the hard-coded prompt version (gap 20), is real but does no harm yet.

---

## 1. What GAIA already records

- **Change log (`gaia_audit_log`).** Each row holds who did it, whether that was a person or a service, what was changed, the action, a before snapshot, an after snapshot and a UTC time (`src/gaia/services/items.py:264-289`; table definition `src/gaia/migrations/databricks/core/0001_core_tables.sql:38-40`).
- **Review decisions.** Every approve, reject, send-to-owner and reassign is logged with its note. Every edit creates a new version, and old versions are kept as history (`items.py:301-365`; `src/gaia/services/review.py:118-175, 369-405`).
- **Settings.** Settings are versioned, never overwritten, and audited with before/after values. Only admins can change them (`src/gaia/services/settings.py:118-166, 196-211`; `src/gaia/ui/model.py:1596-1620`).
- **App actions with the user's name.** Job start and cancel (`model.py:632-703`), module install and uninstall (`model.py:1798-1830`), role grant and revoke (`model.py:1941-1966, 2067-2079`), and business rules, goals, data quality incidents, mapping projects, pipeline promotions and full-refresh approvals (see the evidence lists in the gaps below).
- **Job runs (`gaia_runs`).** Job name, status, start and end time, stats and error for every job (`src/gaia/jobs/core.py:28-70`).
- **AI calls (`gaia_llm_calls`).** Model, prompt version, a fingerprint (hash) of the prompt, tokens, cost and status. The prompt text is deliberately not stored (`src/gaia/llm/gateway.py:139-176`).
- **Publishing.** Each published item carries a fingerprint of the published text and a time. Outside edits to published items ("drift") are recorded in `gaia_drift_events` (`src/gaia/services/publish.py:91-106`; `src/gaia/services/drift.py:37-104`).
- **Masking.** Sample values are masked before being shown, sent to the model or stored as failure samples (`src/gaia/services/masking.py:12-67`; `src/gaia/services/context.py:134-162`; `src/gaia/services/quality/executor.py:78-89`).
- **App sign-in.** On Databricks the app takes the user from platform headers and refuses requests that carry no identity (`src/gaia/ui/session.py:57-69`).

---

## 2. Gaps, ranked high to low

### High

**1. Nobody's viewing of patient-level data is recorded.**
- *Missing:* No log of who opened sample values, failure rows, KPI example SQL or precedence evidence. The app reads customer data as its own service account, so Databricks' audit logs show the app, not the person.
- *Why it matters:* §164.312(b) audit controls, §164.308(a)(1)(ii)(D) activity review, §164.312(a)(1) unique user identification. An auditor asking "who saw member X's data in the last 90 days?" cannot get an answer today.
- *Fix:* Add an access log: user, item, columns shown, masked yes/no. Write one row each time a screen shows sample data, skipping repeats within the same session. Tag warehouse queries with a correlation id so platform logs can be joined to GAIA's log.
- *Size:* M
- *Evidence:* `model.py:429-535, 597-619`; `screens.py:965-990`; `session.py:3-5, 54, 63-77`; `src/gaia/adapters/databricks/grants.py:80-88`
- *Status:* Done in slice 3 (D-118..D-127): `gaia_access_log` (D-123; generated code views too, D-127), one row per person, item and purpose per session, with the columns shown and whether they were masked; values are withheld if the row can't be written. Not done: tagging warehouse queries with a correlation id (moved to slice 4, still open: D-139).

**2. Downloads and exports are not logged.**
- *Missing:* Mapping documents, pipeline bundles, rule and DQX files (which can contain real code values), target YAML and grant scripts leave the system with no record, in both the app and the command line.
- *Why it matters:* Data leaving the system is the highest-risk read (§164.312(b)). The mapping document is described in the spec as being "for customer sign-off and audits" (`docs/GAIA_PRD_and_Build_Spec.md:576`).
- *Fix:* Log an "export" row with the user, format, a fingerprint of the file, and the item versions included.
- *Size:* S
- *Evidence:* `model.py:767, 839-848, 930-935, 1683`; `screens.py:597-620, 1090-1096, 2739-2752`; `src/gaia/cli.py:56, 80, 109, 118, 175-178`
- *Status:* Done in slice 3 (D-118..D-126): `gaia_export_log` (D-124) for every app download and CLI export, with item versions, sha256 and size of the bytes served, and whether values are included.

**3. Some patient data is shown or sent to the AI unmasked.**
- *Missing:*
  - Union "precedence evidence" stores and displays raw key and value pairs, often patient or member IDs (`src/gaia/services/mapping/union.py:313-339`).
  - Analyst SQL from query history, including literal values such as member IDs, is stored, shown and sent to the model (`src/gaia/services/semantics/discover.py:256, 344, 389`; `src/gaia/services/rule_drafting.py:60-127`). The history itself is gated in Databricks because it holds PII (decision D-041).
  - Masking rules are inconsistent:
    - The app ignores the platform's PII tags (`model.py:528`).
    - Approved "name" and "address" meanings don't mask failure samples (`executor.py:84`).
    - GAIA's own PII tag never triggers masking (`publish.py:77`; `src/gaia/domain/config.py:64`; `masking.py:36-39`).
    - Common HIPAA identifiers (MRN, patient_id, member_id, claim number, dates) aren't recognised (`masking.py:19, 22-26`).
    - Date minimum and maximum values are sent to the model (`context.py:150`).
- *Why it matters:* §164.502(b) and §164.514(d) minimum necessary, and §164.514(b) safe harbor (which covers all dates and record numbers). Masking is the control that makes everything else defensible; if it's inconsistent, an auditor can't rely on it.
- *Fix:* Route every display, storage and prompt path through one "is this sensitive?" check that uses the platform tags plus the approved meaning. Add HIPAA identifier patterns. Replace literal values in SQL with placeholders before storing or sending. Mask precedence evidence.
- *Size:* M
- *Correction from verification:* the query-history usernames are only counted, never stored.
- *Status:* Done in slice 3 (D-118..D-127): one sensitivity check with HIPAA patterns, matched anywhere in a column name (D-118, D-127), masked precedence and filter evidence and no min/max for sensitive columns (D-119), query-history literals masked, failing closed for literals with no column to judge them by and for DML values (D-120, D-127). Open: names outside the patterns that have no tag and no approved meaning are judged by value patterns only until a meaning is approved.

**4. The audit log can be edited or deleted, and nothing would notice.**
- *Missing:*
  - The log table has no "append-only" protection and no tamper-evident hash chain.
  - Both GAIA accounts can UPDATE or DELETE rows: the jobs account has ALL PRIVILEGES on the GAIA schema, and the app account has MODIFY.
  - Nothing cross-checks the log against Databricks' own platform audit.
- *Why it matters:* §164.312(c)(1)/(c)(2) integrity, §164.312(b), and segregation of duties: the system being audited must not be able to rewrite its own log.
- *Fix:* Make the table append-only. Move the audit tables into a separate schema owned by an admin group. Add a sequence number and hash chain, plus a nightly verify job that also checks platform history for any non-insert change.
- *Size:* M
- *Evidence:* `0001_core_tables.sql:38-40`; `grants.py:54-65`; `docs/GAIA_PRD_and_Build_Spec.md:692`; `src/gaia/adapters/base.py:44-46`; `src/gaia/adapters/databricks/catalog.py:369-385`

**5. Audit evidence can be destroyed: no retention period, purge drops history, demo reset can wipe production.**
- *Missing:*
  - No retention setting, so Databricks defaults apply (roughly 7-30 days of recoverability).
  - Uninstalling a module with "purge" drops all its review history and approvals with no archive. The purge itself isn't in the audit log, and from the command line there is no named person or confirmation.
  - `demo_reset` will drop the entire GAIA schema, audit log included, on any install. Nothing in the code limits it to dev.
  - Profiles and KPI observations are replaced on every run, so the statistics behind an AI proposal are lost.
- *Why it matters:* §164.316(b)(2)(i) requires six-year retention. §164.308(a)(7)(ii)(A) requires a backup plan.
- *Fix:* Set long retention on the audit and evidence tables. Add a daily archive job. Before any purge, archive the tables and log their names, row counts and fingerprints. Refuse to purge while a retention hold applies. Make `demo_reset` refuse unless the schema is marked as dev.
- *Size:* M
- *Evidence:* `src/gaia/jobs/core.py:132-160`; `src/gaia/services/discovery.py:57-75, 181-182`; `tools/demo_reset.py:86-112, 184-207`; `src/gaia/services/semantics/discover.py:242-244`

**6. Changes GAIA makes to customer systems are not logged.**
Each of these touches production objects with no audit row:
- **Retiring an item** wipes column comments and rewrites or drops KPI views in Unity Catalog (`publish.py:153-171`; `metricview.py:319-345`).
- **KPI publish** replaces the view *before* checking it, and a failed check leaves the view changed with no record (`metricview.py:253-260, 304-310`).
- **Mapping writes into customer tables** record no row counts or table version. The batch ID is generated and thrown away, and a failure after the data was written isn't audited (`src/gaia/services/mapping/writer.py:208-238`; `src/gaia/adapters/databricks/engine.py:32-75`).
- **Full refresh** removes history protection, runs, and re-protects, with no deploy record or result logged. If re-protection fails, nobody knows the table is left unprotected (`src/gaia/services/pipelines/release.py:479-552`).
- **Precheck** pauses production pipelines and starts remap jobs, unlogged when a matching incident already exists (`src/gaia/services/pipelines/precheck.py:89-111`).
- **Pipeline release state, deployment records, request outcomes and approval-triggered publish jobs** are changed in place with no audit (`release.py:91-96, 230-234, 403-446`; `src/gaia/services/pipelines/requests.py:125-140`; `model.py:249-254`).

- *Why it matters:* §164.312(b), §164.312(c)(1), and change-management evidence. Patient history loss on full refresh is the most destructive action the product can take.
- *Fix:* Log an attempt row and an outcome row (success or failure, with before/after values, row counts and table versions) for every platform write. Treat a failed re-protect as a critical incident.
- *Size:* M
- *Status:* Done in slice 4 (D-128..D-131): every platform write found has an attempt and an outcome row (D-128); KPI views are checked on a staging view before the live one changes and restored on failure (D-129); mapping writes record row counts, table versions and the batch id (D-130); release state, deployments, updates and full refreshes are audited, and a failed re-protect is a critical incident and a verify finding until a re-protect or redeploy succeeds (D-131, D-143).

**7. Command-line approvals trust a typed-in name and role.**
- *Missing:* `--as <anyone> --groups <admin>` lets anyone with database access approve, certify or import as any person, and the log records the forged name. The local demo user picker has the same weakness and doesn't mark its rows as unverified.
- *Why it matters:* §164.312(d) person authentication; approvals can't be relied on (non-repudiation).
- *Fix:* On Databricks, use the signed-in identity and ignore `--as`. Stamp every row with its channel (app, CLI or job) and how the user was verified.
- *Size:* S
- *Evidence:* `src/gaia/cli.py:61-131, 201, 257`; `src/gaia/adapters/databricks/runtime.py:18-22`; `screens.py:36, 46-54`

**8. Log rows can't be tied to a click, a session, a role or a job run.**
- *Missing:*
  - Audit rows have no reason, session or request ID, channel, roles held, or run ID.
  - Jobs write under service names (`gaia:publisher`, `gaia-teardown`).
  - `gaia_runs` doesn't record who triggered the run, its parameters, or the Databricks run ID, so "user clicked Run" can only be matched to "these items changed" by time.
  - Jobs run as the installer's personal account, not a service account.
  - The runbook wrongly says the app reads data as the signed-in user (`docs/RUNBOOK.md:59-60`).
- *Why it matters:* §164.312(b) and §164.308(a)(1)(ii)(D) require actions traceable to a person and to the authority they acted under.
- *Fix:* Add columns: channel, session/request ID, run ID, correlation ID, roles held, reason. Pass "requested by" and a correlation ID into every job and store them in `gaia_runs`. Run jobs as a dedicated service account. Correct the runbook.
- *Size:* M
- *Evidence:* `items.py:264-289`; `jobs/core.py:28-46, 108-129`; `model.py:632-650`; `platforms/databricks/core/databricks.yml:129`

**9. An approved item can't be traced to the AI call that produced it, or to what data the AI saw.**
- *Missing:*
  - Items carry only free text such as `ai:<backend>:<template>`, with no run ID, call ID, model or prompt fingerprint. Edit-and-approve overwrites even that.
  - AI calls made from the app (the intent box, target drafts, rule drafting) have no run ID and no user.
  - The AI call log doesn't say which tables or columns were sent, whether samples were included, or whether masking was on.
  - Embedding calls, retries and response fingerprints aren't logged.
- *Why it matters:* AI decision lineage for model-risk and internal audit. Sending PHI to a model endpoint is a disclosure that needs accounting (§164.528 in spirit, §164.312(b), §164.502(b)).
- *Fix:* Have the AI gateway return the call ID and store it, with the run ID, model and prompt fingerprint, on every item version. Add user, session, tables, columns, samples-sent, masked-columns and privacy-settings-version to the AI call log. Log embedding calls too.
- *Size:* M
- *Evidence:* `0001_core_tables.sql:19-36`; `gateway.py:101-176`; `src/gaia/services/meanings.py:349`; `review.py:149-153`; `src/gaia/services/intent/interpret.py:98`; `src/gaia/services/mapping/target_draft.py:39`
- *Status:* Done in slice 4 (D-132, D-133): item versions carry the AI call id (or what they were derived from) on their creation audit row, the review page shows it, and the AI call log is a manifest of fingerprints, tables, columns, sample counts, masked columns, profile snapshots and the privacy settings in effect, with retries, embeddings and the admin connection test. Call sites state what they sent where the context alone doesn't show it (crosswalk codes, mapping source columns, grain and KPI tables, D-143). KPI-formula translations in BI discovery are linked through the observation and the candidate's variant. Owner decision: no prompt or response text is stored.

**10. Auditors have no screen, filter, export or evidence pack.**
- *Missing:* There is no way to view the audit log by user, date, item or action without writing SQL. The item "History" panel shows versions only, not events. There is no command-line export and no one-click "everything about this item" pack.
- *Why it matters:* §164.308(a)(1)(ii)(D) requires regular review of activity records.
- *Fix:* Add an Audit screen for a read-only auditor role, with filters and CSV/JSON download. Add a `gaia audit export` command. Add an evidence pack per item: all versions, events, AI calls, publish fingerprint, drift events and a manifest.
- *Size:* M
- *Evidence:* `screens.py:413-420, 1063-1070, 3510-3530`; `cli.py:37-127`
- *Status:* Done in slice 5 (D-144..D-147): read-only `auditor` role; Audit screen for auditors and admins with eight sources and an integrity view, filters, paging and CSV/JSON downloads, values withheld for everyone and every view logged; `gaia audit export` with a hashed manifest; per-item evidence pack (zip) from Review item and `gaia audit pack`.

**11. Refused actions (permission denials) are never recorded.**
- *Missing:* Denied clicks show an on-screen error only. Bulk-approve skips and missing-identity refusals are not logged either.
- *Why it matters:* §164.308(a)(5)(ii)(C) log-in monitoring; auditors test that access controls work *and* are monitored.
- *Fix:* Write a `denied:<action>` row whenever a permission check fails.
- *Size:* S
- *Evidence:* `screens.py:235-247`; `review.py:80-84, 410-433`; `session.py:60-61`

**12. Changes to who has access are incompletely logged.**
- *Missing:*
  - Grants record no reason and no snapshot of the role row.
  - A revoke is logged even if nothing was removed.
  - Roles loaded from the config file are deleted and re-added on every setup with no log.
  - There is no history of who held which role when.
- *Why it matters:* §164.308(a)(4)(ii)(C) access establishment and modification; §164.308(a)(3)(ii)(B)/(C) workforce clearance and termination.
- *Fix:* Log every grant and revoke with the full row and a required reason. Log the differences when config roles are reloaded. Keep role history with valid-from and valid-to dates.
- *Size:* S
- *Evidence:* `model.py:1941-1966, 2067-2079`; `discovery.py:36-40, 76-93`

### Medium

**13. Anyone signed in can see sample data.**
- *Missing:* Users with no role (shown as "viewer") can open any item and see its samples, failure rows, KPI SQL examples and precedence evidence. Read paths have no role check.
- *Why it matters:* §164.502(b) minimum necessary; §164.312(a)(1) access control.
- *Fix:* Require an engineer, owner or admin role, or a new data-viewer role, before showing samples. Show aggregates only to everyone else.
- *Size:* S
- *Evidence:* `model.py:296-303, 429-535`; `screens.py:4612`
- *Status:* Done in slice 3 (D-118..D-127): data-viewer capability checked in the model layer (item rows and history carry no raw values; value helpers are private, D-127), new `data_viewer` role, one `denied:view_values` row per withheld item per session (D-125). The auditor role (slice 5) won't see values. Since the redesign, a person with no role no longer gets in: they see a page that asks an admin for one.

**14. GAIA's own tables hold unmasked patient data copies.**
- *Missing:* Raw values sit in several places:
  - Profiles keep raw top values and min/max for every column (`src/gaia/services/profiling.py:113-176`).
  - Data quality "accepted values" and join-fix SQL contain real values (`src/gaia/services/quality/baseline.py:123-131`; `src/gaia/services/mapping/joins.py:216-233`).
  - Reference-table proposals contain raw values (`src/gaia/services/mapping/refdata.py:106-146`).
  - AI validation errors and failure messages can echo values into logs (`gateway.py:113-133`; `meanings.py:213-215, 393`; `jobs/core.py:55`).
  - The audit log copies failure samples (`items.py:362`).
  - Quarantine tables copy whole failing rows with no tags, grants or retention (`src/gaia/services/pipelines/render.py:53-68`).
- *Why it matters:* The GAIA schema is an undocumented PHI store (§164.308(a)(1)(ii)(A), §164.310(d)(2), §164.316).
- *Fix:* Mask sensitive columns at write time. Strip input values from error text. Exclude sample fields from audit rows. Add tags, restricted grants and retention to quarantine tables. Document that the GAIA schema can hold PHI.
- *Size:* M
- *Status:* Partly done in slice 3 (D-118..D-127): masking at write time with flags (D-119), scrubbed error text at every stored error site found (D-121, D-127), no samples in audit rows (D-122), quarantine tags, retention and purge in every environment, and the PHI-store grant section (D-126, D-127). Open: quarantine reads are not restricted, because Unity Catalog grants only add access and readers of a pipeline schema inherit read on its quarantine tables (needs a separate quarantine schema or tighter pipeline-schema grants, not verifiable locally). Profile and KPI-observation history done in slice 4 (D-138): appended per run, masked like the current profile, re-masked with it, 6-year retention. Masking-off reason, banner and time limit done in slice 5 (D-150). Still open: the quarantine read restriction.

**15. Approval integrity weaknesses.**
- *Missing:*
  - **Owner sign-off "agreed outside GAIA"** is only free text in the note; the clicker becomes the reviewer, and approving a hand-written KPI overwrites its owner (`screens.py:1019-1028`; `review.py:137-142`).
  - **Admin overrides** are not flagged, and one person can give both halves of a two-person business-rule approval (`review.py:69-70, 196-218`; `src/gaia/services/business_rules.py:139-157`).
  - **Auto-created items** copy a human reviewer who never saw them (`refdata.py:333-340`; `writer.py:122`).
  - **A single owner approval for full refresh** can be reused forever (`release.py:503-510`).
  - **Approved KPI and data quality SQL** is rewritten after approval with no new version (`business_rules.py:494-524`).
- *Why it matters:* Segregation of duties and four-eyes controls (§164.308(a)(3)/(a)(4)); the evidence must match what runs in production (§164.312(c)(1)).
- *Fix:* Add structured on-behalf fields (who, method, evidence reference). Flag admin overrides. Block the same person giving both halves. Mark derived items as "derived from" instead of naming a human reviewer. Make full-refresh approvals single-use. Version the rule expansion.
- *Size:* M
- *Correction from verification:* the "one at a time" admin rule is decision D-078 (`docs/DECISIONS.md:84`).
- *Status:* Done in slice 4 (D-134, D-135): structured on-behalf fields with evidence, flagged admin overrides and self-approvals listed under Approval exceptions, the same person refused for both halves (rule statement/SQL, pipeline impact/code, full-refresh owner/engineer, code approval/promotion, writing/certifying a KPI, and an admin granting a role to themselves or their group), derived items reviewed by the service with `derived_from`, single-use full-refresh approvals, rule expansion versions pinned (D-143). A one-engineer team may turn off second-person promotion (admin setting); its self-promotions are then flagged and listed.

**16. Edits overwrite history with no before value.**
Each of these changes data in place, and the audit row (if any) lacks the prior value:
- Mapping project re-creation, including its creator and target model (`src/gaia/services/mapping/project.py:65-107`).
- Glossary import and delete (`src/gaia/services/semantics/glossary.py:39-72`; `model.py:1866-1876`).
- Drift resolution, publish errors and the live comment/tags overwritten on publish (`publish.py:51-90`).
- Scope changes: tables dropping out of scope, owner changes, waiting grants (`discovery.py:135-149`; `settings.py:226-229`).
- Assignment fixed after propose (`model.py:2052-2057`; `src/gaia/services/rule_drafting.py:180-185`).
- Incident status with no prior value or reason (`src/gaia/services/quality/monitor.py:343-361`).

- *Why it matters:* §164.312(c)(1), §164.316(b); the spec calls mapping specs and the glossary audit artifacts.
- *Fix:* Always record the full prior row. Version mapping projects. Require a reason to close an incident.
- *Size:* M
- *Correction from verification:* closing pipeline drift *is* audited (`src/gaia/services/pipelines/drift.py:141-153`).
- *Status:* Done in slice 4 (D-136): prior values on status changes and in-place field changes, versioned mapping projects, glossary import/delete, drift resolution, scope and owner changes, waiting grants, incident assignment and a required close reason.

**17. A change can happen with no log row, and run records are unreliable.**
- *Missing:*
  - The change is saved first and the log row written separately; if the second step fails, the change has no record (`items.py:317-368`).
  - Run records are overwritten in place and lose partial stats on failure (`jobs/core.py:47-76`).
  - A cancelled run can stay "running" forever.
  - Cancel marks every running instance of that job, not just the one cancelled (`model.py:694-698`).
- *Why it matters:* §164.312(b) completeness; auditors test that every change has a matching log row.
- *Fix:* Write the log row first, or reconcile nightly. Add a sequence number. Record run status changes as append-only events.
- *Size:* M

**18. Application logs are not set up.**
- *Missing:* No logging configuration in the app or jobs, so informational messages are dropped. No structured format, no user or run ID on log lines, no shipping and no retention.
- *Why it matters:* §164.308(a)(1)(ii)(D), §164.316(b)(2).
- *Fix:* A JSON log formatter carrying run, user and correlation IDs, shipped to a governed table or volume with documented retention.
- *Size:* S
- *Evidence:* `src/gaia/demo/load.py:311, 336` (the only logging configuration); `src/gaia/llm/backends/databricks.py:54`
- *Status:* Done in slice 5 (D-148): one logging setup for the app, CLI and jobs; JSON lines with run, user, session, request and correlation ids to stderr (for a SIEM) and to `gaia_app_logs` (append-only, sealed, 6 years), shipped off the request thread, never raising.

**19. Drift can blame the wrong person, and tag drift goes unnoticed.**
- *Missing:* "Changed by" is simply the most recent table editor and can be GAIA itself, because GAIA publishes as the installer. PII tags are never checked for drift.
- *Why it matters:* Wrong attribution in audit evidence (§164.312(c)(1)).
- *Fix:* Filter by column and time window, exclude GAIA's own accounts, record where the attribution came from. Add tag drift detection.
- *Size:* S
- *Evidence:* `catalog.py:367-390`; `drift.py:38-53, 105-115`
- *Status:* Done in slice 4 (D-137): attribution from the platform's change history after the last publish, never GAIA's own principals, with its source recorded; tag drift detected; resolution recorded separately. On Databricks, Delta history attributes at table scope (unverified on a workspace).

### Low

**20. Small accuracy issues.**
- Timestamps read back from the warehouse assume it runs in UTC, and many screens don't label the time zone (`src/gaia/adapters/databricks/sql.py:92-97, 155-170`; `screens.py:151-154`).
- Header-based identity can record the same person under different IDs, and failed group lookups are swallowed silently (`session.py:18, 59-68`).
- No snapshot of the configuration in effect for each run (`jobs/core.py:28-46`; `meanings.py:337-346`).
- Hard-coded `.v1` prompt versions are latent: they would only mislabel items if a prompt is upgraded (`src/gaia/services/quality/drafting.py:278` and six other places).
- Turning masking off is logged, but data shown while it was off isn't marked (`masking.py:45-51`; `screens.py:3926-3951`).

*Fix:* Force UTC on warehouse connections and label times "UTC". Require the email header. Store a configuration fingerprint on each run. Require a reason and show a banner when masking is off.
*Size:* S
- *Status:* Done in slice 5 (D-149, D-150): UTC sessions and labels, email-only identity in lower case with logged group-lookup failures, the masking window in each run's fingerprint (the fingerprint itself came in slice 2), versioned prompt names, and masking off only through a time-limited window with a reason and banner, marked on every access row.

---

## 3. Proposed build plan

1. **Lock down the log (gaps 4, 5).** Make the log append-only with long retention and a separate audit schema with tight grants. Add the hash chain and nightly verify job, archive-before-purge with a retention hold, and the `demo_reset` guard. *About 1-2 weeks.* This comes first because every later slice depends on a log nobody can rewrite. *Done in slice 1 (D-102 to D-108), except three items moved by D-109: profile and KPI-observation history (slice 4), a scheduled daily archive (slice 5), and the `system.access.audit` cross-check (slice 2).*

2. **Know who and why on every row (gaps 7, 8, 11, 12, 17).** Use the signed-in identity on the command line. Add context columns (channel, session, run, correlation ID, roles, reason). Store triggered-by, parameters and Databricks run ID in `gaia_runs`. Run jobs as a service account. Log denials and full role changes. Write the log row before the change. *About 2 weeks.* *Done in slice 2 (D-110 to D-117), with the `system.access.audit` cross-check. In-place status updates are reconciled in slice 4.*

3. **Stop patient-data leaks, then log every read and export (gaps 1, 2, 3, 13, 14).** One masking check everywhere, with HIPAA identifier patterns. Mask SQL literals. Mask at write time. Strip values from error text. Add the access log and export log, and the data-viewer role. *About 2-3 weeks.* This is the largest HIPAA exposure. *Done in slice 3 (D-118 to D-126). Left: tagging warehouse queries with a correlation id (slice 4), a separate restricted quarantine schema (needs a workspace to verify), the masking-off reason, banner and time limit (slice 5), profile history (slice 4). To verify on a workspace: that Lakeflow accepts the quarantine TBLPROPERTIES, that SET TAGS and DELETE work on pipeline-owned quarantine tables, and the exact `class.*` tag keys of Databricks data classification.*

4. **Close the write gaps and AI lineage (gaps 6, 9, 15, 16, 19).** Audit every platform write with attempt and outcome. Link items to their AI call. Add the data manifest to AI calls. Add structured on-behalf and separation-of-duties checks. Always record before values. Fix drift attribution. *About 2-3 weeks.* *Done in slice 4 (D-128 to D-139), with profile and KPI-observation history (D-138). Left (D-139): correlation-id tagging of warehouse queries; to verify on a workspace: the `DESCRIBE HISTORY` reads for write versions and drift attribution, and the staging metric view.*

5. **Auditor tooling and documentation (gaps 10, 18, 20).** Audit screen and auditor role, export command, per-item evidence pack, structured app logs, UTC fixes. Write a new spec section 13.4, "Audit and identity evidence", and correct the runbook. *About 1-2 weeks.* *Done in slice 5 (D-144 to D-152), with the scheduled daily archive moved here by D-109 (D-151) and the masking-off window (D-150).*

---

## 4. Decisions you need to make

| Decision | Recommendation |
|---|---|
| Log every time someone views masked sample data? | **Yes.** Log once per item per session, recording which columns and whether they were masked. Masked values can still be identifying, and HIPAA reviewers expect a record of access. |
| Retention period for the audit log, AI call log, run log and settings history | **6 years minimum** (the HIPAA documentation rule), longer if a customer contract requires it. Add a legal-hold switch that blocks purges. |
| Who can see the audit log? | A **new read-only Auditor role**, plus admins. Not ordinary reviewers. Viewing the audit log should itself be logged. |
| Store full AI prompts and responses? | **No.** Store fingerprints (prompt and response) plus a manifest of which tables, columns and sample counts were sent, and whether masking was on. Full text would turn the log into a second patient-data store. |
| Allow masking to be turned off in production? | **Only with a required reason, a visible banner, and an automatic time limit.** Better still, block it for healthcare customers. |
| Should the app read customer data as each signed-in user or as the app's service account? | **As the user where Databricks supports it**, so platform logs name the person. Keep GAIA's own access log either way. |
| Allow the command-line `--as` option to act as another person? | **Local/demo only.** On Databricks, always use the signed-in identity. |
| Allow module purge in production? | **Only after an automatic archive, and only when no retention hold applies.** It needs a named requester and confirmation from every channel, not just the app. |
| Can an admin override an owner, or one person give both halves of a two-person approval? | **Admin override: allowed but flagged** and shown in an exceptions report. **Both halves by one person: blocked.** |
| Treat GAIA's own tables as a patient-data store? | **Yes.** Add them to the customer's PHI inventory, restrict access, apply retention, and document it in DECISIONS and the spec. |
| Where do app logs go, and for how long? | **A governed table or volume in the customer workspace**, kept for the same 6 years. Feed the customer's security monitoring system if they have one. |

---

## 5. What is still open

All five slices are built. These items are not done, or are done but not yet checked on a Databricks workspace:

| Item | Where it stands |
|---|---|
| Correlation-id tagging of warehouse queries (gap 1) | Not done (D-139). GAIA's access log names the person; Databricks' own query history shows the app's service principal. |
| Restricted quarantine reads (gap 14) | Not done. Unity Catalog grants only add access, so readers of a pipeline schema read its quarantine tables; needs a separate quarantine schema or tighter pipeline-schema grants. |
| Reading customer data as the signed-in user | Not done (owner recommendation). The app reads as its service principal; GAIA's access log is the record of who saw values. |
| Workspace checks | `DESCRIBE HISTORY` reads for mapping write versions and drift attribution (D-130, D-137); the staging metric view (D-129); Lakeflow quarantine TBLPROPERTIES, SET TAGS and DELETE on pipeline-owned tables, and the `class.*` tag keys (slice 3); the `gaia_archive` volume, its grants and the daily archive job writing to it (D-151); `SET TIME ZONE 'UTC'` on the SQL warehouse connection (D-149); that section 1d's revokes leave `audit.auditor_group` with no read on GAIA's schemas, and that an audit admin's login can write `gaia_export_log` for `gaia audit export`/`pack`; the Apps proxy email header (D-149); that a job's last app-log records reach `gaia_app_logs` when the task ends (flushed on exit, D-148). |
| Names outside the HIPAA patterns (gap 3) | Columns with no tag and no approved meaning are judged by value patterns only until a meaning is approved. |
| Archive restore | Documented (runbook) but manual: GAIA writes and verifies the archive, it never reads it back. |
| Blocking masking off for healthcare customers | Available (`privacy.allow_masking_off: false`), not the default. Each healthcare install should set it. |

