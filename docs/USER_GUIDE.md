# Gaia user guide

Gaia reads the tables you point it at, drafts what they mean, what "good data" looks like, how to map them
and how your KPIs are defined. People review those drafts, and what they approve is published to Unity
Catalog. **AI drafts, people approve.** Nothing reaches the catalog without a person's approval.

You only ever need this app. Everything runs from here.

Showing Gaia to someone else? The [demo script](DEMO_SCRIPT.md) walks through every page in order, with
the Crunchy Fit demo data.

## Finding your way

Start on **Home**. The top card lists what needs you, most urgent first, with one button for each. When it says
"You're all caught up", there's nothing to do. Below it are the goal box, where each module stands, and
**Numbers and activity** (health scores, recent jobs, AI budget) for when you want them.

| Menu | Pages |
|---|---|
| Top | **Home**, **To review** (everything waiting for a decision), **Tables**, **Definitions** (business rules and the glossary) |
| **Build** | **Meanings**, **Mapping**, **Data quality**, **Pipelines**, **KPIs**, in the order an engagement usually goes |
| **Manage** | **Jobs**, **Audit** (admins and auditors), **Settings** (admins only), **Help** |

Business owners get a shorter menu: Meanings, Mapping, Pipelines and Jobs are for engineers and admins. Links to
those pages still work.

**Gaia moves on by itself.** When everything a draft needs is ready, Gaia starts it: it looks at new tables as
soon as you save them, drafts quality rules and KPIs when you turn those modules on, writes the mapping code once
the last mapping is approved, and drafts the pipeline once the code is approved. These are drafts only. Nothing is
approved, built, deployed or published without a person. Each start happens once, when an engineer or admin opens
Home or a module, and is in the audit log.

**Times are UTC.** Every date and time in Gaia is in UTC and says so ("2026-12-18 14:05 UTC"), whatever your
own time zone.

## Say what you want (Home)

The box on **Home** turns a goal into a plan. Type what you want in plain words and press
**Plan it** (or Enter):

- Type **@** to tag a table, schema, business domain, KPI, business rule, mapping project or pipeline. A list
  opens as you type; arrows and Enter pick one.
- Start with **/** to say what kind of goal it is: `/describe`, `/quality`, `/build`, `/pipeline`, `/kpi`,
  `/rule` or `/explain`. Without it, Gaia's AI reads the goal, or matches keywords if the AI isn't available.

Examples: `Document what the tables in @crm mean`, `Check data quality on @crm.mbr_mstr`,
`/build a clean customer table from @crm.mbr_mstr and @erp.cust`.

**Gaia understood** shows how it read the goal. Fix anything there: change the kind of goal, remove a tag, or
pick the right one when a name matches more than one thing. The badge says who decided: *AI*, *Keywords* or
*You chose*.

**The plan** lists every step from where things stand today. Done steps fold away; each open step says who
does it and has a button that opens the right page, already filled in (the tables, the project, the right
step). Buttons only take you there: nothing runs or saves until you press the button on that page. Steps
someone else does show *Ask Engineers* or *Ask Admin*.

For a `/build` goal, the Mapping page opens a new project with the name and sources filled in. Press
**Draft the columns with AI** to get a first draft of the target table from the sources' approved meanings;
every column is yours to change before you create the project.

**Team goals.** *Save as team goal* keeps the goal for everyone; anyone can open it from Home. Its creator or
an admin can change or archive it.

**Focus.** *Focus on this* (or the **Focus** list in the sidebar) narrows review lists and Tables to the
goal's tables and to the mappings and pipelines built from them. A blue line always says how much is
hidden; **Show everything** turns it off. Focus never changes what you're allowed to do, and *Approve all
… in focus* only approves what you can see. Your focus comes back for a day.

## Who does what

| Role | What they do in Gaia |
|---|---|
| **Admin** | Sets up scope, models, budgets, notifications and roles on the **Settings** page. |
| **Engineer** | Starts jobs on the **Jobs** page, does the first review pass, bulk-approves confident drafts, reviews generated code. |
| **Owner** | Answers questions about their own tables and certifies KPIs. Sees only items for their tables. |
| **Security** | Approves changes to who can see data (masks, row filters, group access, table owners), one at a time and never their own. Only used by the Governance module. |
| **Auditor** | Reads the audit log on the **Audit** page and downloads evidence. Can't change anything and never sees data values. |

Your roles show under your name in the sidebar. Ask an admin if one is missing.

### Business owners and stewards

Gaia follows the usual data-governance split:

- **Business domain**: a business unit or subject area (Finance, Members, Operations) and the tables in it.
- **Accountable owner**: one named person, usually a business leader, who answers for the domain's data and
  signs off on what it means. They don't need Databricks or Gaia access. A department can't be the owner,
  because someone has to be accountable.
- **Stewards**: the people or Databricks groups who decide in Gaia for the owner, day to day. Using a group
  means the work doesn't stop when one person is away.

Admins set these in **Settings → People → Business owners**. Decisions that need the business go to the domain's
stewards, and the review page shows the accountable owner. If the owner agreed by email or in a meeting, the
steward ticks **"<owner> agreed outside Gaia"**, says how (email, meeting, chat, phone, document) and where the
evidence is, then approves. The approval records who agreed, the method and the evidence, and it is listed under
**Settings → Advanced → Audit & logs → Approval exceptions**, with admin decisions made for an owner. One person can't
give both approvals of a two-person decision (a business rule's statement and SQL, a breaking pipeline change's
impact and code, a full refresh's owner and engineer approvals).
A table with no domain goes to its catalog owner, then to the Gaia admin.

## How each module works

Every page under **Build** (**Meanings**, **Mapping**, **Data quality**, **Pipelines**, **KPIs**, **Governance**) is a short set of
numbered steps. The steps across the top show what's done (✓) and where you are. The page opens on the first
step that still needs you. Each step says what it's for and has one main button. Click any step
across the top to jump straight to it, forward or back, or use **Next** and **Back**.

You approve and reject right on the step: every item is a card with **Approve**, **Reject** and **Details**.
Engineers also get **Gaia is sure about …** with one **Approve all** button, which approves every item Gaia is at least 90% sure of (you can
change that number in Settings). Generated code and KPI versions open on their own page, because you need to
read the code or compare the versions first.

**To review** has the same cards for everything in every module, one type at a time.

## Business rules

**Business rules** (under Definitions) is one library of the rules the business runs on, such as "Members with
status A or F count as active". Each rule has:

- a **statement** in the business owner's words, and
- its **SQL**, with named inputs in braces (`{status} IN ('A', 'F')`), each tied to a business term and the
  column that carries it.

A rule needs **two approvals**: the business owner (or a steward) approves the statement, then an engineer
approves the SQL. Until both are in, nothing can use it.

Mappings, row filters, KPIs and quality checks use a rule by name: write `RULE('active-member')` in their
SQL. Each rule card lists everything that uses it. A **validation** rule (what the data must satisfy) also
becomes a Quality check on its table, proposed for an engineer.

To change a rule, use **Change this rule**. The change is a new version and needs both approvals again.
Then every mapping, KPI and quality check that uses the rule goes back to review, and generated code changes
only after each of them is approved again.

Gaia can draft rules for you: paste legacy SQL, a stored procedure or workshop notes under **Draft from code
or notes**, or use **Find in query history** to turn conditions analysts keep writing into rules. People
approve every one.

## Meanings

1. **Choose tables**: list the tables Gaia should look at, for example `sales.*`. Admins edit the list right here.
2. **Find and describe**: Gaia finds the tables, profiles them and proposes a meaning for every column. It also
   runs every night on its own.
3. **Review meanings**: approve, fix (open **Details**) or reject each one. Columns Gaia isn't sure about go to
   the table's owner.
4. **Publish to the catalog**: approved meanings become column comments in Catalog Explorer within minutes.
   **Publish now** does it right away.
5. **Keep in sync**: if someone edits a comment outside Gaia, the table's owner decides whether to keep it.

### Table descriptions

With the column meanings, Gaia drafts a short description of each table: what one row is ("One row per member
in the CRM"), the business keys by their approved names, the source system, and any known quality caveat, such
as missing keys or an open incident. It's written from names, meanings and profile statistics only; the model
never sees the table's values.

Open the table on the **Tables** page. The **AI suggested description** card shows the draft and its confidence,
next to the table's comment in Unity Catalog now and what it becomes after publishing:

- **Accept** approves it, like approving it in the review queue.
- **Edit** lets you change the text, then saves and approves it. **Write one** does the same when there's no draft.
- **Dismiss** rejects the draft with a reason. Gaia doesn't draft that table again on its own.
- **Regenerate** asks the AI for a new draft to review.

Drafts also wait in **To review** and in **Review meanings**. Once approved, Gaia writes the description
as the table comment. If the table already has a comment someone else wrote (for example one accepted in Catalog
Explorer), Gaia keeps it and the description stays in Gaia, unless an admin allows replacing it. Retiring a
published description puts back the comment that was there before.

### Keys and relationships

With the column meanings, Gaia works out each table's **primary key** (the column or columns that identify one
row) and its **relationships** (a column that points to another table's key). It uses the meanings, joins in query
history and approved mapping joins, then counts the rows. No AI model is asked and only counts are kept.

They wait in **To review** and in **Review meanings**, one at a time. Each card shows what the data says:

- A primary key with blank or repeated values, or on an empty table, can't be approved. Fix the data, then run
  the draft again.
- A relationship shows how many rows point to nothing. You can still approve it: Unity Catalog doesn't check it.
- A relationship can only be written once the other table has its primary key, so approve that one too.

Once approved, Gaia adds the key in Unity Catalog, where Catalog Explorer and Genie can use it.
**Publishing a primary key also makes its columns NOT NULL, so a later load with a blank key fails.** Unity Catalog
does not stop repeated values. A key someone else declared is never replaced. Retiring a published key removes it
and lets the columns be blank again if Gaia was the one that changed that.

An admin can turn off the proposals, or the writing to Unity Catalog, in **Settings → Advanced → Review & publishing → Keys and
relationships**.

## Reviewing one item

**Details** (or **Review item**) shows everything about one proposal:

- **The proposal**: for a column, its proposed meaning, the kind of value and whether it's personal data.
- **The evidence**: why Gaia thinks so, for example the column's values, how queries use it, or its lineage.
- **Masked samples**: personal data is masked before you or the model see it.

Then **Approve**, **Edit and approve** (Gaia keeps its original as history), **Reject** with a reason, or
use **Ask someone else** to send it to the business owner's stewards, hand it to someone else, or add a
question for the owner. Engineers and admins can reassign; the status reads "Waiting for the business owner"
until a steward decides. After a decision, Gaia opens the next item of the same kind.

**Evidence** and **History** are folded under the decision, with sample values, the other answers Gaia weighed and
the AI call behind the draft.

**Filters** on To review: narrow the list by who it's waiting for (engineers or business owners), a minimum
confidence, or **Only mine**.

### Changing a decision later

Nothing approved is final. Open an approved or published item:

- **Change it**: edit the fields and save. Gaia keeps the old version as history, saves a new approved version
  and publishes it again.
- **Retire it**: say why. Gaia stops using it: a retired meaning's column comment is cleared (unless someone
  changed it since), a retired rule stops running, and a retired KPI is removed from its metric view.
- **Reopen**: a rejected or retired item goes back into the queue for a fresh decision.

## Glossary

**Glossary** (under Definitions) lists business terms, synonyms and abbreviations Gaia uses when it reads column
names. Search and filter it, add or edit one term, import a CSV, or remove a term. The CSV needs `term` and
`definition` columns and can add `synonyms` (separated by `;`) and `owner`; a term already there is replaced.
KPI owners, engineers and admins can edit it; changes are audited.

## Data quality

1. **Draft rules**: Gaia proposes rules for each table, such as "Order Date is never in the future", and
   test-runs each on today's data.
2. **Review rules**: each card says how many rows the rule would fail today. A rule that fails more than 20% is
   flagged: either the data has a problem or the rule is wrong. Only approved rules run.
3. **Run checks**: approved rules run every day with no AI calls. **Run approved rules** runs them now.
4. **Fix what fails**: scores, failing rules and incidents. Gaia opens an incident when something jumps, for
   example "Blanks in ZIP Code jumped from 1% to 20%", and sends it to the table's owner. Assign an incident
   to someone, mark it **Investigating**, **Resolve** it, or **Reopen** it.

Under **More options** on each step of Data quality:

- **One table**: draft or run rules for a single table, optionally redrafting rules it already has.
- **Write a rule**: add a rule by hand (pick the table, column and kind of check). It goes to review like any
  other.
- **Rule files**: download approved rules as YAML or as Databricks DQX checks, or import a YAML file of rules.

## Mapping

1. **Describe the target**: name the project, pick the source tables, and list the target columns (name, type,
   required, business key).
2. **Propose mappings**: Gaia proposes which source column feeds each target column and how to join the sources.
3. **Review mappings and joins**: approve each one, or open **Details** to change a transform. When a
   column's SQL doesn't run, Gaia repairs it first and says what it changed; you're asked only if it can't.
4. **Generate code**: Gaia writes the SQL and checks row counts, required columns, types and unique keys. If a
   check fails, Gaia tries to fix the mapping behind it and shows you the changed mapping. Approve it and the
   code is written again (if you can't start jobs, an engineer presses **Generate code**).
5. **Approve and build**: read the code and approve it. Only then does Gaia create the table.

**Joins.** Each join shows its row impact: how many rows the driving table has, how many a left join keeps,
how many an inner join keeps, and how many find no match. When the key alone repeats across companies, Gaia
joins on a composite key (for example `CUST_NO` + `COMPANY_CODE`). When a join multiplies rows (one customer
matching two addresses), Gaia fixes it before you see it: it measures the possible fixes (join only some
right-side rows, for example `ADDR_TYPE = 'PRI'`, or keep the newest right-side row per key), the AI picks the
one that fits the target, and Gaia measures the result. The card says what was fixed and why; check the choice
and approve. **Details** has the other fixes, and the join type and filter, if you want something else. A fix
you reject isn't proposed again. If nothing works, the join stays blocked and says what Gaia tried. Joins that
were already waiting when you updated have a **Fix it for me** button.

**Grain.** Gaia measures what one row of the main source table means ("one row per order number and line
number") and compares it with the target ("one row per order"). If the target is coarser, code generation
stops and Gaia proposes an **aggregation**: group by the target's key, keep columns that never change within a
key, sum amounts and quantities, count rows for counts. Approve it in **Review**, or change it first.

**Row filters.** Gaia looks for rows that don't belong (test records, soft-deleted rows) and proposes a filter
with how many rows it leaves out. Add your own with **Add a row filter**: say which rows to leave out in
plain words, and Gaia writes the condition, measures it and sends it for review. **Write the SQL myself** takes
a condition for the rows to keep, or a business rule such as `RULE('active-member')`. Only
approved filters go into the code.

**Two or more systems.** When several source systems each hold the whole entity (two ERPs both hold
customers), Gaia builds one branch per system, each with its own mappings, joins and filters, and stacks
them with a `_source_system` column. The target's `key_collision` decides how keys from different systems
meet. `prefix` (the default) puts the system code in front (`ERP2:US01-K00001`). `crosswalk` maps keys through
a column that holds the first system's key (`LEGACY_CUST_NO`), so the same customer merges into one row.
`none` uses keys as they are. When systems disagree on a value for the same key, Gaia proposes a
**precedence rule** for that column, and the business owner approves it. The choices are: the system of
record first with the others filling gaps, the most recently changed value, or the first system that has a
value. Code isn't generated until every precedence rule is approved.

**Code translations.** When a column holds codes (`A`, `I`, `F`), Gaia doesn't write the translation into the
mapping. It proposes a **reference table** from the codes it sees in the data, with how many rows each code
has, and the mapping uses it as `CODE_MAP('member-status', MBR_STS_CD)`. Every reference table has a default
for codes it doesn't know ("unknown"), and the review card lists any code Gaia couldn't translate. The
business owner approves it in **Review**; open **Details** to change translations, add codes, or set the
default. Saving makes a new version that's reviewed again, and the approved one stays in use until then.
Because one reference table can serve many mappings, fixing a translation fixes it everywhere. Once a
reference table is approved and Quality is installed, Gaia adds a quality check on the source column that
warns when a code with no translation shows up.

**Loading an existing table.** On the **Load an existing table** tab, type `catalog.schema.table` and press
**Import its columns**. Gaia reads the table's columns, types and comments, and makes its primary key the
business key. Edit the columns in **Build it** if you need to: drop any Gaia shouldn't fill, and they're left as
they are. The approved code never replaces the table. It **merges** on the business key (updating only the
columns Gaia fills, and adding new rows), or **appends** when the table has no key. Before you approve,
validation checks that the table still has every column the code writes, with a compatible type.

**Keys, audit columns and missing values.** In the target YAML you can add:
- `surrogate_key: {name: account_sk, method: hash}`, a BIGINT built from the source system and the business
  key (the same row always gets the same value). `method: identity` uses a Databricks identity column instead:
  Gaia creates the table first and then loads it, and existing rows keep their numbers on later merges.
- `audit_columns: [_source_system, _source_tables, _loaded_at, _batch_id, _record_hash]`. `_batch_id` is
  the same for every row one load writes; `_record_hash` changes when any value in the row changes.
- per column, `null_policy: keep`, `default` (with `default: "'unknown'"`, a SQL value), or `reject` to leave
  out rows where it's missing. Validation reports how many rows the policy leaves out.

**Values that don't fit.** For `string(40)` columns Gaia counts values longer than 40 characters, and for
`decimal(p,s)` columns values that the type would round or can't hold. Either blocks approval until you fix
the mapping or widen the type. Timestamps that come from a source with no time zone are noted, since they're
read in the session's time zone (UTC unless set).

**Reconciliation.** Besides row counts, the code's checks compare the target with its sources:
- the sum of each amount column, month by month (by the target's first date column), source against target;
- the number of distinct business keys;
- 25 sample rows, compared value by value with the source columns they come from.
Sums may differ by 0.1% (Settings → Modules → Mapping and KPIs → Allowed difference in reconciled amounts). When duplicate keys were collapsed, the
report shows how much they added up to, so a difference has an explanation. Anything out of tolerance fails
the checks, and code that failed its checks can't be approved. You'll find the report under each table in
**Approve and build**.

**Mapping document.** In **Approve and build**, **Download Excel** and **Download markdown** build the source-to-target
spec for sign-off, as Excel or markdown. It has one row per target column (sources, transform in plain
English and SQL, business rules, default, null policy, owner, status, approver), and sheets for joins,
filters, precedence, aggregation, reference tables, business rules and the last validation. The document
holds code values, so it needs the data_viewer, engineer, owner or admin role. Every download is logged with a
fingerprint of the file (D-124).

**When a source table changes.** Each time Gaia proposes a project, it remembers the source columns it
used. If Core later finds a source's schema changed, the next proposal lists what was removed, added or
changed type, and sends every mapping and join that read a changed column back for review. Step 2 shows a
notice with the details. The table Gaia already built stays as it is: new code isn't generated or written
until those items are approved again.

**More transforms.** Besides direct, cast, concat, lookup and the rest, Gaia can propose `conditional`
(CASE on other columns), `standardize` (trim, case, ISO dates), `convert` (units or currency through a rate
table), `parse` (a field from JSON or a delimited string) and `code_map` (a reference table).

**Edit this project** reopens the form with its sources and target. **Archive** hides a project and rejects
what's still waiting in it; **Restore** brings it back. **Generate code for <project> only** limits code
generation to one project.

## Pipelines

Pipelines turns approved mappings into production Lakeflow pipelines, with your quality rules checked on every
load. It needs Mapping. Pick a pipeline at the top (one per subject area, such as Customers or Orders), then:

1. **Draft pipelines**: Gaia writes the pipeline code from the approved mappings and lists where each source's
   data comes from: already in Unity Catalog, a file drop (loaded with Auto Loader), or not landed yet (with
   the landing table it expects). Engineers approve the sources. Nothing is deployed.
2. **Review code and checks**: **What changed** shows the difference from the approved version; **Code** shows
   every file and **Download the bundle** gives the whole Databricks Asset Bundle as a zip; **Checks** lists
   the rules applied on every load and what happens to a failing row (kept aside in a quarantine table by
   default, or dropped, or stop the load); **Schedule and cost** shows the schedule, the monthly cost alert and
   the estimate. Approve the code at the bottom. A **breaking change** (a removed or narrowed column, a new
   business key, different history rules) needs the business owner first, then an engineer.
3. **Test in dev**: **Test without writing data** deploys the definition to dev, validates it and estimates the
   cost. Once the code is approved, **Deploy to dev and run** deploys it, runs it once and reconciles row counts
   with what Mapping checked.
4. **Release to production**: what happens depends on how your team releases code. With Git, **Approve and open
   the pull request** opens a pull request with the approvals, test results and cost in its description, and your
   CI/CD releases it (or Gaia deploys the merged commit, if set up that way, and only if it is the approved
   code). Without Git, **Approve and deploy to prod** deploys it. The table lists every deployment and pull
   request.
5. **Run and watch**: runs (rows loaded, kept aside and dropped, cost, errors), incidents for failed runs and the
   cost alert (at 80% and 100% of the monthly cap; Gaia never stops a pipeline over cost), and code changed
   outside Gaia (**Restore the approved code** or **Keep the edit**). If a source column the pipeline reads
   disappears, Gaia pauses the schedule before the next run and Mapping proposes a remap; once you've approved
   it, press **Resume the schedule**.

**Full refresh** (on Run and watch) rebuilds tables from scratch. Gaia never does this on its own. An engineer
picks the tables and says why; tables that keep history (SCD type 2) lose anything the sources no longer hold,
so the business owner must first press **Accept losing history** (a second person).

Actions that change a pipeline (promote, full refresh, restore, keep, resume) are approved on this page and
carried out by the `gaia-pipe-act` job a moment later; **Approved actions** shows each one and its result.
The engineer who approved a pipeline's code can't also promote it: a second engineer or admin does.

## KPIs

1. **Find KPIs**: Gaia reads past queries and dashboards and groups the different versions of each KPI, for
   example "30 of 70 uses take SUM(Amount); 20 subtract refunds; 8 use invoice date".
2. **Choose official versions**: the owner certifies one version, or several to keep them as separate KPIs
   (Gross revenue, Net revenue). Pressing **Approve** on a found KPI anywhere else (the review queue, the
   review item page) certifies Gaia's recommended version under the KPI's name. If what Gaia found isn't
   a KPI (a one-off analysis, say), press **Not a KPI** and say why; **Turned down** lists them, with Reopen.
3. **KPI library** step: certified KPIs and anything still waiting for you. **Add a KPI by hand** covers one
   Gaia didn't find: pick the table, name it, write the calculation (an aggregate such as `SUM(AMT)`) and
   say what it means. Gaia checks it runs on the table. You can add KPIs to tables where you are an engineer or owner. It waits for the table's business owner. Someone
   other than its author has to certify it, even when the author is the owner.
4. **Publish**: each certified KPI becomes a measure in a Databricks metric view
   (`<metric view schema>.<table>_metrics`). Gaia publishes on its own a few minutes after you certify;
   this step shows what is **waiting to publish**, what is **published** (and where), and anything that
   **couldn't publish**, with the reason. Engineers and admins can press **Publish now**.


If a KPI can't publish, the Publish step says why in one sentence and shows **Gaia's fix**: a calculation Gaia
tested, which publishes and gives the same number. The owner presses **Approve and publish again**. If there's no
fix yet, press **Fix it for me**; if Gaia can't find one, it says what it needs to know. You can always use
**Change it yourself**, or **Remove from the library** if the KPI isn't needed.

To change a certified KPI, open the **Library** step and click **Edit** on its card. Saving makes a new version,
publishes it again, and updates the metric view in the catalog. Don't edit metric views in Databricks: Gaia
flags those changes for review.

## Governance

Decides who can see which data. It's off until an admin turns it on, because it lets Gaia change access to your
tables. Set it up in **Settings → Modules → Governance**: a schema for the mask functions (its own, not Gaia's), and the
groups that see real values. Then give a security group the **security** role in **Settings → People → Roles**.

1. **Choose who decides**: shows who approves, who sees real values, and what is still missing.
2. **Find what's exposed**: Gaia looks for sensitive columns without a mask, groups that are too broad, and tables
   with the wrong owner. It runs every day and changes nothing itself.
3. **Review changes**: one card per change. **Review** opens it with who read the table lately, what may stop
   working, and the exact SQL. **Approve and apply** runs it. Only the security role can approve, never the person
   who proposed it, and a Gaia admin without that role can't either.
4. **Keep in place**: every day Gaia checks the changes it made. If someone altered one in Databricks, it asks
   whether to put it back.

| Change | What it does |
|---|---|
| Column mask | People outside your chosen groups see a hidden, partial or coded value. |
| Row filter | Each group sees only its own rows, by a code such as region or site. |
| Group access | Gives a group read or change access to one table, or takes it away. Groups only, never one person. |
| Table owner | Makes a group the owner. |
| Policy tag | Adds the tag that your own tag-based access policies look for, if you use those instead of masks. |

Engineers, owners, admins and the security role can **propose a change** under **More options** on
the Review step. To undo a mask, filter
or grant, open it and press **Propose removing it**; that is approved too. If the table changed between approval
and applying, nothing runs and the change comes back to the approver.

Good to know:

- Copies of the data in other tables aren't covered by a mask or filter. Time travel, clones and Delta Sharing stop
  working on a masked or filtered table.
- Gaia's own jobs keep seeing real values, so profiles, rules and loads stay right. You can turn that off.
- Access that a group gets from the schema or the catalog can't be taken away on one table. Gaia lists it for your
  Databricks admin.
- Turning the module off leaves everything in place. **Never delete the schema with the mask functions**: tables
  that use them can't be read without it.

## Running jobs

The **Jobs** page starts any Gaia job now. You rarely need it. Admins also see **Check audit log now** and **Archive now**. Jobs
also run on their own (times in UTC, as installed; an admin changes them in **Settings → Schedules & alerts → Schedules**):

| Job | When |
|---|---|
| Find and describe tables | Every night at 02:30 |
| Publish approved items | Every 15 minutes, and right after an approval |
| Check for outside changes | Every day |
| Run approved quality rules | Every day at 06:00 |
| Find KPIs | Every week |
| Collect pipeline runs | Every 6 hours, and after each scheduled update |
| Check deployed pipeline code | Every day at 03:40 |
| Check who can see data (Governance) | Every day at 04:30 |
| Apply approved access changes (Governance) | Right after an approval |

Recent runs and their status are listed under the buttons and on Home. A job that fails shows its error
there. **Running now** lists jobs in progress; engineers and admins can **Cancel** one. Work it already saved
stays, and running it again finishes the rest. Cancel also clears a job left showing as running after it
died.

The **Tables** page can re-run meanings for one table (**Redo approved meanings too** replaces approved ones),
and opens any column's meaning or rule for review.

## Settings

Only admins see the **Settings** page. Gaia works with the defaults: most teams only ever use Tables, People and
Modules. Every change is saved as a new version with a note, and each job
uses it from its next run, with no redeploy.

Anything Gaia can look up is a dropdown: model endpoints, catalogs and schemas, tables, secret scopes and keys,
users, groups and service principals. You can still type a name the list doesn't show. If Gaia can't read the
list (for example, no permission), the field becomes a text box. Fields that depend on a switch only appear when
it's on: turn on BI tools to see Power BI and Tableau, and turn on Power BI to see its settings.

| Tab | What it controls |
|---|---|
| **Tables** | Which tables Gaia looks at. Before you save, it shows which tables come in and which drop out. A new catalog or schema shows the grants to run, and waits for grants until a discovery run can read it. |
| **People** → Roles | Who is an admin, engineer, owner or security approver, and for which tables. Domain stewards get the owner role for their domain automatically. |
| **People** → Business owners | Business domains: their tables, the accountable owner, and the stewards who decide for them. Saving moves waiting decisions to the new stewards. |
| **AI & privacy** → Models and budget | Chat and embedding endpoints, with **Test connection** (it tests the app's access; jobs use the grants), the AI budget per run and per month, columns per model call, and the cost per 1,000 tokens. |
| **AI & privacy** → Privacy | Whether sample values go to the model, how many, which platform tags mean personal data, and the group that may read Gaia's copies of personal data. **Masking** is always on; to see real values for a while, turn it off with a reason and a length (up to the limit set here). A banner shows on every page until it turns back on by itself, or you turn it back on. |
| **Modules** | Turn Mapping, Data quality, Pipelines, KPIs and Governance on or off. Pipelines needs Mapping; Mapping, KPIs, Pipelines and Governance need their schema set first. Removing asks you to type the module name and pauses its jobs; deleting its tables too asks for `purge <module>`. A module with an update waiting shows **Apply update**. Each module's own settings are below: |
| Modules → Data quality | Anomaly sensitivity, when a draft rule is flagged, and how the health score is weighted. |
| Modules → Mapping and KPIs | Where mapped tables and metric views are written, how mapping candidates are scored, sample rows and reconciliation tolerance, one metric view per fact table or subject area, the view name, BI names that differ from table names, and the BI tools Gaia reads. |
| Modules → Pipelines | How code reaches production (pull request or Gaia), the Git repository and its token, dev and production schemas, the service principals runs use, schedule, time zone, what happens to rows that break an error rule, how long quarantined rows are kept, file drops and sources not in Unity Catalog yet, and the monthly cost alert. |
| Modules → Governance | How sensitive columns are protected (a mask, or a tag your own policies look for), where mask functions are kept, which groups see real values, which groups are too broad, who should own which tables, and whether Gaia's jobs see real values. Needs a note. |
| **Schedules & alerts** → Schedules | When each Gaia job runs (daily, weekly or a Quartz expression, with a time zone; publishing every N minutes), and pausing one. Saving starts a small job that applies it; jobs of a module that's off stay paused. |
| **Schedules & alerts** → Alerts | Teams or Slack webhooks, and who gets an email when a Gaia job fails. **Set value…** next to a secret field sends the value straight to Databricks secrets (scope `gaia`); Gaia keeps only the reference and never shows the value again. Then press Save on the card. |
| **Advanced** → Updates | Which version is installed, which is deployed, and the pending changes. After whoever installed Gaia deploys new code (`make upgrade`), **Apply update** runs Core's setup, then the modules'. **Run setup again** repairs a module. It shows the last Core setup run and whether it finished; when an update changes audit tables kept in a separate audit schema, it says an audit admin must run `gaia-core-setup` from Databricks Jobs. Admins also see a note on Home when an update is waiting. |
| **Advanced** → Grants | The grant script for the current scope, to copy or download, with **Include REVOKEs** (reads the current grants; if Gaia can't see them all, it says so and lists none), **Open SQL editor**, and links to the model endpoints and warehouse. Gaia runs nothing itself. |
| **Advanced** → Review & publishing | Confidence thresholds, when to send to owners, the catalog comment format, governed mode. **Table descriptions**: whether the AI drafts them, whether approved ones are written as the table comment, and whether Gaia may replace a comment it didn't write (off by default). |
| **Advanced** → Reading data | How many days of query history and lineage Gaia reads, and from which table. **Profiling**: how many rows and top values Gaia profiles. |
| **Advanced** → Audit & logs | **Audit**: legal hold, history kept, when a job counts as stuck, the auditor group, principals allowed to write audit tables directly, and where item checks start (these last two need a note, are announced on the review webhook and are listed in the next audit check). **App logs**: how much Gaia logs. **Keep Delta history longer**: SQL to copy. Every step is in the audit log. |
| **Advanced** → History | Who changed what and when, what each version changed, and one-click revert to any version. |

Gaia's own catalog and schema are set at deploy time, because the app needs them to start. They're shown
under **Modules → Set when Gaia was installed**, read only. **Reset to defaults** goes back to the install values. Every change is in the
audit log.

## For auditors

You get the **auditor** role from an admin. You see three pages: **Audit**, **Review item** and **Help**. You
can't change anything, and you never see data values: where an item would show sample values, you see that
they're withheld. Everything you open is itself recorded.

**The Audit page.** Pick what to look at under **Show**:

| Show | What it lists |
|---|---|
| Changes | Every change: who, when (UTC), through the app, the command line or a job, the item, the action, the reason, and what changed (values withheld). |
| Data views | Who was shown data values, for which item and columns, and whether they were masked. |
| Exports | Every download and command-line export, with a fingerprint (sha256) of the file. |
| AI calls | Every call to the AI model: who asked, for what, which tables and columns it was given, and fingerprints of what was sent and received. The text itself is never stored. |
| Runs | Every job run, who started it, and how it ended. |
| Refusals | Every time someone tried something their role doesn't allow. |
| Approval exceptions | Admin overrides, approvals on someone's behalf, and self-approvals. |
| App logs | Gaia's own log messages. |
| Integrity | Whether the audit log is intact: the last nightly check and anything it found, the seals, the daily archive, whether masking was ever off, and whether a legal hold is on. **Check files** re-checks one day of the archive against its manifest and seal. Admins also get **Check audit log now**, **Archive now** and **Accept…** for an open finding (with a reason; Gaia checks again first, and the acceptance goes to the review webhook). |

Filter by dates (UTC days), person, action (end with `*` for "starts with", for example `platform:*`), item,
channel, module and outcome. **Download** gives CSV or JSON of everything that matches, not just the page shown.
**Download everything (zip)** gives every source and the integrity report for the dates in the filter, with a
`manifest.json` of each file's fingerprint (sha256).

**One item.** On **Review item**, **Evidence pack (zip)** downloads everything about that item: its versions,
every event, the AI calls behind it, what was published, outside edits, who viewed or exported it, and a check of
each record's fingerprint. `manifest.json` inside lists a fingerprint of every file, so you can show later that
nothing in the pack was changed.

Everything is in the app: on a Databricks workspace your own login has no access to Gaia's tables, so use the
Audit page, **Download everything** and the evidence pack. Each is recorded in the export log.

## Questions

- **I approved something but don't see it in Catalog Explorer.** Publishing takes a few minutes. Check
  Home → Numbers and activity for a failed publish job.
- **A button says the job couldn't start.** The module's job isn't deployed or the app isn't allowed to run
  it. Whoever installed Gaia runs `make upgrade` once.
- **I don't see a screen.** It belongs to a module that isn't installed, or your role can't use it.
- **Gaia learned nothing from past queries.** Query history may be hidden from Gaia's service principal. See
  "Query history" in the install guide.
