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

## How each module works

Every module page (**Column meanings**, **Data quality**, **Mapping**, **KPI library**) is a short set of
numbered steps. The steps across the top show what's done (✓) and where you are. The page opens on the first
step that still needs you. Each step says what it's for and has one main button. Use **Next** and **Back** to move
between steps.

You approve and reject right on the step: every item is a card with **Approve**, **Reject** and **Details**.
Engineers also get **Approve all confident …**, which approves every item GAIA is at least 90% sure of (you can
change that number in Settings). Generated code and KPI versions open on their own page, because you need to
read the code or compare the versions first.

The **Review queue** has the same cards for everything in every module, one type at a time.

## Column meanings

1. **Choose tables**: list the tables GAIA should look at, for example `sales.*`. Admins edit the list right here.
2. **Find and describe**: GAIA finds the tables, profiles them and proposes a meaning for every column. It also
   runs every night on its own.
3. **Review meanings**: approve, fix (open **Details**) or reject each one. Columns GAIA isn't sure about go to
   the table's owner.
4. **Publish to the catalog**: approved meanings become column comments in Catalog Explorer within minutes.
   **Publish now** does it right away.
5. **Keep in sync**: if someone edits a comment outside GAIA, the table's owner decides whether to keep it.

## Reviewing one item

**Details** (or **Review item**) shows everything about one proposal:

- **The proposal**: for a column, its proposed meaning, the kind of value and whether it's personal data.
- **The evidence**: why GAIA thinks so, for example the column's values, how queries use it, or its lineage.
- **Masked samples**: personal data is masked before you or the model see it.

Then **Approve**, **Edit and approve** (GAIA keeps its original as history), **Reject** with a reason, or
**Send to owner** when only the business owner can answer.

## Data quality

1. **Draft rules**: GAIA proposes rules for each table, such as "Order Date is never in the future", and
   test-runs each on today's data.
2. **Review rules**: each card says how many rows the rule would fail today. A rule that fails more than 20% is
   flagged: either the data has a problem or the rule is wrong. Only approved rules run.
3. **Run checks**: approved rules run every day with no AI calls. **Run approved rules** runs them now.
4. **Fix what fails**: scores, failing rules and incidents. GAIA opens an incident when something jumps, for
   example "Blanks in ZIP Code jumped from 1% to 20%", and sends it to the table's owner.

## Mapping

1. **Describe the target**: name the project, pick the source tables, and list the target columns (name, type,
   required, business key).
2. **Propose mappings**: GAIA proposes which source column feeds each target column and how to join the sources.
3. **Review mappings and joins**: approve each one, or open **Details** to change a transform.
4. **Generate code**: GAIA writes the SQL and checks row counts, required columns, types and unique keys.
5. **Approve and build**: read the code and approve it. Only then does GAIA create the table.

## KPIs

1. **Find KPIs**: GAIA reads past queries and dashboards and groups the different versions of each KPI, for
   example "30 of 70 uses take SUM(Amount); 20 subtract refunds; 8 use invoice date".
2. **Choose official versions**: the owner certifies one version, or several to keep them as separate KPIs
   (Gross revenue, Net revenue). Pressing **Approve** on a found KPI anywhere else (the review queue, the
   review item page) certifies GAIA's recommended version under the KPI's name.
3. **KPI library**: certified KPIs and anything still waiting for you.
4. **Publish**: each certified KPI becomes a measure in a Databricks metric view
   (`<metric view schema>.<table>_metrics`). GAIA publishes on its own a few minutes after you certify;
   this step shows what is **waiting to publish**, what is **published** (and where), and anything that
   **couldn't publish**, with the reason. Engineers and admins can press **Publish now**.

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
