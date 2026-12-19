# GAIA spec: Intent box, goals, focus lens, navigation regroup

Version 1.0 · December 19, 2026. Status: **approved for build**. Decisions D-094 to D-098.

This spec started as an independent plan (written by a separate model and reviewed). The open questions
were settled with the product owner on December 19, 2026, and the spikes were run against the code. Where
the text below still says "plan", read it as the spec.

## Settled decisions

| # | Question | Decision |
|---|---|---|
| 1 | Target table for `/build` | **AI drafts the target model** from the goal and the approved meanings of the sources (new purpose `target_draft`). The draft pre-fills the Mapping "New project" form; an engineer reviews and edits it there, and creating the project is the approval. |
| 2 | Who sees a goal | **Shared with everyone** who uses the app, like a team board. Only the creator or an admin can edit or archive it. Focus stays personal (per session). |
| 3 | Review contract | Goals are **not** review items: they change no customer data and no governance state (5.3). Every write is audit-logged. |
| 4 | What goes to the model | Object **names plus people-approved business names** (table and column business names whose meaning is approved). Never row values, samples, statistics or descriptions. |
| 5 | Focus persistence | Restore the last focused goal for 24 hours, always with the banner. |
| 6 | BI reports and glossary terms as `@` objects | Not in v1. Glossary terms are used only to match plain words to tables. |
| 7 | Goal types | The seven listed, including `/rule`. `/explain` routes to evidence (KPI differences, lineage, approved meanings); no AI-written answer in v1. |
| 8 | Node in CI | No. JS logic is kept thin; the token grammar is tested in Python; browser smoke test by hand. |
| 9 | Per-user AI quota | Session throttle only in v1. |
| 10 | Where the box lives | Home only in v1. |
| 11 | Streamlit minimum | Raised to 1.51 (done with the Settings change): Components v2 and `accept_new_options` are available, so the `@` component (12) is built, over the plain fallback. |

## Spike results (December 19, 2026)

- Streamlit 1.68 in the dev environment; `st.components.v2.component` exists. The Apps runtime installs from
  the staged `requirements.txt`, now `streamlit>=1.51`.
- Core profile and infer jobs take **one** `asset` parameter. Slice 7 widens it to a comma-separated list
  (additive; one value still works).
- Mapping propose drafts missing source meanings itself (`ensure_meanings`), so for `build` the meanings steps
  are **recommended**, not prerequisites.
- Queue `asset` per item type: tables (`asset_id`, `left_asset`, `driving_asset`, `source_asset`) for meanings,
  quality, joins, branches, filters, reference tables, KPIs and rules; the **target name** (`target_entity`,
  `target_object`) for mappings, precedence, aggregations and code; the **pipeline id or subject area** for
  pipelines. The focus set therefore holds table ids, target names and pipeline ids/subject areas (8.1).
- The sidebar collapsed past ten pages ("View 3 more"); fixed with `st.navigation(..., expanded=True)`.

## 0. What we are building, in one paragraph

An intent box on Home. The user types (or picks with `/` and `@`) what they want. A model, constrained to a fixed list
of goal types and to objects that exist in scope, turns the text into a *structured goal*. Gaia then builds the step
plan **deterministically** from real state. Each step says done / what is needed / who does it, with a button that opens
the right existing screen pre-filled. Goals are saved per user and can act as a **focus lens** (display filter only).
Nothing executes from the box, and nothing is gated. In the same release the navigation is regrouped
(Overview / Work / Define / Build / Browse / Admin).

Principle check ("AI drafts, people approve"): the model's only output is a classification + object picks, which the user
sees as editable chips before anything is saved. It writes no customer data, publishes nothing, and starts no job.
Buttons in the plan only navigate (and pre-fill). So no review-contract row is needed for goals (see 5.3).

## 1. Findings from the code that shape the plan

| Finding | Where | Consequence |
|---|---|---|
| Screens are plain functions in `SCREEN_FNS`; `NAV` is a dict group -> `[(screen, icon)]`; URL = lowercased screen name (`url_path`) | `ui/screens.py` ~3971-4066 | Regroup = edit `NAV` only; **URLs stay stable** (Home's HTML tiles link `./column-meanings` etc.). |
| `st.navigation` has no per-page "hidden" flag | `main()` | "Review item" must stay a registered page (used by `_open_item` -> `st.switch_page(PAGES["Review item"])`). Hide the link with CSS (see 11). |
| Hand-off between screens already works through `st.session_state` before `st.switch_page` (`item`, `map_project`, `pipe_pick`, `np_*`) | screens.py 248, 1776, 3661 | Reuse the pattern, but through **one** `_handoff` slot per target screen so coupling to widget keys lives in one function per screen (7.3). |
| Mapping form keys `NP_KEYS`; `np_sources` is a multiselect: setting a value not in its options raises | screens.py 1582-1700 | Prefill must be filtered against `m.mapping_source_options()` first. |
| `AppModel` (ui/model.py) is the only thing screens call; `AppModel.queue()` has `asset_like` (one glob) but no asset *set* filter | model.py 386 | Focus lens needs `assets=` parameters on `queue`, `home`/`command`, `waiting`, `approve_confident`. |
| LLM calls go through `Gateway.complete_json(purpose, RenderedPrompt, PydanticModel)`: one retry, budget check, row in `gaia_llm_calls` (hash only, no prompt text); purposes registered in `llm/templates.REGISTRY`; schema json generated by `tools/gen_prompt_schemas.py`; fake responders in `llm/backends/fake_heuristics.py` | llm/ | Intent = new purpose `intent` v1. `gaia_llm_calls` has **no user column**, so per-user rate limiting cannot be derived from it (see 6.6). |
| `Gateway.__init__` computes `month_tokens_used` by selecting *all* of `gaia_llm_calls` | gateway.py | Fine for jobs, but an interactive call per click re-reads the table. Cache the month figure in the app per session/minute (6.6). |
| State is accessed through `StateStore.select(table, {col: value-or-list}, order_by, limit)`: no aggregates | adapters | Planner reads whole tables once and groups in Python, as `AppModel.home()` already does. Fine for hundreds of tables; needs a scale test (10). |
| Migrations are additive per module; "a module upgrade adds tables only when its own setup runs" (items.py comment); sqlite copies are generated by `tools/gen_sqlite_migrations.py` | migrations/, `make gen` | `gaia_goals` goes in **Core 0006**. Existing installs must re-run Core setup; the app must work (unsaved goals) when the table is missing. |
| Review roles: `Role.ENGINEER / OWNER / ADMIN`; `reviewer_for(g, asset)` resolves domain stewards -> catalog owner -> admin; business rules have two approvals | services/ownership.py, D-074/D-078 | "Who does it" per step is computed with the same functions, not invented. |
| `AppModel.screens()` returns screens in `SCREENS` order and `test_screens_follow_installed_modules` asserts that list | tests/e2e/test_app.py | Leave `SCREENS` order alone; reorder only `NAV`. |
| `gaia_assets` keeps rows with `in_scope = false` after scope shrinks (discovery.py ~147) | discovery | Lets us distinguish "exists but out of scope" from "Gaia has never seen it". |
| App uses `unsafe_allow_html` heavily | screens.py | **User-typed goal text must be `html.escape`d everywhere it is rendered.** Add a test with `<script>` in a goal. |
| Core/module job parameters: Quality jobs take `asset`/`force` (D-075); Mapping takes `project` (D-063). Core `profile`/`infer` per-asset params: **VERIFY** (tests call `job_draft(g, assets=[...])`) | jobs/, model.RUNNABLE_JOBS | Needed for "meanings for just those tables". If Core jobs lack an asset filter, slice 7 must add one first (small, additive). |
| Which `asset` the queue shows for mapping/pipeline item types (target vs source) | `items.ITEM_TYPES[*].asset_sql` | The lens depends on it. **VERIFY** per type; decide whether lens matches on source, target, or both (see 8.2). |

## 2. Goal types (fixed list)

Defined once in `gaia/domain/intent.py` as a `StrEnum` `GoalType`; the prompt schema, slash commands, keyword lexicon and
planner table are all generated from / checked against it (a unit test fails if any of the four disagree).

| Slash | `GoalType` | Typical text | Needs module(s) |
|---|---|---|---|
| `/describe` | `describe` | "Document @crm" / "What do these columns mean?" | core |
| `/quality` | `quality` | "Make sure @pos.txn_hdr has no bad dates" | quality |
| `/build` | `build` | "Build a clean customer table from @crm.mbr_mstr and @erp2 for finance" | core + mapping (quality optional) |
| `/pipeline` | `pipeline` | "Run the customer build every night" | mapping + pipelines |
| `/kpi` | `kpi` | "Define net revenue from @pos" | core + semantics |
| `/rule` | `rule` | "A member is active when status is A or F" | core (business rules live in Core, D-076) |
| `/explain` | `explain` | "Why does net revenue differ between @pos and the Power BI report?" | semantics (differences) / core (lineage) |
| (none) | `unclear` | model could not decide | none; UI asks the user to pick a type (never saved as a type) |

**Additions to the product owner's list (need a yes/no):** `/rule` (Business rules is a Define screen, so a goal for it
is natural) and the `unclear` outcome (needed so the model is never forced to guess). `/owner` (assign domains) was
considered and left out: it is a step inside others (S_OWNER), not a goal.

Honest note on `explain`: Gaia has no question-answering capability today. v1 `explain` produces *routes to evidence*
(KPI differences step, lineage on the Tables page, approved meanings of the referenced tables), not an AI-written
answer. If the product owner expects an answer, that is a separate feature (needs retrieval over lineage/meanings and
its own prompt/review story). Say so in the spec.

## 3. The step library and the per-goal plans

### 3.1 Facts snapshot (one batched read, shared by all steps)

`gaia/services/intent/facts.py: gather(g, assets: set[str], modules: set[str]) -> Facts`. One read per state table, then
group by `asset_id` in Python. All reads are `is_current = true` where the table is versioned.

| Fact | Source table / function |
|---|---|
| `in_scope`, `profiled` (`last_profiled_at` not null), `columns` count | `gaia_assets`, `gaia_profiles` |
| meaning counts per asset by status (`none` / `proposed` / `needs_owner` / `approved|published` / `rejected`) | `gaia_column_meanings` |
| domain + reviewer per asset | `ownership.domain_for`, `reviewer_for` |
| business rules touching the asset (by status) | `gaia_business_rules` (`asset_id`) |
| DQ rules per asset by status; latest result/incident | `gaia_dq_rules`, `gaia_dq_results`, `gaia_dq_incidents` |
| mapping projects whose `sources_json` contain the asset; their mappings/joins/branches/filters/ref tables by status; artifact status + `inputs hash` current? (D-086) | `gaia_map_*`, `gaia_ref_*` |
| pipelines for those projects; artifact approved + hash match; last validate/deploy; open requests/incidents | `gaia_pipelines`, `gaia_pipeline_artifacts`, `_deployments`, `_requests`, `_runs` |
| KPI candidates / KPIs whose source is the asset; publication state | `gaia_kpi_candidates`, `gaia_kpis`, `gaia_kpi_publications` |
| running or last job per job name | `gaia_runs` |
| installed modules | `items.installed_modules` |

`Facts` is a frozen dataclass of dicts keyed by asset id (and project id). Missing tables (module not installed) give
empty facts plus `module_missing` entries; never an exception.

### 3.2 Step states

`done` | `ready` (can be done now) | `waiting` (someone's decision or a running job is pending; nothing for *you* to do
unless you hold the role) | `needs_first` (depends on other steps, listed by name) | `unavailable` (module not installed or
table out of scope) | `optional`.

**"No gates" is implemented as follows:** `needs_first` is *information*, never a disabled state. A step with unmet
prerequisites shows "Needs: <missing step names>" with **two** buttons: "Do <first missing piece>" (the offer) and "Open
<screen> anyway" (the existing screen, un-prefilled or pre-filled where safe). The only disabled buttons are those the
person's role cannot perform (then the text names who can, via `reviewer_for` / engineers / admins).

### 3.3 Reusable steps

Each step is a small pure function `check(facts, goal) -> StepResult(state, detail, counts)` plus a static `Action`
(screen, handoff kwargs, role). Detail strings are plain English with counts, e.g. "38 of 41 columns have approved
meanings; 3 are waiting for ops-stewards".

| Step id | State query ("done when") | Role (who) | Opens (screen / pre-fill) |
|---|---|---|---|
| `S_SCOPE` | every referenced table has `gaia_assets.in_scope = true` | **Admin** (never automatic) | Settings -> Scope, prefill an *include pattern* for the table(s) in the add-list; the existing `scope_preview` shows impact before save |
| `S_MODULE(m)` | `m in installed_modules` | Admin | Settings -> Modules (`module_action`) |
| `S_PROFILE` | `last_profiled_at` set for every table | Engineer | Run screen: job `gaia-core-profile`, parameter = the asset list (**VERIFY** param) |
| `S_MEANINGS_DRAFT` | every column of every table has a current meaning (any status) | Engineer | Column meanings, "Draft" step, scoped to the listed tables (job `gaia-core-infer`, asset param) |
| `S_MEANINGS_APPROVE` | no `proposed`/`needs_owner` meanings left on the tables (rejected ones counted, not blocking) | owner/steward via `reviewer_for(asset)` (group by reviewer); Engineer for confident ones | Review queue with `assets=` pre-set and type = column_meaning |
| `S_OWNER` (advisory) | `domain_for(asset)` is not None | Admin | Settings -> Business owners, prefill domain table pattern |
| `S_PROJECT` | a non-archived mapping project exists whose sources include **all** referenced sources | Engineer / Admin | Mapping -> New project form: `np_sources` (filtered to valid options), `np_name` = goal title |
| `S_PROPOSE` | project has current mappings for each target column (any status) | Engineer | Mapping -> propose for that project (`gaia-map-propose project=<id>`; D-063) |
| `S_MAP_APPROVE` | no waiting `mapping` / `map_join` / `map_branch` / `map_filter` / ref-table items for the project; no `fan_out` join unresolved (D-079) | Engineer, owner for crosswalks (D-082) | Mapping workbench for that project, review step |
| `S_CODE` | an approved `map_artifact` whose inputs hash is current (D-086) | Engineer | Mapping -> generate / approve code |
| `S_DQ_DRAFT` | at least one current DQ rule for the table | Engineer | Quality, one-table draft (`asset` param, D-075) |
| `S_DQ_APPROVE` | no DQ rules in proposed/needs_owner | owner/Engineer | Quality, review step, table filter |
| `S_DQ_RUN` | latest result newer than the newest approved rule | Engineer | Quality, run for table (`run_for_table`) |
| `S_PIPE_DRAFT` | a pipeline exists for the project with a current spec | Engineer | Pipelines, draft |
| `S_PIPE_APPROVE` | approved `pipeline_artifact` with matching `code_hash` (D-090) | Engineer | Pipelines, approval |
| `S_PIPE_VALIDATE` | validate report stored on the approved artifact | Engineer | Pipelines, validate (job) |
| `S_PIPE_DEPLOY_DEV` | a dev deployment of the approved artifact exists | Engineer | Pipelines, deploy to dev. **Promotion to prod is shown as a final advisory step only** and is a request to a job (D-093), never done here |
| `S_KPI_FIND` | candidates exist for the source | Engineer | KPI library, find step (job) |
| `S_KPI_CERTIFY` | KPI has an approved/certified version (D-065) | owner/steward | KPI library, choose official version |
| `S_KPI_PUBLISH` | KPI publication ok (D-072/073) | Engineer | KPI library, publish |
| `S_RULE_DRAFT` | a business rule exists on the table | Engineer/owner | Business rules, "draft from text" (`draft_business_rules`), text prefilled with the goal text |
| `S_RULE_APPROVE` | rule `approved` (two approvals, D-078) | owner then Engineer | Review queue, type = business_rule |
| `S_COMPARE` | n/a (never "done"; informational) | any | KPI library -> Differences; Tables page -> lineage for the first referenced table |

### 3.4 Plans per goal type

Steps appear in this order; any may be `done`, so a mature estate shows mostly ticks. "needs" = prerequisite edges used
only for the `needs_first` text and the "Do the first missing piece" button.

| Goal | Steps (needs) | Notes |
|---|---|---|
| `describe` | `S_SCOPE` -> `S_PROFILE` -> `S_MEANINGS_DRAFT` (needs profile) -> `S_MEANINGS_APPROVE` (needs draft) -> `S_OWNER` (advisory) | "Done" = tables fully described. If a schema was mentioned, plan is per *schema summary* (counts per step) with the top 10 tables listed (see 9). |
| `quality` | `S_SCOPE` -> `S_MODULE(quality)` -> `S_MEANINGS_APPROVE` (advisory: drafting uses meanings; D-064) -> `S_DQ_DRAFT` -> `S_DQ_APPROVE` -> `S_DQ_RUN` | If meanings are not approved the plan *offers* them but does not block drafting. Offer is "meanings first" because rule quality depends on it; user may skip. |
| `build` | `S_SCOPE` -> `S_PROFILE` -> `S_MEANINGS_DRAFT` -> `S_MEANINGS_APPROVE` -> `S_MODULE(mapping)` -> `S_PROJECT` -> `S_PROPOSE` -> `S_MAP_APPROVE` -> `S_CODE` -> (advisory) `S_DQ_DRAFT` for the target | Mapping needs meanings of the sources (`source_meanings` / `ensure_meanings` exist; the project job may draft them itself, D-063 -> **VERIFY**; if so `S_MEANINGS_*` become "recommended", not prerequisites). The **target model is not drafted by the intent box** (see 14, gap G1). |
| `pipeline` | `build` steps for the project (collapsed to a single "mapping approved" check) -> `S_MODULE(pipelines)` -> `S_PIPE_DRAFT` -> `S_PIPE_APPROVE` -> `S_PIPE_VALIDATE` -> `S_PIPE_DEPLOY_DEV` -> advisory promotion | Requires a mapping *project* object; if none is referenced and none matches the tables, plan starts at `S_PROJECT`. |
| `kpi` | `S_SCOPE` -> `S_MODULE(semantics)` -> `S_MEANINGS_APPROVE` (recommended) -> `S_KPI_FIND` -> `S_KPI_CERTIFY` -> `S_KPI_PUBLISH` | KPI objects already existing short-circuit to certify/publish. |
| `rule` | `S_SCOPE` -> `S_MEANINGS_APPROVE` (recommended) -> `S_RULE_DRAFT` -> `S_RULE_APPROVE` | Goal text is passed as the rule text. |
| `explain` | `S_MEANINGS_APPROVE` (grounding) + `S_COMPARE` (KPI differences if semantics installed, lineage always) | Informational. See note in section 2. |

Plan data structure (`gaia/services/intent/plan.py`): `Plan(goal, steps: list[PlanStep], summary: PlanSummary,
warnings: list[str])`; `PlanStep(id, title, state, detail, role, can_do: bool, who: str, needs: list[str],
action: Action | None, extra_actions: list[Action])`; `Action(screen, label, handoff: dict)`. A registry
`PLANNERS: dict[GoalType, Callable[[Facts, Goal], list[PlanStep]]]`. The plan is **never stored**: it is recomputed on
render from live state (stored plans would go stale the moment someone approves something elsewhere). Only the goal is
stored.

## 4. Object resolution

### 4.1 Object kinds and the catalog

`gaia/services/intent/catalog.py: build_catalog(g, model) -> Catalog`, a list of `ObjRef(kind, id, label, detail,
aliases, in_scope)`:

| Kind | Source | `id` | `label` / aliases |
|---|---|---|---|
| `table` | `gaia_assets` (in_scope true, plus in_scope false flagged) | `asset_id` (`cat.schema.table`) | `schema.table`; alias `table`; BI/business name from approved meaning of the table (if any) |
| `schema` | derived `catalog.schema` from assets | `catalog.schema` | `schema` |
| `domain` | `cfg.ownership.domains[*].name` (D-074) | domain name | name |
| `kpi` | `gaia_kpis` + `gaia_kpi_candidates` (current) | `kpi_id` / candidate id | KPI name |
| `rule` | `gaia_business_rules` (current, not retired) | `rule_id` | rule name |
| `project` | `gaia_map_projects` (non-archived) | `project_id` | name |
| `pipeline` | `gaia_pipelines` | `pipeline_id` | name |
| `term` (glossary) | `gaia_glossary_terms` | term | **Not in v1 list; used for name matching only** (a glossary term "member" helps map text to tables). Open question Q7. |

The catalog is built once per app session (cached in `st.session_state` with a cheap signature: row counts + max
`last_seen_at`/`updated_at`, refreshed on the sidebar "Refresh" or after 5 minutes) and passed to both the autocomplete
and the resolver. Names only; never values.

### 4.2 Canonical text with tokens

Free text keeps mentions as explicit tokens so that the stored text is self-describing and the component is a thin editor
(see 12): `@[table:gaia_demo.crm.mbr_mstr]`. Pure functions in `intent/parse.py`:
`parse(text) -> ParsedIntent(clean_text, slash: GoalType|None, mentions: list[Mention(kind,id)], raw_names: list[str])`.
`clean_text` replaces tokens with readable labels (`crm.mbr_mstr`) for the model and for display.

### 4.3 Resolution algorithm (`intent/resolve.py`)

1. Explicit tokens: look up `(kind, id)` in the catalog. Unknown id -> dropped with a warning ("`@x` no longer exists").
   In-scope check for tables.
2. Untagged names (plain typing, and the entire path in the keyword fallback): normalized tokens (lower-case, split on
   `. _ -` and spaces) matched against catalog aliases, ordered: exact `schema.table` > exact table name > exact
   schema/domain/KPI/project/pipeline name > prefix > token-subset > trigram/Levenshtein <= 1 on names >= 5 chars.
3. Ambiguity: a name matching several objects (`customer` in `crm.customer` and `erp.customer`, or a table and a
   schema both called `erp2`) is **never silently picked**. It becomes `Candidate(name, options[<=5])` and the UI shows
   "Which one did you mean?" chips; the plan is computed once exactly one option per name is chosen (plan shows
   "pending" for that name meanwhile). Exception: an exact `schema.table` match is unambiguous.
4. `@erp2` where `erp2` is a schema: object kind `schema`; expands lazily to its tables for planning/lens (section 9).
5. Out of scope (exists in `gaia_assets` with `in_scope = false`, or matches no asset but looks like `a.b(.c)`):
   becomes `OutOfScope(name)` -> plan step `S_SCOPE` "Add `x` to Gaia's scope" for **Admin**, with the Settings -> Scope
   form prefilled (include pattern). Gaia never adds scope by itself. A name that matches nothing at all -> "Gaia
   doesn't know `x`" with 3 nearest names; Gaia only knows catalogs configured for discovery (say so).
6. Model path: the model gets a **closed candidate list** (4.4); anything it returns that is not in that list is dropped
   (not an error), counted, and surfaced as "Gaia ignored 1 thing it could not find".

### 4.4 What the user can correct

Interpretation is displayed as editable chips *before* saving: goal type (dropdown), objects (x to remove, plus "add
object" which uses the same autocomplete/multiselect). Edits mark `source = "manual"` in `interpretation_json` and keep
the original model output (for later accuracy tuning; see G9).

## 5. Data model

### 5.1 New Core migration `0006_goals.sql`

Both `src/gaia/migrations/databricks/core/0006_goals.sql` and the generated sqlite twin (`make gen` /
`tools/gen_sqlite_migrations.py`):

```sql
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_goals (
  goal_id STRING, owner STRING, title STRING, text STRING,
  goal_type STRING, objects_json STRING, interpretation_json STRING,
  status STRING,              -- 'active' | 'archived'
  created_at TIMESTAMP, updated_at TIMESTAMP, last_focused_at TIMESTAMP);
```

- `objects_json`: `[{"kind":"table","id":"gaia_demo.crm.mbr_mstr","label":"crm.mbr_mstr"}, ...]`.
- `interpretation_json`: `{"source":"model|keyword|slash|manual","model":"...","confidence":0.82,"dropped":[...],
  "clarification":null,"original":{...model output...}}`. No row values ever.
- No `version` / `is_current` columns: a goal is edited in place (`updated_at`), history is the audit log.
- `text` length capped (500 chars) in the service; `title` is the first 80 chars of the cleaned text unless set.

### 5.2 Service `gaia/services/intent/goals.py`

`create_goal / update_goal / archive_goal / list_goals(owner) / get_goal / touch_focus(goal_id)`; each write adds a
`gaia_audit_log` row via `items.audit(...)` with `entity_type="goal"`, `action="create|update|archive"`. Every user sees every
active goal (decision 2), newest first, with the creator's name. Only the creator or an admin can change or
archive a goal; enforced in the service, tested.

### 5.3 Why this is *not* a review-contract item (spec 8.4)

The contract (`version`, `is_current`, `status` proposed -> approved, `assigned_role`, `reviewer`) exists for things that
change customer data or governance state once approved. A goal changes neither: it is the user's own working note and a
display filter. Putting it in the queue would make people "approve" other people's notes, which is noise and contradicts the
purpose of the queue. Mitigations: audit-logged, owner-only edits, no effect on any approval or publish path (verified by a
test that a focused/unfocused session produces identical `ReviewService.approve` behaviour). Needs the product owner's
explicit nod (Q3), because the PRD's text on "every proposed thing is reviewable" must be read as "every proposed
*change*".

### 5.4 Upgrade path

`items.installed_modules`/setup records a migration per module; existing installs get `gaia_goals` only after Core setup is
re-run (admin, Settings -> Modules or the `gaia-core-setup` job). `IntentService.available()` = `store.table_exists
("gaia_goals")`. When false: the intent box still interprets and plans, "Save goal" is disabled with "Ask an admin to
update Gaia Core (Settings -> Modules)". Add this to the INSTALL/RUNBOOK upgrade notes.

### 5.5 Focus state

- Active focus = `st.session_state["focus_goal_id"]` (None = "All work").
- Persistence across sessions: on selecting a goal set `last_focused_at = now`; on session start restore the goal with the
  newest `last_focused_at` **only if it was set within the last 24 h** and always show the banner (8.4). Clearing focus
  clears `last_focused_at`. This avoids a new table; trade-off in Q5.

## 6. The model call

### 6.1 Contract (`gaia/domain/intent.py`, exported through `gaia.domain.contracts` if that is the convention)

```python
class IntentObject(BaseModel):  ref: str                      # an id from the candidate list, nothing else
class IntentResponse(BaseModel):
    goal_type: GoalType                                      # Literal enum incl. "unclear"
    objects: list[IntentObject] = []                         # <= 20
    summary: str                                             # one sentence, restating the goal (shown to the user)
    clarification: str | None = None                         # a question when goal_type == "unclear"
    confidence: float  (0..1)
```

Register `"intent": (1, IntentResponse)` in `llm/templates.REGISTRY`; add `llm/prompts/intent.v1.md` and the generated
`intent.v1.schema.json` (`python tools/gen_prompt_schemas.py`; CI runs `--check` via `make gen`).

### 6.2 Prompt (`intent.v1.md`, system / user as the other templates)

System: you map a request to ONE goal type from the list and pick objects **only from the candidate list by `ref`**; if
none fits, `unclear` + a clarification question; do not invent names; shortest `summary`; JSON only matching `{{schema}}`.
Context JSON (`{{context}}`): `text` (tokens replaced by labels), `forced_goal_type` (null unless a slash was used — then the
model is not called at all, see 6.4), `goal_types: [{id, meaning, examples}]`, `candidates: [{ref, kind, label, schema,
domain}]`, `explicit: [refs the user tagged]` (always included, always kept).

### 6.3 Privacy (requirement 6)

Context holds: user text, goal-type descriptions, object **names** (table / schema / domain / KPI / rule / project /
pipeline names) and **approved business names** of tables and their columns (decision 4; only names a person has
approved). Not included: row values, samples, profile stats, meaning *descriptions*, glossary definitions. The
user's own free text can contain values they paste: hard cap 500 chars, a visible hint under the box ("Don't paste data
values"), and a unit test asserting the context builder only reads names (it receives a `Catalog`, not the store). The
call is logged like the others (`purpose=intent`, hash only).

### 6.4 When the model is not called

- `/slash` given: goal type is forced; objects resolved by 4.3 (tokens + names). No model call, no tokens.
- `settings.llm.backend` unusable, no chat endpoint configured, `BudgetExceeded`, `AIFailed`, or the per-session throttle
  (6.6): fall back to the keyword path and show "Gaia used keyword matching (AI unavailable)". The fallback result is
  flagged `source="keyword"` and its confidence is capped at 0.6 so the UI asks for confirmation.

### 6.5 Candidate selection (keeps the prompt small at 100s of tables)

Candidates = explicit tokens + (all schemas, domains, KPIs, rules, projects, pipelines; these are few) + tables chosen by
lexical pre-match against the text (same matcher as 4.3 step 2, top 40) + tables of explicitly named schemas/domains up to 40.
The full table list is **never** sent. If the user's text names nothing recognisable, the model sees schemas/domains only and
will usually return `unclear`/schema-level objects, which is the right behaviour.

### 6.6 Validation, budget, caching, throttling

- Validation = pydantic (unknown `goal_type` fails -> Gateway retries once with the error text, then `AIFailed`) +
  post-validation: refs outside the candidate list dropped, explicit tokens force-included, `unclear` with no
  clarification -> default question.
- Budget: reuses `Gateway`; ~1.5-3k tokens in, <400 out; `max_tokens=400`. Cost shows on the existing Home AI-budget gauge
  with no extra work. Month token total is read once per minute per session (cache) to avoid scanning `gaia_llm_calls` on every
  click (patch inside the new `IntentService`, do not touch Gateway).
- Cache: per session, key = sha256(normalized text + catalog signature + forced type); no cross-user cache and no table
  in v1 (avoids storing/sharing text between users).
- Throttle: per session, max 20 interpretations per hour, and a hard cap on text length. A real per-user quota would need a
  `requested_by` column on `gaia_llm_calls` (additive, but it touches every module's logging): **not in v1** (Q9).
- Fake backend: add an `intent` responder to `llm/backends/fake_heuristics.py` that works from the context only (picks the goal
  type from the same lexicon and picks refs whose label appears in the text). Supports `fail_first` for the retry path and the
  `RecordingBackend` for real-model recordings.
- Cost of being wrong: the worst model outcome is a wrong goal type or a wrong object. Both are visible as chips and corrected
  by the user; the plan only navigates. No action path depends on the model being right.

### 6.7 Keyword fallback (`intent/keywords.py`)

Deterministic lexicon, one entry per goal type (stemmed): build = build/create/make/consolidate/merge/combine/"from ... and";
pipeline = pipeline/schedule/nightly/ingest/refresh/load; kpi = kpi/metric/measure/revenue/margin/"net ..."; quality =
quality/clean(*)/duplicate/null/invalid/valid/check; rule = rule/"is active when"/"defined as"; explain = why/differ/mismatch/
reconcile/explain/"not match"; describe = describe/document/meaning/what is. Scoring = weighted hits; top score must beat
second by a margin, else `unclear` with the top two as chips. (*) "clean customer table" scores both `quality` and `build`;
that is the intended demo of ambiguity: the margin rule yields `unclear` with chips [Build, Quality] and **never** guesses.
Objects via 4.3.

## 7. UI

### 7.1 Home layout

Order: header -> **intent box** -> (if focus) focus banner -> existing command-center panel -> next move/activity. Keep the
command center untouched except for lens-aware numbers (8.3). Not on any other screen in v1 (Q10).

Box states (all in `ui/intent.py`, new module to keep `screens.py` from growing; `home()` just calls `intent_panel(m)`):

1. **Empty**: input with placeholder "What do you want to get done? Try `@crm.mbr_mstr` or `/build`"; below: up to 3 *saved
   goals* (chips) and 3 example prompts built from real in-scope table names (not hard-coded text).
2. **Interpreting**: spinner "Reading your request..." (existing busy CSS). Triggered by an explicit "Plan it" button (or Enter
   with the component). **Not** live-as-you-type (cost).
3. **Interpreted**: "Gaia understood" card: goal-type select, object chips (x), summary sentence, source badge
   (AI / keyword / you chose), confidence only if < 0.7 as "Please check". Ambiguities as "Which one?" radios.
   `unclear`: shows the clarification + goal-type chips.
4. **Plan card** (below): header (goal type, counts "3 of 8 steps done"), then steps as a compact list. Per step: status dot
   (done/ready/waiting/needs-first/unavailable), title, one-line detail, who ("You" / "Engineers" / `ops-stewards@...` / "Admin"),
   and the buttons from 3.2. Done steps are collapsed in a single "N steps already done" line (expandable). Max 12 steps visible,
   the rest "Show all".
5. **Save**: "Save as goal" (name editable) and "Focus on this goal" (saves first). Unsaved goals live in session only and say
   "Draft".
6. **Error/empty states**: no tables in scope ("Nothing to plan yet. An admin needs to choose what Gaia covers"
   + Settings link for admins); model/budget failure banner (6.4); `gaia_goals` missing (5.4); viewer role (plan visible, action
   buttons disabled with "Ask <who>").

All rendered text is escaped. All buttons have stable `key`s derived from goal id + step id (AppTest relies on them).

### 7.2 Saved goals and focus switcher

- Home: "Your goals" row under the box: chips with title, goal type, `done/total` steps (cheap: only computed for the focused
  goal; other chips show type + age; a goal's progress is computed on open). Actions: Open (loads into the plan card), Focus,
  Rename, Archive.
- **Sidebar, top** (below "Signed in"): `Focus:` selectbox [All work | goal 1 | goal 2 | ...] + "Clear". One place, visible on every
  page. Changing it sets `focus_goal_id` and `last_focused_at`.

### 7.3 Pre-fill hand-off to existing screens

One mechanism: `ui/handoff.py`

```python
def go(screen: str, **kw): st.session_state["_handoff"] = {"screen": screen, "kw": kw, "goal": goal_id}; st.switch_page(PAGES[screen])
def take(screen) -> dict|None:  # pops only if handoff["screen"] == screen
```

Each target screen calls `take("<its name>")` at the top and translates it into its **own** widget keys, validating against its
own options (never trusting the payload). The translation lives next to the screen, so a screen refactor cannot silently break
the contract (a test per screen, see 10). Never set widget keys for another page without validation. Handoffs are one-shot (popped),
so back/forward does not re-apply them.

| Target | Payload | What the screen does |
|---|---|---|
| Mapping workbench, new project | `sources=[asset ids]`, `name` | sets `np_sources` (intersection with `mapping_source_options`), `np_name`; opens the "New project" expander/section; shows a note "Pre-filled from your goal; target columns are still up to you" |
| Mapping workbench, existing project | `project_id`, `step` | sets `map_project` (validated) and wizard step |
| Column meanings | `assets=[...]` | sets a table filter (new `cm_assets` filter shown as a removable chip) so the Draft / Review steps list only those; job buttons pass the asset list |
| Quality | `asset`, `step` | selects the table in the existing one-table draft/run controls |
| Review queue | `assets`, `types` | sets `queue_type` and the table filter (the lens mechanism, 8) |
| Run | `job`, `params` | preselects the job and params (assets / project); the person still presses Run |
| Settings | `section="scope"`, `include=[pattern]` | opens Scope section with the pattern in the include list *unsaved*, shows `scope_preview` |
| KPI library, Pipelines, Business rules | `kpi_id / pipeline_id / text` | select the object / fill the text |

No handoff starts a job or saves anything: it only positions the user. This keeps "Nothing executes from the intent box".

### 7.4 Accessibility and look

Use existing theme classes (`gaia-stepno`, `gaia-why`, `cc-*`), add a few `intent-*` classes in `ui/theme.py`. Status uses
icon + word, not colour alone. Keyboard: Enter submits (component), Esc closes the mention list, arrows move.

## 8. Focus lens

### 8.1 Definition

`focus_assets(goal, facts_or_store) -> set[str] | None` (None = no lens). Per object kind: table -> itself; schema -> all assets
in it; domain -> assets matching its table patterns (`ownership.domain_for`); kpi -> its source assets; rule -> `asset_id`;
project -> sources **and target** (if the target is already a known asset); pipeline -> its project's sources + targets. Result
cached per render. Objects that no longer exist are ignored and listed in the banner ("1 table in this goal no longer exists").

### 8.2 Where it applies (v1)

| Surface | Behaviour |
|---|---|
| Home command center | counts, coverage gauge, module tiles, "decisions waiting" and "next move" computed over `assets` (new optional arg on `AppModel.home/command`). Health trend and AI budget stay global (budget is global by nature; label it). |
| Review queue | table filter pre-set to the lens; `queue(assets=...)`; "Show all" toggle in the banner |
| Column meanings, Tables (Asset) | list filtered; banner |
| Quality, Mapping, Pipelines, KPI library, Business rules, Glossary | **banner only + filter where cheap** (project/pipeline/KPI lists filtered by relation to the focus assets); full filtering of every list is v1.1. Say so in the spec. |
| Run | not filtered (jobs are global); the job form shows the goal's assets as a suggestion |

Queue item "asset" semantics (**VERIFY**, section 1): for `mapping` items we match if source *or* target is in the lens
(`asset_sql` plus a join through project) — otherwise approving a build goal's mappings would be invisible. Decide in slice 8
after reading each `asset_sql`.

### 8.3 Rules that keep the lens honest

1. **Focus never restricts actions.** Direct URLs, search, and "Show all" always work; the lens is a default filter.
2. **Always visible and always explained**: banner on every filtered screen: "Focused on *Customer build* - showing 12 of 340
   tables, 31 of 412 waiting items. [Show everything] [Switch goal]". Counts of what is hidden are mandatory (never silently
   empty).
3. **Bulk actions act only on what is displayed** and say so in the button ("Approve 9 confident (in focus)"); `approve_confident`
   gets an explicit `assets` argument, and a unit test proves hidden items are untouched. The existing "Approve all confident"
   without lens is unchanged.
4. Lens never changes roles, permissions, notifications or what jobs do.
5. Empty lens result: "Nothing in focus is waiting. 28 items elsewhere. [Show everything]".

### 8.4 Session restore and staleness

Restore rule in 5.5. If the focused goal was archived or deleted in another tab, clear focus and say so once.

## 9. Scale (hundreds of tables, many schemas)

| Concern | Approach |
|---|---|
| Autocomplete payload | the catalog index sent to the browser is `[kind, id, label, group]` strings only; ~500 tables + schemas + others is ~40 KB. Hard cap 3,000 entries: above it send schemas/domains/KPIs/rules/projects/pipelines + tables filtered to in-scope, and require >= 2 typed characters with prefix match on the capped set sorted by "recently touched by this user" then name. A server round trip per keystroke is **not** used (a Streamlit rerun per key is too slow); beyond 3,000 tables, selecting a schema first narrows the list (spec this as a known limit). |
| Resolution / candidate list | lexical match over an in-memory index (dict by normalized token); O(tokens), no state reads. |
| Plan cost | one batched read per table in `Facts` (not per asset). For `schema`/`domain` objects the plan is a **summary** across all member tables: per step "n of N tables done", listing at most 10 examples with a "see all" link; step buttons carry an `assets` filter (a list in the handoff, capped at 500, otherwise a schema/domain pattern via `asset_like`). |
| Hard limits | `MAX_OBJECTS=20` per goal; `MAX_PLAN_ASSETS=500` (beyond it: "This goal covers 1,240 tables. Narrow it to a schema or domain, or accept a summary-only plan" and the summary path is used); text 500 chars. |
| Reads | `Facts.gather` reads whole state tables once per render, like `AppModel.home()` already does. Add a render-level memo (`_RUN`, which `main()` clears each run) so Home + banner + plan share one `Facts`. If it measures slow on the scale fixture (10), add `where asset_id IN (...)` using the store's list filter. |
| Many goals | `list_goals` limited to 50 active per user, archive the rest. |

## 10. Tests

Naming follows existing layout (`tests/unit`, `tests/e2e`, `tests/contract`).

**Unit (no Streamlit):**
- `test_intent_parse.py`: tokens round trip, slash extraction, escaped text, 500-char cap, weird input (nested brackets, unicode).
- `test_intent_resolve.py`: exact/prefix/fuzzy ordering, ambiguity never auto-picked, schema vs table name clash, out-of-scope,
  unknown + suggestions, dropped model refs.
- `test_intent_keywords.py`: lexicon per goal type, the "clean customer table" ambiguity -> `unclear`, margin rule, every
  `GoalType` has lexicon + slash + planner + prompt description (consistency test).
- `test_intent_catalog.py`: kinds present only when module installed; names only (assert no value-bearing field).
- `test_intent_plan_*.py`: each goal type over demo states built with the existing `gaia_local` fixtures at stages (nothing run /
  discovered / profiled / inferred / approved / project created / proposed / approved / code / ...); assert the exact step states and
  roles, "no gate" (every `needs_first` step still has an action), viewer role disables buttons but shows `who`.
- `test_intent_goals.py`: CRUD, audit rows, owner-only edit, archive, missing-table behaviour.
- `test_intent_interpret.py`: fake backend happy path; invalid JSON -> retry -> `AIFailed` -> keyword fallback flag;
  `BudgetExceeded` -> fallback; forced slash -> **zero** `gaia_llm_calls`; unknown goal type rejected; explicit tokens force-kept;
  privacy test: capture the backend call and assert the context contains only allowed keys and no profile/sample values.
- `test_intent_schema.py`: `gen_prompt_schemas.py --check`; schema enum equals `GoalType`.
- Migration: apply 0006 on sqlite twice (idempotent), and the generated sqlite file matches the generator (`make gen` is clean).

**e2e on the local demo (`tests/e2e/test_intent.py`):**
- "Build a clean customer table from @crm.mbr_mstr and @erp.cust" (demo names) through `IntentService.interpret` + `plan`, run
  through each stage of the demo and assert the plan advances as jobs/approvals happen (this is the strongest test: plan = real
  state). Include the approved-by-someone-else case and a rejected meaning.
- Focus lens: filtering of `AppModel.queue/home` and the "bulk touches only displayed items" test.
- Scale: synthetic 500 assets x 20 columns (like `test_quality_scale.py`): plan for a schema goal under a time bound, and catalog size bound.

**AppTest (`tests/e2e/test_app.py` additions, same pattern as the render-every-screen test):**
- Every screen still renders under the new NAV; NAV lists each `SCREENS` entry exactly once, groups in the agreed order, Build order
  Core -> Mapping -> Quality -> Pipelines -> KPI; "Review item" still in `PAGES`.
- Home with the intent box renders; fallback input path: type text + choose type -> plan card appears -> Save -> goal in the list ->
  Focus -> Review queue shows the banner and the filtered count -> Clear.
- Each handoff: one AppTest per target screen verifying the keys it sets (e.g. `np_sources` equals the valid intersection; an invalid
  source id is dropped, no exception).
- XSS: goal text `<script>` is escaped in every place it renders.
- Role matrix: engineer / owner / viewer / admin see correct enabled buttons.

**Component:** see 12.5.

`make lint typecheck test` stays the gate for every slice.

## 11. Navigation regroup

| Group | Pages (in order) | Change from today |
|---|---|---|
| Overview | Home | same |
| Work | Review queue, Run, (Review item: hidden) | "Review item" visually hidden |
| Define | Business rules, Glossary | new group; moved from Browse |
| Build | Column meanings, Mapping, Data quality, Pipelines, KPI library | was "Modules"; order Core -> Mapping -> Quality -> Pipelines -> KPIs (Quality and Mapping swap) |
| Browse | Tables | was Asset + Glossary + Business rules |
| Admin | Settings, Help | same |

- `url_path` for every page is unchanged (derived from the screen name), so deep links, Home tiles and the app listing README
  keep working. Only group labels and order change; page *titles* unchanged (`TITLES` already maps `Asset` -> Tables, `Mapping
  workbench` -> Mapping, `Quality` -> Data quality).
- Group visibility: a group with no visible page disappears (existing behaviour).
- **Review item**: stays in `SCREEN_FNS` and `PAGES`, registered under Work, hidden with CSS added to `theme.py`:
  `[data-testid="stSidebarNav"] a[href$="/review-item"]{display:none}` (**VERIFY** the selector on the pinned Streamlit; the
  sidebar markup changes between versions). Reachability stays: every card's Details (`_open_item`), the `_open_picker`
  selectbox, Home links. Direct URL `/review-item` with no `item` in session shows a message "Open an item from the review queue"
  with a link (check current behaviour at screens.py ~857-872 and keep it).
- Fallback if CSS hiding proves fragile after a Streamlit upgrade: `st.navigation(..., position="hidden")` plus our own sidebar
  menu with `st.page_link` per group (full control, same pages registered). More code, restyle needed; not chosen for v1.
- `SCREENS` order and `AppModel.screens()` untouched (the existing assertion keeps passing).
- Docs to touch: `USER_GUIDE.md` (every "go to Modules > ..." phrase; screen-by-screen headings), app README screenshots
  (`app/screenshots/`, D-070), `RUNBOOK.md`/`INSTALL_DATABRICKS.md` if they name menu groups. Grep for "Modules" and "Browse".
- Home tiles' links use `./<url_path>`; unchanged.

## 12. `@` autocomplete: options and recommendation

### 12.1 Options

| Option | How it works | Pros | Cons / risks |
|---|---|---|---|
| A. Components **v2** (`st.components.v2.component(name, html=, css=, js=)`) | inline HTML/CSS/JS strings, no build, mounted in the page DOM (not an iframe), bidirectional via `setStateValue` / `setTriggerValue`, theme CSS variables (`--st-primary-color`, `--st-font`) available | no build step, no static dir to serve (good for Databricks Apps), inherits the app theme, small | needs a recent Streamlit (the repo pins `streamlit>=1.38`; v2 is newer: **VERIFY** the minimum and that Databricks Apps runtime honours our `requirements.txt` pin, as D-061 suggests); newer API may change; AppTest support unknown (**VERIFY**) |
| B. Components v1 `declare_component(path=...)` with hand-written HTML/JS | static dir served by Streamlit, iframe, you implement the `streamlit:componentReady/setComponentValue` postMessage protocol by hand | works on old Streamlit | iframe: no theme inheritance, resize handling, extra files must ship in the wheel/staged app; protocol boilerplate; heavier than A for no gain |
| C. Pure Streamlit: `st.text_area` + `st.multiselect("Tag tables, schemas, domains...")` + goal-type `selectbox`/`segmented_control` | no JS | works everywhere incl. AppTest, accessible, already in the toolbox | not `@` typing; a two-step UX |
| D. `st.chat_input`-style or `streamlit-extras`/third-party mention component | external package | quick | new dependency in a customer's workspace, supply-chain review, not tested with Apps |

### 12.2 Recommendation

**A as progressive enhancement over C, with C always built first and kept permanently.**
- Build C (the fallback) in slice 6: it is a complete feature (type text, pick goal type, tag objects). It is what AppTest drives,
  what runs if the component or JS fails, and what runs on a Streamlit older than the v2 minimum.
- Add A in slice 9 as a drop-in replacement of the *input widget only*. Both produce the same thing: **one string with canonical
  tokens** (`@[kind:id]`, leading `/type`). Everything else (parse, resolve, interpret, plan) is shared and tested in Python.
  The component is therefore a pure editor with no business logic; the server re-parses and re-resolves everything (never trusts
  the client).
- Pick-or-fallback is decided by `hasattr(st.components, "v2")` (+ a config flag `ui.mention_component: auto|off` in
  `gaia.yaml` so an admin can switch it off without a redeploy: an app env var is enough).

### 12.3 Component spec (v2, `ui/mention_input.py` + `ui/mention_input.js` inline string)

- Data in: `{index: [[kind,id,label,group]...], goal_types: [[slash,label]...], initial: "<canonical text>", max_len: 500}`.
- UI: a `contenteditable` single-block (or textarea + overlay) with: `@` opens a grouped list (Tables / Schemas / Domains / KPIs /
  Rules / Projects / Pipelines), type to filter (substring, case-insensitive, ranks prefix first), arrows/Enter/Tab select, Esc
  closes; selecting inserts a pill. `/` at the *start* opens the goal type list; selecting inserts a goal pill; Backspace deletes a
  pill as a unit. Paste is plain text only.
- Data out: `setStateValue("text", canonicalText)` debounced 300 ms (state, so rerun only when the value changes) and
  `setTriggerValue("submit", true)` on Ctrl/Cmd+Enter or the "Plan it" button (trigger, so one shot). Python reads
  `result.text` / `result.submit`; the "Plan it" Streamlit button remains for mouse users and works the same.
- Render rules: no `innerHTML` with user text (use `textContent`), so no XSS from labels; labels come from names that may contain
  odd characters.
- Cleanup function returned from the JS (listeners removed) as the v2 contract requires.
- Streamlit-side wrapper `mention_input(catalog, initial, key) -> IntentDraft | None`.

### 12.4 Databricks Apps specifics

Apps proxy the app origin; v2 inline components need no extra asset requests (v1 does: component static files). Verify on the
test workspace: no CSP/proxy blocks, theme variables apply, and that the Apps runtime installs the pinned Streamlit from our staged
`requirements.txt` (the build stamps a version per D-061). If the runtime cannot take the newer Streamlit, the fallback is the
product (Option C) and the component slice is parked, which is why C comes first.

### 12.5 How to test it

1. Python side (the part that matters): `parse()` / resolver / interpret tests operate on canonical strings, so everything the
   component can emit is covered without a browser.
2. AppTest: drives the **fallback** path (widget keys). A smoke test calls `mention_input` under AppTest with the v2 call monkeypatched
   to a stub returning `{"text": "...", "submit": True}` to prove the Python wrapper's state handling (does AppTest render v2 components?
   **VERIFY** in the spike; if it shows them as unknown elements the stub approach stays).
3. JS logic: keep the pure functions (filter/rank, pill insert, token serialize/parse) in a separate JS string section with no DOM, and
   test them with `node --test` **if** Node is in CI (it may not be: optional job, skipped when `node` is missing; Q8). The token
   grammar is shared with Python through a golden file (`tests/fixtures/intent_tokens.json`) that both the Python parser and the JS
   test load.
4. Browser smoke (manual checklist in `docs/RUNBOOK.md`, run once on the Databricks test workspace after deploy): `@` list opens, filter,
   select with keyboard, pill delete, `/` list, submit, theme in light mode, 500-table index latency < 100 ms. Optionally a Playwright script
   in `demo/` run by hand (not in CI).
5. Failure injection: component raises/not available -> fallback input appears and a one-line notice; tested by flipping the config flag.

## 13. Build order (small slices, each ends green: `make lint typecheck test`)

| # | Slice | Contents | Risk |
|---|---|---|---|
| 0 | **Spikes** (no merge) | (a) Streamlit v2 component: minimum version, AppTest behaviour, Databricks Apps runtime pin; (b) core job asset params; (c) `asset_sql` per item type for lens; (d) hide nav link CSS selector on the pinned version; (e) app SP can query the chat endpoint (already used by `draft_business_rules`? confirm on the test workspace) | decides 9 and shapes 7/8 |
| 1 | **Nav regroup** | `NAV` edit, hidden Review item, CSS, tests, USER_GUIDE/README text. Ships alone, valuable alone | low |
| 2 | **Domain + resolver (pure)** | `domain/intent.py` (GoalType, contracts), `services/intent/{parse,catalog,resolve,keywords}.py`, unit tests | low |
| 3 | **Facts + planner** | `facts.py`, `plan.py`, the 7 planners, role/`who` logic, unit + staged e2e tests | **highest logic risk**; most of the product value |
| 4 | **Goals persistence** | migration 0006 (+ sqlite twin via `make gen`), `goals.py`, audit, missing-table path, tests | low |
| 5 | **LLM interpret** | prompt + schema + registry + fake responder + `interpret()` (fallback, budget, cache, throttle) + privacy test | medium |
| 6 | **Home UI (fallback input)** | `ui/intent.py`, plan card, chips, save/list/archive, sidebar focus switcher (no filtering yet), CSS, AppTests incl. XSS | medium |
| 7 | **Hand-offs** | `ui/handoff.py` + `take()` in Mapping, Column meanings, Quality, Run, Settings (scope), KPI, Rules, Review queue; add a job asset param if slice 0(b) found a gap; one test per target | medium (touches many screens: keep each edit small) |
| 7b | **Target draft** | prompt `target_draft.v1` (names, approved business names, types of the source columns; the goal text) returning a `TargetModel`; validated with `load_target_model`; fake responder; Mapping form pre-fill with a "Drafted by AI: check every column" note; tests | medium |
| 8 | **Focus lens** | `focus_assets`, `assets=` on queue/home/command/waiting/approve_confident, banners, restore rule, bulk tests | medium |
| 9 | **Mention component** | v2 component + wrapper + switch + checklist; parked if slice 0(a) fails | medium/ high (environment) |
| 10 | **Docs + demo** | USER_GUIDE section "Say what you want", DECISIONS D-094 (intent/goals/plan deterministic), D-095 (focus is display-only), D-096 (nav regroup), D-097 (mention component, if built); PRD sections on app/Home/LLM purposes/data model (`gaia_goals`); INSTALL/RUNBOOK upgrade note; demo script updates; screenshots | low |

**Status (December 19, 2026): slices 1 to 10 are built.** Differences from the plan above: the lens filters
review lists (wherever they appear) and Tables, and Home opens the focused goal's plan instead of re-counting
the command center for the focus; the command center stays global. The component sends text on submit only
(a trigger), not on every keystroke.

Slices 1 and 2-4 are independent of each other and could run in parallel by different people; 5 needs 2; 6 needs 3-5; 7-8 need 6.
Each slice's PR description lists what is deliberately not done yet.

## 14. Risks, gaps, open questions

### 14.1 Gaps in the feature as described (things I think are missing)

| # | Gap | Proposal |
|---|---|---|
| G1 (resolved: decision 1, slice 7b) | `build` needs a **target table definition** (name, columns); mapping projects require a target model YAML. The intent text ("clean customer table for finance") does not contain it, and the plan can only pre-fill name + sources. This is the biggest usability cliff: users reach the form and face a column grid. | v1: pre-fill name/description from the goal and link to "Load an existing table". v1.1 (separate feature, separate review): AI *drafts* a target model from the goal + source meanings, reviewed by an engineer. Needs a decision now because it changes how "complete" `/build` feels. |
| G2 | `explain` has no engine behind it (section 2). | Ship as "routes to evidence" and say so, or defer `explain` to a later release. |
| G3 | **Who is told?** A plan step that is "waiting on ops-stewards" has no way to nudge them. `services/notify.py` exists (webhook digest). | v1: show who and link; v1.1: "Remind" button reusing notify. |
| G4 | **Completion**: when all steps are done the goal should say "Done" and offer Archive; and detect "partially done by someone else". | Included: `done` is computed live; add a "complete" badge and an archive prompt. |
| G5 (resolved: decision 2, shared read, creator edits) | **Shared goals / team goals** (steward asks an engineer to do the build). | Out of scope v1; goals are private to the owner, visible to admins in state. Q2. |
| G6 | **Cost visibility**: a step that runs a job spends AI tokens. | Show "uses AI budget" on job-starting steps and the month gauge; estimate is a later nicety. |
| G7 | **BI reports** as an `@` object: the example "the Power BI report" has no Gaia object in the list given. `tests/e2e/test_bi_readers.py` suggests BI definitions are read somewhere. | Q6: add a `report`/`bi_asset` kind if it exists in state; otherwise the example prompt can't resolve that noun and the plan says so. |
| G8 | Table-level privileges: autocomplete lists in-scope table names for every app user regardless of their own Unity Catalog grants (the app runs as its own service principal). Same as the Tables screen today. | Keep, state it in the spec; if undesired, filter by `ownership`/role later. |
| G9 | No feedback loop: nobody learns where the model was wrong. | Store the model's original output next to the final (already in `interpretation_json`); add an admin-only "intent corrections" view later. |
| G10 | Plan steps for things happening *in a running job* (e.g. a profile job already running for these tables). | `waiting` state with "running since ..." from `gaia_runs`; included in `Facts`. |
| G11 | Viewer role: can they type goals? | Yes (read-only value); plan buttons disabled. |
| G12 | Multi-user concurrency: two people plan the same build and both create the project. | The `S_PROJECT` check re-runs at click time (the target screen re-validates); mapping project name collisions already handled by `create_project` (verify). |

### 14.2 Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Component v2 unavailable or unstable on Databricks Apps | no `@` typing | Fallback (C) is a first-class build; slice 9 is optional and last. |
| Planner drifts from the real screens' rules (e.g. what counts as "approved & current code") | wrong "done"/"ready" | Planner reuses the *same service functions* the screens use (`steps()`, hash checks), not re-implemented SQL where one exists; the staged e2e test asserts agreement with `AppModel.steps(module)`. |
| Lens hides things people must see | missed approvals | 8.3 rules (banner with hidden counts, bulk acts on displayed only, Show all always present). |
| Wrong AI interpretation steers users | wasted clicks | Chips visible and editable; the keyword path refuses to guess; plan is just navigation. |
| Prompt text leakage | privacy | names only, tested with a capturing backend; length cap and warning; no prompt stored (hash only, as today). |
| Existing installs lack `gaia_goals` | save disabled | explicit message + upgrade note (5.4). |
| `screens.py` is already 4,000 lines | maintainability | new code goes into `ui/intent.py`, `ui/handoff.py`, `services/intent/*`; screens only add small `take()` calls. |
| `Gateway` interactive use re-reads the whole `gaia_llm_calls` | latency/cost | month-total cache in `IntentService` (6.6). |
| Hidden nav link CSS breaks on a Streamlit upgrade | Review item visible again (cosmetic) | test asserts the CSS exists; fallback plan in 11. |
| Scope creep (goals as a project manager) | delay | explicit non-goals below. |

### 14.3 Non-goals for v1

No chat/answers, no job started from the box, no auto-adding scope, no assigned goals, no notifications, no cross-user cache, no per-user token quota, no full lens filtering on every module list.

### 14.4 Open questions (all settled; see "Settled decisions" at the top)

1. **Q1 Target model for `/build` (G1).** Do we accept "name + sources prefilled, columns by hand" for v1, or is an AI-drafted
   target model (reviewed) required for the feature to feel right?
2. **Q2 Goal visibility.** Private per user (plan) or shareable/assignable to a team or role?
3. **Q3 Review contract.** Confirm goals are *not* review items (5.3).
4. **Q4 What metadata may go to the model?** Names only (plan) vs. also approved column business names/meaning text, which would
   improve object matching ("customer" -> table) but crosses "names only" into derived descriptions.
5. **Q5 Focus persistence.** Restore last focus for 24 h (plan) vs. never restore vs. always restore. Sticky filters are the classic
   cause of "where did my items go".
6. **Q6 BI reports and glossary terms as `@` objects?** (G7, `term` kind).
7. **Q7 Extra goal types** `/rule` (proposed) and whether `explain` ships as routes-only in v1 (G2).
8. **Q8 Node in CI** for the JS unit tests, or accept manual browser smoke only.
9. **Q9 Per-user AI quota.** Session throttle only (plan), or add `requested_by` to `gaia_llm_calls` now (cross-module change).
10. **Q10 Intent box only on Home**, or also a compact version in the sidebar/top bar so goals can be entered from anywhere?
11. **Q11 Streamlit minimum.** OK to raise the `streamlit` pin for the app extra if v2 needs it (affects the staged app and Apps runtime)?

## 15. Spike checklist (slice 0, answers needed before specs)

1. `pip install` the pinned Streamlit; confirm `st.components.v2.component` exists, minimum version, whether `AppTest` renders/ignores it.
2. On the Databricks test workspace: deploy a hello-world v2 component in the staged app; confirm it renders and that the Apps runtime
   honours the `requirements.txt` Streamlit pin.
3. Read `jobs/core.py` and the Core bundle: do `profile` / `infer` take asset filters? If not, add (additive).
4. Read `asset_sql` for every `ItemType` (items.py) and decide the lens rule per type (8.2).
5. Read `AppModel.steps(module)` and `waiting()` so planner steps reuse them rather than duplicate.
6. Confirm `ensure_meanings` in the mapping propose job (does proposing a project draft missing source meanings itself?) to settle
   whether `S_MEANINGS_*` are prerequisites or recommendations for `build`.
7. Confirm the Review item page's behaviour when opened without `item` in session (nav hiding relies on it).
8. Check whether BI report definitions exist in state (`test_bi_readers.py`) for Q6.
9. Verify the hide-link CSS selector on the pinned Streamlit's DOM.
10. Confirm the app service principal has CAN_QUERY on the chat endpoint in the deployed app (used today by `draft_business_rules`).

## 16. Decision log entries to write with the spec

D-094 Intent box and goals (model only classifies; Gaia plans deterministically; goals are shared, not review items). D-095 Focus is a
display filter; bulk actions act on displayed items only. D-096 Navigation regroup; Review item hidden but registered. D-097 Mention
input is a Components v2 enhancement over a permanent Streamlit fallback; canonical token text is the contract. D-098 `/build` drafts
the target model with AI; the Mapping form is where an engineer reviews it.
