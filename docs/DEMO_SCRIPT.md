# GAIA customer demo script

A live demo of every GAIA feature, told as one story. **AI drafts, people approve.**

The story: *Crunchy Fit*, a fitness chain, wants a clean customer table, trusted KPIs and pipelines it can
audit. Its data is typical: cryptic column names, two ERPs that overlap, bad rows nobody has found yet, and
four different definitions of "revenue". GAIA works through it in the order a real engagement goes:
**Core → Mapping → Quality → Pipelines → KPIs**, then settings and audit.

Labels in **bold** are the exact words on screen. Screen paths read *Screen → step or tab → button*.

---

## Contents

1. [The demo company](#1-the-demo-company)
2. [Before the demo](#2-before-the-demo)
3. [Timing options](#3-timing-options)
4. [Audience tailoring](#4-audience-tailoring)
5. [The story in 12 acts](#5-the-story-in-12-acts)
6. [Appendix A: cheat sheet](#appendix-a-cheat-sheet)
7. [Appendix B: reset between demos](#appendix-b-reset-between-demos)
8. [Appendix C: target files to paste](#appendix-c-target-files-to-paste)
9. [Appendix D: local backup](#appendix-d-local-backup)

---

## 1. The demo company

All demo data lives in its own catalog, `gaia_demo`. It is dev-only and never part of a customer install.

| Schema.table | Business name GAIA gives it | What's planted in it |
|---|---|---|
| `crm.mbr_mstr` | Members (2,000 rows) | 10 null member IDs (0.5%). Status codes A, I, F, P. |
| `crm.mbr_addr` | Member Addresses | 20 invalid state codes (XX, ZZ, QQ). 20 four-digit ZIPs. 1% blank ZIPs. |
| `pos.txn_hdr` | Transactions (8,040 rows) | 40 duplicate transaction IDs, 40 future order dates, 40 negative amounts, 28 refunds bigger than the sale, 80 ship-before-order dates, 80 sales at locations 901–905 that don't exist. Cryptic names: `C_O_D` is the order date. |
| `pos.txn_dtl` | Transaction Details | `DT1` and `DT2`: only analysts' query aliases reveal they are the line order and ship dates. |
| `erp.loc` | Locations (25) | No load for 10 days. |
| `erp.cust` | Customers (1,500) | `STATUS` and `CD2`: generic names nobody can decode without the owner. |
| `erp2.cust_hdr` | Second ERP customers (800) | Two companies (US01, CA01) reuse the same customer numbers. 300 customers also exist in `erp.cust` (`LEGACY_CUST_NO`), often spelled differently. 25 test customers. Status code `X` that nothing translates. |
| `erp2.cust_addr` | Second ERP addresses | 60% of customers have two addresses (`PRI` and `BIL`), so a naive join multiplies rows. |
| `erp2.ord_line` | Second ERP order lines | Line-level grain under an order-level target. |
| `raw.query_history` | (not described) | 200 planted analyst queries: the KPI versions and join paths. |

**Conflicting KPIs planted in the query log**

| KPI | Versions | Uses |
|---|---|---|
| Revenue (`pos.txn_hdr`) | `SUM(AMT)` by order date · net of refunds · excluding tax · `SUM(AMT)` by invoice date | 30 · 20 · 12 · 8 (70 in all) |
| Active Members (`crm.mbr_mstr`) | status `A` only · status `A` or `F` (frozen) | 15 · 8 |

**Business domains** (Settings → Business owners)

| Domain | Tables | Accountable owner | Stewards |
|---|---|---|---|
| Members | `gaia_demo.crm.*` | Priya Shah, VP Member Experience | `crm-stewards` |
| Sales & Finance | `gaia_demo.pos.*` | Marcus Lee, CFO | `finance-stewards` |
| Operations | `gaia_demo.erp.*` (add `gaia_demo.erp2.*`) | Elena Ruiz, COO | `ops-stewards` |

These are fictional personas from `demo/gaia.local.yaml`. On a Databricks workspace, stewards must be real
users or groups, so use groups that exist in your demo workspace.

---

## 2. Before the demo

### 2.1 Where to run it

- **Primary: the `gaia-review` app on your Databricks demo workspace.** Jobs run for real there, the
  model is real, and approved meanings show up in Catalog Explorer.
- **Backup: the local app on your laptop** (Appendix D). It looks the same, but buttons that start jobs
  only record the request locally. You run the matching command in a terminal, then press **Refresh**.
  Keep it open in a second window in case the workspace misbehaves.

Never point the local backup or any reset tool at a customer workspace.

**Who is signed in where.** Two-person controls are real, so one login can't do the whole demo. Use three
browser windows (separate profiles), each signed in to the app as a different workspace user:

| Window | Gaia role | Used in |
|---|---|---|
| **You** (the presenter) | `admin` | Everything, unless a step says to switch |
| **Second engineer** | `engineer` | Prep: approves the pipeline code. Act 6: approves a business rule's SQL. |
| **Auditor** | `auditor` only | Act 11 |

Why: Gaia refuses the same person for both halves of a two-person decision (a business rule's statement and
SQL, a pipeline's code approval and its promotion, a full refresh's owner and engineer approvals), and the
author of a hand-written KPI can't certify it. The auditor role is read only and can't be combined with any
other role. A steward window is optional (Act 4, Act 5).

**Presenting alone?** In **Settings → Modules → Pipelines**, turn off **A second engineer promotes to production** so you
can approve and promote yourself; each self-promotion is then listed under **Approval exceptions**, which you
can show in Act 11. Business rules have no such switch: in Act 6, show the refusal and skip the row filter
that uses the rule. Act 11 still needs the auditor login, or show the Audit page as yourself (admins see it too)
and say what the auditor sees.

### 2.2 The day before: reset and set up (about 2 hours, mostly waiting)

1. **Settle the config first.** `tools/demo_reset.py` keeps `platforms/databricks/config/gaia.yaml`, so put
   the demo settings there before you reset:
   - `scope.include`: `gaia_demo.crm.*`, `gaia_demo.pos.*`, `gaia_demo.erp.*`, `gaia_demo.erp2.*`
   - Free Edition only: `context.query_history_table: gaia_demo.raw.query_history`
   - `mapping.target_schema: gaia_demo.curated` and `semantics.metric_view_schema: gaia_demo.metrics`
   - the three business domains above, under `ownership.domains`, with real stewards
2. **Reset the workspace** (dev and demo workspaces only):
   ```bash
   export DATABRICKS_HOST=https://<demo workspace> DATABRICKS_TOKEN=<token>
   make demo-reset-dev WAREHOUSE_ID=<warehouse id> CONFIRM=reset-demo
   ```
   This tears down GAIA and the demo catalog, loads the demo data, reinstalls Core and the four modules,
   runs the grants and starts the app. 20 to 30 minutes on Free Edition. It refuses while a legal hold is on,
   so never turn on **Legal hold** in a demo.
3. **Open the app as an admin.** Check the sidebar shows your name and the `admin` pill.
4. **Give the other two logins their roles** in **Settings → Users and roles → Add someone** (a **Why** is
   required; it goes in the audit log):
   - the second engineer: **Role** `engineer`, **Tables** `*`;
   - the auditor: **Role** `auditor`, **Tables** `*`. Pick a user with no other Gaia role who isn't in an
     admin, engineer or steward group: Gaia refuses to combine `auditor` with any other role. Don't grant it
     to yourself: Gaia refuses an admin who grants a role to themselves (only another admin, or the install
     file, can).

   A full reset deletes roles granted in the app, so do this after every full reset. The scripted prep (2.3)
   can grant both for you: add `ENGINEER=<second engineer>` and `AUDITOR=<auditor>` to `make demo-prep-dev`
   (it never grants anything to you). Then sign in as each one in its own browser profile. The auditor's sidebar reads "Auditor: read only. Nothing can be changed
   from this account." and the app opens on **Audit**.
5. **Settings → Tables**: confirm the four `gaia_demo` patterns. **Settings → Grants → Download grant
   script** and run it if the scope changed. **Settings → Models and budget → Test the connection** must pass.
6. **Settings → Modules → Pipelines**: set **Dev tables go to** and **Production tables go to** (for example
   `gaia_demo.curated_dev` and `gaia_demo.curated_prod`; Mapping builds its own tables in `curated`). For **How code reaches production**, *No Git: Gaia
   deploys after approval* is simplest for a demo. Pick a pull request mode only if a demo Git repository
   is set up. Leave **A second engineer promotes to production** on, unless you present alone (2.1).
7. **Settings → Review and publishing → Publishing**: leave **Replace column comments someone else wrote** off.
   The demo data has one comment Gaia didn't write (`erp.loc.LOC_NM`, "Store name"), and Act 5 shows Gaia
   keeping it. Leave **Replace table comments Gaia didn't write** (under **Table descriptions**) off too.
8. **Settings → Business owners**: check the three domains. Leave the **Members** domain out if you want
   to add it live in Act 5.

### 2.3 Jobs to run in advance

**Scripted (dev and demo workspaces only).** One command does every row below, and 2.4, in order:

```bash
make demo-prep-dev WAREHOUSE_ID=<warehouse id> GAIA_STATE=<catalog.schema> CONFIRM=prep-demo \
  [ENGINEER=<second engineer>] [AUDITOR=<auditor>]
# or straight after a full reset:
make demo-reset-dev WAREHOUSE_ID=<warehouse id> CONFIRM=reset-demo PREP=1 [ENGINEER=...] [AUDITOR=...]
```

It runs as the Databricks job `gaia-demo-prep` (about 2 hours, mostly waiting; your laptop can sleep) and
makes every decision as two stand-in logins, `demo-prep-admin@gaia.demo` and
`demo-prep-engineer@gaia.demo`, which you (an admin) authorise in its first step. It refuses unless GAIA's
schema is marked dev, the demo catalog carries the GAIA demo marker, no legal hold is on and
`CONFIRM=prep-demo` is given (a refusal still shows as a failed `gaia-demo-prep` run on Home → Activity, so
the audit check can match it to the Databricks run). Each step is skipped when its work is already there, so a re-run is safe.
After a failure, read the step's message in the job output, fix the cause and re-run with `FROM=<step>`
(names in the **Step** column below). The job output ends with a status table and the 2.5 check table.
Never run it on a customer install (D-153).

The table below is what it does, and the manual fallback: each job takes a few minutes on serverless (longer
on Free Edition), so run these before the audience arrives. Start them from **Jobs → Run now** unless noted.
Wait for each to show *Finished* on Home → Activity.

| # | Step | What | Where | Why |
|---|---|---|---|---|
| 1 | `describe` | **Find and describe tables** | Run | Profiles every table and drafts all column meanings, table names and table descriptions (its last task drafts them). Leave them **unapproved**: Act 4 approves them live. |
| 2 | `dq_draft` | **Draft quality rules** | Run | Drafts the rules with a dry run each. |
| 3 | `dq_approve` | Approve the quality rules for `crm.mbr_addr`, `crm.mbr_mstr` and `erp.loc` | To review → **What to review**: Quality rules → **Find a table**: `mbr_addr` → **Approve all *N***, then approve the rest of that table by hand. Repeat for `mbr_mstr` and `erp.loc`. | Leaves the `pos.*` and `erp.cust` rules for Act 7. |
| 4 | `dq_baseline` | **Run approved rules** three times | Data quality → Run checks | Builds the baseline the anomaly check needs (three runs minimum). |
| 5 | `zip_anomaly`, `dq_after` | Plant the ZIP anomaly, then **Run approved rules** once more | SQL editor, then Data quality | Opens the incident "Blanks in ZIP Code jumped from 1% to 20%". SQL below. |
| 6 | `kpi_find` | **Find KPIs** | Run | Finds the two KPIs and their versions. |
| 7 | `kpi_certify` | Certify **Active Members** v1 only | KPIs → Choose versions → **Certify** | A metric view is already published when you reach Act 9. Leave **Revenue** for live. As an admin you stand in for the owner, so it is flagged under Approval exceptions: fine, Act 11 shows it (scripted: under `demo-prep-admin@gaia.demo`). |
| 8 | `order_build` | Create and build the `crunchy_order` project | Mapping (see 2.4) | A built table with its reconciliation and mapping document, ready to show. |
| 9 | `customer_projects` | Create `customer_account`, `customer_master` and `crunchy_customer` and let them propose | Mapping (see 2.4) | The fixed fan-out join, the union with precedence and the reference table wait for live decisions. |
| 10 | `pipe_draft` | **Draft pipelines** | Run, after step 8's code is approved | The *Sales & Finance* and *Landing* pipelines appear. |
| 11 | `pipe_dev` | **In the second engineer's window** (scripted: the prep's stand-in engineer): approve the *Sales & Finance* code, its checks and its schedule, then **Deploy to dev and run** | Pipelines → Review code → **Approve code**; Test in dev → **Deploy to dev and run** | So you can promote to production live in Act 8: the engineer who approved the code can't promote it. **Test without writing data** (`gaia-pipe-validate`) runs first; wait until Test in dev shows the validation report and "In dev: this version". Leave the *Landing* pipeline unapproved. |
| 12 | `audit` (opt-in, `--audit-jobs`) | Check the audit jobs ran | Audit → **Is the log intact?** | It should say *The log is intact* and **Seals** at least 1. `gaia-core-audit-verify` runs nightly at 05:30 UTC and `gaia-core-audit-archive` at 06:30 UTC; if they haven't run since the reset, press **Check the log now**, then **Archive now** on the same page. Rows younger than 6 hours aren't sealed yet, which is why you reset the day before. |

**If step 11 fails.** Pipelines deploy on Databricks was fixed only recently, so rehearse it. Read the error on
Test in dev or Home → Activity and run it once more. If it still fails, plan Act 8 as steps 1 to 6 only
(draft, code, diff, checks, schedule) and describe promotion in words.

Planting the ZIP anomaly (dev demo catalog only; it carries the GAIA demo marker). The prep's `zip_anomaly`
step runs exactly this, only on the marked demo catalog and only after three baseline runs:

```sql
UPDATE gaia_demo.crm.mbr_addr
SET ZIP5 = NULL
WHERE ZIP5 IS NOT NULL AND pmod(hash(MBR_ID), 100) < 19;   -- 1% blank becomes about 20%
```

Optional, for the "Gaia keeps a comment someone else wrote" stretch topic: give one table a comment of its
own before the demo (any time after the reset):

```sql
COMMENT ON TABLE gaia_demo.erp.loc IS 'Club locations. Maintained by Operations.';
```

### 2.4 Mapping projects to prepare

Create each one with **Mapping → Describe the table → New mapping project**. Use the **Paste or upload
YAML** tab for the YAML in Appendix C, then **Load into the builder** and **Create project and propose
mappings**.

| Project | Target | Sources | Leave it at |
|---|---|---|---|
| `crunchy_order` | `demo/targets/order.yaml` | `pos.txn_hdr`, `erp.loc` | Fully built: approve mappings and join, **Generate code**, approve the generated code. |
| `crunchy_customer` | `demo/targets/customer.yaml` | `crm.mbr_mstr`, `crm.mbr_addr`, `erp.cust` | Proposed. The **member-status** reference table waits for the owner. |
| `customer_account` | Appendix C | `erp2.cust_hdr`, `erp2.cust_addr` | Proposed. The fixed fan-out join waits. |
| `customer_master` | Appendix C | `erp.cust`, `erp2.cust_hdr` | Proposed. Three precedence rules wait for the owner. |

### 2.5 Fifteen minutes before

After the scripted prep, its check table (end of the `gaia-demo-prep` job output) covers most of this list
per act; the clicks below still confirm the app shows it.

- [ ] Home loads. The headline reads "*N* decisions are waiting".
- [ ] Home → Activity shows the jobs above as *Finished*, none *Failed*.
- [ ] Data quality → Fix what fails shows the ZIP incident.
- [ ] KPIs → Publish shows Active Members published.
- [ ] Mapping → Approve and build shows `order` built.
- [ ] Pipelines → *Sales & Finance* → Test in dev shows "In dev: this version" (2.3 step 11).
- [ ] No masking banner at the top of the page (masking is on).
- [ ] Catalog Explorer open in another tab on `gaia_demo.pos.txn_dtl`.
- [ ] Second engineer window signed in, on **Business rules**.
- [ ] Auditor window signed in, on **Audit**. **Show**: Integrity reads *Passed* (2.3 step 12).
- [ ] The local backup app running in another window.
- [ ] Browser zoom at 110 to 125% so the back row can read it. Notifications off.
- [ ] Optional: a steward window, to show the owner's view.

---

## 3. Timing options

### 45-minute full demo (book 60 with questions)

| Act | Topic | Minutes |
|---|---|---|
| 1 | The problem and Home | 2 |
| 2 | The goal box | 3 |
| 3 | Core discovery | 2 |
| 4 | The review contract and table descriptions | 6 |
| 5 | Glossary and business owners | 3 |
| 6 | Mapping v1.1 and business rules | 8 |
| 7 | Quality | 5 |
| 8 | Pipelines | 5 |
| 9 | KPIs | 4 |
| 10 | Settings and admin | 2 |
| 11 | Audit and governance | 4 |
| 12 | Close | 1 |

### 15-minute executive cut

| Act | What to show | Minutes |
|---|---|---|
| 1 | Home: decisions waiting, nothing changed yet | 2 |
| 2 | Type one goal, show the plan | 3 |
| 4 | Open `DT1`, show the evidence, approve. Show `STATUS` going to the owner. | 3 |
| 9 | Revenue: 70 queries, four definitions. Certify Gross and Net. | 3 |
| 11 | Auditor window: Audit → Approval exceptions (your Act 4 and Act 9 decisions, flagged) → AI calls (fingerprints, no prompt text) → Integrity. Open `STATUS` → **Evidence pack (zip)**. | 3 |
| 12 | Close and pilot | 1 |

### Stretch topics (add when there's time)

| Topic | Act | Minutes |
|---|---|---|
| Drift: edit a column comment in Catalog Explorer, then **Check for outside changes now** | 4 | 3 |
| Grain: `erp2.ord_line` into an order-level target, Gaia proposes the aggregation | 6 | 3 |
| Load into an existing table (**Load an existing table → Import its columns**) | 6 | 2 |
| **Draft from code or notes**: paste a legacy stored procedure, get business rules | 6 | 3 |
| **Write a rule yourself** and **Rule files** import | 7 | 2 |
| Pipeline drift: edit the pipeline in the workspace, then **Restore the approved code** | 8 | 3 |
| Full refresh with **Accept losing history**: the owner (steward window) accepts, an engineer runs it; one person can't do both | 8 | 3 |
| Metric view drift: edit a measure in Databricks, Gaia sends it back for review | 9 | 3 |
| **Add a KPI by hand**, then certify it from another login: its author can't | 9 | 2 |
| Settings **History** and one-click revert | 10 | 2 |
| Team goals and **Focus on this** | 2 | 2 |
| Masking off with a reason and a time limit, the banner, then **Turn masking back on** | 11 | 2 |
| Audit → **Download everything**: every source plus `manifest.json` with sha256 | 11 | 2 |
| A table comment someone else wrote (needs the optional comment in 2.3): **Tables** → `erp.loc` → **Description** card. **Now** and **After publishing** both show the customer's comment: "The table has a comment Gaia didn't write, so Gaia keeps it." Accept the draft; it stays in Gaia. | 4 | 2 |

---

## 4. Audience tailoring

| Audience | Stretch | Trim or skip | Land this point |
|---|---|---|---|
| **Executives** (CDO, CIO, VP Data) | 1, 2, 9, 12 | 3, 7 details, 8 code, 10 | Months of analyst work become days of review. People stay accountable. |
| **Data engineers** | 6, 7, 8 (code, diff, checks, quarantine), stretch topics | 5 | The generated code is plain SQL in your Git, validated and reconciled before anyone approves it. |
| **Business owners and stewards** | 4 (owner questions, sign-off), 5, 9 | 8, 10 | You decide in plain words. You never need Databricks. |
| **Internal audit and compliance** | 4 (history, owner sign-off), 6 (two-person rule), 7 (no AI in runs), 11 and its stretch topics | 2, 6 details, 8 code | Every decision has a named person, a time, a channel and a reason. One person can't approve both halves. An auditor can check it all without seeing a single data value. |
| **Healthcare and insurance (HIPAA)** | 4 (masking), 11 (Data views, masking windows, 6-year retention) | — | Swap "member" for "patient" or "policyholder" in your talk track. Who saw values is logged; masking is on unless someone turns it off with a reason and a time limit. The demo data is synthetic. |

---

## 5. The story in 12 acts

Each act has the same parts: **Goal**, **Clicks**, **Say**, **They see**, **Wow**, **Questions**,
**If it fails**.

---

### Act 1. The problem and the cockpit (2 min)

**Goal.** Set up the problem and show that GAIA starts by proposing, not changing.

**Clicks**
1. Open **Home**.
2. Point at the card at the top (**N things need you**), then **Your way through**, then open **Numbers and activity**.

**Say**
> "Crunchy Fit has three source systems and a second ERP from an acquisition. The column names are
> cryptic, nobody agrees on revenue, and the data has problems nobody has found yet. Last night GAIA read
> all of it. It has drafted a meaning for every column and a rule for every table. Nothing has changed
> in their catalog yet. Every one of these is waiting for a person."

**They see**
- The headline "*N* things need you", with one line and one button for each.
- Under **Numbers and activity**, gauges: **Data health**, **Meanings approved** (0%), **Decisions** with a bar per module, **AI budget
  this month**.
- One tile per module saying where it stands.
- A row like *Review 89 drafts* with one **Review** button that opens the right step.

**Wow.** "0% approved" next to a full set of drafts. The AI did the work; the decision is still theirs.

**Questions**
- *Where does this run?* Inside your own Databricks workspace, as an app and jobs. Data stays there.
  Model calls go only to the serving endpoints you name in Settings → Models and budget.
- *Which model?* Whichever endpoints you approve. GAIA logs every call with tokens and cost.

**If it fails.** Home shows "Gaia hasn't found your tables yet": discovery didn't run. Switch to the local
backup and start job 1 for next time.

---

### Act 2. Say what you want: the goal box (3 min)

**Goal.** Show that people start from an outcome, and GAIA turns it into a plan with owners.

**Clicks**
1. In **What do you want to get done?**, type `/build a clean customer table from @` and pick
   `crm.mbr_mstr` from the list. Type ` and @` and pick `erp.cust`. Press Enter (or **Plan it**).
2. Show **How Gaia read your goal**: **Kind of goal**, **What it covers**, and the line under them that says
   whether the AI, keywords or you decided.
3. Show **The plan**: the steps, who does each, and the button on each open step.
4. Press **Start a mapping project**. The Mapping form opens with the name and sources filled in.
5. Press **Draft the columns with AI**. Show the drafted columns.
6. Don't create it. Say you built the same project yesterday; you'll open it in Act 6.
7. Optional: back on Home, **Save as team goal**, then **Focus on this**.

**Say**
> "Nobody here has to know which screen comes first. You say what you want. @ tags a table, schema,
> KPI or project; slash says what kind of goal it is. GAIA reads it, shows how it understood it, and lays
> out the plan from where things stand today. Each step says who does it. The buttons only take you to
> the right page. Nothing runs from this box."

**They see**
- "Build a clean customer table from crm.mbr_mstr and erp.cust" under **How Gaia read your goal**.
- **The plan · 1 of 2 steps done**, with *Approve column meanings* (Optional, waiting for the stewards)
  and *Describe the table you need · AI drafts*, Ready, for Engineers.
- The Mapping form: "Pre-filled from your goal", then a drafted target and the note
  "Gaia drafted *N* columns. Check each one before you create the project."

**Wow.** A sentence becomes a plan with named owners, and the AI drafts the target table from approved
meanings, which you edit before anything exists.

**Questions**
- *What if the AI reads my goal wrong?* Change **Kind of goal** or remove a tag. The badge says who
  decided. Without the AI, GAIA matches keywords and refuses to guess between close types.
- *Does the model see my data?* For the goal box, only object names and approved business names. Never
  row values.
- *Can a team share goals?* **Save as team goal**. **Focus on this** narrows review lists to the goal's
  tables. A blue line always says how much is hidden.

**If it fails**
- The @ list doesn't open: type the goal in plain words. The fallback box works the same.
  (Admins can set `GAIA_MENTION_INPUT=off` on the app.)
- AI slow on **Draft the columns with AI**: skip it and say "it drafts from approved meanings; we'll
  approve those in a minute."

---

### Act 3. Core discovery: what's in the data (2 min)

**Goal.** Show what GAIA learned about each table: profile, owners, meanings, table names and descriptions.

**Clicks**
1. **Tables**. Pick `gaia_demo.crm.mbr_mstr`.
2. Show **Business owner**, **Catalog owner**, **Rows**, **Profiled**, the **Description** card (an AI
   suggestion, not approved yet: Act 4 approves one), then **Columns**, **Lineage**, **Rules**.
3. **Meanings** → step 2 **Find and describe**: show the last run and **Find and describe tables**.
4. Step 3 **Review meanings**: show the first table-name card (**Members**) and a few column cards.

**Say**
> "For every table GAIA profiles the data, reads lineage and reads how analysts actually query it. From
> that it drafts a plain business meaning for each column, with a confidence and the evidence. It also
> names the table: `mbr_mstr` becomes *Members*, `txn_dtl` becomes *Transaction Details*, and writes a short
> description of it: what one row is, its keys, where it comes from and any known quality problem. Once
> those are approved, every card in the app leads with the business name."

**They see**
- `crm.mbr_mstr`: business owner *Priya Shah, VP Member Experience*, about 2,000 rows.
- Table names: Members, Member Addresses, Transactions, Transaction Details, Locations, Customers.
- Column cards like **Email** · `C_EML · crm.mbr_mstr` · **Sure** · "Personal data: Likely".

**Wow.** `C_EML` becomes *Email*, flagged as personal data, with "aliased as email in 6 queries" as the
evidence. GAIA learns from how people already use the data.

**Questions**
- *How long does discovery take on 5,000 tables?* It runs nightly and in batches. Columns that changed
  are re-described; approved meanings are never overwritten.
- *What does it read?* Catalog metadata, profiles, lineage and query history. Sample values are masked
  before the model sees them.

**If it fails**
- Lineage shows an error: expected on Free Edition (no `system.access` lineage). Say so and move on.
- No meanings: discovery hasn't finished. Use the local backup.

---

### Act 4. The review contract and table descriptions (6 min)

**Goal.** Show how people decide: approve, edit, reject, send to the owner, and the history behind it. Then
approve a table description that becomes the Unity Catalog table comment.

**Clicks**
1. **Meanings → Review meanings**. Press **Approve all *N*** beside **Gaia is sure about …**. Point at
   "Its confidence is 90% or higher", and at **… to check one by one** underneath: GAIA sorted the pile first.
2. Find **Line Order Date** (`DT1 · pos.txn_dtl`). Press **Details**.
3. On **Review item**, walk down: **Proposal**, **Why**, then open **Evidence** for the masked samples.
   Press **Approve**. The next item opens by itself.
4. Open **Home Location** (`HM_LOC_NO · crm.mbr_mstr`) → **Edit and approve**. Change the meaning to
   *Home Club* → **Save and approve**.
5. Open any meaning you disagree with → **Reject** → type a reason → **Reject item**.
6. **To review**. **Filters** → **Waiting for**: *Business owners*. Open **Customer Status** (`STATUS · erp.cust`).
7. Show the 40% confidence, **Waiting for the business owner**, **Business owner** *Elena Ruiz, COO*,
   and the question "What does STATUS on gaia_demo.erp.cust mean, and what do the values A, I, F, P
   stand for?".
8. Open **Ask someone else**. Show **Who decides**, **Reassign** and **Add question**. Close it.
9. Tick **Elena Ruiz, COO agreed outside Gaia**. **Who agreed** is filled in. Pick **How**: *email*. Type
   **Evidence**: *Email from Elena Ruiz, Dec 18*. (Approve stays greyed out until who and evidence are
   filled in.) Then **Edit and approve**: *Customer status: A active, I inactive, F frozen, P pending* →
   **Save and approve**.
10. Open **History** on that item.
11. Open the approved **Home Club** item: show **Change it** and **Retire it**. A rejected or retired item
    shows **Reopen** instead.
12. **Tables** → `gaia_demo.pos.txn_dtl`. On the **Description** card read the **AI suggested description**
    and its confidence. Under **Unity Catalog table comment**, show **Now** "(no comment)" and **After
    publishing** (the draft). Press **Edit** to tighten a word, then **Save and approve** (or just
    **Accept**). The chip turns to "Approved · publishing", then "Approved · in Unity Catalog".

**Say**
> "This is the contract. AI drafts, people approve. Confident drafts can be approved in bulk, and that's
> logged. Anything GAIA isn't sure about goes to the business owner with a question in plain words.
> Look at DT1 and DT2: nobody could guess those from the name. GAIA worked them out from how analysts
> alias them in their queries. And look at STATUS: GAIA doesn't pretend. It says it doesn't know, and asks
> the person who does. If the owner agreed by email, the steward records who, how and where the evidence is,
> and that approval is flagged for audit. Every decision keeps who, when and why, and an edit keeps GAIA's
> original as history. Nothing is final: you can change, retire or reopen anything.
>
> Tables get the same treatment. GAIA drafts a description from names, approved meanings and statistics,
> never the values. A person approves it, and only then does it become the table comment in Unity Catalog."

**They see**
- `DT1` evidence: "aliased as line_order_date in 10 queries", "values are dates from …".
- `STATUS` and `CD2` on `erp.cust` at 40%, sent to the Operations stewards.
- **History**: version 1 proposed by the AI, version 2 approved by you. The sign-off (Elena Ruiz, COO, by
  email, with the evidence) is on the audit record and listed under **Approval exceptions**; Act 11 shows it.
- The table description next to what the Unity Catalog comment is now and what it will be.

**Wow.** The honest "I don't know" on `STATUS`, routed to a named owner with a question, next to the
"aha" on `DT1`.

**Questions**
- *Who can approve what?* Roles in **Settings → Users and roles**: admin, engineer, owner, per table, and a
  read-only auditor. Owners only see items for their tables.
- *Can someone approve their own AI draft in bulk?* Only engineers and admins get bulk approve, only
  above the confidence bar, and every approval is logged.
- *Where does it go?* Approved meanings publish to Unity Catalog as column comments within minutes
  (**Publish to the catalog → Publish now**), and approved table descriptions as the table comment. Show
  `DT1` and the table comment in Catalog Explorer now or at the end of Act 5.
- *We already wrote comments on some tables. Will GAIA overwrite them?* No. On first publish GAIA keeps a
  column or table comment it didn't write; the item stays approved in GAIA and the decision is logged. An
  admin can allow replacing them in **Settings → Review and publishing** (**Replace column comments someone
  else wrote**; for tables, **Replace table comments Gaia didn't write**). Act 5 shows one kept.
- *Does the model see table values for the description?* No: names, meanings, row counts, keys, lineage and
  null and unique ratios. No sample values, no min or max.

**If it fails**
- A button shows an error: read it out. It names what's missing, usually a role.
- The comment isn't in Catalog Explorer yet: publishing runs every 15 minutes and after each approval.
  Press **Publish now** and come back to it.
- The Description card says "No description yet": the last task of **Find and describe tables** didn't
  finish for that table. Press **Regenerate** (a few seconds with the real model) or use another table.

---

### Act 5. Glossary and business owners (3 min)

**Goal.** Show that approvals become a shared vocabulary, owned by named people.

**Clicks**
1. **Definitions → Glossary**. Search *member*. Filter **Show**: *Column meaning*.
2. Show **Add or change a term** and **Import a CSV**. The CSV needs `term` and `definition` columns, and
   can add `synonyms` (separated by `;`) and `owner`. A term already there is replaced. Sample:
   ```csv
   term,definition,synonyms,owner
   Home Club,The club a member joined at and visits most,home location;home gym,Priya Shah
   ```
3. **Settings → Business owners**. Show the domains, their tables, the accountable owner and stewards.
4. Optional: add the **Members** domain live (`gaia_demo.crm.*`, *Priya Shah, VP Member Experience*,
   stewards) → **Save**. Show that waiting decisions move to the new stewards.
5. Switch to Catalog Explorer: `gaia_demo.pos.txn_dtl`. The table comment is the description you approved
   in Act 4, and `DT1` reads "Line Order Date: …".
6. Still in Catalog Explorer, open `gaia_demo.erp.loc`: `LOC_NM` still reads "Store name", the comment the
   customer wrote, even though GAIA's meaning for it is approved (if the bulk approval in Act 4 didn't cover
   it, approve it first). Optional: in GAIA, **Audit**, **Show**: *Changes*, **Action** `publish:*` lists the
   `publish:kept_existing_comment` row.

**Say**
> "Every approval feeds the glossary, so the next table gets described with the business's own words.
> And every domain has one accountable owner, a person, not a department, plus stewards who decide day
> to day. The owner doesn't need a Databricks login."

**They see**
- Terms you just approved (Email, Line Order Date, Home Club) as *Column meaning*.
- The domains table. Tables without a domain are listed under **Tables without a domain**.
- The column comment and the table comment in Catalog Explorer.
- `LOC_NM` keeping its "Store name" comment.

**Wow.** The comments you approved three minutes ago are in Unity Catalog, where every tool and Genie
space sees them, and the one comment the customer wrote is untouched.

**Questions**
- *Can we import our existing glossary?* Yes, **Import a CSV** (`term`, `definition`, optional `synonyms`
  and `owner`). Every import is audited with the definitions it replaced.
- *Why didn't it replace "Store name"?* A comment someone else wrote is kept on first publish. An admin can
  turn on **Replace column comments someone else wrote** in **Settings → Review and publishing**.
- *What if the owner is away?* Stewards can be a group, so work doesn't stop.

**If it fails**
- Glossary empty: no meanings approved yet. Approve two or three in Act 4 first.
- `LOC_NM` shows GAIA's meaning: its meaning wasn't approved in Act 4 (press **Approve** on it), or someone
  turned on **Replace column comments someone else wrote**. Skip step 6.
- The table comment isn't there yet: **Meanings → Publish to the catalog → Publish now**.

---

### Act 6. Mapping v1.1: two ERPs, one customer table (8 min)

**Goal.** Show GAIA proposing how to fill a target table, catching the mistakes that cost weeks, and
producing a signed-off mapping document.

**Clicks**

*Joins and the fan-out catch*
1. **Mapping**. **Project**: `customer_account`. Step 3 **Review mappings and joins**.
2. Open the join `cust_hdr → cust_addr` with **Details**. Show the banner "Gaia fixed this join. It turned
   800 rows into 1,268; now they stay 800." and the reason. Show "Joined on CUST_NO + COMPANY_CODE (a
   composite key)" and the filter `cust_addr.ADDR_TYPE = 'PRI'`. Point out the other fixes it measured.
3. Approve it.

*Two ERPs with precedence*
4. **Project**: `customer_master`. Show the two **Source system** cards (`erp`, `erp2`) and the
   **Row filter** "Leave out test records" (25 of 800 rows).
5. Open **Which system wins for customer_name** with **Review**: "82 of 300 keys found in several systems have
   different customer_name values", and how many differ only in capitals or spaces. **How to choose**: **System of
   record first, others fill gaps**, `erp` then `erp2`. It waits for the business owner. Approve it as
   the owner. Show `region` (237 of 300 differ) and `email` (**First system that has a value**).

*Reference tables*
6. **Project**: `crunchy_customer`. Open the **Reference table** `member-status` with **Review**. Show the
   **Translations** (A → active, I → inactive, F → frozen, P → pending) with **Rows seen**, and **Any
   other code becomes** *unknown*. Say the mapping uses `CODE_MAP('member-status', MBR_STS_CD)`.

*Generated code and reconciliation*
7. **Project**: `crunchy_order`. Step 5 **Approve and build**. Open `order → gaia_demo.curated.order`.
8. Show **Reconciliation ✅**: gross and refund amounts month by month, source vs target, with
   **Duplicates collapsed**. Then "Distinct keys: …" and "Compared 25 sample rows …: all match."
9. Show the generated code.
10. Press **Mapping document, Excel**. Open it.

*Business rules and impact*
11. **Definitions → Business rules** → **Find in query history** → **Find repeated logic**. GAIA
    drafts rules from the two filters analysts keep writing on member status.
12. Or **Write one yourself**: Name *Active member*, Kind **Classification**, Statement *Members with status A or
    F count as active.*, SQL `{status} IN ('A', 'F')`, Input `status` → *Member status* →
    `gaia_demo.crm.mbr_mstr.MBR_STS_CD` → **Propose the rule**.
13. Show the card: two halves, owner approves the statement, engineer approves the SQL. Press **Approve
    the statement**. You're standing in for the owner, so GAIA flags it as an admin decision for the owner.
14. Now press **Approve the SQL** yourself. With **Ask for two people, even for admins** on (Settings → Users and
    roles; turn it on before the demo), GAIA refuses: "You gave the first approval of this business rule (its statement),
    so someone else has to give the second." The refusal is logged. With it off, an admin gives both and the log marks it.
15. Switch to the **second engineer's** window → **Business rules** → open *Active member* → **Approve the
    SQL**. The rule is approved.
16. Back in your window: **Mapping → Review mappings and joins → Add a row filter → Write the SQL
    myself**: `RULE('active-member')` → **Measure and propose**. (A rule can't be used until both halves are in.)
17. On the rule card show **Change this rule**: a change is a new version, needs both approvals again, and
    everything that uses the rule goes back to review.

**Say**
> "Mapping is where projects lose months. GAIA proposes a source and a transform for every target
> column, with a confidence, and it measures every join before anyone approves it. This join would have
> turned 800 customers into 1,268, because most customers have a billing address too. GAIA won't let you
> approve it until you pick a fix, and it suggests the fixes.
>
> The second ERP overlaps the first. 300 customers are in both. GAIA builds one branch per system,
> merges them on the legacy customer number, and where the systems disagree it asks the owner which
> system wins. Code isn't generated until the owner decides.
>
> Before anyone approves code, GAIA reconciles it: amounts month by month, distinct keys, sample rows
> value by value. When duplicates were collapsed it shows how much they added up to, so a difference has
> an explanation. And the mapping document is the source-to-target spec your auditors and business
> sign off, generated from the decisions, never typed by hand.
>
> Business rules take two people: the business approves the words, an engineer approves the SQL. Watch
> what happens when I try to do both."

**They see**
- Fan-out: 800 → 1,268, then 800 after the fix.
- `customer_master`: 1,500 rows from `erp` and 775 from `erp2` after the test filter. The 300 shared
  customers are matched through `LEGACY_CUST_NO`. Result: 1,985 rows.
- `order`: 8,040 source rows, 8,000 in the target (the 40 duplicate transaction IDs collapsed),
  reconciliation within 0.1%.
- An Excel file with one row per target column plus sheets for joins, filters, precedence, aggregation,
  reference tables, business rules and the last validation.

**Wow.** The repeated-rows join GAIA fixed on its own, the reconciliation table matching to the cent with the duplicates
explained, and GAIA refusing to let one person approve both halves of a rule.

**Questions**
- *Can we load into a table we already have?* **Load an existing table → Import its columns**. GAIA
  merges on the business key and never replaces the table.
- *What if a source column changes later?* The next proposal lists what changed and sends the affected
  mappings back for review. The built table stays as it is until new code is approved.
- *Is the code locked to GAIA?* No. It's plain Spark SQL you can read, keep in Git and run without GAIA.
- *Grain mismatch?* If the source is finer than the target (order lines into orders), GAIA stops code
  generation and proposes the aggregation. (Stretch topic.)

**If it fails**
- Proposals not there yet: "Propose mappings" is still running. Show `crunchy_order` (built yesterday)
  and come back.
- The join is still blocked: press **Fix it for me** (engineers and admins).
- Presenting alone: stop at step 14 (the refusal is the point) and skip step 16.
- The real model proposes a different driving table, so there's no fixed-join banner: open the
  `customer_account` **Aggregation** card instead. It says the same thing: "1,268 cust_addr rows roll
  up to 800 customer_account rows".

---

### Act 7. Quality: rules people agree with, checked every day (5 min)

**Goal.** Show drafted rules with dry runs, a reviewer rejecting a bad one, checks with no AI, and an
incident.

**Clicks**
1. **Data quality → Review rules**. Show a card: the rule in plain words, its kind, severity, and
   "Passes on today's data" or how many rows would fail.
2. Show the `pos.txn_hdr` rules and their dry-run failures: duplicates, future dates, negative amounts,
   refunds over the amount, orphan locations, ship before order.
3. Approve "Each Transaction ID appears once." Point at "Would fail 0.5% of rows today (40 of 8,040)".
4. **Reject** "Customer Code is one of the 3 values seen today." (`CD2 · erp.cust`) with the reason
   *We don't know what CD2 means yet; the owner hasn't answered.* The real model's wording may differ: pick
   any rule that only restates today's values.
5. **Approve all *N***.
6. Step 3 **Run checks** → **Run approved rules**. (Results for the other tables are already there.)
7. Step 4 **Fix what fails**: scores, failing rules, then the incident
   *"Open · crm.mbr_addr: Blanks in ZIP Code jumped from 1% to 20%"*. Expand it: **Likely cause**,
   **Suggested action**. Press **Acknowledge**, then **Assign** to a steward.
8. Expand **Rule files: export, import, DQX** → **Download as DQX checks**.

**Say**
> "GAIA drafts rules and test-runs every one on today's data, so you see the impact before you approve.
> A rule that fails a lot is either a data problem or a wrong rule. The 40 duplicate transactions are a
> real problem. Approve. This one about CD2 just describes today's data, and we don't even know what CD2
> means. Reject, with a reason, and it's logged.
>
> Approved rules run every day as plain code. No AI in the run. When something jumps, like blank ZIP codes
> going from 1% to 20% overnight, GAIA opens an incident and sends it to the table's owner. And if you
> already use Databricks Labs DQX, take the rules with you."

**They see**
- Dry runs on the planted problems (expect at least 8 of the 10 caught; the bar is 8):
  10 null member IDs, 40 duplicate transaction IDs, 40 future order dates, 80 ship-before-order, 20
  invalid state codes, 40 negative amounts, 28 refunds over the amount, 80 orphan locations, 20 short
  ZIPs, and `erp.loc` failing freshness 100% (no load in 10 days).
- Freshness on `erp.loc` flagged for failing over 20%. Here the data is the problem: approve it.
- The ZIP incident with cause and action.

**Wow.** The anomaly the audience didn't know about, explained in one sentence, with "no AI calls" in the
daily run.

**Questions**
- *Can we write our own rules?* **Write a rule yourself**; it goes to review like the others. Or import
  a YAML file.
- *Does the AI decide whether data is bad?* No. The AI drafts the rule. People approve it. The run is
  deterministic.
- *Where do results go?* Scores and results are tables in GAIA's schema, and the trend shows on Home.

**If it fails**
- **Run approved rules** is slow: the results from the pre-runs are already on step 4. Show those.
- No incident: the anomaly needs three runs before the change, then one after. Show it on the local
  backup.

---

### Act 8. Pipelines: from approved mappings to production (5 min)

**Goal.** Show pipeline code generated from approved work, reviewed like any change, and released with
an approval.

> **Check first.** 2.3 step 11 (**Deploy to dev and run**) must have finished. Deploying pipelines on
> Databricks was fixed only recently, so rehearse this act on your demo workspace. If step 11 failed, show
> steps 1 to 6 only and describe the rest.

**Clicks**
1. **Pipelines**. Pick *Sales & Finance*.
2. Step 1 **Draft pipelines**: **Where the data comes from**: `pos.txn_hdr` and `erp.loc` read from Unity
   Catalog.
3. Pick *Landing*: the partner file drop loads through Auto Loader; `class_bookings` is flagged: "Expected
   landing table gaia_demo.landing.class_bookings doesn't exist yet".
4. Back to *Sales & Finance*. Step 2 **Review code**: tabs **What changed**, **Code**
   (**Download the bundle (.zip)**), **Checks**, **Schedule and cost**.
5. On **Checks**: each check's action, by default rows kept aside in a quarantine table.
6. On **Schedule and cost**: daily at 05:00 and the $300 monthly cost alert.
7. Step 3 **Test in dev**: the validation report and "In dev: this version".
8. Step 4 **Release** → note → **Approve and deploy to prod** (or **Approve and open the pull
   request** in Git mode). Say why you can: a second engineer account approved the code in prep, and the
   engineer who approved the code can't also promote it. (After the scripted prep that account is the
   stand-in `demo-prep-engineer@gaia.demo`; Act 11 lists that approval as *Approved by a demo-prep
   stand-in*. Say so if asked.)
9. Step 5 **Run and watch**: runs, rows loaded, kept aside and dropped, cost, incidents.

**Say**
> "Pipelines don't start from a blank editor. GAIA turns the approved mappings into Lakeflow declarative
> pipelines, one per subject area, and every approved quality rule becomes a check on every load. Rows that
> break a rule are kept aside, not silently dropped. You review the code and the diff like any pull
> request. A breaking change, like a removed column or a new key, needs the business owner first.
> Promotion is an approval too, by a second person if you ask for two people: then whoever approved the code can't promote it. With Git,
> GAIA opens the pull request with the approvals and test results in it, and your CI/CD releases it."

**They see**
- Generated SQL files and a diff.
- Checks such as `order_id_present`, `order_date_present`, `gross_amount_present` (quarantine) and
  `business_key_unique` (warn).
- The deployments table filling in after the promotion.

**Wow.** The data team's backlog item "build the order pipeline" becomes a code review.

**Questions**
- *Who can deploy?* The app approves; the `gaia-pipe-act` job carries it out as the person who asked.
  **Approved actions** lists each one and its result. The engineer who approved the code can't promote it.
- *We're a one-engineer team.* An admin turns off **A second engineer promotes to production** in
  **Settings → Modules → Pipelines**. Each self-promotion is then listed under **Approval exceptions**.
- *What if someone edits the pipeline by hand?* **Check deployed pipeline code** finds it. You choose
  **Restore the approved code** or **Keep the edit**. (Stretch topic.)
- *Cost?* Alerts at 80% and 100% of the monthly cap. GAIA never stops a pipeline over cost.

**If it fails**
- Promotion still running: **Refresh** in a minute. Move to Act 9 and come back to **Run and watch**.
- "You approved this code, so another engineer or admin has to promote it.": you approved the code in a
  manual prep (the scripted prep never does this as you). Promote from the second engineer's window, or say "that's the control working" and move on.
- **Approve and deploy to prod** is greyed out: this version hasn't run in dev (2.3 step 11).
- Nothing drafted: `crunchy_order`'s code isn't approved yet, or **Draft pipelines** didn't run.

---

### Act 9. KPIs: one agreed definition (4 min)

**Goal.** Show GAIA finding conflicting definitions, the owner certifying, and a published metric view.

**Clicks**
1. **KPIs → Choose versions**. Read the **Revenue** summary aloud.
2. In **Certify which versions**, pick **v1** and **v2**. Name them *Gross revenue* and *Net revenue*.
   Definition for v2: *Transaction amount minus refunds, by order date.* → **Certify**. Certifying is the
   owner's call; as an admin you stand in, and GAIA flags it as an admin decision for the owner (Act 11).
3. Show **Active Members**: 15 uses count status A only, 8 count A or F. Link it to the *Active member*
   business rule from Act 6. Say it's the owner's call. (Active Members v1 was certified yesterday.)
4. Show **Not a KPI** and **Turned down**.
5. Step 3 **KPI library**: certified KPIs, **Edit**, **Add a KPI by hand**. A KPI added by hand has to be
   certified by someone other than its author.
6. Step 4 **Publish**: **Published** (Active Members, already there) and **Waiting to publish** (Revenue).
   Press **Publish now**.
7. In Databricks, open the metric view `gaia_demo.metrics.txn_hdr_metrics` (or the schema set in
   Settings → Modules → Mapping).

**Say**
> "Seventy queries call something revenue. Thirty sum the amount by order date. Twenty take off refunds.
> Twelve take off tax. Eight date it by invoice. All of them end up on someone's slide. GAIA finds them,
> explains the difference in one sentence, and the CFO's team decides. Here they keep two: Gross and Net,
> clearly named. GAIA publishes them as a Databricks metric view, so every dashboard and Genie space uses
> the same definition."

**They see**
- "30 of 70 uses take SUM(Amount) by Order Date. 20 subtract Refund Amount; 12 subtract Tax Amount; 8
  date it by Invoice Date instead of Order Date."
- "Gaia recommends v1".
- The metric view with `gross_revenue` and `net_revenue` measures; its value matches the certified SQL.

**Wow.** The four revenue numbers the company has been arguing about, side by side with who uses each.

**Questions**
- *Power BI and Tableau?* KPI discovery also reads AI/BI dashboards, Power BI and Tableau when turned on
  in **Settings → Modules → Mapping**.
- *What if someone edits the metric view in Databricks?* GAIA flags it and sends it back for review.
- *What if it's not really a KPI?* **Not a KPI**, with a reason. **Turned down** lists them to reopen.
- *Can someone write a KPI and certify it themselves?* No. GAIA refuses the author and logs the attempt.

**If it fails**
- No KPIs found: query history is hidden from GAIA or redacted. On Free Edition, check **Settings →
  Advanced → Reading data → Query history table** is `gaia_demo.raw.query_history`.
- Listed under **Couldn't publish**: the step says why in one sentence. Approve **Gaia's fix**, or press
  **Fix it for me**. Show Active
  Members, published yesterday.

---

### Act 10. Settings and admin (2 min)

**Goal.** Show that the whole product is run from one screen, with no redeploys.

**Clicks**
1. **Settings**. Walk the tabs: **Scope** (preview of tables coming in and dropping out), **Review &
   publishing** (confidence thresholds, **Replace column comments someone else wrote**, **Table
   descriptions**), **AI models** (**Test connection**, budget per run and per month), **Privacy & audit**
   (**Send sample values to the model**; the **Masking** card, a stretch topic in Act 11), **Pipelines** (**A second
   engineer promotes to production**), **People & roles** (admin, engineer, owner, auditor), **Modules**,
   **Grants** (**Download grant script**), **History**.
2. On **Modules**, show **Install** / **Remove** for each module.
3. On **History**, show a version, what it changed, and the revert button.

**Say**
> "Admins set everything here: what GAIA reads, which model endpoints it may call, the AI budget, privacy,
> who can approve what, and which modules are installed. Every change is a new version with a note, jobs
> pick it up on their next run, and any version can be reverted in one click. GAIA never runs grants
> itself. It writes the script, and your admin runs it."

**They see.** Dropdowns filled from the workspace (endpoints, catalogs, groups), the grant script, and
the settings history.

**Wow.** Turning a module on or off and changing the model endpoint, with no redeploy.

**Questions**
- *Can we use our own model endpoint?* Yes. Pick it in **AI models**. **Test connection** checks it.
- *Can we start with just Core?* Yes. Modules install in order: Core, then Mapping, Quality, Pipelines
  (needs Mapping) and KPIs.

**If it fails.** "Only Gaia admins see settings": you're signed in without the admin role. Show the local
backup as `gaia-admin@insightglobal.example`.

---

### Act 11. Audit and governance (4 min)

**Goal.** Show that an auditor can answer who did what, who saw what, what the AI was given, and whether the
log is intact, without seeing a single data value. Aim it at internal audit and HIPAA buyers.

**Clicks**
1. Switch to the **auditor** window. Point at the `auditor` pill and "Auditor: read only. Nothing can be
   changed from this account." The menu has only **Audit**, **Review item** and **Help**. The page says
   "Times are UTC. The audit log never shows data values."
2. **Show**: *Approval exceptions*. Your decisions from this demo are there: *Recorded for someone else*
   (`STATUS`, Elena Ruiz by email, with the evidence you typed), *Admin decided for the owner* (the rule
   statement, the Revenue certification) and *Refused: same person for both approvals* (Act 6). After the
   scripted prep, the prep's own rows are there too: the Active Members certification and owner-routed rule
   approvals (*Admin decided for the owner*, by `demo-prep-admin@gaia.demo`) and the Sales & Finance code
   approval (*Approved by a demo-prep stand-in*). On *Changes* they show channel *job* and auth *Demo prep
   stand-in (unverified)*, with reasons starting "Demo prep (DEMO_SCRIPT".
3. **Show**: *Refusals*: the refused SQL approval from Act 6, with who tried and what was required.
4. **Show**: *Changes*. Type your name in **Person**. Each row: who, when, channel (app, command line, job),
   item, action, reason, before and after with values withheld. Press **Download CSV**, then **Show**:
   *Exports*: the download you just made is listed with its sha256.
5. **Show**: *AI calls*: who asked, the prompt template, which tables and columns went in, how many sample
   values, which columns were masked, and fingerprints of the prompt and answer. No prompt text.
6. Back on *Changes*, **Open an item**: pick the `STATUS` column meaning → **Open**. It reads "Read only:
   auditors can't change items." Show "Drafted by AI call …" and expand **What the AI was sent**. Press
   **Evidence pack (zip)**.
7. **Show**: *Integrity*: **Last check** *Passed*, **Seals**, **Last seal hash**, **Legal hold** *Off*,
   **Masking** *On*, then **Daily archive** and **Masking windows**.

**Say**
> "This is the auditor's login. It can read everything and change nothing, and it never sees a data value,
> not even here. Every decision you watched today is a row: who, when, through which channel, and why. When
> the steward recorded the owner's email sign-off, GAIA kept who agreed, how and where the evidence is. When
> I stood in for an owner as an admin, it's flagged. And when I tried to approve both halves of a rule, it
> refused me and wrote that down too.
>
> Every AI call is logged as a manifest: which tables and columns, how many sample values, what was masked,
> and a fingerprint of the prompt. Never the prompt itself, so the log can't leak what the model saw.
> Viewing data is logged, and so is every download, including this one, with a fingerprint of the file.
>
> The log is append-only. Every row carries a hash, and a nightly job chains them into seals and checks
> nothing was changed or deleted. A copy is archived every day with its own fingerprints. History is kept
> six years, and a legal hold stops anything being deleted. For one item, the evidence pack is the whole
> story in one zip, with a manifest you can check later."

**They see**
- Your own actions from Acts 4, 6 and 9, flagged, within minutes of doing them.
- Fingerprints instead of prompt text, and "values withheld" instead of data.
- The evidence pack: versions, events, AI calls, platform writes, who viewed or exported the item, each
  row's hash and the seal covering it, and `manifest.json`.

**Wow.** The refused attempt from five minutes ago, visible to an auditor who can't see one member's data.

**Questions**
- *Is the log tamper-proof?* Tamper-evident. The evidence tables refuse updates and deletes, every row is
  hashed, and the nightly check (05:30 UTC) re-hashes rows, checks the seal chain and reads the table
  history for anything but appends. A finding stays open until an admin accepts it with a reason, and nothing
  new is sealed until then. The daily archive (06:30 UTC) writes the sealed rows to files with chained
  manifests; **Check files** under Integrity re-checks a day against its manifest and seal.
- *Where does the archive live?* By default in a volume in the same workspace. Point `audit.archive_path`
  somewhere else for a copy outside it. The audit tables can also live in their own schema, owned by an
  admin group. Say this plainly.
- *Who saw a member's data?* **Data views**: person, item, columns, masked or not, and whether masking was
  off at the time. GAIA reads data as its own service principal, so Databricks' own logs show the app;
  GAIA's log names the person.
- *Can masking be turned off?* Only by an admin, with a reason and a time limit (**Settings → Privacy**). Every page shows a banner until it turns back on, by hand or at the time limit, and
  every window is listed under **Is the log intact?**. (Stretch topic.)
- *Can an admin make themselves an auditor, or approve their own work?* No. An admin can't grant themselves
  a role, an auditor can't hold any other role, and the same person can't give both halves of a rule, a
  breaking pipeline change or a full refresh. Promotion needs a second engineer unless an admin turns that
  off, and then every self-promotion is flagged.
- *Can we pull it into our GRC tool or SIEM?* **Download CSV** or **JSON** on every view. For everything:
  **Download everything**, every source as files plus `manifest.json` with each file's sha256. It is
  logged like any export. GAIA's own app logs are in a table for your SIEM.
- *Retention?* Six years for audit, AI-call, run and settings history. **Legal hold** in **Settings →
  Advanced → Audit and logs** keeps everything.
- *Is GAIA's own schema PHI?* Treat it as such: it holds masked samples and query text. The grant script
  limits reads to GAIA, the audit admin group and named data viewers. Auditors get no direct table access;
  they read through the app, which withholds values and logs the view.
- *Anything not covered yet?* Quarantine tables from pipelines can be read by anyone who can read the
  pipeline's schema. Keep that schema tight.

**If it fails**
- No auditor login: show **Audit** in your own window (admins see it too) and say what the auditor sees.
- **Approval exceptions** or **Changes** empty: the filter is in UTC days. Late in the day in the Americas,
  set **From (UTC)** to yesterday, or press **Clear filters**.
- **Is the log intact?** says *Not yet* or **Seals** is 0: the nightly jobs haven't run since the reset (2.3
  step 12). Say it runs every night and seals rows once they are 6 hours old.
- "Couldn't record this view, so nothing is shown.": GAIA couldn't write the access log row, so it shows
  nothing. That's deliberate. Switch to the local backup.
- **Evidence pack (zip)** is slow: it builds on click. Talk through the list above while it runs.

---

### Act 12. Close (1 min)

**Say**
> "What you saw: GAIA read the data, drafted meanings, descriptions, rules, mappings, pipelines and KPI
> definitions, and your people made every decision, with the evidence in front of them. Your auditors can
> check every one of those decisions without seeing your data. It runs in your Databricks
> workspace, uses your model endpoints, and leaves plain SQL and standard Databricks objects behind.
>
> For a pilot we'd pick one domain, say members or claims, put 20 to 50 tables in scope, and in a few
> weeks you'd have approved meanings in Unity Catalog, quality checks running daily, one mapped and
> reconciled target, and your top KPIs certified. We measure it against how long the same work takes
> today."

**Next steps to propose**
1. Pick the pilot domain and its accountable owner.
2. Workspace prerequisites: grants (from **Settings → Grants**), model endpoints, query history access, and
   who holds the admin and auditor roles.
3. Install (about a day), then a weekly review rhythm with the stewards.
4. Agree success measures: share of columns approved, rules running, time to a reconciled target, KPIs
   certified.

---

## Appendix A: cheat sheet

**Click path**

| Act | Screen → step | Press |
|---|---|---|
| 1 | Home | (point) the first **Review** button |
| 2 | Home goal box | `/build … @crm.mbr_mstr … @erp.cust` → **Plan it** → **Start a mapping project** → **Draft the columns with AI** |
| 3 | Tables → `crm.mbr_mstr`; Meanings → Find and describe | — |
| 4 | Meanings → Review meanings; Tables → `pos.txn_dtl` | **Approve all *N*** → `DT1` **Details** → **Approve** → `HM_LOC_NO` **Edit and approve** → **Reject** → To review, *Business owners* → `STATUS` → **Ask someone else** → "agreed outside Gaia" (**How**: email, **Evidence**) → **Edit and approve** → **History** → Description card → **Accept** |
| 5 | Glossary; Settings → Business owners; Catalog Explorer | **Import a CSV** (show) → **Save** → `txn_dtl` table comment, `DT1`, `erp.loc.LOC_NM` kept |
| 6 | Mapping: `customer_account` → `customer_master` → `crunchy_customer` → `crunchy_order`; Business rules | the join Gaia fixed → **Approve** → approve precedence → **Prepare the mapping document** → **Download Excel** → **Find repeated logic** / **Propose the rule** → **Approve the statement** → **Approve the SQL** (refused) → second engineer: **Approve the SQL** → **Add a row filter** |
| 7 | Data quality → Review rules → Run checks → Fix what fails | **Approve** / **Reject** → **Run approved rules** → **Acknowledge** → **Assign** → **Download as DQX checks** |
| 8 | Pipelines → *Sales & Finance* | tabs → **Approve and deploy to prod** (code approved by the second engineer) → Run and watch |
| 9 | KPIs → Choose versions → Publish | v1 + v2 → **Certify** → **Publish now** |
| 10 | Settings | **Test connection**, **Download grant script**, History |
| 11 | Auditor window: Audit | **Show**: Approval exceptions → Refusals → Changes (**Download CSV**) → Exports → AI calls → **Open an item** `STATUS` → **Evidence pack (zip)** → Integrity |

**Key numbers**

| Fact | Number |
|---|---|
| Tables in scope (crm, pos, erp) / with erp2 | 6 / 10 |
| Members · customers (ERP) · customers (ERP2) | 2,000 · 1,500 · 800 (US01 500, CA01 300) |
| Transactions · after duplicates collapse | 8,040 · 8,000 |
| Planted quality issues · acceptance bar | 10 · at least 8 caught |
| Duplicate transaction IDs · future order dates · negative amounts | 40 · 40 · 40 |
| Refunds over amount · ship before order · orphan locations (901–905) | 28 · 80 · 80 |
| Invalid states · short ZIPs · null member IDs | 20 · 20 · 10 |
| ZIP blanks before → after the anomaly | 1% → 20% |
| Fan-out join | 800 → 1,268; fixed back to 800 |
| ERP2 test customers filtered | 25 of 800 |
| Customers in both ERPs (crosswalk) · name conflicts · region conflicts | 300 · 82 · 237 |
| `customer_master` rows | 1,985 (1,500 from ERP, 775 from ERP2, shared customers merged) |
| `customer` rows (members with an ID) | 1,990 of 2,000 |
| Revenue queries: gross · net · ex-tax · by invoice | 30 · 20 · 12 · 8 (70) |
| Active members queries: A only · A or F | 15 · 8 (23) |
| Bulk approve threshold | 90% confidence |
| Reconciliation tolerance | 0.1% |
| Pipeline schedule · cost alert | daily 05:00 · $300/month |
| Audit check · daily archive · seal lag | 05:30 UTC · 06:30 UTC · rows older than 6 hours |
| Audit history kept | 6 years (2,190 days) |
| Masking off, longest window | 24 hours by default (an admin can raise it to 168) |

**Demo objects**: `gaia_demo.crm.mbr_mstr`, `crm.mbr_addr`, `pos.txn_hdr`, `pos.txn_dtl`, `erp.loc`,
`erp.cust`, `erp2.cust_hdr`, `erp2.cust_addr`, `erp2.ord_line`; targets in `gaia_demo.curated`; metric
views in `gaia_demo.metrics`; reference table `member-status`; business rule `active-member`.

---

## Appendix B: reset between demos

**Full reset** (clean slate, 20 to 30 minutes on Free Edition, then section 2.3 again):

```bash
make demo-reset-dev WAREHOUSE_ID=<warehouse id> CONFIRM=reset-demo
make demo-prep-dev WAREHOUSE_ID=<warehouse id> GAIA_STATE=<catalog.schema> CONFIRM=prep-demo [ENGINEER=...] [AUDITOR=...]
```

or both in one: add `PREP=1` to the reset. The prep only follows a full reset; it doesn't do a quick reset.

It removes GAIA's schema (review history, approvals, the audit log, roles and settings changed in the app),
the demo catalog and every GAIA job, and installs both again. `platforms/databricks/config/gaia.yaml` is kept.
Dev and demo workspaces only: it refuses without `CONFIRM=reset-demo`, drops the demo catalog only when it
carries the demo marker, and refuses while a legal hold is on or when the audit tables live in a separate
audit schema. Afterwards grant the second engineer and auditor roles again (2.2 step 4), or let the prep do it.

**From the app** (D-195): **Settings → Demo → Reset the demo**, then type `reset demo`. It clears Gaia's work and
what Gaia made in Databricks and loads fresh demo data, without reinstalling. Afterwards finish **Get started** on
Home and run the prep again. It needs the `gaia-demo-reset` job (`make demo-reset-button`, once per upgrade).

**Quick reset** (same day, second audience): instead of a full reset, **Reopen** the items you decided on
stage (open each → **Reopen**), **Retire** the Gross and Net revenue KPIs and **Reopen** the Revenue
candidate under **Turned down** or **Retired or removed**. **Retire** the *Active member* rule and the row
filter that uses it: proposing the rule again on stage starts a fresh version that needs both approvals.
Retire, then **Reopen**, the `txn_dtl` table description (retiring clears the table comment Gaia wrote). This keeps the pre-run jobs. The pipeline stays promoted, so
for Act 8 show the deployments table and **Run and watch**, or do a full reset. It leaves extra audit rows,
which can't be deleted anyway (the log is append-only) and make Act 11 richer. If masking was turned off,
turn it back on. If anything looks odd, do the full reset.

To undo the ZIP anomaly without a reset, reload the demo:
`databricks bundle run gaia_demo_load -t dev --params confirm=load-demo-data` (from
`platforms/databricks/demo`).

---

## Appendix C: target files to paste

Paste into **Mapping → New mapping project → Paste or upload YAML**, then **Load into the builder**. The same
files are in the repository as `demo/targets/customer_account.yaml` and `demo/targets/customer_master.yaml`
(the scripted prep uses them; a test keeps them equal to the blocks below).

`customer_account` (sources `gaia_demo.erp2.cust_hdr`, `gaia_demo.erp2.cust_addr`; shows the fan-out
catch):

```yaml
target: customer_account
description: One row per ERP2 customer account, with its main address.
grain: one row per company and customer number
columns:
  - {name: company_code, type: string, required: true, business_key: true, description: "Company code"}
  - {name: customer_no, type: string, required: true, business_key: true, description: "Customer number"}
  - {name: customer_name, type: string, description: "Customer name"}
  - {name: email, type: string, description: "Customer email address"}
  - {name: region, type: string, description: "Sales region"}
  - {name: city, type: string, description: "City of the customer's address"}
```

`customer_master` (sources `gaia_demo.erp.cust`, `gaia_demo.erp2.cust_hdr`; shows the union, crosswalk
and precedence):

```yaml
target: customer_master
description: One row per customer across both ERPs.
key_collision: crosswalk
columns:
  - {name: customer_key, type: string, required: true, business_key: true, description: "Customer number"}
  - {name: customer_name, type: string, description: "Customer name"}
  - {name: region, type: string, description: "Sales region"}
  - {name: email, type: string, description: "Customer email address"}
```

`crunchy_customer` and `crunchy_order` use `demo/targets/customer.yaml` and `demo/targets/order.yaml`.

---

## Appendix D: local backup

The same app on your laptop: SQLite state, local Spark, and a stand-in model with canned answers. Good
for rehearsal and as a fallback. Buttons that start jobs only record the request; run the matching
command below, then press **Refresh**. Pipelines jobs have no command here, so use screenshots for Act 8.

```bash
make venv && make demo-data          # once
G="gaia --config demo/gaia.local.yaml --data-dir demo/data --state .gaia/state.db"
$G setup && $G discover && $G profile && $G infer
$G setup quality && $G dq-draft
$G setup mapping && $G setup semantics && $G kpi-discover && $G setup pipelines
$G app                               # http://localhost:8501
```

- Pick who you are in the sidebar under **Local demo: act as** (**Principal**):
  `gaia-admin@insightglobal.example` (admin), `data-engineers@crunchyfit.example` (engineer, your "second
  engineer") or a stewards group (owner). This picker is for local demos only, and every row it writes is
  marked `local_unverified`.
- For Act 11, as the admin grant `auditor` (**Tables** `*`) to a new name such as
  `auditor@crunchyfit.example` in **Settings → Users and roles**, then pick it in **Principal**.
- Audit locally: `$G audit-verify` checks and seals (rows younger than 6 hours aren't sealed, so a fresh
  setup shows few or no seals), `$G audit archive --as gaia-admin@insightglobal.example` runs the daily
  archive, and `$G audit export --out .gaia/audit_export --as gaia-admin@insightglobal.example` writes every
  source plus `manifest.json` (the stretch topic in Act 11).
- The local scope covers crm, pos and erp. For Act 6's two-ERP story, add `gaia_demo.erp2.*` in
  **Settings → Tables**, then run `$G discover && $G profile && $G infer` again.
- Job buttons and their commands: **Find and describe tables** → `discover`, `profile`, `infer`;
  **Draft quality rules** → `dq-draft`; **Run approved rules** → `dq-run` then `dq-monitor`; **Propose
  mappings** → `map-propose`; **Generate code** → `map-codegen`; **Find KPIs** → `kpi-discover`;
  **Publish approved items** → `publish`; **Check for outside changes** → `drift`.
- Planting the ZIP anomaly locally (after three `dq-run` runs):
  ```bash
  PYTHONPATH=src python -c "from pathlib import Path; from gaia.demo.generator import set_zip_blank_rate; set_zip_blank_rate(Path('demo/data'), 0.20)"
  $G dq-run && $G dq-monitor
  ```
- Scripted prep locally: `make demo-prep-local` marks the local state dev (`gaia demo-mark-dev --confirm
  mark-dev`), then runs `gaia demo-prep --confirm prep-demo --as gaia-admin@insightglobal.example`: the same
  steps as 2.3, with jobs run in the terminal. It adds `gaia_demo.erp2.*` to scope as an audited settings
  change. Run it after every module is set up (the commands above).
- The stand-in model's wording is plainer than the real model's (table summaries read "Member records
  from …"). Say so if anyone asks.
- `make demo-local` runs the whole story end to end in a few minutes and prints every key number above.
  Use it to check the data before a demo.
