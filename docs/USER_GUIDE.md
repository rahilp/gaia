# GAIA user guide

GAIA reads the tables you point it at, drafts what they mean, what "good data" looks like, how to map them
and how your KPIs are defined. People review those drafts, and what they approve is published to Unity
Catalog. **AI drafts, people approve.** Nothing reaches the catalog without a person's approval.

You only ever need this app. Everything runs from here.

## Who does what

| Role | What they do in GAIA |
|---|---|
| **Admin** | Sets up scope, models, budgets, notifications and roles on the **Settings** page. |
| **Engineer** | Starts jobs on the **Run** page, does the first review pass, bulk-approves confident drafts, reviews generated code. |
| **Owner** | Answers questions about their own tables and certifies KPIs. Sees only items for their tables. |

Your roles show under your name in the sidebar. Ask an admin if one is missing.

## First steps after install

1. **Settings → Scope**: list the tables GAIA should look at, for example `sales.*.*`.
2. **Settings → People & roles**: give your engineers and table owners their roles. Groups work too.
3. **Run → Find and describe tables**: GAIA finds the tables, profiles them and proposes a meaning for every
   column. This also runs every night on its own.
4. **Review queue**: approve, edit or reject what GAIA drafted. Approved meanings appear as column comments in
   Catalog Explorer within a few minutes.

The **Home** page shows a checklist of these steps and where you are.

## Reviewing

The **Review queue** lists everything waiting for a person. Filter by module, role, confidence or table.

Open an item to see:

- **The proposal**: for a column, its proposed meaning, the kind of value and whether it's personal data.
- **The evidence**: why GAIA thinks so, for example the column's values, how queries use it, or its
  lineage. Every proposal has at least two pieces of evidence.
- **Masked samples**: personal data is masked before you or the model see it.

Then choose:

- **Approve**: publish as it is.
- **Edit and approve**: change the wording first. GAIA keeps its original draft as history.
- **Reject**: with a reason, so the next draft can do better.
- **Send to owner**: when only the business owner can answer.

Engineers can **bulk-approve** the most confident drafts. Generated code, KPIs and KPI choices are always
approved one at a time.

## Data quality

**Data quality → Draft quality rules** proposes rules for each table, such as "Order Date is never in the
future". Each draft shows a dry run on today's data, for example "would fail 0.5% of rows (40 rows)". A rule
that would fail more than 20% of rows is flagged: either the data has a problem or the rule is wrong.

Approved rules run every day with no AI calls. GAIA scores each table and opens an **incident** when something
jumps, for example "Blanks in ZIP Code jumped from 1% to 20%". The incident goes to the table's owner and,
if set up, to your Teams or Slack channel.

## Mapping

Use **Mapping → New mapping project** when you need a new target table built from your sources:

1. Name the project, pick the source tables, and list the target columns: name, type, whether it's required,
   and which columns form the business key.
2. Click **Create project and propose mappings**. GAIA proposes which source column feeds each target
   column and how to join the sources, each checked on a sample of the data.
3. Review the mappings and joins in the queue.
4. Click **Generate code**. GAIA writes the SQL and checks it: row counts, required columns, types and
   unique keys.
5. Approve the generated code. Only then does GAIA create the table. It then publishes the new table's
   column meanings and proposes quality rules for it.

## KPIs

**KPI library → Find KPIs now** reads past queries and dashboards for totals and counts like "revenue",
groups the different versions of each KPI and says how they differ. For example: "30 of 70 uses take
SUM(Amount); 20 subtract refunds; 8 use invoice date instead of order date."

The KPI's owner picks a version, edits it, or splits it into several KPIs (Gross revenue, Net revenue).
Certified KPIs are published as a Databricks metric view, and GAIA checks that the view returns the same
numbers as the approved SQL. If someone edits the view outside GAIA, it comes back to the owner to keep or
undo.

## Running jobs

The **Run** page starts any GAIA job now. Jobs also run on their own (times in UTC):

| Job | When |
|---|---|
| Find and describe tables | Every night at 02:30 |
| Publish approved items | Every 15 minutes, and right after an approval |
| Check for outside changes | Every day |
| Run approved quality rules | Every day at 06:00 |
| Find KPIs | Every week |

Recent runs and their status are listed under the buttons and on Home. A job that fails shows its error
there.

## Settings

Admins change everything on the **Settings** page. Changes apply from the next run of each job.

| Tab | What it controls |
|---|---|
| Scope | Which tables GAIA looks at, and how much query history and lineage it reads. |
| Review & publishing | Confidence thresholds, when to send to owners, the catalog comment format, governed mode. |
| AI models & budgets | The chat and embedding model endpoints, and token budgets per run and per month. |
| Privacy | Whether sample values go to the model, and masking of personal data. |
| Quality | Anomaly sensitivity and when a draft rule is flagged. |
| Mapping & KPIs | Where mapped tables and metric views are written. |
| Notifications | Teams or Slack webhooks for review digests and quality incidents. |
| People & roles | Who is an admin, engineer or owner, and for which tables. |
| Modules | Which modules are installed. |

Every change is recorded in the audit log with who made it. **Reset to defaults** goes back to the values set
at install.

## Questions

- **I approved something but don't see it in Catalog Explorer.** Publishing takes a few minutes. Check
  Home → Recent jobs for a failed publish job.
- **A button says the job couldn't start.** The module's job isn't deployed or the app isn't allowed to run
  it. Ask whoever installed GAIA (see the install guide).
- **I don't see a screen.** It belongs to a module that isn't installed, or your role can't use it.
- **GAIA learned nothing from past queries.** Query history may be hidden from GAIA's service principal. See
  "Query history" in the install guide.
