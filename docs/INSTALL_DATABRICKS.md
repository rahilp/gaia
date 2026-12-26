# Installing GAIA on Databricks

This guide installs GAIA in a customer's Databricks workspace. The main path is one command,
`make install`. It checks the workspace first, then deploys everything, and stops once so the customer's
Databricks admin can run the grants. Allow about an hour, plus however long your admin takes.

**After the install, everything happens in the app** (D-155): turning modules on and off, applying updates,
setting secret values, job schedules, grants and the audit checks. The one exception is deploying new code
(`git pull && make upgrade`, section 7).

**New to this?** [INSTALL_QUICKSTART.md](INSTALL_QUICKSTART.md) is the same install in plain English, step by
step, with screenshots.

> **Status:** GAIA has been deployed and run end to end on a Databricks test workspace (December 2026), by
> hand and with the demo reset script. The one-command installer (`tools/install.py`, D-154) is new: it is
> tested against a simulated Databricks CLI, not yet against a real workspace. For the first customer,
> install into the customer's **dev workspace first** and get their sign-off before production (spec 14.3).

## Contents

1. [What gets installed](#1-what-gets-installed)
2. [Before you start: decisions and prerequisites](#2-before-you-start-decisions-and-prerequisites)
3. [Set up your machine](#3-set-up-your-machine)
4. [Install in one command](#4-install-in-one-command)
5. [What your Databricks admin does, and when](#5-what-your-databricks-admin-does-and-when)
6. [Finish in the app](#6-finish-in-the-app)
7. [Upgrading](#7-upgrading)
8. [Adding a module later](#8-adding-a-module-later)
9. [Manual install (fallback)](#9-manual-install-fallback)
10. [Uninstalling](#10-uninstalling)
11. [Troubleshooting](#11-troubleshooting)
12. [Optional: BI readers, demo data, demo reset](#12-optional-bi-readers-demo-data-demo-reset)

## 1. What gets installed

GAIA ships as six Databricks Asset Bundles that share one config file
(`platforms/databricks/config/gaia.yaml`). The installer deploys all six; an admin turns each module on in
**Settings → Modules** when the customer wants it (its jobs stay paused until then).

| Bundle | Folder | What it adds |
|---|---|---|
| Core | `platforms/databricks/core` | The `gaia-review` app, and jobs to find, describe and publish tables (`gaia-core-*`). |
| Quality | `platforms/databricks/quality` | Quality rules, scores and incidents (`gaia-dq-*`). |
| Mapping | `platforms/databricks/mapping` | Source-to-target mappings and generated code (`gaia-map-*`). |
| Semantics | `platforms/databricks/semantics` | KPI discovery and metric views (`gaia-kpi-*`). |
| Pipelines | `platforms/databricks/pipelines` | Lakeflow pipelines built from approved mappings (`gaia-pipe-*`). Needs Mapping. |
| Governance | `platforms/databricks/governance` | Masks, row filters, group access and table owners (`gaia-gov-*`). The only module whose grants include `MANAGE` on the in-scope tables. |

Who runs what:

| Who | Does what |
|---|---|
| **You** (the installer) | Run `make install` from your machine. Your identity deploys the bundles, so it owns the deployment. Upgrades must be run by the same person (or the same service principal in CI). |
| **The customer's Databricks admin** (metastore admin and workspace admin) | Runs the grant files the installer writes. GAIA never grants itself data or Unity Catalog privileges. |
| **Your deploy** (`bundle deploy`, your identity) | Gives the app's service principal CAN USE on the SQL warehouse (needs your CAN MANAGE on it, W5) and CAN MANAGE RUN on GAIA's own jobs. These come from the bundle's app resources, not from the admin's files. |
| **The job principal** | Runs every GAIA job on serverless compute: a service principal (recommended) or you. |
| **The app's service principal** | Created by Databricks with the `gaia-review` app. Reads GAIA's tables and in-scope data (read only), and calls the models. |

## 2. Before you start: decisions and prerequisites

Agree these with the customer before you install. Each one becomes an answer in the answers file (section 4).

- [ ] **Who runs the jobs.** Use a service principal made for GAIA (target `customer_sp`, D-113): jobs keep
      running when people leave, audit rows name a stable identity, and it has only the access in the grant
      script. Note its **application id**. For a trial you can run jobs as yourself instead (target `customer`);
      GAIA then works with all of your own access. Changing this later is a move, not an upgrade
      (RUNBOOK "Jobs as a service principal").
- [ ] **A separate audit schema?** For segregation of duties, keep the audit evidence in its own schema owned
      by an audit admin group (D-105). Recommended for regulated customers. Name the schema (`catalog.schema`)
      and the **audit admin group**.
- [ ] **An auditor group** (optional, D-144): read-only auditors who work in the app's Audit screen.
- [ ] **PHI store acknowledgement** (D-126). GAIA's schema holds PHI copies: masked profiles, failing-row
      samples, code lists, access and export logs. The customer must agree to treat it as a PHI store, and
      should name a **data viewer group** cleared to read those copies. Healthcare customers should also set
      `privacy.allow_masking_off: false` in the answers (an upgrade never turns it back on).
- [ ] **Query history.** `system.query.history` shows statement text as `<REDACTED>` unless the reader is an
      account admin or in the account group `databricks_pii_access`. Decide whether the job principal is added
      to that group. Without it GAIA still works but learns nothing from past queries (D-041).
- [ ] **Legal hold from day one?** It blocks module purges and archive deletion (RUNBOOK "Audit evidence").
- [ ] **Models approved.** The customer approves the chat and embedding endpoints. The defaults are
      `databricks-claude-sonnet-5-5` and `databricks-gte-large-en` (D-053). They must be READY under
      **Serving**.
- [ ] **Scope.** Which tables GAIA may read and comment on, as `catalog.schema.table` patterns with a fixed
      catalog (`sales.*`, `crm.core.*`). GAIA's own and the audit schema are always excluded.
- [ ] **Who may see the data in GAIA.** GAIA reads tables with its own access, not the access of the person who is
      signed in. **Anyone with a GAIA role can see values and counts from the tables in scope, even from a table they
      can't open in Databricks.** Personal data is masked unless masking is turned off, but row filters and column
      masks that Databricks applies to that person don't apply inside GAIA. So give roles only to people who may see
      the data in scope, and keep tables that few people may see out of the scope.
- [ ] **Modules and their schemas.** Mapping needs a target schema, Semantics a metric view schema, Pipelines
      a production schema (dev defaults to the mapping target). Pipelines needs Mapping. The admin's grant file
      creates these schemas; GAIA never creates catalogs.
- [ ] **Workspace prerequisites** (the installer checks them): Unity Catalog; serverless compute for jobs;
      Databricks Apps; system schemas `system.access` and `system.query` enabled; a SQL warehouse for the app
      (note its id: SQL Warehouses → the warehouse → Overview); a catalog for GAIA's own tables.
- [ ] **Who your admin is**, and when they're free: they run one file during the install (section 5).
- [ ] With a service principal: the admin gives **you** the **Service Principal User** role on it before you start.

## 3. Set up your machine

- [ ] The [Databricks CLI](https://docs.databricks.com/dev-tools/cli/install.html), signed in to the
      workspace: `databricks auth login --host https://<workspace-url>` (add `--profile <name>` to keep
      several workspaces apart). The installer was built against CLI v1.32.0.
- [ ] Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).
- [ ] This repository: `git clone https://github.com/rahilp/gaia && cd gaia`.
- [ ] `make venv` (or let `make install` create the virtualenv for you).

## 4. Install in one command

**0. Get the compiled release wheel** (D-156). Customers get GAIA compiled, with no readable Python source in
their workspace. Download the release you're installing (needs the GitHub CLI, signed in):

```bash
make fetch-release      # writes releases/gaia-<version>-cp311-...-manylinux_2_28_x86_64.whl
```

It fetches the release that belongs to your checkout; the version is written in `src/gaia/__init__.py`. The installer
refuses a wheel of another version, or one without a job or a database change that this checkout needs, and says what
is missing.

Pass it as `WHEEL=` to every install, resume and upgrade command below. Without it the installer warns and
builds a source wheel from your checkout, which is fine for your own dev workspace but not for a customer.
Releases are built by CI (`.github/workflows/release.yml`) when a `v*` tag is pushed; `make wheel-compiled`
builds one locally on Linux.

**1. Write your answers.** Copy the example, name it after the customer, and fill in the three required lines:
the workspace URL, the SQL warehouse id and GAIA's catalog. Keep it out of the repository folder; it holds no
secrets, but it is the customer's setup, and upgrades reuse it.

```bash
cp platforms/databricks/config/install.example.yaml "$HOME/acme-gaia.yaml"
```

The example also has the recommended `jobs` lines: put in the application id of GAIA's service principal, or set
`run_as: installer` for a trial.

Everything else is optional (D-157). Left out, the person installing is GAIA's first admin, no tables are in scope yet, and the customer's two approvals (the AI models, and GAIA keeping copies of
sensitive data) are given by an admin in the app on **Home → Get started**. Until both are given, GAIA's data
jobs are recorded as skipped and nothing is sent to a model. Give any of them in the file to skip that step.
Anything missing is asked for at the prompt (or given as a flag: `.venv/bin/python tools/install.py --help`).
Tokens and passwords are refused.

**2. Check, without changing anything:**

```bash
make install-check ANSWERS="$HOME/acme-gaia.yaml" WHEEL=releases/gaia-...whl
```

This runs the preflight, shows the plan, and writes the proposed `gaia.yaml` and a preview of the grant file
to the install's state folder (`.gaia/install/<workspace>__<catalog>.<schema>/`). The preflight is a table:

| ID | Checks |
|---|---|
| L1-L4 | Python, uv, the Databricks CLI, a full clone of the repository |
| W1 | The CLI is signed in to the workspace in your answers |
| W2-W4 | Unity Catalog, Apps, serverless jobs (W4 can only be confirmed when the first job runs) |
| W5-W6 | The warehouse exists (and whether you have CAN MANAGE on it); both model endpoints are READY |
| W7-W8 | Every catalog exists; system schemas are enabled |
| W9 | Each scope pattern matches at least one table you can see (lists tables through the warehouse, which may start it) |
| W10 | Your privileges (only checked strictly with `--run-grants`) |
| W11 | The job service principal exists and is active (customer_sp) |
| W12-W14 | No GAIA there yet (or an upgrade); no GAIA installed in another schema and no other `gaia-review` app (a dev trial) in the workspace; the same job principal and deployer as before; no demo marker; a valid gaia.yaml |

Any FAIL stops before the first change and says how to fix it. `--skip-check W9` skips the scope check when
only the job principal can see the tables.

**3. Install:**

```bash
make install ANSWERS="$HOME/acme-gaia.yaml" WHEEL=releases/gaia-...whl
```

What you'll see:

1. The same preflight table.
2. A summary of the answers, the steps, and the change to `gaia.yaml`. Type `y` to go on (`ARGS=--yes` skips
   the question). The old `gaia.yaml` is kept in the state folder.
3. The installer writes `gaia.yaml`, stages the app, deploys Core and looks up the app's service principal.
4. **ADMIN STEP.** It writes the grant files and stops in a box like this:

   ```
   ADMIN STEP (metastore admin + workspace admin): GAIA never grants itself data or Unity Catalog privileges. Your Databricks admin must:
     - run .gaia/install/.../grants-1.sql in a SQL editor
     - run .gaia/install/.../grants-1-permissions.sh with the Databricks CLI
     - Account console: add <job principal> to the account group databricks_pii_access ...
   Then press Enter here, or stop now and rerun: make install-resume
   ```

   Leave it waiting and press Enter when the admin is done, or stop it (it exits with code 3) and run
   `make install-resume` later. The installer checks that the grants are there before it goes on.
5. Core is deployed again with the app's principal, every module bundle is deployed, `gaia-core-setup`
   creates GAIA's tables (and pauses the jobs of modules that are off), modules you pre-enabled with
   `modules:` or `--modules` are set up, and the app is started on the new code.
6. A smoke check (app RUNNING, every setup run succeeded, each pre-enabled module's tables present), then the summary:
   the app URL, what to do next, admin to-dos still open, and the path of the install report.

If a step fails, fix the cause and run `make install-resume`: finished steps are skipped, and every step is
safe to repeat. If you change the answers in the middle, the installer asks you to rerun with `ARGS=--restart`.

**Between the deploy and the end of setup** (normally the admin pause), GAIA's scheduled jobs exist but its
tables don't, so the 15-minute `gaia-core-publish` sweep and any nightly job in that window fail harmlessly.
Ignore those runs.

The state folder keeps: `answers.yaml` (used by upgrades), `state.json` (finished steps), the grant files,
`install.log` (every command, tokens removed), `install-report.md`, and the `gaia.yaml` backups.
`.gaia/` is ignored by git.

**If you are the admin** (metastore admin and workspace admin), `ARGS=--run-grants` runs the grant files
for you instead of pausing. The report records that the installer ran them.

**Dev workspaces.** The installer refuses a schema marked as a demo install (`gaia.env=dev`, set by the demo
loader), because the demo reset may delete it. Use another schema, or `ARGS=--allow-dev` for a dev trial.

## 5. What your Databricks admin does, and when

The admin needs to be a metastore admin (system schema and catalog grants) and a workspace admin (endpoint
and warehouse permissions). They review and run these files, all in the install's state folder:

| When | File or task | What it does |
|---|---|---|
| Before you start | Service Principal User role (customer_sp only) | Lets you deploy jobs that run as the service principal. |
| Install pause | `grants-1.sql` (SQL editor) | Creates GAIA's schema and grants on it to the job principal and the app; the audit schema (owned by the audit admin group); the PHI store section (data viewer group, revokes); in-scope read and `MODIFY` (for comments); the four system tables GAIA reads; creates and grants the mapping, metric view and pipeline schemas. |
| Install pause | `grants-1-permissions.sh` (Databricks CLI) | CAN QUERY on both model endpoints for the job principal and the app; CAN USE on the warehouse for the job principal. Uses `update-permissions`, which adds to the existing permissions and never replaces them. Pay-per-token endpoints may not accept permission changes; the script notes that and goes on. |
| Install pause | Account console | Add the job principal to `databricks_pii_access`, if agreed (D-041). |
| Only if the installer couldn't | `secrets-scope.sh` (Databricks CLI) | Creates the `gaia` secret scope with WRITE for the app and READ for the job principal. The installer does this itself; the file is written only when scope creation is restricted in the workspace. It never holds a value. |
| After setup (not blocking) | `grants-2-after-setup.sql` | The archive volume grants (D-151): only possible once `gaia-core-setup` has created the `gaia_archive` volume. Listed as an open to-do in the summary and the report (upgrades remind you, but don't pause for it). |
| Upgrades | `grants-upgrade-<time>.sql` | Only the lines that are new since the last install. The upgrade pauses only when there are some. |

Not in the admin's files: your own `bundle deploy` gives the app's service principal CAN USE on the warehouse and
CAN MANAGE RUN on GAIA's jobs (the bundle's app resources), and module jobs get their `permissions:` blocks the same
way. A security reviewer should read `platforms/databricks/*/databricks.yml` alongside the grant files.

**What the script opens.** A grant on a schema or catalog opens everything in it, and Databricks can't take a table
back out. So GAIA asks for a whole schema or catalog only when your scope takes in all of it. If you left something
out or named single tables, access is given table by table:

- The script names the tables GAIA knows. It also has a query. Run the query, then run the lines it returns. With
  `--run-grants` the installer does this itself.
- New tables need the script again.
- Tables you left out that are in a schema GAIA writes to stay readable, because Databricks has no narrower grant.
  The script lists them in section 11, and Settings → Grants shows them.
- Section 10 takes back the wider access that earlier versions asked for. It is safe to run every time. If the jobs run
  as a person, those lines are commented out, because they could be that person's own access.

The grant script is the same one `gaia grants` prints (spec 13.1), so the admin can compare it with
`.venv/bin/gaia --config platforms/databricks/config/gaia.yaml grants --principal <job principal> --app-principal <app id>`.

## 6. Finish in the app

Open the app URL from the summary. Then:

1. **Home → Get started** (admins): approve the AI models, agree that GAIA keeps copies of sensitive data,
   choose the tables GAIA looks at (Settings → Tables shows the grants your Databricks admin runs), say who knows
   the data and pick what you want help with. The last two can wait. The list goes away when GAIA has read the
   first tables.
2. **Settings → Users and roles**: add your engineers and table owners. A role lets a person see values from the
   tables in scope, also from tables they can't open in Databricks (section 2). GAIA's first admin came from the
   answers, or is you if they named none.
3. **Settings → Modules**: turn on the modules the customer wants (set its schema first where asked:
   Data quality → Put corrected tables in, Mapping → Write mapped tables to, KPIs → Publish metric views to, Pipelines → Production tables go to).
4. **Settings → Alerts**: paste each webhook's address and save. Gaia stores it in Databricks secrets
   (scope `gaia`); GAIA keeps only the reference and never shows the value again.
5. **Jobs → Find and describe tables**: the first discovery. It also runs every night at 02:30 UTC.
6. **To review**: engineers approve the confident drafts, owners answer their own. Approved column
   meanings appear in Catalog Explorer within minutes.

If Core setup didn't finish, the install doesn't stop: it still starts the app and the summary lists it under
"First, in the app". Open the app as a GAIA admin and press **Finish setup** (fix the cause first if the run
says what it is, such as a missing grant). A pre-enabled module whose setup didn't finish is turned on again in
Settings → Modules. The archive volume grant file stays an admin to-do until then.

### After install: everything is in the app

| Task | Where |
|---|---|
| Turn a module on or off | Settings → Modules (removing pauses its jobs; its job definitions stay deployed) |
| Apply new code after `make upgrade` | Settings → Updates → Apply update (also shown on Home for admins) |
| Set a webhook, Power BI, Tableau or Git token | A webhook: Settings → Alerts. The others: Settings → Modules, **Set value…** beside the field |
| Change when jobs run, or pause one | Settings → Schedules |
| Email people when a job fails | Settings → Alerts → Email when a job fails |
| Grants (with REVOKEs for governed mode) | Settings → Grants (copy into the SQL editor; GAIA runs nothing) |
| Keep Delta history longer than 6 years | Settings → Audit and logs (SQL to copy) |
| Check the audit log or archive now, accept a finding | Audit → Is the log intact? |
| Check archive files, download all evidence | Audit → Is the log intact? → Check files; Audit → Download everything |

All later setting changes happen in the app, versioned, with no redeploy; `gaia.yaml` stays the install
default. The [user guide](USER_GUIDE.md) (also on the app's **Help** page) covers day-to-day use.

## 7. Upgrading

```bash
git checkout -- platforms/databricks/config/gaia.yaml   # the installer rewrote it; it is regenerated below
git pull
make fetch-release
make upgrade WHEEL=releases/gaia-...whl
```

`make upgrade` reuses the saved answers (`.gaia/install/.../answers.yaml`). It stages the app, deploys Core
with the app's principal, compares the grant script with the last one the admin ran (and pauses only for new
lines), runs `gaia-core-setup` (new migrations only), deploys every module and sets up the ones that are on,
restarts the app, runs the smoke check and writes `upgrade-report-<time>.md`. If it couldn't read which modules
are on, or Settings → Updates still lists pending changes, press **Apply update** there.

- **Settings** changed in the app live in `gaia_settings` and are kept.
- **gaia.yaml** is rendered again from the release's committed template plus the saved answers (the previous
  file is kept in the state folder). Change deploy-time settings in the answers file, not in gaia.yaml. Four
  things set by hand in gaia.yaml are kept: `audit.legal_hold: true`, `privacy.allow_masking_off: false` and
  roles added there, so an upgrade never loosens them, and `sql.extra_functions`, the functions of your own
  that a formula, rule or mapping may call (D-194). To lift a legal hold, set it false in both.
- **Unfinished install?** `make upgrade` refuses until it is finished (`make install-resume`) or restarted.
- **Run it as the person who installed** (or the same CI identity): a bundle deployment belongs to the user
  who deployed it. The preflight refuses otherwise.
- **Separate audit schema:** migrations that change audit tables must be run by a member of
  `audit.admin_group` (D-105). If `gaia-core-setup` fails with that message, have an audit admin run it.
- **Changing who runs the jobs** (customer ↔ customer_sp) or GAIA's schema is a move, not an upgrade:
  see RUNBOOK "Jobs as a service principal".
- **An install made by hand:** write an answers file that matches it and run
  `make install ANSWERS=...`. The installer finds GAIA there and runs an upgrade.
- Release-specific notes stay in the RUNBOOK ("Upgrading to slice 4", "Upgrading to slice 5").

## 8. Adding a module later

Every module is already deployed. An admin turns it on in **Settings → Modules** (set its schema in Settings
first if it needs one). If the admin's grants for that schema aren't in place yet, Settings → Grants shows the
lines to run. (Scripted installs only: `make upgrade ARGS="--add-module semantics"` does the same and also adds
the module to the saved answers. Operators don't need it.)

**Governance needs more than the others.** Once it's on, Settings → Grants adds section 9: `MANAGE` on the in-scope
catalogs and schemas for the job principal, and a schema for the mask functions. Whoever holds `MANAGE` can give
anyone access to those tables, so grant it only if the customer wants GAIA to change access, and run the jobs as a
service principal. Admins can approve access changes. To let a security team do it, give its group the `security` role
(Settings → Users and roles, or `governance.security_group` in the answers file). If the customer wants two people for
every access change and release, turn on `review.two_people` (the switch is on the same page).

## 9. Manual install (fallback)

Use this when the installer can't run (for example, no Python on the install machine). These are the same
steps the installer runs. Replace `<T>` with `customer_sp` (jobs as a service principal, recommended) or `customer`
(jobs as you, for a trial).

```bash
VARS="--var=catalog=<catalog> --var=gaia_schema=gaia --var=chat_endpoint=<chat endpoint> --var=embed_endpoint=<embedding endpoint>"
SP="--var=job_principal=<sp application id>"    # customer_sp only; leave empty for customer
```

1. Set `platforms/databricks/config/gaia.yaml`: `state`, `scope` (exclude GAIA's own and the audit schema),
   `llm` endpoints, `databricks.warehouse_id`, `roles` (your first admin), `audit`, `privacy.data_viewer_group`,
   `mapping.target_schema`, `semantics.metric_view_schema`, `pipelines` schemas, and leave
   `context.query_history_table` empty.
2. `make app-stage`
3. Deploy Core: `cd platforms/databricks/core && databricks bundle deploy -t <T> $VARS $SP --var=warehouse_id=<warehouse id>`
4. The app's service principal: `databricks apps get gaia-review` → `service_principal_client_id`.
5. Print the grant script and have the admin run it, **except** the `ON VOLUME` lines (they fail until
   setup has created the volume):
   `.venv/bin/gaia --config platforms/databricks/config/gaia.yaml grants --principal <job principal> --app-principal <app id>`.
   It creates the mapping, metric view and pipeline schemas. Also: CAN QUERY on both endpoints for the job
   principal **and** the app's principal, CAN USE on the warehouse for the job principal
   (`databricks serving-endpoints update-permissions ...`, `databricks warehouses update-permissions ...`;
   never `set-permissions`, which replaces the existing permissions).
6. Deploy Core again with the app's principal (D-117):
   `databricks bundle deploy -t <T> $VARS $SP --var=warehouse_id=<warehouse id> --var=app_principal=<app id>`
7. `databricks bundle run gaia_core_setup -t <T> $VARS $SP --var=warehouse_id=<warehouse id> --var=app_principal=<app id> --params requested_by=<you>`
8. The admin runs the `ON VOLUME` lines.
9. For each module (Mapping before Pipelines), in `platforms/databricks/<module>`. Modules have no
   `warehouse_id` variable; passing one is an error:
   `databricks bundle deploy -t <T> $VARS $SP --var=app_principal=<app id>`, then
   `databricks bundle run gaia_<module>_setup -t <T> $VARS $SP --var=app_principal=<app id> --params requested_by=<you>`.
   `app_principal` lets the app's Run buttons start the module's jobs.
10. Start the app: in `core`, `databricks bundle run gaia_app -t <T> $VARS $SP --var=warehouse_id=<warehouse id> --var=app_principal=<app id>`.
    It prints the app's URL.

Pass `bundle run` the same `--var`s as `bundle deploy`.

**How the app finds module jobs.** Core's jobs are resources of the app, so their ids reach it through
`value_from` (`GAIA_JOB_GAIA_CORE_*`). Module jobs live in their own bundles, so the app finds them by name
(including the `[dev <user>]` prefix of `-t dev`). For a fixed id, deploy Core with
`--var="map_propose_job_id=<job id>"` (D-046, D-063).

**Pipelines from the app.** The Pipelines screen records approvals in `gaia_pipeline_requests` and starts
`gaia-pipe-act`; the job, running as the job principal, carries them out. The app never deploys, refreshes or
opens a pull request itself (D-093).

## 10. Uninstalling

The installer never removes anything. To remove a module, use **Settings → Modules** (keep or delete its
tables). Its jobs are paused and its screens go away; its job definitions stay deployed and paused.

Removing Governance leaves masks, filters and access in place. Keep the schema that holds its functions
(`governance.policy_schema`): tables that use a dropped function can't be read. To take the controls off, approve
their removal in the app before removing the module, then run section 9's grants as `REVOKE`.

**Full removal only** (taking the bundles out of the workspace) is a command-line step, in the module's folder
with the same `--var`s as the install:

```bash
databricks bundle run gaia_quality_teardown -t <T> $VARS $SP --var=app_principal=<app id>
databricks bundle destroy -t <T> $VARS $SP --var=app_principal=<app id>
```

The teardown keeps the module's tables; `--params purge=true,reason=...,requested_by=...` archives and drops
them, and is refused under a legal hold. Core can't be removed while modules use it. Removing Core
(`bundle destroy` in `core`) deletes the app and the jobs; GAIA's schema and its evidence stay until the
customer's admin drops them, which a legal hold and the 6-year retention may forbid.

## 11. Troubleshooting

| What you see | What to do |
|---|---|
| W1 FAIL: "the CLI points at ..." | You're signed in to another workspace. Pass `PROFILE=<name>` or run `databricks auth login --host <host>`. |
| W6 FAIL: endpoint not READY | Check the name under **Serving**; a stopped provisioned endpoint must be started. The customer must approve any other endpoint. |
| W9 FAIL: "no tables match ..." | Fix the pattern, or `ARGS="--skip-check W9"` if only the job principal can see those tables. |
| W12 FAIL: target or owner move | GAIA's jobs run as someone else than the answers say, or were deployed by someone else. Run as the original deployer, or follow RUNBOOK "Jobs as a service principal". |
| W12 FAIL: "already installed in <catalog.schema>" | GAIA is installed in another schema of this workspace. Upgrade that one (its catalog and schema in the answers), or uninstall it first (section 10). One GAIA per workspace and deployer. |
| W12 FAIL: "an app named gaia-review already exists" | Usually a dev trial (`-t dev`) or another install. Remove or rename it after checking with its owner, or bind it to this install (RUNBOOK "Jobs as a service principal", step on `bundle deployment bind`). |
| W13 FAIL: dev-marked schema | That schema is a demo install the demo reset may delete. Use another schema, or `ARGS=--allow-dev` on a dev workspace. |
| Paused for the admin (exit code 3) | Send the admin the files named in the box; then `make install-resume`. If you can't read grants yourself, `make install-resume ARGS=--grants-done` once the admin confirms. `--grants-done` only continues a paused install, and the report records it as "confirmed by the operator, not verified". |
| `git pull` refuses: local changes to gaia.yaml | The installer rewrote it. `git checkout -- platforms/databricks/config/gaia.yaml`, pull, then `make upgrade` (it regenerates the file). |
| `bundle deploy` fails with -t customer_sp | You lack the Service Principal User role on the service principal (W11b). |
| `gaia-core-setup` fails naming the audit admin group | Audit tables in a separate schema are changed only by `audit.admin_group` (D-105): have an audit admin open `gaia-core-setup` in Databricks (Jobs) and press **Run now** once. Settings → Updates says when an update needs this and shows the last setup run. |
| A setup job fails on compute | Serverless jobs aren't enabled (W4). |
| "answers changed; rerun with --restart" | You edited the answers mid-install: `make install ANSWERS=... ARGS=--restart` (steps are safe to repeat). |
| The app says PERMISSION_DENIED | The admin hasn't run `grants-1.sql` with the app's lines, or ran an older copy. |
| "Couldn't start" on a Run button | The module was deployed without `app_principal`. Run `make upgrade` once. |
| The summary lists a `secrets-scope.sh` to-do | Secret scope creation is restricted here. A workspace admin runs the file; then saving a webhook or a token works in the app. |
| Settings → Schedules says a job couldn't change | The job principal lacks CAN MANAGE on that job (customer_sp). Run `make upgrade` once so the bundles grant it. |
| "Project saved, but GAIA couldn't start proposing" | The Mapping bundle isn't deployed, or was deployed without `app_principal`. |
| The mapping form says GAIA doesn't know where to create tables | Set **Settings → Modules → Mapping → Write mapped tables to** (`catalog.schema`). |
| No column meanings after discovery | Check the job's run on the app's Jobs page, then **Settings → Tables**. |
| GAIA learns nothing from past queries | Query history is redacted for the job principal (`databricks_pii_access`, section 2). |
| Comments don't show up in Catalog Explorer | Look at Home → Recent jobs for a failed publish job. |
| Test connection fails in Settings | The app's principal lacks CAN QUERY on the endpoint (`grants-1-permissions.sh`). |

**Free Edition** has no `system.query.history` and no account console. For a test there, load the demo data
(below) and set **Settings → Reading data → Query history table** to `gaia_demo.raw.query_history`. The app can't
read `system.access` lineage on Free Edition, so lineage shows an error on the table page there.

## 12. Optional: BI readers, demo data, demo reset

### BI readers (Semantics)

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

### Demo data (dev workspaces only)

A new dev or trial workspace has no tables, lineage or query history for GAIA to work on. The **Crunchy
Fit** demo fixes that, and it only ever arrives when you ask for it (D-054):

- It is **not** part of any install. The installer and the five bundles never create it.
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
comment, a PII tag, steward tags on each schema, and 200 planted analyst queries. The queries are replayed
on the warehouse so they appear in `system.query.history`, and also written to
`gaia_demo.raw.query_history`. On Free Edition point GAIA at that stand-in (D-055):

```yaml
context: { query_history_days: 90, lineage_hops: 1, query_history_table: gaia_demo.raw.query_history }
```

Leave `query_history_table` empty on every real install (the installer always does).

### Resetting a demo workspace (dev only)

`tools/demo_reset.py` removes everything GAIA and the demo put in a **dev** workspace and installs both
again (D-066). It refuses unless GAIA's schema is marked dev and no legal hold is on (D-108). It is not the
customer installer and must never be pointed at a customer workspace.

```bash
make demo-reset-dev WAREHOUSE_ID=<warehouse id> CONFIRM=reset-demo
```

**From the app (D-195).** Deploy one more dev-only job and admins get **Settings → Demo → Reset the demo**, which
clears GAIA's work and what GAIA made in Databricks, loads fresh demo data and keeps the app and its jobs. Deploying
it runs nothing. It needs this workspace's `gaia.yaml` in `platforms/databricks/config`, because the reset goes back
to that file's settings:

```bash
make demo-reset-button WAREHOUSE_ID=<warehouse id> APP_PRINCIPAL=<the app's application id> GAIA_STATE=<catalog.schema>
```

Deploy it again after each upgrade, so it carries the same version as the app. Never deploy it to a customer
workspace; it would refuse to run there.

Remove the demo when you're done (also only if the catalog carries the marker):

```bash
databricks bundle run gaia_demo_drop -t dev --params confirm=drop-demo-data
databricks bundle destroy -t dev
```

### App listing image

The installer sets the image on the app's page. By hand (needs CAN MANAGE on the app):

```bash
python3 -c "import base64,json;print(json.dumps({'app_thumbnail':{'thumbnail':base64.b64encode(open('platforms/databricks/core/app-thumbnail.png','rb').read()).decode()}}))" > /tmp/thumb.json
databricks apps update-app-thumbnail gaia-review --json @/tmp/thumb.json
```

### First-deploy checklist (still to confirm on a customer workspace)

- [ ] The installer's preflight output matches the workspace (`make install-check`), including the CLI JSON
      shapes it reads (`auth describe`, `grants get-effective`, `system-schemas list`, `jobs get`).
- [ ] `grants-1-permissions.sh` is accepted for the customer's endpoints (pay-per-token endpoints may refuse).
- [ ] `gaia-core-setup` creates every table and view in `<catalog>.gaia`, and the `gaia_archive` volume.
- [ ] `system.information_schema.tables`, `system.access.table_lineage` / `column_lineage` and
      `system.query.history` are readable, and statement text isn't redacted.
- [ ] `CREATE OR REPLACE VIEW ... WITH METRICS LANGUAGE YAML` accepts GAIA's YAML, and `SELECT MEASURE(...)`
      matches the certified SQL.
- [ ] The app receives `X-Forwarded-Email` and `X-Forwarded-Access-Token`, and the user's groups map to
      GAIA roles.
- [ ] An approval in the app triggers `gaia-core-publish`, and the comment shows up in Catalog Explorer.
- [ ] `DESCRIBE HISTORY` / `system.access.audit` name who changed a comment outside GAIA.
- [ ] Power BI scanner and Tableau Metadata API calls work, if they are configured.
