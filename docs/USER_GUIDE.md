# Gaia user guide

Gaia reads the tables you point it at, drafts what they mean, what "good data" looks like, how to map them
and how your KPIs are defined. People review those drafts, and what they approve is published to Unity
Catalog. **AI drafts, people approve.** Nothing reaches the catalog without a person's approval.

You only ever need this app. Everything runs from here.

Showing Gaia to someone else? The [demo script](DEMO_SCRIPT.md) walks through every page in order, with
the Crunchy Fit demo data.

## Finding your way

Until Gaia has read its first tables, an admin's **Home** shows one list, **Get started**. The steps marked
**Can wait** don't hold anything up. Once the tables are read, the list makes way for what is described here.

Start on **Home**. **Waiting for you** lists what to do next, most urgent first, with one button for each. **Answer** means Gaia has a question it can't settle from the data. **Review** means a draft is ready for you to approve, fix or reject. When it says
"You're all caught up", there's nothing to do. **Your way through** shows the whole path, from bringing data in to
numbers people agree on, and which step you're on; press a step to open it. **Numbers and
activity** has health scores, recent jobs and the AI budget for when you want them. Business owners see their own
tables there instead, with each table's quality.

**Search** at the top of every page finds a table, column, KPI, business rule or glossary term by its name.
Type a few letters and pick a result to open it. **Ask Gaia** beside it opens help with the page you're on.

**Getting help.** Press **Ask Gaia** at the top of any page (on a phone, the chat bubble). It explains the page and the step you have open, and answers
questions you type, such as "how do I undo an approval?". Answers come from this guide and Gaia's own help. The chat
can't see your data and can't change anything, so ask about how Gaia works, not about your numbers. Don't type
names or personal details: Gaia hides dates and long codes before the AI reads your question, but not a name. When an answer
is written by AI, it says so. If the AI budget is nearly used up, or an admin has turned the AI off for help, you get
the closest written answer instead. **Help** in the menu has the same chat, common questions, the words Gaia uses and
this guide.

The numbers in the menu are the decisions waiting on each page. For a business owner they count only what is theirs.

| Menu | Pages |
|---|---|
| Top | **Home**, **To review** (everything waiting for a decision), **Tables**, **Definitions** (business rules and the glossary) |
| **Build** | **Meanings**, **Mapping**, **Match records**, **Data quality**, **Pipelines**, **KPIs**, in the order an engagement usually goes |
| **Manage** | **Jobs**, **Audit** (admins and auditors), **Settings** (admins only), **Help** |

A page is in the menu only while its module is on. Admins see what is off under **Turned off**, at the bottom of the
menu, with a link to turn it on.

Business owners get a shorter menu: Meanings, Mapping, Match records, Pipelines and Jobs are for engineers and
admins. Links to those pages still work, and Home sends an owner to the matches that need their answer.

**Gaia moves on by itself.** When everything a draft needs is ready, Gaia starts it: it looks at new tables as
soon as you save them, drafts quality rules for tables it has just described, runs approved rules for the first
time, looks for records to match once your tables are described, looks for KPIs when you turn that module on, writes the mapping code once the last mapping is approved, and
drafts the pipeline once the code is approved. These are drafts and checks only. Nothing is approved, built,
deployed or published without a person. Gaia looks every 15 minutes, and whenever an engineer or admin opens
Home. Each start is in the audit log.

**Gaia tries again before it asks you.** When one of its drafting or checking jobs fails, Gaia runs it again, at
most twice a day (once when it doesn't recognise the error). If the cause is one a second run can't fix, such
as a missing permission, a table that is gone, a fault in the job or a run someone cancelled, it doesn't retry.
Only then does Home show the job, with what went wrong and what to do in plain words. The
full error is one click away on Jobs. Gaia never retries a job that builds, releases or changes access. An admin
can turn either behaviour off in Settings → Schedules.

**A second model checks what Gaia is sure about.** The drafts Gaia calls sure are the ones people approve
together, so a second model reads each of them against the same evidence, one call per table. When it agrees, the
banner over the list says so. When it disagrees or can't tell, the draft is left out of *Approve all*, carries a
"Second model disagrees" or "Second model wasn't sure" flag, and says why when you open it. To make the check more independent, an admin can pick a different
model for it in Settings → Models and budget. The check stops when the AI budget is nearly used, and the drafts
wait for you as they always did.

**Gaia asks when it can only guess.** A name such as `mdeoff` or `_c0` says nothing by itself. When no comment,
query, approved meaning or readable value explains it, the draft goes to the owner as a question and never into
*Approve all*. A comment on the column, or a table comment with a line such as `mdeoff: medical deductible`, answers
all of these at once: add it and draft again. Gaia also asks whether a text such as `NA` or `-` means there is no value.

**One question for the columns it is about.** When Gaia asks the same thing about several columns of a table, it
asks once, above the list on To review and Meanings: "What do 23 column names in pitching mean?", "Are 7 columns
personal data?", "Does NA mean no value in 3 columns?". A column that is in several tables of a schema is asked
about once too, with the tables listed ("Is playerID personal data? It is in 3 tables of baseball"), unless its
name says nothing (`id`, `name`, `_c0`). Each question says what the problem is, why it matters and what to do,
and shows every column with Gaia's guess and the values it saw, never the values of a column it hides.

You decide each column on its own row: **Approve**, **Edit** or **Reject** for a guess, **Personal** or **Not
personal**, **No value** or **Real value**. Edit opens the name and the description under the row and approves what
you wrote. Reject asks for a reason. Approvals and rejections can be undone right away. The other answers are taken back under **Answers given**. To answer for several at once,
pick the columns or tables below the list. For names you can also paste a list of what they mean, one column a line
(`mdvis: visits to a doctor`). The columns you don't answer stay open, so you can do some now and the rest later,
or leave them with **I don’t know**, which decides nothing and moves the question to the end of your list.
Engineers and admins can also send a question on with **Ask someone else**.

Gaia checks each guess against the data. When a column's values are the ids of another table, a guess that says
something else ("Distance") becomes "Link to airports". The row says how many values match and what the AI guessed
first. When the values speak against a guess and Gaia can't tell what is right, the row says **Check this**: a yes or
no guess for a column with 345 different values, or a table's own key described as something from another table. For a
column that isn't asked about, the same note is in the draft's evidence, and **Approve all** leaves it out.

Nothing is picked for you where a wrong answer would matter: no guess is marked
right, and no column is marked **Not personal**, until you pick it. A guess for a column whose values Gaia hides
can't be marked right before someone has said **Personal** or **Not personal**, because approving it would show
the values. Every answer is saved as you give it and written to the audit log for each column. The line at the
top says how far along everyone is ("Answered for 12 of 40 columns"), and the page opens on the next open
question. Questions about columns that a key, a link or a mapping uses come first, and say so. **Answers given**
lists the answers on drafts that still wait, each with **Ask again**. An approved meaning is changed on Meanings
as before. Gaia no longer asks about `NA` in a column where every other value is a number.

**Gaia can approve column meanings by itself, if you let it.** This is off unless an admin turns it on in
Settings → Schedules and says why. With it on, Gaia approves a column meaning when it is sure, the second model
agrees and the column holds nothing personal. Everything else still waits for a person. The review screen says
how many it approved this week with one **Undo** for all of them, anyone who may approve can undo one at any
time, and Gaia never approves an undone one again. Each approval is in the audit log as *Approved without a
person*.

**Approved work becomes a Genie space.** Once something is approved, Gaia writes a Genie space from it: the
tables with approved descriptions or meanings, how they join, your business rules, and every certified KPI with
its formula. Gaia rewrites it when approved work changes, so edits made in the space itself are replaced. Home has
an **Ask in Genie** button once the space exists, and the publish step of Meanings and of KPIs has an "Ask in
Genie" box: before there is a space it says what it is waiting for, after that it has the link. About once a day Gaia also asks Genie each certified KPI and
shows the score there, like "Genie got 7 of 8 certified KPI questions right", with the query Genie wrote for
any it answered differently. That usually means a KPI's meaning or a column meaning needs clearer words. A space
holds 25 tables. While everything approved fits, there is one space for all your schemas, so a question can
cross them. When it no longer fits, the box says how many tables were left out, and Gaia also keeps one space per
schema and lists them there. **Share** on the box shows who can ask, lets an engineer or admin add a group or a person by
email, and has the link to send. Sharing lets someone open the space and ask; Genie answers each person only from
the tables they can already read, so it gives no access to data. To take someone off, use Share in the space in
Databricks. An admin can also list groups, and choose whether to keep a space per schema, in Settings →
Schedules. If someone deletes the space in
Databricks, Gaia doesn't make another until an engineer or admin presses **Make it again**.

**Times are in your own time zone.** The app shows every date and time as your browser's clock does, and names the
zone ("today, 10:26 EST"). Files you download use UTC.

## Say what you want (Home)

The box on **Home** turns a goal into a plan. Type what you want in plain words and press
**Plan it** (or Enter):

- Type **@** to tag a table, schema, business area, KPI, business rule, mapping project or pipeline. A list
  opens as you type; arrows and Enter pick one.
- Start with **/** to say what kind of goal it is: `/describe`, `/quality`, `/build`, `/pipeline`, `/kpi`,
  `/rule` or `/explain`. Without it, Gaia's AI reads the goal, or matches keywords if the AI isn't available.

Examples: `Document what the tables in @crm mean`, `Check data quality on @crm.mbr_mstr`,
`/build a clean customer table from @crm.mbr_mstr and @erp.cust`, `Connect our Salesforce`,
`Fix the bad values in @crm.mbr_mstr`, `Find the same customers across systems`, `Hide personal data from analysts`.

The plan opens as its own page. On the left is every step from where things stand today: what's done, the next one
you can do, and who does the others. The button on a step opens the right page, already filled in (the tables, the
project, the right step). Buttons only take you there: nothing runs or saves until you press the button on that page.

**How Gaia read your goal** is on the right. If it got something wrong, change the kind of goal, remove a tag, or pick
the right one when a name matches more than one thing. The plan updates at once. **Back to Home** keeps your plan as a
draft you can open again; **Start over** drops it.

For a `/build` goal, the Mapping page opens a new project with the name and sources filled in. Press
**Draft the columns with AI** to get a first draft of the target table from the sources' approved meanings;
every column is yours to change before you create the project.

**Team goals.** *Save as team goal* keeps the goal for everyone; anyone can open it from Home. Its creator or
an admin can change or archive it.

**Focus.** *Focus on this* (or the **Focus** list under your name in the sidebar) narrows review lists and Tables to the
goal's tables and to the mappings and pipelines built from them. A line always says how much is
hidden; **Show everything** turns it off. Focus never changes what you're allowed to do, and *Approve all
… in focus* only approves what you can see. Your focus comes back for a day.

## How do I…

| To | Do this |
|---|---|
| **Give a colleague access, or change what they can do** | An admin opens **Settings → Users and roles**, presses **Add someone**, picks the person or group and ticks their roles. To change someone, press **Change** on their line. |
| **See what waits for me** | Open **To review** in the sidebar. **Assigned to me** lists what was sent to you by name. |
| **Take back a decision** | Right after approving, press **Undo**. Later, open the item on **Review item** and use **Change it**, **Retire it** or **Reopen**. |
| **Limit what Gaia spends on AI** | An admin opens **Settings → Models and budget** and sets the budget per run and per month. |
| **Stop a job from running by itself** | An admin opens **Settings → Schedules** and turns it off there. |
| **See which rows a rule leaves out** | Open the rule and press **Approve**. Gaia shows the exact rows first, and approves nothing until you say so. |
| **Hide personal data** | Open **Governance**, step **Review changes**, and approve the mask. |
| **Go back to earlier settings** | An admin opens **Settings → History**, then **Go back to an older version**. |

## Who does what

| Role | What they do in Gaia |
|---|---|
| **Admin** | Can do everything in Gaia, alone. Sets up tables, models, budgets, alerts and who has which role on the **Settings** page. Keep this to a few people. |
| **Engineer** | Starts jobs on the **Jobs** page, does the first review pass, bulk-approves confident drafts, reviews generated code. |
| **Owner** | Answers questions about their own tables and certifies KPIs. Sees only items for their tables. |
| **Security** | Approves changes to who can see data (masks, row filters, group access, table owners), never their own. Only used by the Governance module. |
| **Viewer** | Looks around and changes nothing. |
| **Auditor** | Reads the audit log on the **Audit** page and downloads evidence. Can't change anything and never sees data values. |

Your roles show under your name in the sidebar. Without any role you can't open Gaia: the page says who you're signed
in as and has a request to copy for your admin. **Viewer** is enough to look around.

### Business owners and helpers

Gaia follows the usual data-governance split:

- **Area**: a business unit or subject area (Finance, Members, Operations) and the tables in it.
- **Accountable owner**: one named person, usually a business leader, who answers for the area's data and
  signs off on what it means. They don't need Databricks or Gaia access. A department can't be the owner,
  because someone has to be accountable.
- **Helpers**: the people or Databricks groups who decide in Gaia for the owner, day to day. Using a group
  means the work doesn't stop when one person is away.

Admins set these in **Settings → Business owners**. Decisions that need the business go to the area's
helpers, and the review page shows the accountable owner. If the owner agreed by email or in a meeting, the
helper ticks **"<owner> agreed outside Gaia"**, says how (email, meeting, chat, phone, document) and where the
evidence is, then approves. The approval records who agreed, the method and the evidence, and it is listed under
**Settings → Audit and logs → Approvals outside the usual rules**, with admin decisions made for an owner. One person can't
give both approvals of a two-person decision (a business rule's statement and SQL, a breaking pipeline change's
impact and code, a full refresh's owner and engineer approvals), unless they are an admin.
A table in no area goes to its catalog owner, then to the Gaia admin.

## How each module works

Every page under **Build** (**Meanings**, **Mapping**, **Data quality**, **Pipelines**, **KPIs**, **Governance**) is a
short set of numbered steps. The steps across the top show what's done (✓) and where you are. The page opens on the first
step that still needs you. Each step says what it's for and has one main button. Click any step
across the top to jump straight to it, forward or back, or use **Next** and **Back**.

You approve and reject right on the step. The list on the left has everything waiting, with how sure Gaia is as a
percentage, such as **95% confident**. Click a row to see the draft and why Gaia thinks so on the right, then **Approve**,
change it, or reject it. The next one opens on its own. Engineers also get one button that approves every item Gaia is
at least 90% sure of (you can change that number in **Settings → Review and publishing**). Generated code and KPI
versions open on their own page, because you need to read the code or compare the versions first.

**Undo.** After a decision, a line at the top says what you did, with **Undo**. It puts the draft back as it was. You can
undo your own decisions for an hour, as long as nobody has changed the item since. Approved code, KPIs, pipelines and
access changes can't be undone this way: open the item and retire or remove it. Both the decision and the undo stay in
the audit log. If Gaia was already writing the approved text to the catalog when you undid it, the same run takes it
out again.

**SQL you type, and SQL Gaia drafts.** A mapping expression, a row filter, a join condition, a quality rule's
condition and a KPI's formula are each one SQL expression over the table's columns, made of Spark's built-in
functions. Gaia checks every one before it runs it, a model's draft and your edit alike, and says why when it
refuses: a second statement, a query inside the expression, a function that reads secrets or files or calls a
model, `${`, or a function that isn't built in. A function your team wrote can run any code, so an admin names
the ones you trust in `gaia.yaml` (`sql.extra_functions`). A quality rule written as a whole query may read
only its own table. Generated code can't be edited while you approve it: change what it is built from, and
Gaia writes it again.

**What you type is what runs.** Gaia stores and runs your SQL in the words you typed. It changes only the
spacing, the case of keywords and function names, and a few spellings Spark reads as the same thing (`==`
becomes `=`, `!=` becomes `<>`, `CURRENT_DATE` gets its brackets). A text it can't keep that way is refused, with
how Gaia reads it, so you can write it that way if that is what you mean: `a = b IS NULL` is read as
`(a = b) IS NULL`.

**One row per key.** Where Gaia keeps one row among several with the same key (the newest row for a business
key, one row of a joined table, the first system that has a value), two rows that tie are told apart by every
other column, so the same row is kept on every run.

**To review** has the same lists for everything in every module, one type at a time.

## Business rules

**Business rules** (under Definitions) is one library of the rules the business runs on, such as "Members with
status A or F count as active". Each rule has:

- a **statement** in the business owner's words, and
- its **SQL**, with named inputs in braces (`{status} IN ('A', 'F')`), each tied to a business term and the
  column that carries it.

A rule needs **two approvals**: the business owner (or a helper) approves the statement, then an engineer
approves the SQL. Until both are in, nothing can use it. An admin can give both, one after the other on the same page.
If only the SQL is edited, the approval of the statement stays.

Rejected and retired rules are under **Rejected or retired** on the same page, with a button to put them back in review.

Mappings, row filters, KPIs and quality checks use a rule by name: write `RULE('active-member')` in their
SQL. Each rule card lists everything that uses it. A **validation** rule (what the data must satisfy) also
becomes a Quality check on its table, proposed for an engineer.

To change a rule, use **Change this rule**. The change is a new version and needs both approvals again.
Then every mapping, KPI and quality check that uses the rule goes back to review, and generated code changes
only after each of them is approved again.

Gaia can draft rules for you: paste legacy SQL, a stored procedure or workshop notes under **Draft rules from code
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

Open the table on the **Tables** page. The **Gaia suggests** part shows the draft and its confidence,
next to the table's comment in Unity Catalog now and what it becomes after publishing:

- **Approve** approves it, like approving it in To review.
- **Edit** lets you change the text, then saves and approves it. **Write one** does the same when there's no draft.
- **Reject** turns the draft down with a reason. Gaia doesn't draft that table again on its own.
- **Regenerate** asks the AI for a new draft to review.

Drafts also wait in **To review** and in **Review meanings**. Once approved, Gaia writes the description
as the table comment. If the table already has a comment someone else wrote (for example one accepted in Catalog
Explorer), Gaia keeps it and the description stays in Gaia, unless an admin allows replacing it. Retiring a
published description puts back the comment that was there before.

### Keys and relationships

With the column meanings, Gaia works out each table's **primary key** (the column or columns that identify one
row) and its **relationships** (a column that points to another table's key). It uses the meanings, joins in query
history and approved mapping joins, then counts the rows. When the names say nothing, it looks for columns that are
different in every row, and for columns whose values are all in another table's key. Those cards say "Found from the
values", and need a closer look. No AI model is asked and only counts are kept.

They wait in **To review** and in **Review meanings**, one at a time. Each card shows what the data says:

- A primary key with blank or repeated values, or on an empty table, can't be approved. Fix the data, then run
  the draft again.
- A relationship shows how many rows point to nothing. You can still approve it: Unity Catalog doesn't check it.
- A relationship that can't be used is shown with the reason: too many rows without a match, or a number on one side
  and a text on the other. You can't approve it until that is fixed.
- A relationship can only be written once the other table has its primary key, so approve that one too.

Once approved, Gaia adds the key in Unity Catalog, where Catalog Explorer and Genie can use it.
**Publishing a primary key also makes its columns NOT NULL, so a later load with a blank key fails.** Unity Catalog
does not stop repeated values. A key someone else declared is never replaced. Retiring a published key removes it
and lets the columns be blank again if Gaia was the one that changed that.

An admin can turn off the proposals, or the writing to Unity Catalog, in **Settings → Review and publishing → Keys and
relationships**.

## Reviewing one item

Every decision starts with a box that says what Gaia asks and why it matters. Beside **Approve** and **Reject** it
says what happens after each.

**Open the full page** shows everything about one proposal:

- **The proposal**: for a column, its proposed meaning, the kind of value and whether it's personal data.
- **The evidence**: why Gaia thinks so, for example the column's values, how queries use it, or its lineage.
- **Masked samples**: personal data is masked before you or the model see it. When Gaia can't tell whether a column is
  personal, for example because its name is in another language or it holds nested data, it hides the values and asks.
  Answer **Personal** and the values stay hidden. Answer **Not personal** and Gaia can show and use them after it next
  reads the table. You can't approve the draft without an answer.
- **Couldn't read**: Gaia doesn't draft a meaning for a column or table it couldn't read. It says so on the table's page.

Then **Approve**, **Edit and approve** (Gaia keeps its original as history), **Reject** with a reason, or
use **Ask someone else** to send it to the business owner's helpers, hand it to someone else, or add a
question for the owner. Engineers and admins can reassign, and an owner can pass an item they may decide to another owner; the status reads "Waiting for the business owner"
until a helper decides. After a decision, Gaia goes back to the page you opened the item from. From To review, it
opens the next item of the same kind.

**Evidence** and **History** are folded under the decision, with sample values, the other answers Gaia weighed and
the AI call behind the draft.

**Filters** on To review: narrow the list by who it's waiting for (engineers or business owners), a minimum
confidence, or **Assigned to me**.

### Rows a decision leaves out

Some decisions leave rows out of a table: a filter, a join that keeps only matches, code that keeps one row per key, a
pipeline check that sets failing rows aside, a business rule that says which rows count, or a correction that drops
copies. For a business rule this comes when its formula is approved, after its words. Before you approve one, Gaia opens
**Look at these rows first** with the exact rows, why each group goes and how many there are in all. Personal data is
masked. Nothing happens until you press **Leave these rows out and approve**. When nothing would be left out today,
there is no window. These decisions are never part of **Approve all**.

### Two people, or one admin

An admin can do every step alone, also approving their own work. Each time, the audit log marks it as approved by the
same person. If your company needs two people for access changes, production releases, business rules and KPI formulas,
turn on **Ask for two people, even for admins** in **Settings → Users and roles**. Where this guide says that someone
else approves, that is true for everyone but an admin, and for admins too once the setting is on.

### Changing a decision later

Nothing approved is final. Open an approved or published item:

- **Change it**: edit the fields and save. Gaia keeps the old version as history, saves a new approved version
  and publishes it again. A KPI's formula is the exception: a formula you change waits for someone else's
  approval, and the old one stays in use until then.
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
   flagged: either the data has a problem or the rule is wrong. Only approved rules run. A rule that can't run,
   for example because it names a column that isn't there, can't be approved: Gaia says what is wrong with it.
   **Rules already decided**, below the list, has every approved, rejected and retired rule. Open one there to
   change it, retire it, or bring it back.
3. **Run checks**: approved rules run every day with no AI calls. **Run approved rules** runs them now.
4. **Fix what fails**: scores, failing rules and incidents. Gaia opens an incident when something jumps, for
   example "Blanks in ZIP Code jumped from 1% to 20%", and sends it to the table's owner. Assign an incident
   to someone, press **I am looking into it**, **Resolve** it, or **Reopen** it. Under a failing rule Gaia says
   what it would do, already tested on the table. When the rule is behind the data, for example a new status
   code that hundreds of rows use, it suggests the corrected rule and says how many rows would still fail:
   press **Apply** and the table is checked again. **Not this** removes a suggestion for good. When the data is
   wrong, Gaia drafts a correction; see below.

### Correcting bad data

Under a failing rule, Gaia shows each value as it is now and as it would be, and how many rows would still
fail. Nothing changes until someone approves.

- **Approve** puts the correction in the corrected table, a view beside the original. The loaded table and its
  source don't change. Rows loaded later are corrected as well. The column `_gaia_original` keeps what was
  loaded in every corrected row.
- **Take back** removes a correction, and the loaded values show again.
- **No correction** means the data doesn't show what the value should be, for example a date that can be read
  two ways or an amount outside its range. Gaia says why and doesn't guess.
  You also see it while Gaia can't tell whether the column is personal: approve its meaning with the answer Not
  personal, and Gaia drafts a correction once it has read the table again.
- **Correct it yourself** is for when you know the answer: say what each value should be, write the values
  differently, fill blanks from another column, or leave bad values blank. Gaia tests it on the table, and it
  is approved like any other. A value that can't be right, such as a word in a number column or a code that isn't
  in the table it points to, is refused with the reason.
- **Where it started** names the first table that already has the problem, as far back as Databricks has a record.
  **Message for the owner** has a text to copy, so it can be corrected at the source. Gaia doesn't send it.

**Correct it yourself** isn't there for a late load or for two columns that disagree. Those can only be put right
where the table is loaded.

An admin first picks where corrected tables go: Settings → Modules → Data quality → **Put corrected tables in**.
Until then a correction can't be approved, and the page has a button that opens the setting.
Everyone who can read that schema can read the corrected tables.

### Using the corrected data

A corrected table changes nothing by itself. Under **Use the corrected data**, on **Fix what fails**, Gaia lists the
mappings and KPIs that read the table, and Home reminds you until you choose:

- **A mapping** gets new code, which you approve like any other. Its pipeline follows from the approved mapping.
- **The KPIs of a table** change together, so two numbers never disagree because one uses corrected rows. You see each
  number now and after before you confirm, and you need the right to approve every one of them.
- **A mapping that only adds new rows** keeps the loaded table. Rows it added earlier would not change, so the result
  would be part corrected and part not.

You can go back to the loaded table in the same place. Three things follow from choosing the corrected data:

- A correction approved later changes those numbers at once. The approval names the KPIs and mappings it changes.
- **Compare the versions** of a KPI uses the corrected data too.
- Data quality can't be turned off until everything reads the loaded data again.

Under **More options** on each step of Data quality:

- **One table**: draft or run rules for a single table, optionally redrafting rules it already has.
- **Write your own rule**: say in plain words what must be true ("order date is never in the future"). Gaia picks the kind of
  check, tries it on the table and shows how many rows would fail. You can also pick the table, column and check
  yourself. It goes to review like any other.
- **Rule files**: download approved rules as YAML or as Databricks DQX checks, or import a YAML file of rules.

## Mapping

1. **Describe the table**: name the project, pick the source tables, and list the target columns (name, type,
   required, business key).
2. **Propose mappings**: Gaia proposes which source column feeds each target column and how to join the sources.
3. **Review mappings**: approve each one, or open **Details** to change a transform. When a
   column's SQL doesn't run, Gaia repairs it first and says what it changed; you're asked only if it can't.
4. **Generate code**: press **Generate and check**. Gaia writes the SQL and checks row counts, required columns, types and unique keys. If a
   check fails, Gaia tries to fix the mapping behind it and shows you the changed mapping. Approve it and the
   code is written again (if you can't start jobs, an engineer presses **Generate and check**).
5. **Approve and build**: read the code and approve it. Only then does Gaia create the table.

**Summary tables.** For a table such as sales by store and day, Gaia starts from the table it adds up, and drafts how
several source rows become one row: which columns identify it, and what is added up or counted. You approve that
choice before the code is written. When a check fails, **Why it failed** says what was found, in numbers.

**Joins.** Each join shows its row impact: how many rows the driving table has, how many a left join keeps,
how many an inner join keeps, and how many find no match. When the key alone repeats across companies, Gaia
joins on a composite key (for example `CUST_NO` + `COMPANY_CODE`). When a join multiplies rows (one customer
matching two addresses), Gaia fixes it before you see it: it measures the possible fixes (join only some
right-side rows, for example `ADDR_TYPE = 'PRI'`, or keep the newest right-side row per key), the AI picks the
one that fits the target, and Gaia measures the result. The card says what was fixed and why; check the choice
and approve. **Details** has the other fixes, and the join type and filter, if you want something else. A fix
you reject isn't proposed again. If nothing works, the join stays blocked and says what Gaia tried. Joins that
were already waiting when you updated have a **Fix it for me** button.

**Which rows stay** is your choice on every join, and the generated code follows it:

- **Left** keeps every row of the main table. A row with no match gets blanks in the columns that come from
  the joined table.
- **Inner** keeps only the main-table rows that have a match. The others are left out of the new table, and
  the check on the generated code shows how many, marked **As approved**.

Each join shows both with the rows they keep today and says which one Gaia recommends and why. Gaia drafts
left, so that no row is left out without someone deciding it. There is no right or full join to pick: the main
table is the one the target's key comes from, so to keep every row of the other table, make that table the main
one.

**Grain.** Gaia measures what one row of the main source table means ("one row per order number and line
number") and compares it with the target ("one row per order"). If the target is coarser, code generation
stops and Gaia proposes an **aggregation**: group by the target's key, keep columns that never change within a
key, sum amounts and quantities, count rows for counts. Approve it in **Review**, or change it first.

**Row filters.** Gaia looks for rows that don't belong (test records, soft-deleted rows) and proposes a filter
with how many rows it leaves out. Add your own with **Add a row filter**: say which rows to leave out in
plain words, and Gaia writes the condition, measures it and sends it for review. **Write the SQL myself** takes
a condition for the rows to keep, or a business rule such as `RULE('active-member')`. Only
approved filters go into the code. A filter on a joined table narrows that table before the join. It doesn't
take rows out of the main table: with a left join, a member whose claims the filter all leaves out stays in the
list, with blanks. Choose an inner join if those rows should go.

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

**Columns inside columns.** A source column can hold fields (`name.common`) or a list (the lines of an order).
Gaia offers each field as a source of its own, also several levels down, and you can type one as
`table.column.field`. Put backticks around a name with spaces or signs in it. A field counts as personal when its
column does. Gaia has no counts for a single field, so it can't translate codes held in one and asks instead.

For a row for each item of a list, choose the list under **One row for each item in** when you describe the target
(`one_row_per: orders.lines` in YAML). The table with the list becomes the main table. For a list named `lines` you
can then map `lines_item`, or a field such as `lines_item.sku`, and `lines_position`, which counts from 1. Use the
position in the business key when nothing else tells the items apart: Gaia doesn't build a table that would lose items. A row with an empty list gives no rows, and
Gaia says how many there are. Only one list per target can become rows. If the load merges into the table, an item
that is later removed from its list stays there.

**Loading an existing table.** On the **Load an existing table** tab, type `catalog.schema.table` and press
**Load its columns**. Gaia reads the table's columns, types and comments, and makes its primary key the
business key. Edit the columns in **Build it here** if you need to: drop any Gaia shouldn't fill, and they're left as
they are. The approved code never replaces the table. It **merges** on the business key (updating only the
columns Gaia fills, and adding new rows), or **appends** when the table has no key. Before you approve,
validation checks that the table still has every column the code writes, with a compatible type.

**Keys, audit columns and missing values.** In the target YAML you can add:
- `surrogate_key: {name: account_sk, method: hash}`, a BIGINT built from the source system and the business
  key (the same row always gets the same value). `method: identity` uses a Databricks identity column instead:
  Gaia creates the table first and then loads it, and existing rows keep their numbers on later merges.
- `audit_columns: [_source_system, _source_tables, _loaded_at, _batch_id, _record_hash]`. `_batch_id` is
  the same for every row one load writes; `_record_hash` changes when any value in the row changes.
- per column, `null_policy: keep`, `default` (with `default: "'unknown'"`: a SQL value that reads no column,
  such as `'unknown'`, `0` or `current_date()`), or `reject` to leave out rows where it's missing. Validation reports how many rows the policy leaves out.

**Values that don't fit.** For `string(40)` columns Gaia counts values longer than 40 characters, and for
`decimal(p,s)` columns values that the type would round or can't hold. Either blocks approval until you fix
the mapping or widen the type. Timestamps that come from a source with no time zone are noted, since they're
read in the session's time zone (UTC unless set).

**Reconciliation.** Besides row counts, the code's checks compare the target with its sources:
- the sum of each amount column, month by month (by the target's first date column), source against target;
- the number of distinct business keys;
- 25 sample rows, compared value by value with the source columns they come from.
Sums may differ by 0.1% (Settings → Modules → Mapping → Fine tuning). When duplicate keys were collapsed, the
report shows how much they added up to, so a difference has an explanation. Anything out of tolerance fails
the checks, and code that failed its checks can't be approved. You'll find the report under each table in
**Approve and build**.

**Mapping document.** In **Approve and build**, **Excel document** and **Markdown document** build the source-to-target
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

To change a project, open step 1, edit it and save. **Archive this project** hides it and rejects what's still
waiting in it; **Restore** brings it back.

## Match records

The same thing is often recorded differently in each system: one part number with dashes and one without, or a
supplier under two spellings. **Match records** works out which records are the same and saves the answer as a table.
What the things are depends on your business. Gaia reads it from your tables, in any language, and assumes nothing.

1. **Gaia looks.** Once your tables are described, it lists what they track and which systems have it. For each
   thing in more than one place it drafts rules and tries them on your data. **Look now** does this again. When only
   one system has something, or both already use the same IDs, Gaia says that there is nothing to match.
Open one of them and the page takes you through three steps, one at a time. Each says what the issue is, what you
decide, and has at most one main button.

2. **Step 1, approve the rules.** Each rule says when two records are the same, for example "If the part number is the
   same, Gaia matches them". Other rules only ask: similar names never match records by themselves. Below them you see
   how many records there are, how many match a record in another table and how many match nothing, and an example of
   two records the rules match. Gaia leaves out a rule whose records differ in everything else. That catches two
   systems that both count from 1. When nothing else in the tables can confirm a rule, the page says so and asks
   you: **yes, always** (Gaia matches them all), **no** (Gaia doesn't use the rule), or **not sure** (a person answers
   each pair in step 2). One answer settles all of a rule's pairs. A pair is two records from different tables, so
   one customer that is in three tables makes three pairs. Only long codes that hardly repeat, such as a tax number, can confirm themselves; a postcode can't.
   Numbers and codes are compared without case, punctuation and leading zeros, unless one of your tables uses just
   that to tell two records apart. Then they have to be spelled the same.
   **Change the rules** opens a form for all of it. Gaia checks a change on your data before anyone can approve it. An
   owner or engineer of every table in the rules approves. Approved rules can be changed later, or stopped with **Stop
   using these rules**.
3. **Step 2, answer unclear pairs.** Gaia shows two records side by side, says what agrees and what differs, and you
   answer **Same** or **Different**. The list on the left has every waiting pair, so you can open any of them, in any
   order. To work on another kind of record, switch at the top of the page. Your answer counts more than a rule, and is kept when the table is updated. You can
   answer before or after the rules are approved. A pair nobody answers stays separate. When many pairs are there
   for the same reason, **They are always the same** answers them all at once. **Look at other pairs** shows
   what the rules matched, the least convincing ones first, so you can separate a wrong one, and what people answered,
   so you can take an answer back.
   Personal data says **Hidden**. When you aren't sure, look both records up in your systems by their record ID. Gaia
   also hides a column when it can't tell whether it is personal. You can say so from the pair if you want to see the
   values: the button opens that column, and you come back to the pair after your decision.
4. **Step 3, use the matches.** Gaia writes a table with one row per record: the system, the table, the record's own key
   and a `match_id`. Records that are the same share a `match_id`, which stays the same from one update to the next.
   **Combine them into one table** starts a mapping with your tables and the matches: each of your tables is joined
   to its own records, and records with the same `match_id` become one row. Where systems disagree about a value, Gaia
   asks which one wins. **For your data team** says how to query the matches: join on `source_key`, for the rows whose
   `source_table` is your table. Your own tables never change.

After that, Gaia updates the table every day, and when you press **Update now**. If you change the rules, the table
keeps using the approved ones until the new ones are approved, and goes on with them if the change is rejected.

**When the AI gets it wrong.** Gaia checks each draft against your data, whichever model you use. It adds numbers and
codes that two tables share and the draft missed, replaces a key that repeats, and says so next to the rules. How sure
a draft is comes from what the rules do on your data, not from what the AI says about itself. If the AI gives no
usable answer, Gaia drafts the rules from the data alone, or lists the tables it couldn't work out.

**Did Gaia miss something?** Name it, choose the tables that have it, and Gaia drafts the rules. If you know better,
**Write the rules** starts with the tables and leaves the rest to you, and **Add a table** adds one to rules you have.

**Personal data.** The AI sees names, meanings and counts, never a value. The comparison runs inside Databricks, and
Gaia keeps only IDs that say nothing about the record. Side by side, personal data is masked, so you may see two
masked emails that look alike and are marked **Different**, with "The hidden parts differ" next to them. Each view is in the audit log. The table does hold each record's own key, so treat
it like the tables it comes from.

**What it can't match on yet:** maps, text that holds JSON, and lists inside other lists. A value that more than 50
records share, or a word such as "unknown", is ignored. The limits are in **Settings → Modules → Mapping**.

## Pipelines

Pipelines turns approved mappings into production Lakeflow pipelines, with your quality rules checked on every
load. It needs Mapping. Pick a pipeline at the top (one per subject area, such as Customers or Orders), then:

1. **Draft pipelines**: Gaia writes the pipeline code from the approved mappings and lists where each source's
   data comes from: already in Unity Catalog, a file drop (loaded with Auto Loader), or not landed yet (with
   the landing table it expects). Engineers approve the sources. Nothing is deployed.
   **Systems to connect** is for data that isn't in Databricks yet; see below.
2. **Review code**: **What changed** shows the difference from the approved version; **Code** shows
   every file and **Download the bundle** gives the whole Databricks Asset Bundle as a zip; **Checks** lists
   the rules applied on every load and what happens to a failing row (kept aside in a quarantine table by
   default, or dropped, or stop the load). Approve or reject each check on its own. When you change or reject one,
   Gaia writes new code to match, and the old code can't be released. A row without a business key fails the key check: each such row
   is kept aside as it arrived, never merged with another one. **Schedule and cost** shows the schedule, the
   monthly cost alert and the estimate. Approve the code at the bottom. A **breaking change** (a removed or narrowed column, a new
   business key, different history rules) needs the business owner first, then an engineer.
3. **Test in dev**: The dev tables go to a schema of their own (Mapping's schema with `_dev` added,
   unless Settings, Modules names another), so they never touch the tables that Mapping built. **Test without writing** deploys the definition to dev, validates it and estimates the
   cost. Once the code is approved, **Deploy to dev and run** deploys it, runs it once and reconciles row counts
   with what Mapping checked.
4. **Release**: what happens depends on how your team releases code. With Git, **Approve and open
   the pull request** opens a pull request with the approvals, test results and cost in its description, and your
   CI/CD releases it (or Gaia deploys the merged commit, if set up that way, and only if it is the approved
   code). Without Git, **Deploy to production** deploys it. Decide the checks and the schedule first: until
   then the button is off and says what is waiting. If an approved release hasn't started after 20 minutes,
   **Carry it out now** starts it. The table lists every deployment and pull
   request.
5. **Run and watch**: runs (rows loaded, kept aside and dropped, cost, errors), incidents for failed runs and the
   cost alert (at 80% and 100% of the monthly cap; Gaia never stops a pipeline over cost), and code changed
   outside Gaia (**Restore the approved code** or **Keep the edit**). If a source column the pipeline reads
   disappears, Gaia pauses the schedule before the next run and Mapping proposes a remap; once you've approved
   it, press **Resume**.

### Connect a system

On **Draft pipelines**, press **Connect a system**. Say what kind of system it is, where its tables should land and
which tables to copy (you can paste them from a spreadsheet). **Never type a password or key**: Gaia has no field for
one and refuses text that looks like one.

- **Databricks has a ready-made connector** (Salesforce, ServiceNow, SQL Server, Oracle and others): Gaia drafts the
  setup. If the name is only a likely match, Gaia asks you to choose.
- **Databricks has one, but Gaia doesn't draft it**, or **there is none**: Gaia writes a handoff for your data team with
  the tables, their keys and the names they should land under.

Then:

1. An engineer opens the setup, reads the steps and the warnings, and approves it.
2. A Databricks admin adds the connection in Databricks, signs in there, and runs the grants listed in the setup.
3. A different engineer presses **Create it in Databricks** (or **Open the pull request**, if your team releases through
   Git). Gaia first checks that the connection exists and is of the right type.

The list then shows how many of the tables have arrived. Once they have, add their schema to the tables Gaia reads.
Gaia doesn't watch the runs of these loads yet: see them in Databricks under Jobs. To change what is copied, open the
setup and press **Change it**; it's reviewed again. The connection of a load that already runs can't be changed.

**Full refresh** (on Run and watch) rebuilds tables from scratch. Gaia never does this on its own. An engineer
picks the tables and says why; tables that keep history (SCD type 2) lose anything the sources no longer hold,
so the business owner must first press **Accept losing history** (a second person, or an admin working alone).

**Old failing rows** (on Checks): rows that a check set aside stay in their table until someone looks at them and presses
**Delete old failing rows**. The next check of the pipeline then deletes the ones you saw, up to the date you picked.

Actions that change a pipeline (promote, full refresh, restore, keep, resume) are approved on this page and
carried out by the `gaia-pipe-act` job a moment later; **Approved actions** shows each one and its result.
The engineer who approved a pipeline's code can't also promote it: a second engineer or admin does. **Ask a second
engineer** puts the release on the other engineers' Home and sends a message to the review webhook if there is one.

**Run now** (on Run and watch) loads a live pipeline once, outside its schedule. An engineer or admin presses it, and
it's in the audit log.

## KPIs

1. **Find KPIs**: Gaia reads past queries and dashboards and groups the different versions of each KPI, for
   example "30 of 70 uses take SUM(Amount); 20 subtract refunds; 8 use invoice date".
2. **Choose versions**: the owner certifies one version, or several to keep them as separate KPIs
   (Gross revenue, Net revenue). Opening a found KPI from **To review** or the search brings you to this step too. If the
   owner agreed by email or in a meeting, turn on **agreed outside Gaia** and say where the evidence is. If what Gaia found isn't
   a KPI (a one-off analysis, say), press **Not a KPI** and say why; **Turned down** lists them, with Reopen.
   When a KPI has more than one version, **Compare the versions** helps the people who own it agree. It says each
   version in words and who uses it: people, dashboards, reports. **Work out the results** runs every version on
   the whole table, which uses your SQL warehouse, and shows how far each is from the most used one, over all rows
   and for the latest full month they share. There is no currency or unit, because Gaia doesn't know it. When a
   result can't be worked out, it says why. **Download the brief** gives the same as a page to send or print; it
   fits one page unless the formulas are long. Seeing results and names needs the data viewer, engineer, owner or
   admin role on the table. If a result would show a private column's values, only percentages are shown.
3. **KPI library** step: certified KPIs and anything still waiting for you. **Add a KPI** covers one
   Gaia didn't find: say what it measures in plain words and press **Write the formula**, or write the calculation
   yourself (an aggregate such as `SUM(AMT)`). Gaia checks it runs on the table. You can add KPIs to tables where you are an engineer or owner. It waits for the table's business owner. Someone
   other than its author has to certify it, even when the author is the owner, so it isn't in the author's own list.
   The person who approves it sees the calculation next to the words, to check that they say the same. Each certified
   KPI says who made it official, when, and the note they left.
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
flags those changes for review, and the person who made the edit can't be the one who keeps it.

**A formula you change is approved by someone else.** If you change a KPI's calculation, from Edit in the
library, from Edit and approve or Change on its review page, or after a failed publish, Gaia saves it as your
proposal and it waits in To review for another person who may approve on that table. Until they decide,
the certified formula stays in the metric view and the library shows the KPI with **Change waiting**. If they
reject your change, the certified formula simply stays. The meaning, the breakdown columns and Gaia's own fix
for a failed publish are still saved in one step.

## Governance

Decides who can see which data. It's off until an admin turns it on, because it lets Gaia change access to your
tables. Set it up in **Settings → Modules → Governance**: a schema for the mask functions (its own, not Gaia's), and the
groups that see real values. Then give a security group the **security** role in **Settings → Users and roles**.

1. **Choose who decides**: who approves, who sees real values, and where the mask functions go. When you save it, Gaia
   checks the tables again, because it can only suggest a mask once these are set.
2. **Find what's exposed**: Gaia looks for sensitive columns without a mask, groups that are too broad, and tables
   with the wrong owner. It runs every day and changes nothing itself.
3. **Review changes**: one card per change. **Review** opens it with who read the table lately, what may stop
   working, and the exact SQL. A count of customers or the name of a store isn't personal data, so Gaia doesn't
   suggest a mask for it. **Approve and apply** runs it. **Approve several** lists all of them
   with what each group will see: tick the ones you agree with and approve them together. The security role and
   admins can approve. Someone with only the security role can't approve what they proposed themselves.
4. **Watch for changes**: every day Gaia checks the changes it made. If someone altered one in Databricks, it asks
   whether to put it back.

| Change | What it does |
|---|---|
| Column mask | People outside your chosen groups see a hidden, partial or coded value. |
| Row filter | Each group sees only its own rows, by a code such as region or site. |
| Group access | Gives a group read or change access to one table, or takes it away. Groups only, never one person. |
| Table owner | Makes a group the owner. |
| Policy tag | Adds the tag that your own tag-based access policies look for, if you use those instead of masks. |

**What a mask shows.** On the first step an admin picks what others see for each kind of data, such as emails, phone
numbers or dates. The example beside each one is made up, never a real value.

Engineers, owners, admins and the security role can open **Propose a change yourself** on
the Review step. To undo a mask, filter
or grant, open it and press **Propose removing it**; that is approved too. What was taken off is listed under **Taken off** on the step
Watch for changes, where you can propose putting it back. If the table changed between approval
and applying, nothing runs and the change comes back to the approver.

Good to know:

- A mask can also go on a table that one of Gaia's pipelines builds. One approval covers it in dev and production, and
  the rows its checks set aside. Gaia puts the mask on straight away and writes it into the pipeline's code, so an
  engineer approves and releases the new code. **Release it soon: until then, an update of the old code can take the
  mask off.** To remove a mask, release the code without it; Gaia then finishes at its next daily check.
- Gaia can't mask tables that take files as they arrive or tables that keep every version of a row. Limit who can
  read those.
- Copies of the data in other tables aren't covered by a mask or filter. Time travel, clones and Delta Sharing stop
  working on a masked or filtered table.
- Gaia's own jobs keep seeing real values, so profiles, rules and loads stay right. You can turn that off.
- Access that a group gets from the schema or the catalog can't be taken away on one table. Gaia lists it for your
  Databricks admin.
- Turning the module off leaves everything in place. **Never delete the schema with the mask functions**: tables
  that use them can't be read without it.

## Running jobs

The **Jobs** page shows everything Gaia does in one place. **Queued and running now** is at the top. Under it, each
job says whether it runs by itself and when it's next, how its last run went, and what waits for you. You rarely
need to start one. While a job is queued or running its button is off, here and on every other page, and the page says why,
so nobody starts it twice. **Details** on a recent run says what it did, or what went wrong.

You can leave a page after pressing a button. Gaia keeps going, and the page shows how it went when you come back.
That's also true for drafting inside a page and for approving many at once. If the app restarts in the middle of
those two, what was saved stays saved and you ask for the rest again.

Admins also see **Check the log now** and **Archive now** on the Audit page. These jobs run on a schedule (times in
UTC, as installed; an admin changes them in **Settings → Schedules**):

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

Others start after the step before them, or after a decision. **Settings → Schedules** lists those under **Also starts
by itself**.

A job that fails shows why. Engineers and admins can **Cancel** a run that is queued or running. Work it already
saved stays, and running it again finishes the rest. Cancel also clears a job left showing as running after it
died.

The **Tables** page can re-run meanings for one table (**Redo approved meanings too** replaces approved ones),
and opens any column's meaning or rule for review.

## Settings

Only admins see the **Settings** page. Gaia works with the defaults: most teams only ever use Tables, Modules and Roles.
Pick a section on the left. Each section has one **Save changes** button, says what a change will do, and saves
everything in it at once or nothing. Every save is a new version, and each job uses it from its next run.

Anything Gaia can look up is a dropdown: model endpoints, catalogs and schemas, tables, secret scopes and keys,
users, groups and service principals. You can still type a name the list doesn't show. If Gaia can't read the
list (for example, no permission), the field becomes a text box. **Fine tuning** holds what few teams change.

| Section | What it controls |
|---|---|
| **Tables** | Which tables Gaia looks at. Before you save, it lists by name which tables come in and which drop out. Tables Gaia built are included until you leave them out. The dev, production, quarantine and check tables its pipelines write are left out unless you name one in full. A new catalog or schema shows the grants to run, and waits for them until Gaia can read it. |
| **Modules** | Turn Mapping, Data quality, Pipelines, KPIs and Governance on or off, with each module's own settings under it. Pipelines needs Mapping: turn both on together and Pipelines starts by itself when Mapping is ready. Mapping, KPIs, Pipelines and Governance need a schema to write to, and Gaia suggests one. Turning one off asks you to type its name and pauses its jobs; deleting its tables too asks for `purge <module>`. |
| **Schedules** | When each Gaia job runs, its time zone, its next run in your own time, and turning one off. It also lists what starts without a schedule. Changes survive Gaia updates. Saving starts a small job that applies it. |
| **Alerts** | The Teams or Slack webhooks for the daily summary and for problems, with **Send a test**, and who gets an email when a Gaia job fails. Gaia puts a webhook address straight into Databricks secrets (scope `gaia`) and never shows it again. |
| **Users and roles** | Every person and group with their roles, to add, change or remove. Who is an admin, engineer, business owner, security approver, auditor or viewer, and for which tables. |
| **Business owners** | Areas: their tables, the accountable owner, and the helpers who decide for them. A schema's name is enough for the tables, such as crm: Gaia fills in the rest, or says what there is to choose from. When an area gets new helpers, its waiting decisions move to them. |
| **Models and budget** | The model endpoints, with **Test the connection** (it tests the app's access; jobs use the grants), and the AI budget per run and per month. |
| **Privacy** | Whether sample values go to the model, how many, which tags mean personal data, and the group that may read Gaia's copies of personal data. **Mask personal data** is always on; to see real values for a while, turn it off with a reason and a length (up to the limit set here). A banner shows on every page until it turns back on. |
| **Review and publishing** | How sure Gaia must be for one-click approval, when to ask owners, how catalog comments look, table descriptions, keys, and governed mode. |
| **Reading data** | How many days of query history and lineage Gaia reads, from which table, and how much it profiles. |
| **Audit and logs** | How long evidence is kept, legal hold, the auditor group, and how much Gaia logs. **Approvals outside the usual rules** lists admin overrides and approvals on someone's behalf. |
| **Grants** | The grant script for the current scope, to copy or download, with the access Gaia no longer needs if you ask for it. Gaia runs nothing itself. |
| **Updates** | Which version is installed and which is deployed. After whoever installed Gaia deploys new code (`make upgrade`), **Apply update** runs Core's setup, then the modules'. You can also run a module's setup again to repair it. When an update changes audit tables kept in a separate audit schema, it says an audit admin must run `gaia-core-setup` from Databricks Jobs. |
| **History** | Who changed what and when, and going back to an earlier version. |
| **Demo** | Only there when Gaia is set to the demo's tables. Clears everything in Gaia and everything Gaia made in Databricks, and loads fresh demo data, after an admin types `reset demo`. It can't be undone, and it refuses on anything but the demo. |

Gaia's own catalog and schema are set at deploy time, because the app needs them to start. **Changed from the
defaults** in a section lists each value that differs, with its default. **Put back the defaults** puts back the ones you
tick. What starts out empty, like who sees real values, isn't ticked, because putting it back clears it. Every change is in the audit log.

## For auditors

You get the **auditor** role from an admin. You see three pages: **Audit**, **Review item** and **Help**. With only that role you
can't change anything, and you never see data values: where an item would show sample values, you see that
they're withheld. Everything you open is itself recorded.

**What happened** on the Audit page lists one kind of record at a time:

| Show | What it lists |
|---|---|
| Changes | Every change: who, when, what they did, to which item, and through the app, the command line or a job. |
| Data views | Who was shown data values, for which item, and whether they were masked. |
| Exports | Every download and command-line export, with a fingerprint (sha256) of the file. |
| AI calls | Every call to the AI model: who asked, for what, which tables and columns it was given, and fingerprints of what was sent and received. The text itself is never stored. |
| Runs | Every job run, who started it, and how it ended. |
| Refusals | Every time someone tried something their role doesn't allow. |
| Exceptions | Admin overrides, approvals on someone's behalf, and self-approvals. |
| App logs | Gaia's own log messages. |

The table shows the main columns; **All columns** shows the rest, such as the reason and what changed (values
withheld). Filter by dates (whole days in UTC, as in the downloads), person, action, module and item, and under **More filters** by kind of item,
channel and result. For an action you can also type its name, ending with `*` for "starts with", for example
`platform:*`. **CSV** and **JSON** give everything that matches, not just the page shown.

**Is the log intact?** shows the last check of the log and anything it found, how many newer entries aren't
sealed yet (an entry is sealed about six hours after it is written), the seals, the daily archive, whether
masking was ever off, and whether a legal hold is on. **Notices from the last check** lists what the check
reported without failing: a run that stopped without saying so, a change to a sensitive audit setting, an
item whose row no longer holds what the log recorded for it (someone changed the table directly; the notice
names the columns, never the values), an item version that is in its table twice, a write to one of Gaia's tables that looks like Databricks' own table
maintenance, such as a vacuum, but that Databricks hasn't listed yet (if Databricks still doesn't list it a day
and a half later, it is reported as a problem), and job runs that Databricks ended before Gaia's own records begin, which Gaia
can't compare with anything (expected after a first install or after the demo is started over; the notice
says which). **Check files** re-checks one day of the archive against its
manifest and seal. Admins also get **Check the log now**, **Archive now** and **Accept a finding** (with a reason;
Gaia first makes sure the finding is still there, and the acceptance goes to the review webhook). An accepted
finding leaves the open list right away. When the last one is accepted, Gaia starts the check by itself, and
seals the entries that are due once it passes.

**Download everything** gives every source and the integrity report for the dates on the page (the other filters
don't apply; use **CSV** or **JSON** for those), with a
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
- **"Gaia can't reach its data right now".** Databricks isn't answering: the SQL warehouse can't start, or the
  account reached its usage limit. Nothing you saved is lost. Press **Try again** later, or ask whoever manages
  Databricks. An account at its limit also refuses new jobs, and Gaia says so when you start one.
- **I don't see a screen.** It belongs to a module that isn't installed, or your role can't use it.
- **Gaia learned nothing from past queries.** Query history may be hidden from Gaia's service principal. See
  "Query history" in the install guide.
