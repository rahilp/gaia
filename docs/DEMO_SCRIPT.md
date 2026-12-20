# GAIA customer demo script

A live demo of every GAIA feature, told as one story. **AI drafts, people approve.**

The story: *Crunchy Fit*, a fitness chain, wants a clean customer table, trusted KPIs and pipelines it can
audit. Its data is typical: cryptic column names, two ERPs that overlap, bad rows nobody has found yet, and
four different definitions of "revenue". GAIA works through it in the order a real engagement goes:
**Core → Mapping → Quality → Pipelines → KPIs**, then settings and trust.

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
   runs the grants and starts the app. 20 to 30 minutes on Free Edition.
3. **Open the app as an admin.** Check the sidebar shows your name and the `admin` pill.
4. **Settings → Scope**: confirm the four `gaia_demo` patterns. **Settings → Grants → Download grant
   script** and run it if the scope changed. **Settings → AI models → Test connection** must pass.
5. **Settings → Pipelines**: set **Dev tables go to** and **Production tables go to** (for example
   `gaia_demo.curated` and `gaia_demo.curated_prod`). For **How code reaches production**, *No Git: Gaia
   deploys after approval* is simplest for a demo. Pick a pull request mode only if a demo Git repository
   is set up.
6. **Settings → Business owners**: check the three domains. Leave the **Members** domain out if you want
   to add it live in Act 5.

### 2.3 Jobs to run in advance

Each job takes a few minutes on serverless (longer on Free Edition), so run these before the audience
arrives. Start them from **Run → Run now** unless noted. Wait for each to show *Finished* on Home →
Activity.

| # | What | Where | Why |
|---|---|---|---|
| 1 | **Find and describe tables** | Run | Profiles every table and drafts all column meanings and table names. Leave them **unapproved**: Act 4 approves them live. |
| 2 | **Draft quality rules** | Run | Drafts the rules with a dry run each. |
| 3 | Approve the quality rules for `crm.mbr_addr`, `crm.mbr_mstr` and `erp.loc` | Review queue → **What to review**: Quality rules → **Find a table**: `mbr_addr` → **Approve all *N* confident quality rules**, then approve the rest of that table by hand. Repeat for `mbr_mstr` and `erp.loc`. | Leaves the `pos.*` and `erp.cust` rules for Act 7. |
| 4 | **Run approved rules** three times | Data quality → Run checks | Builds the baseline the anomaly check needs (three runs minimum). |
| 5 | Plant the ZIP anomaly, then **Run approved rules** once more | SQL editor, then Data quality | Opens the incident "Blanks in ZIP Code jumped from 1% to 20%". SQL below. |
| 6 | **Find KPIs** | Run | Finds the two KPIs and their versions. |
| 7 | Certify **Active Members** v1 only | KPI library → Choose official versions → **Certify** | A metric view is already published when you reach Act 9. Leave **Revenue** for live. |
| 8 | Create and build the `crunchy_order` project | Mapping (see 2.4) | A built table with its reconciliation and mapping document, ready to show. |
| 9 | Create `customer_account`, `customer_master` and `crunchy_customer` and let them propose | Mapping (see 2.4) | The fan-out join, the union with precedence and the reference table wait for live decisions. |
| 10 | **Draft pipelines** | Run, after step 8's code is approved | The *Sales & Finance* and *Landing* pipelines appear. |
| 11 | Approve the *Sales & Finance* code, then **Deploy to dev and run** | Pipelines → Review code and checks → **Approve code**; Test in dev | So Act 8 can promote to production live. Leave the *Landing* pipeline unapproved. |

Planting the ZIP anomaly (dev demo catalog only; it carries the GAIA demo marker):

```sql
UPDATE gaia_demo.crm.mbr_addr
SET ZIP5 = NULL
WHERE ZIP5 IS NOT NULL AND pmod(hash(MBR_ID), 100) < 19;   -- 1% blank becomes about 20%
```

### 2.4 Mapping projects to prepare

Create each one with **Mapping → Describe the target → New mapping project**. Use the **Paste or upload
YAML** tab for the YAML in Appendix C, then **Load into the builder** and **Create project and propose
mappings**.

| Project | Target | Sources | Leave it at |
|---|---|---|---|
| `crunchy_order` | `demo/targets/order.yaml` | `pos.txn_hdr`, `erp.loc` | Fully built: approve mappings and join, **Generate code**, approve the generated code. |
| `crunchy_customer` | `demo/targets/customer.yaml` | `crm.mbr_mstr`, `crm.mbr_addr`, `erp.cust` | Proposed. The **member-status** reference table waits for the owner. |
| `customer_account` | Appendix C | `erp2.cust_hdr`, `erp2.cust_addr` | Proposed. The fan-out join waits. |
| `customer_master` | Appendix C | `erp.cust`, `erp2.cust_hdr` | Proposed. Three precedence rules wait for the owner. |

### 2.5 Fifteen minutes before

- [ ] Home loads. The headline reads "*N* decisions are waiting".
- [ ] Home → Activity shows the jobs above as *Finished*, none *Failed*.
- [ ] Data quality → Fix what fails shows the ZIP incident.
- [ ] KPI library → Publish shows Active Members published.
- [ ] Mapping → Approve and build shows `order` built.
- [ ] Catalog Explorer open in a second tab on `gaia_demo.pos.txn_dtl`.
- [ ] The local backup app running in a third window.
- [ ] Browser zoom at 110 to 125% so the back row can read it. Notifications off.
- [ ] Optional: a second browser profile signed in as a steward, to show the owner's view.

---

## 3. Timing options

### 45-minute full demo (book 60 with questions)

| Act | Topic | Minutes |
|---|---|---|
| 1 | The problem and Home | 3 |
| 2 | The goal box | 4 |
| 3 | Core discovery | 3 |
| 4 | The review contract | 5 |
| 5 | Glossary and business owners | 3 |
| 6 | Mapping v1.1 and business rules | 8 |
| 7 | Quality | 5 |
| 8 | Pipelines | 5 |
| 9 | KPIs | 4 |
| 10 | Settings and admin | 2 |
| 11 | Trust and audit | 2 |
| 12 | Close | 1 |

### 15-minute executive cut

| Act | What to show | Minutes |
|---|---|---|
| 1 | Home: decisions waiting, nothing changed yet | 2 |
| 2 | Type one goal, show the plan | 3 |
| 4 | Open `DT1`, show the evidence, approve. Show `STATUS` going to the owner. | 3 |
| 9 | Revenue: 70 queries, four definitions. Certify Gross and Net. | 3 |
| 11 | Who approved what, and nothing runs without a person | 2 |
| 12 | Close and pilot | 2 |

### Stretch topics (add when there's time)

| Topic | Act | Minutes |
|---|---|---|
| Drift: edit a column comment in Catalog Explorer, then **Check for outside changes now** | 4 | 3 |
| Grain: `erp2.ord_line` into an order-level target, Gaia proposes the aggregation | 6 | 3 |
| Load into an existing table (**Load an existing table → Import its columns**) | 6 | 2 |
| **Draft from code or notes**: paste a legacy stored procedure, get business rules | 6 | 3 |
| **Write a rule yourself** and **Rule files** import | 7 | 2 |
| Pipeline drift: edit the pipeline in the workspace, then **Restore the approved code** | 8 | 3 |
| Full refresh with **Accept losing history** (two people) | 8 | 3 |
| Metric view drift: edit a measure in Databricks, Gaia sends it back for review | 9 | 3 |
| **Add a KPI by hand** | 9 | 2 |
| Settings **History** and one-click revert | 10 | 2 |
| Team goals and **Focus on this** | 2 | 2 |

---

## 4. Audience tailoring

| Audience | Stretch | Trim or skip | Land this point |
|---|---|---|---|
| **Executives** (CDO, CIO, VP Data) | 1, 2, 9, 12 | 3, 7 details, 8 code, 10 | Months of analyst work become days of review. People stay accountable. |
| **Data engineers** | 6, 7, 8 (code, diff, checks, quarantine), stretch topics | 5 | The generated code is plain SQL in your Git, validated and reconciled before anyone approves it. |
| **Business owners and stewards** | 4 (owner questions, sign-off), 5, 9 | 8, 10 | You decide in plain words. You never need Databricks. |
| **Compliance and audit** | 4 (history), 7 (no AI in runs), 11 | 2, 6 details | Every decision has a named person, a time and a reason. Data is masked before the model sees it. Be clear about what is still coming (Act 11). |
| **Healthcare and insurance** | 4 (masking), 11 | — | Swap "member" for "patient" or "policyholder" in your talk track. The demo data is synthetic. |

---

## 5. The story in 12 acts

Each act has the same parts: **Goal**, **Clicks**, **Say**, **They see**, **Wow**, **Questions**,
**If it fails**.

---

### Act 1. The problem and the cockpit (3 min)

**Goal.** Set up the problem and show that GAIA starts by proposing, not changing.

**Clicks**
1. Open **Home**.
2. Point at the **Command center**, then the four module tiles, then **Your next move**.

**Say**
> "Crunchy Fit has three source systems and a second ERP from an acquisition. The column names are
> cryptic, nobody agrees on revenue, and the data has problems nobody has found yet. Last night GAIA read
> all of it. It has drafted a meaning for every column and a rule for every table. Nothing has changed
> in their catalog yet. Every one of these is waiting for a person."

**They see**
- The headline "*N* decisions are waiting", for example 122 on the local demo.
- "*X* tables in scope · *Y* columns described · *Z* open incidents".
- Gauges: **Data health**, **Meanings approved** (0%), **Decisions** with a bar per module, **AI budget
  this month**.
- Module tiles marked **Needs you** or **Not started**.
- **Your next move**: *Review meanings*, with **Go to Column meanings**.

**Wow.** "0% approved" next to a full set of drafts. The AI did the work; the decision is still theirs.

**Questions**
- *Where does this run?* Inside your own Databricks workspace, as an app and jobs. Data stays there.
  Model calls go only to the serving endpoints you name in Settings → AI models.
- *Which model?* Whichever endpoints you approve. GAIA logs every call with tokens and cost.

**If it fails.** Home shows "Gaia hasn't found your tables yet": discovery didn't run. Switch to the local
backup and start job 1 for next time.

---

### Act 2. Say what you want: the goal box (4 min)

**Goal.** Show that people start from an outcome, and GAIA turns it into a plan with owners.

**Clicks**
1. In **What do you want to get done?**, type `/build a clean customer table from @` and pick
   `crm.mbr_mstr` from the list. Type ` and @` and pick `erp.cust`. Press Enter (or **Plan it**).
2. Show **Gaia understood**: **Kind of goal**, **What it covers**, and the badge (*You chose*, *AI* or
   *Keywords*).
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
- "Build a clean customer table from crm.mbr_mstr and erp.cust" under **Gaia understood**.
- **The plan · 1 of 2 steps done**, with *Approve column meanings* (Optional, waiting for the stewards)
  and *Describe the target table · AI drafts*, Ready, for Engineers.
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

### Act 3. Core discovery: what's in the data (3 min)

**Goal.** Show what GAIA learned about each table: profile, owners, meanings, table names.

**Clicks**
1. **Tables** (under Browse). Pick `gaia_demo.crm.mbr_mstr`.
2. Show **Business owner**, **Catalog owner**, **Rows**, **Profiled**, then **Columns**, **Lineage**,
   **Rules**.
3. **Column meanings** → step 2 **Find and describe**: show the last run and **Find and describe tables**.
4. Step 3 **Review meanings**: show the first table-name card (**Members**) and a few column cards.

**Say**
> "For every table GAIA profiles the data, reads lineage and reads how analysts actually query it. From
> that it drafts a plain business meaning for each column, with a confidence and the evidence. It also
> names the table: `mbr_mstr` becomes *Members*, `txn_dtl` becomes *Transaction Details*. Once those are
> approved, every card in the app leads with the business name."

**They see**
- `crm.mbr_mstr`: business owner *Priya Shah, VP Member Experience*, about 2,000 rows.
- Table names: Members, Member Addresses, Transactions, Transaction Details, Locations, Customers.
- Column cards like **Email** · `C_EML · crm.mbr_mstr` · "92% confident" · "Personal data: Likely".

**Wow.** `C_EML` becomes *Email*, flagged as personal data, with "aliased as email in 6 queries" as the
evidence. GAIA learns from how people already use the data.

**About table descriptions.** GAIA drafts a table's business name and a short summary, and people
approve or edit both in Gaia (open **Details** on the table card). **Coming:** a full AI table
description published to Unity Catalog as the table's comment, like the one Databricks Genie can
generate. Today GAIA doesn't write the table comment, because it belongs to the table's owner.

**Questions**
- *How long does discovery take on 5,000 tables?* It runs nightly and in batches. Columns that changed
  are re-described; approved meanings are never overwritten.
- *What does it read?* Catalog metadata, profiles, lineage and query history. Sample values are masked
  before the model sees them.

**If it fails**
- Lineage shows an error: expected on Free Edition (no `system.access` lineage). Say so and move on.
- No meanings: discovery hasn't finished. Use the local backup.

---

### Act 4. The review contract (5 min)

**Goal.** Show how people decide: approve, edit, reject, send to the owner, and the history behind it.

**Clicks**
1. **Column meanings → Review meanings**. Press **Approve all *N* confident column meanings**. Point at
   "Confident means 90% or more. Approvals are logged and can be changed later."
2. Find **Line Order Date** (`DT1 · pos.txn_dtl`). Press **Details**.
3. On **Review item**, walk down: **Proposal**, **Why**, **Evidence**, **Sample values (masked)**.
   Press **Approve**.
4. Open **Home Location** (`HM_LOC_NO · crm.mbr_mstr`) → **Edit and approve**. Change the meaning to
   *Home Club* → **Save and approve**.
5. Open any meaning you disagree with → **Reject** → type a reason → **Reject item**.
6. **Review queue**. **Waiting for**: *Business owners*. Open **Customer Status** (`STATUS · erp.cust`).
7. Show the 40% confidence, **Waiting for the business owner**, **Business owner** *Elena Ruiz, COO*,
   and the question "What does STATUS on gaia_demo.erp.cust mean, and what do the values A, I, F, P
   stand for?".
8. Open **Owner / reassign**. Show **Who decides**, **Reassign** and **Add question**. Close it.
9. Tick **Elena Ruiz, COO agreed outside Gaia**, type *Email on Dec 18* in **How they agreed**. Then
   **Edit and approve**: *Customer status: A active, I inactive, F frozen, P pending* → **Save and
   approve**.
10. Open **History** on that item.
11. Open the approved **Home Club** item: show **Change it** and **Retire it**. A rejected or retired item
    shows **Reopen** instead.

**Say**
> "This is the contract. AI drafts, people approve. Confident drafts can be approved in bulk, and that's
> logged. Anything GAIA isn't sure about goes to the business owner with a question in plain words.
> Look at DT1 and DT2: nobody could guess those from the name. GAIA worked them out from how analysts
> alias them in their queries. And look at STATUS: GAIA doesn't pretend. It says it doesn't know, and asks
> the person who does. If the owner agreed by email, the steward records it here. Every decision keeps who,
> when and why, and an edit keeps GAIA's original as history. Nothing is final: you can change, retire or
> reopen anything."

**They see**
- `DT1` evidence: "aliased as line_order_date in 10 queries", "values are dates from …".
- `STATUS` and `CD2` on `erp.cust` at 40%, sent to the Operations stewards.
- **History**: version 1 proposed by the AI, version 2 approved by you with the note
  "Owner sign-off: Elena Ruiz, COO (Email on Dec 18)".

**Wow.** The honest "I don't know" on `STATUS`, routed to a named owner with a question, next to the
"aha" on `DT1`.

**Questions**
- *Who can approve what?* Roles in **Settings → People & roles**: admin, engineer, owner, per table.
  Owners only see items for their tables.
- *Can someone approve their own AI draft in bulk?* Only engineers and admins get bulk approve, only
  above the confidence bar, and every approval is logged.
- *Where does it go?* Approved meanings publish to Unity Catalog as column comments within minutes
  (**Publish to the catalog → Publish now**). Show `DT1` in Catalog Explorer now or at the end of Act 5.

**If it fails**
- A button shows an error: read it out. It names what's missing, usually a role.
- The comment isn't in Catalog Explorer yet: publishing runs every 15 minutes and after each approval.
  Press **Publish now** and come back to it.

---

### Act 5. Glossary and business owners (3 min)

**Goal.** Show that approvals become a shared vocabulary, owned by named people.

**Clicks**
1. **Glossary** (under Define). Search *member*. Filter **Show**: *Column meaning*.
2. Show **Add or change a term** and **Import a CSV**.
3. **Settings → Business owners**. Show the domains, their tables, the accountable owner and stewards.
4. Optional: add the **Members** domain live (`gaia_demo.crm.*`, *Priya Shah, VP Member Experience*,
   stewards) → **Save domains**. Show that waiting decisions move to the new stewards.
5. Switch to Catalog Explorer: `gaia_demo.pos.txn_dtl` → `DT1` now reads "Line Order Date: …".

**Say**
> "Every approval feeds the glossary, so the next table gets described with the business's own words.
> And every domain has one accountable owner, a person, not a department, plus stewards who decide day
> to day. The owner doesn't need a Databricks login."

**They see**
- Terms you just approved (Email, Line Order Date, Home Club) as *Column meaning*.
- The domains table. Tables without a domain are listed under **Tables without a domain**.
- The column comment in Catalog Explorer.

**Wow.** The comment you approved three minutes ago is in Unity Catalog, where every tool and Genie
space sees it.

**Questions**
- *Can we import our existing glossary?* Yes, **Import a CSV**. Changes are audited.
- *What if the owner is away?* Stewards can be a group, so work doesn't stop.

**If it fails.** Glossary empty: no meanings approved yet. Approve two or three in Act 4 first.

---

### Act 6. Mapping v1.1: two ERPs, one customer table (8 min)

**Goal.** Show GAIA proposing how to fill a target table, catching the mistakes that cost weeks, and
producing a signed-off mapping document.

**Clicks**

*Joins and the fan-out catch*
1. **Mapping**. **Project**: `customer_account`. Step 3 **Review mappings and joins**.
2. Open the join `cust_hdr → cust_addr` with **Details**. Show **Row impact**: 800 `cust_hdr` rows, 1,268
   after a left join, and the red banner "This join multiplies rows: 800 become 1,268. Pick a fix before
   approving." Show "Joined on CUST_NO + COMPANY_CODE (a composite key)."
3. Press **Only join cust_addr rows where ADDR_TYPE = 'PRI' · 100.0% of rows still match**. The join is
   measured again: 800 stay 800. Approve it.

*Two ERPs with precedence*
4. **Project**: `customer_master`. Show the two **Source system** cards (`erp`, `erp2`) and the
   **Row filter** "Leave out test records" (25 of 800 rows).
5. Open the **Precedence rule** for `customer_name` with **Review**: "82 of 300 keys found in several systems have
   different customer_name values", for example *Ryan Martin* vs *RYAN MARTIN*. Strategy: **System of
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
10. Press **Prepare the mapping document** → **Download Excel**. Open it.

*Business rules and impact*
11. **Business rules** (under Define) → **Find in query history** → **Find repeated logic**. GAIA
    drafts rules from the two filters analysts keep writing on member status.
12. Or **Add a rule**: Name *Active member*, Kind **Classification**, Statement *Members with status A or
    F count as active.*, SQL `{status} IN ('A', 'F')`, Input `status` → *Member status* →
    `gaia_demo.crm.mbr_mstr.MBR_STS_CD` → **Propose the rule**.
13. Show the card: two halves, owner approves the statement, engineer approves the SQL.
14. Back in **Mapping → Review mappings and joins → Add a row filter**: `RULE('active-member')` →
    **Measure and propose**.
15. On the rule card show **Change this rule**: a change is a new version, and everything that uses
    the rule goes back to review.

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
> sign off, generated from the decisions, never typed by hand."

**They see**
- Fan-out: 800 → 1,268, then 800 after the fix.
- `customer_master`: 1,500 rows from `erp` and 775 from `erp2` after the test filter. The 300 shared
  customers are matched through `LEGACY_CUST_NO`. Result: 1,985 rows.
- `order`: 8,040 source rows, 8,000 in the target (the 40 duplicate transaction IDs collapsed),
  reconciliation within 0.1%.
- An Excel file with one row per target column plus sheets for joins, filters, precedence, aggregation,
  reference tables, business rules and the last validation.

**Wow.** The red fan-out banner, and the reconciliation table matching to the cent with the duplicates
explained.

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
- The fix button isn't shown: you're not an engineer or admin, or the join was already approved.
- The real model proposes a different driving table, so there's no fan-out banner: open the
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
5. **Approve all *N* confident quality rules**.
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

> **Status.** Pipelines is built and has run end to end on the local simulator. It has **not yet been
> run on the test workspace** (README). Rehearse this act on your demo workspace first. If it isn't
> ready, show steps 1 and 2 only (draft, code, diff, checks) and describe the rest.

**Clicks**
1. **Pipelines**. Pick *Sales & Finance*.
2. Step 1 **Draft pipelines**: **Where the data comes from**: `pos.txn_hdr` and `erp.loc` read from Unity
   Catalog.
3. Pick *Landing*: the partner file drop loads through Auto Loader; `class_bookings` is flagged: "Expected
   landing table gaia_demo.landing.class_bookings doesn't exist yet".
4. Back to *Sales & Finance*. Step 2 **Review code and checks**: tabs **What changed**, **Code**
   (**Download the bundle (.zip)**), **Checks**, **Schedule and cost**.
5. On **Checks**: each check's action, by default rows kept aside in a quarantine table.
6. On **Schedule and cost**: daily at 05:00 and the $300 monthly cost alert.
7. Step 3 **Test in dev**: the validation report and "In dev: this version".
8. Step 4 **Release to production** → note → **Approve and deploy to prod** (or **Approve and open the pull
   request** in Git mode).
9. Step 5 **Run and watch**: runs, rows loaded, kept aside and dropped, cost, incidents.

**Say**
> "Pipelines don't start from a blank editor. GAIA turns the approved mappings into Lakeflow declarative
> pipelines, one per subject area, and every approved quality rule becomes a check on every load. Rows that
> break a rule are kept aside, not silently dropped. You review the code and the diff like any pull
> request. A breaking change, like a removed column or a new key, needs the business owner first.
> Promotion is an approval too: with Git, GAIA opens the pull request with the approvals and test results
> in it, and your CI/CD releases it."

**They see**
- Generated SQL files and a diff.
- Checks such as `order_id_present`, `order_date_present`, `gross_amount_present` (quarantine) and
  `business_key_unique` (warn).
- The deployments table filling in after the promotion.

**Wow.** The data team's backlog item "build the order pipeline" becomes a code review.

**Questions**
- *Who can deploy?* The app approves; the `gaia-pipe-act` job carries it out as the person who asked.
  **Approved actions** lists each one and its result.
- *What if someone edits the pipeline by hand?* **Check deployed pipeline code** finds it. You choose
  **Restore the approved code** or **Keep the edit**. (Stretch topic.)
- *Cost?* Alerts at 80% and 100% of the monthly cap. GAIA never stops a pipeline over cost.

**If it fails**
- Promotion still running: **Refresh** in a minute. Move to Act 9 and come back to **Run and watch**.
- Nothing drafted: `crunchy_order`'s code isn't approved yet, or **Draft pipelines** didn't run.

---

### Act 9. KPIs: one agreed definition (4 min)

**Goal.** Show GAIA finding conflicting definitions, the owner certifying, and a published metric view.

**Clicks**
1. **KPI library → Choose official versions**. Read the **Revenue** summary aloud.
2. In **Certify which versions**, pick **v1** and **v2**. Name them *Gross revenue* and *Net revenue*.
   Definition for v2: *Transaction amount minus refunds, by order date.* → **Certify**.
3. Show **Active Members**: 15 uses count status A only, 8 count A or F. Link it to the *Active member*
   business rule from Act 6. Say it's the owner's call. (Active Members v1 was certified yesterday.)
4. Show **Not a KPI** and **Turned down**.
5. Step 3 **KPI library**: certified KPIs, **Edit**, **Add a KPI by hand**.
6. Step 4 **Publish**: **Published** (Active Members, already there) and **Waiting to publish** (Revenue).
   Press **Publish now**.
7. In Databricks, open the metric view `gaia_demo.metrics.txn_hdr_metrics` (or the schema set in
   Settings → Mapping & KPIs).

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
  in **Settings → Mapping & KPIs**.
- *What if someone edits the metric view in Databricks?* GAIA flags it and sends it back for review.
- *What if it's not really a KPI?* **Not a KPI**, with a reason. **Turned down** lists them to reopen.

**If it fails**
- No KPIs found: query history is hidden from GAIA or redacted. On Free Edition, check **Settings →
  Scope → Query history table** is `gaia_demo.raw.query_history`.
- Listed under **Couldn't publish**: the step says why in one sentence. Use **Fix and publish again**. Show Active
  Members, published yesterday.

---

### Act 10. Settings and admin (2 min)

**Goal.** Show that the whole product is run from one screen, with no redeploys.

**Clicks**
1. **Settings**. Walk the tabs: **Scope** (preview of tables coming in and dropping out), **AI models**
   (**Test connection**, budget per run and per month), **Privacy** (**Send sample values to the
   model**, **Mask personal data before sending**), **People & roles**, **Modules**, **Grants**
   (**Download grant script**), **History**.
2. On **Modules**, show **Install** / **Remove** for each module.
3. On **History**, show a version, what it changed, and the revert button.

**Say**
> "Admins set everything here: what GAIA reads, which model endpoints it may call, the AI budget, masking,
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

### Act 11. Trust and audit (2 min)

**Goal.** Say clearly what GAIA records today and what is coming. Don't overclaim.

**Clicks**
1. Open any approved item → **History**.
2. In the Databricks SQL editor, show the audit log (use GAIA's schema, shown read-only under **Settings
   → Modules**; on the demo workspace it's usually `workspace.gaia`):
   ```sql
   SELECT event_at, actor, actor_type, entity_type, entity_id, action
   FROM workspace.gaia.gaia_audit_log ORDER BY event_at DESC LIMIT 20;
   ```
3. Show `gaia_llm_calls`: model, prompt version, tokens, cost and a hash of the prompt. No prompt text.

**Say**
> "Every state change has a row: who, person or service, what, and before and after. Every AI call is
> logged with its cost and a fingerprint of the prompt, never the prompt itself. Personal data is masked
> before the model or a reviewer sees it. Nothing is published and no data changes until a named person
> approves, and approved rules run as plain code with no AI in the path."

**What exists today (on this branch)**
- Versioned items: every edit is a new version; old versions stay as history.
- `gaia_audit_log`: actor, actor type, action, before and after, UTC time, for every state change.
- Approvals, rejections, send-to-owner and reassign logged with their notes; owner sign-off recorded.
- Settings versioned and audited, with revert. Only admins change them.
- `gaia_runs` (every job) and `gaia_llm_calls` (every model call, prompt hash only).
- Masking of sample values before display, model calls and stored failure samples.
- Drift detection for column comments, metric views and pipeline code.

**Coming** (from `docs/AUDIT_READINESS.md`; not built yet, don't demo)
- An append-only, tamper-evident audit log (hash chain and nightly verification), in a schema GAIA can't
  rewrite.
- Retention and legal hold (six years for HIPAA), and archive before any purge.
- Access logging: who viewed sample data, and who downloaded exports.
- Reading data as the signed-in user, so platform logs name the person.
- Wider masking (platform PII tags, HIPAA identifiers, SQL literals).
- An auditor role, an audit screen and a one-click evidence pack.

**Wow.** The History panel: the AI's draft, the steward's edit, the owner's email sign-off, in one place.

**Questions**
- *Is the audit log tamper-proof?* Not yet. Today the GAIA service accounts could modify it. The
  append-only, hash-chained log is on the plan. Say this plainly.
- *Is GAIA's own schema PHI?* Treat it as such: it can hold masked samples and query text. Add it to your
  PHI inventory and restrict access.
- *Who saw a member's data?* Not answerable from GAIA today. Access logging is coming.

**If it fails.** No SQL access in the room: stay in the app and use **History** only.

---

### Act 12. Close (1 min)

**Say**
> "What you saw: GAIA read the data, drafted meanings, rules, mappings, pipelines and KPI definitions, and
> your people made every decision, with the evidence in front of them. It runs in your Databricks
> workspace, uses your model endpoints, and leaves plain SQL and standard Databricks objects behind.
>
> For a pilot we'd pick one domain, say members or claims, put 20 to 50 tables in scope, and in a few
> weeks you'd have approved meanings in Unity Catalog, quality checks running daily, one mapped and
> reconciled target, and your top KPIs certified. We measure it against how long the same work takes
> today."

**Next steps to propose**
1. Pick the pilot domain and its accountable owner.
2. Workspace prerequisites: grants (from **Settings → Grants**), model endpoints, query history access.
3. Install (about a day), then a weekly review rhythm with the stewards.
4. Agree success measures: share of columns approved, rules running, time to a reconciled target, KPIs
   certified.

---

## Appendix A: cheat sheet

**Click path**

| Act | Screen → step | Press |
|---|---|---|
| 1 | Home | (point) **Go to Column meanings** |
| 2 | Home goal box | `/build … @crm.mbr_mstr … @erp.cust` → **Plan it** → **Start a mapping project** → **Draft the columns with AI** |
| 3 | Tables → `crm.mbr_mstr`; Column meanings → Find and describe | — |
| 4 | Column meanings → Review meanings | **Approve all *N* confident column meanings** → `DT1` **Details** → **Approve** → `HM_LOC_NO` **Edit and approve** → **Reject** → Review queue, *Business owners* → `STATUS` → **Owner / reassign** → "agreed outside Gaia" → **Edit and approve** → **History** |
| 5 | Glossary; Settings → Business owners; Catalog Explorer | **Save domains** |
| 6 | Mapping: `customer_account` → `customer_master` → `crunchy_customer` → `crunchy_order`; Business rules | **Only join cust_addr rows where ADDR_TYPE = 'PRI'** → approve precedence → **Prepare the mapping document** → **Download Excel** → **Find repeated logic** / **Propose the rule** → **Add a row filter** |
| 7 | Data quality → Review rules → Run checks → Fix what fails | **Approve** / **Reject** → **Run approved rules** → **Acknowledge** → **Assign** → **Download as DQX checks** |
| 8 | Pipelines → *Sales & Finance* | tabs → **Approve and deploy to prod** → Run and watch |
| 9 | KPI library → Choose official versions → Publish | v1 + v2 → **Certify** → **Publish now** |
| 10 | Settings | **Test connection**, **Download grant script**, History |
| 11 | Review item → **History**; SQL editor | — |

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

**Demo objects**: `gaia_demo.crm.mbr_mstr`, `crm.mbr_addr`, `pos.txn_hdr`, `pos.txn_dtl`, `erp.loc`,
`erp.cust`, `erp2.cust_hdr`, `erp2.cust_addr`, `erp2.ord_line`; targets in `gaia_demo.curated`; metric
views in `gaia_demo.metrics`; reference table `member-status`; business rule `active-member`.

---

## Appendix B: reset between demos

**Full reset** (clean slate, 20 to 30 minutes on Free Edition, then section 2.3 again):

```bash
make demo-reset-dev WAREHOUSE_ID=<warehouse id> CONFIRM=reset-demo
```

It removes GAIA's schema (review history, approvals, settings changed in the app), the demo catalog and
every GAIA job, and installs both again. `platforms/databricks/config/gaia.yaml` is kept. Dev and demo
workspaces only: it refuses without `CONFIRM=reset-demo`, and drops the demo catalog only when it carries
the demo marker.

**Quick reset** (same day, second audience): instead of a full reset, **Reopen** the items you decided on
stage (open each → **Reopen**), **Retire** the Gross and Net revenue KPIs and **Reopen** the Revenue
candidate under **Turned down** or **Retired or removed**. This keeps the pre-run jobs. It leaves extra
history rows, which is fine and even makes Act 11 richer. If anything looks odd, do the full reset.

To undo the ZIP anomaly without a reset, reload the demo:
`databricks bundle run gaia_demo_load -t dev --params confirm=load-demo-data` (from
`platforms/databricks/demo`).

---

## Appendix C: target files to paste

Paste into **Mapping → New mapping project → Paste or upload YAML**, then **Load into the builder**.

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

- Pick who you are in the sidebar under **Local demo: act as**: `gaia-admin@insightglobal.example`
  (admin), `data-engineers@crunchyfit.example` (engineer) or a stewards group (owner). This picker is
  for local demos only.
- The local scope covers crm, pos and erp. For Act 6's two-ERP story, add `gaia_demo.erp2.*` in
  **Settings → Scope**, then run `$G discover && $G profile && $G infer` again.
- Job buttons and their commands: **Find and describe tables** → `discover`, `profile`, `infer`;
  **Draft quality rules** → `dq-draft`; **Run approved rules** → `dq-run` then `dq-monitor`; **Propose
  mappings** → `map-propose`; **Generate code** → `map-codegen`; **Find KPIs** → `kpi-discover`;
  **Publish approved items** → `publish`; **Check for outside changes** → `drift`.
- Planting the ZIP anomaly locally (after three `dq-run` runs):
  ```bash
  PYTHONPATH=src python -c "from pathlib import Path; from gaia.demo.generator import set_zip_blank_rate; set_zip_blank_rate(Path('demo/data'), 0.20)"
  $G dq-run && $G dq-monitor
  ```
- The stand-in model's wording is plainer than the real model's (table summaries read "Member records
  from …"). Say so if anyone asks.
- `make demo-local` runs the whole story end to end in a few minutes and prints every key number above.
  Use it to check the data before a demo.
