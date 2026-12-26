"""The Home intent box: say what you want, see the plan, save it as a shared goal (spec 7, D-094)."""

from __future__ import annotations

import contextlib
import hashlib
import html
import re
import time
from typing import TYPE_CHECKING, Any

import streamlit as st

from gaia.domain.intent import GOALS, MAX_TEXT, Goal, GoalType, ObjRef
from gaia.domain.scrub import plain_error
from gaia.services.intent import goals as goals_svc
from gaia.services.intent.catalog import Catalog, build_catalog
from gaia.services.intent.interpret import interpret
from gaia.services.intent.plan import ANY_TABLES, Plan, PlanStep, build_plan, can_do
from gaia.ui import handoff, mention_input

if TYPE_CHECKING:
    from gaia.ui.model import AppModel

MAX_PER_HOUR = 20
MAX_STEPS = 12
STATE_WORD = {
    "waiting": "Waiting",
    "needs": "Needs a step first",
    "unavailable": "Not available",
    "optional": "Optional",
}
WHO_WORD = {"engineer": "Engineers", "owner": "Business owners", "admin": "Admin"}
E = html.escape


def catalog(m: AppModel) -> Catalog:
    """Built once per script run; cheap enough at hundreds of tables."""
    from gaia.ui.screens import _run

    run = _run()
    if "catalog" not in run:
        run["catalog"] = build_catalog(m.g)
    cat: Catalog = run["catalog"]
    return cat


def _role_names(m: AppModel) -> set[str]:
    return {r.value for r in m.roles()}


# --- interpretation ---------------------------------------------------------------------------------------
def _throttled() -> bool:
    now = time.time()
    hits = [t for t in st.session_state.get("_intent_hits", []) if now - t < 3600]
    st.session_state["_intent_hits"] = hits
    if len(hits) >= MAX_PER_HOUR:
        return True
    hits.append(now)
    return False


def _interpret(m: AppModel, cat: Catalog, text: str) -> Goal:
    key = hashlib.sha256(f"{text.strip().lower()}|{cat.signature()}".encode()).hexdigest()
    cache: dict[str, Goal] = st.session_state.setdefault("_intent_cache", {})
    if key in cache:
        return _copy(cache[key])
    use_model = not _throttled()
    goal = interpret(m.g, cat, text, use_model=use_model)
    if not use_model:
        goal.clarification = goal.clarification or None
        st.session_state["_intent_note"] = (
            "You've planned a lot this hour, so Gaia read this one by keywords."
        )
    else:
        cache[key] = goal  # keyword-only readings aren't cached, so the AI reads it next time
    return _copy(goal)


def _copy(goal: Goal) -> Goal:
    from dataclasses import replace

    return replace(
        goal,
        objects=list(goal.objects),
        ambiguous=dict(goal.ambiguous),
        unknown=list(goal.unknown),
        out_of_scope=list(goal.out_of_scope),
    )


def _set_text(text: str) -> None:
    st.session_state["intent_text"] = text
    st.session_state["intent_seq"] = (
        st.session_state.get("intent_seq", 0) + 1
    )  # the editor takes the new text


def _examples(
    cat: Catalog, builds: bool, open_: dict[str, int] | None = None, quality: bool = True
) -> list[str]:
    """Goals to start from. ``builds``: this person may start Gaia's jobs; others see only what they can do.
    ``open_``: this person's tables and how many columns of each have no approved meaning. The examples are about
    those, with the most work first."""
    todo = open_ or {}
    tables = [o for o in cat.objects if o.kind == "table" and o.in_scope and (not open_ or o.id in todo)]
    tables.sort(key=lambda o: -todo.get(o.id, 0))
    schemas = [o for o in cat.objects if o.kind == "schema" and o.in_scope]
    if tables:
        first = [t.group for t in tables]
        schemas = sorted((o for o in schemas if o.id in first), key=lambda o: first.index(o.id)) or schemas
    out: list[str] = []
    if schemas:
        out.append(f"Document what the tables in @{schemas[0].label} mean")
    if tables and quality:
        out.append(f"Check data quality on @{tables[0].label}")
    if not builds:
        return out
    if len({t.group for t in tables}) > 1:
        out.append("Match the same records across our systems")
    elif len(tables) >= 2:
        out.append(f"/build a clean table from @{tables[0].label} and @{tables[1].label}")
    out.append("Connect a system")
    return out


# --- panel ------------------------------------------------------------------------------------------------
def intent_panel(m: AppModel) -> None:
    cat = catalog(m)
    with st.container(border=True, key="intent_card"):
        if not any(o.kind == "table" and o.in_scope for o in cat.objects):
            _no_tables(m)
            return
        placeholder = "What do you want to get done?"
        if mention_input.enabled():
            text = mention_input.mention_input(
                cat,
                initial=st.session_state.get("intent_text", ""),
                seq=st.session_state.get("intent_seq", 0),
                placeholder=placeholder,
                key="intent_mention",
            )
            go = text is not None
            text = text or ""
        else:
            with st.form("intent_form", border=False, enter_to_submit=True):
                c1, c2 = st.columns([6, 1], vertical_alignment="bottom")
                text = c1.text_input(
                    "Your goal",
                    key="intent_text",
                    max_chars=MAX_TEXT,
                    placeholder=placeholder,
                    label_visibility="collapsed",
                )
                go = c2.form_submit_button("Plan it", type="primary", width="stretch")
        ex = _examples(cat, m.can_run_jobs(), m.undescribed(), "quality" in m.installed())
        if ex:
            ex_row = st.container(horizontal=True, gap="small")
            for i, e in enumerate(ex):
                ex_row.button(
                    re.sub(
                        r"@([\w.]+)",
                        lambda x: "**" + _md_escape(x[0]) + "**",
                        e.removeprefix("/").capitalize(),
                    )
                    if e.startswith("/")
                    else re.sub(r"@([\w.]+)", lambda x: "**" + _md_escape(x[0]) + "**", e),
                    key=f"intent_ex_{i}",
                    on_click=_set_text,
                    args=(e,),
                    help="Type @ to name a table, schema, KPI or project, and / to pick the kind of goal.",
                )
        if go and text.strip():
            with st.spinner("Reading your request…"):
                _open(_interpret(m, cat, text))
        _saved_goals(m, cat)


def _open(goal: Goal, gone: list[str] | None = None) -> None:
    st.session_state["intent_goal"] = goal
    st.session_state["_intent_gone"] = gone or []
    st.session_state["intent_open"] = True
    st.session_state.pop("intent_all_steps", None)
    st.rerun()


def _close(*, forget: bool) -> None:
    st.session_state.pop("intent_open", None)
    if forget:
        st.session_state.pop("intent_goal", None)
        st.session_state.pop("_intent_gone", None)
        for k in [str(k) for k in st.session_state if str(k).startswith("_goal_ctx_")]:
            del st.session_state[k]  # the pages its steps opened would still say "From your goal"


def _no_tables(m: AppModel) -> None:
    """Say exactly what's missing before a goal can be planned, with the one button that fixes it."""
    if not m.g.cfg.scope.include:
        st.caption("Nothing to plan yet. An admin chooses which schemas Gaia covers in Settings → Tables.")
        return
    from gaia.ui import job_status
    from gaia.ui import screens as ui

    if job_status.state(m, "gaia-core-discover").busy:
        st.caption(
            "Gaia is finding your tables now. This takes a few minutes, and the page updates by itself."
        )
        job_status.watch(m, {"gaia-core-discover": None})
        return
    st.caption(
        "Gaia hasn't found your tables yet. Find and describe tables runs every night; "
        + (
            "start it now to plan a goal today."
            if m.can_run_jobs()
            else "an engineer or admin can start it now."
        )
    )
    if m.can_run_jobs():
        ui._job_step(m, "gaia-core-discover", "Find and describe tables")


def _saved_goals(m: AppModel, cat: Catalog) -> None:
    rows = goals_svc.list_goals(m.g.store)
    draft: Goal | None = st.session_state.get("intent_goal")
    if draft is not None and draft.goal_id:
        draft = None  # it's in the list
    if not rows and draft is None:
        return
    st.markdown(
        f'<div class="intent-sub">{"Team goals" if rows else "Your plan"}</div>', unsafe_allow_html=True
    )
    row = st.container(horizontal=True, gap="small", key="g-sm-goals")
    if draft is not None and row.button(
        f"{_md_escape(draft.summary or draft.text)} · Draft", key="intent_open_draft"
    ):
        _open(draft)
    for r in rows[:4]:
        label = f"{_md_escape(str(r['title']))} · {_type_label(str(r['goal_type']))}"
        if row.button(label, key=f"intent_open_{r['goal_id']}"):
            _open(*goals_svc.to_goal(r, cat))
    if len(rows) > 4:
        st.caption(f"{len(rows) - 4} more in the Focus list, under your name in the sidebar.")


def _md_escape(text: str) -> str:
    """Button labels render Markdown; goal titles are free text."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~<>:$])", r"\\\1", text)


def _type_label(value: str) -> str:
    try:
        return GOALS[GoalType(value)].label
    except (ValueError, KeyError):
        return "Goal"


def goal_page(m: AppModel) -> bool:
    """The open goal as a page of its own (D-176): the plan on the left, how Gaia read the goal on the right.
    False when no goal is open, and Home shows as usual."""
    goal: Goal | None = st.session_state.get("intent_goal")
    if goal is None or not st.session_state.get("intent_open"):
        return False
    from gaia.ui import screens as ui

    cat = catalog(m)
    unclear = goal.goal_type == GoalType.UNCLEAR
    plan = None
    if not unclear:
        with st.spinner("Working out the steps…"):
            plan = build_plan(m.g, cat, goal)
    sub = (
        "Gaia needs to know what kind of goal this is."
        if plan is None
        else "This is a question about your data. Gaia shows what it has for it, and says what it can't do."
        if plan.is_question
        else "Every step is done. If none of the KPIs there are is the one you meant, add it on the KPIs page."
        if plan.complete and plan.goal.goal_type == GoalType.KPI
        else "Every step is done."
        if plan.complete
        else f"{_progress(plan)} Nothing runs until you press the button on each step."
    )
    head = ui._header(goal.summary or goal.title or goal.text, sub, leaf="Your goal")
    if not unclear:
        _actions(m, goal, head)
    left, right = st.columns([3, 2], gap="medium")
    with right:
        _reading(cat, goal)
    with left:
        if plan is None:
            st.info(goal.clarification or "Pick the kind of goal on the right.")
        else:
            if goal.guess:
                st.info(_md_escape(goal.guess) + " If that is wrong, change it on the right.")
            if plan.is_question:
                _what_gaia_has(m, plan)
            _plan_card(m, plan)
    return True


def _what_gaia_has(m: AppModel, plan: Plan) -> None:
    """A goal that asks something: the numbers there are for it, where to ask, and plainly what Gaia can't say."""
    from gaia.ui import build
    from gaia.ui import screens as ui

    pages = ui._pages()
    kpis = m.kpis_about(plan.goal.text, plan.tables) if "semantics" in m.installed() else []
    genie = ui._genie_url(m)
    with st.container(key="panel_rows_answer"):
        with st.container(key="panelhead_answer"):
            st.markdown(
                '<div class="panel-title">What Gaia has for your question</div>', unsafe_allow_html=True
            )
        day = build.kpi_day(m, kpis, "goal") if kpis else {}
        for i, k in enumerate(kpis):
            says = str((day.get(str(k["kpi_id"])) or {}).get("says") or "").rstrip(".")
            about = str(k.get("business_definition") or "").removeprefix(f"{k['name']}: ")
            with st.container(
                key=f"prow_answer_{i}",
                horizontal=True,
                horizontal_alignment="distribute",
                vertical_alignment="center",
            ):
                st.markdown(
                    f'<div class="need-title">{E(str(k["name"]) + (f". {says}." if says else ""))}</div>'
                    f'<div class="gaia-meta">{E(about)}</div>',
                    unsafe_allow_html=True,
                )
                if "KPI library" in pages and st.button("Open KPIs", key=f"answer_kpi_{i}"):
                    ui._open_step("KPI library", "semantics", "publish")
        with st.container(
            key="prow_answer_ask",
            horizontal=True,
            horizontal_alignment="distribute",
            vertical_alignment="center",
        ):
            none = "" if kpis else "No official KPI measures this yet. "
            can = (
                "Gaia agrees what your data means and how numbers are counted. It can't work out the reason behind "
                "a number, or compare it by place, time or customer here. "
            )
            ask = (
                "Ask in Genie can: it answers questions like yours from the data people approved."
                if genie
                else "Ask in Genie can, but it isn't turned on. "
                + (
                    "You can turn it on in Settings."
                    if m.is_admin()
                    else "An admin can turn it on in Settings."
                )
            )
            st.markdown(f'<div class="gaia-meta">{E(none + can + ask)}</div>', unsafe_allow_html=True)
            if genie:
                st.link_button("Ask in Genie", genie, icon=":material/forum:", type="primary")


def _progress(plan: Plan) -> str:
    """How far along, with every step of the list accounted for: some may be skipped."""
    more = sum(1 for s in plan.steps if s.state == "optional")
    skip = f", and {more} more you can skip" if more else ""
    return f"{plan.done} of {plan.counted} steps done{skip}."


MAX_CHOICES = 500


def _could_cover(cat: Catalog, goal: Goal) -> list[ObjRef]:
    """What a person can add to the goal: what it covers now, then what is nearest to that."""
    mine = [t for o in goal.objects for t in cat.tables_of(o)]
    schemas, catalogs = {t.rsplit(".", 1)[0] for t in mine}, {t.split(".")[0] for t in mine}

    def far(o: ObjRef) -> int:
        at = o.group if o.kind == "table" else o.id
        return 0 if at in schemas else 1 if at.split(".")[0] in catalogs else 2

    rest = [o for o in cat.objects if o.in_scope and o not in goal.objects]
    return [*goal.objects, *sorted(rest, key=far)[:MAX_CHOICES]]


def _reading(cat: Catalog, goal: Goal) -> None:
    """How Gaia read the goal. A change here changes the plan at once."""
    note = st.session_state.pop("_intent_note", None)
    gone = st.session_state.pop("_intent_gone", [])
    gid = goal.goal_id or "draft"
    with st.container(key="panel_goal"):
        st.markdown('<div class="panel-title">How Gaia read your goal</div>', unsafe_allow_html=True)
        types = [t for t in GoalType if t != GoalType.UNCLEAR]
        idx = types.index(goal.goal_type) if goal.goal_type in types else None
        pick = st.selectbox(
            "Kind of goal",
            types,
            index=idx,
            format_func=lambda t: GOALS[t].label,
            key=f"intent_type_{gid}_{goal.goal_type.value}",
            placeholder="Pick one",
        )
        if pick is not None and pick != goal.goal_type:
            goal.goal_type = pick
            goal.clarification, goal.guess = None, ""
            st.rerun()
        kept = st.multiselect(
            "What it covers",
            _could_cover(cat, goal),
            default=goal.objects,
            format_func=_obj_label,
            key=f"intent_objs_{gid}_{len(goal.objects)}_{hash(tuple(o.ref for o in goal.objects))}",
        )
        if [o.ref for o in kept] != [o.ref for o in goal.objects]:
            goal.objects, goal.guess = list(kept), ""
            st.rerun()
        for name, options in list(goal.ambiguous.items()):
            now = next((i for i, o in enumerate(options) if o in goal.objects), None)  # Gaia's best guess
            choice = st.radio(
                f"Which “{name}”?",
                options,
                index=now,
                format_func=_obj_label,
                horizontal=True,
                key=f"intent_amb_{name}",
            )
            if choice is not None and choice not in goal.objects:
                goal.objects = [o for o in goal.objects if o not in options]
                goal.guess = ""
                (goal.objects if choice.in_scope else goal.out_of_scope).append(choice)
                del goal.ambiguous[name]
                st.rerun()
        if goal.unknown or gone:
            st.caption("Gaia doesn't know: " + ", ".join(E(x) for x in [*goal.unknown, *gone]))
        if goal.dropped:
            n = len(goal.dropped)
            st.caption(f"Gaia ignored {n} thing{'s' if n != 1 else ''} it could not find.")
        if goal.out_of_scope:
            st.caption(
                "Gaia doesn't read these yet: "
                + ", ".join(E(o.label) for o in goal.out_of_scope)
                + ". The plan starts by adding them."
            )
        if note:
            st.caption(note)
        st.markdown(f'<div class="gaia-meta">{E(_read_by(goal))}</div>', unsafe_allow_html=True)
        saved = bool(goal.goal_id)
        row = st.container(horizontal=True)
        row.button("Back to Home", key="intent_back", on_click=lambda: _close(forget=False))
        if not saved:
            row.button(
                "Start over", key="intent_clear", on_click=lambda: _close(forget=True), type="tertiary"
            )


def _read_by(goal: Goal) -> str:
    if goal.goal_id:
        return f"A team goal, saved by {goal.owner}. A change here updates your plan. Save it for everyone."
    how = {"model": "Read by AI.", "keyword": "Read by keywords."}.get(
        goal.source, "You chose the kind of goal."
    )
    sure = " Gaia isn't sure about this one." if goal.source == "model" and goal.confidence < 0.7 else ""
    return f"{how}{sure} If it got this wrong, change it here and the plan updates."


def _obj_label(o: ObjRef) -> str:
    kind = {
        "table": "Table",
        "schema": "Schema",
        "domain": "Domain",
        "kpi": "KPI",
        "rule": "Rule",
        "project": "Mapping",
        "pipeline": "Pipeline",
    }
    return f"{kind.get(o.kind, o.kind)}: {o.label}"


def _actions(m: AppModel, goal: Goal, row: Any) -> None:
    store = m.g.store
    if not goals_svc.available(store):
        st.caption("Saving goals needs Core setup to run once more. Ask an admin.")
        return
    actor = m.actor.name
    admin = m.is_admin()
    mine = not goal.goal_id or goal.owner == actor or admin
    gid = goal.goal_id or "draft"
    if mine and row.button(
        "Save changes" if goal.goal_id else "Save as team goal",
        key=f"intent_save_{gid}",
        icon=":material/bookmark_add:",
    ):
        try:
            goal.goal_id = goals_svc.save(store, goal, actor, admin=admin)
        except ValueError as e:
            st.error(plain_error(e))
            return
        goal.owner = goal.owner or actor
        st.toast("Saved. Everyone can see this goal.")
        st.rerun()
    focused = st.session_state.get("focus_goal_id")
    if (
        goal.goal_id
        and focused != goal.goal_id
        and row.button("Focus on this", key=f"intent_focus_{gid}", icon=":material/center_focus_strong:")
    ):
        set_focus(m, goal.goal_id)
        _say(f"You are focused on “{goal.title or goal.text}”. Lists show only its tables until you show all work again.",
             focus=goal.goal_id)  # fmt: skip
        st.rerun()
    if (
        goal.goal_id
        and mine
        and row.button("Archive", key=f"intent_archive_{gid}", icon=":material/archive:")
    ):
        goals_svc.archive(store, goal.goal_id, actor, admin=admin)
        if focused == goal.goal_id:
            set_focus(m, None)
        _close(forget=True)
        _say(
            f"Archived “{goal.title or goal.text}”. Nobody sees it in the list any more.",
            archived=goal.goal_id,
        )
        st.rerun()


def _say(text: str, **about: str) -> None:
    st.session_state["goal_said"] = {"text": text, "step": 0, **about}


def said_strip(m: AppModel) -> None:
    """What was just done with a goal, on Home or on the goal, with the way to take it back."""
    ss = st.session_state
    said = ss.get("goal_said")
    if not said:
        return
    if said.get("focus") and ss.get("focus_goal_id") != said["focus"]:
        del ss["goal_said"]  # they went back to all work
        return
    with st.container(
        key="okstrip_goal", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;{E(said["text"])}',
            unsafe_allow_html=True,
            width="stretch",
        )
        if said.get("focus") and st.button("Show all work", key="goal_unfocus", type="tertiary"):
            set_focus(m, None)
            ss.pop("goal_said", None)
            st.rerun()
        if said.get("archived") and st.button("Undo", key="goal_unarchive", type="tertiary"):
            goals_svc.restore(m.g.store, said["archived"], m.actor.name, admin=m.is_admin())
            _say("The goal is back in the list.")
            st.rerun()


def _plan_card(m: AppModel, plan: Plan) -> None:
    from gaia.ui.screens import _pages

    roles = _role_names(m)
    with st.container(key="panel_rows_plan"):
        with st.container(key="panelhead_plan"):
            st.markdown(
                f'<div class="panel-title">{"Steps that can help" if plan.is_question else "The plan"}</div><div class="panel-sub">{E(_scope_line(plan))}</div>',
                unsafe_allow_html=True,
            )
        for i, w in enumerate(plan.warnings):
            with st.container(key=f"prow_planwarn_{i}"):
                st.markdown(E(w))
        show_all = st.session_state.get("intent_all_steps", False)
        steps = plan.steps
        if len([s for s in steps if not s.done]) > MAX_STEPS and not show_all:
            steps = steps[: next((i for i, s in enumerate(steps) if not s.done), 0) + MAX_STEPS]
        for n, s in enumerate(steps, start=1):
            _step_row(m, plan, s, n, roles, _pages())
        if len(steps) < len(plan.steps):
            with st.container(key="more_plan"):
                st.button(
                    "Show all steps",
                    key="intent_all",
                    type="tertiary",
                    on_click=lambda: st.session_state.update(intent_all_steps=True),
                )


def _scope_line(plan: Plan) -> str:
    n = len(plan.tables)
    if not n:
        return (
            ""
            if plan.goal.goal_type == GoalType.CONNECT
            else "Looks at every table Gaia reads"
            if plan.goal.goal_type in ANY_TABLES
            else "No tables chosen yet"
        )
    return f"Covers {n} table{'s' if n != 1 else ''}" + (" (too many to list)" if plan.summary_only else "")


def _next_for(plan: Plan, roles: set[str]) -> PlanStep | None:
    """The first step this person can do now, a review that waits for a yes included."""
    mine = (
        s for s in plan.steps if s.action and can_do(s, roles) and s.state in ("ready", "needs", "waiting")
    )
    return next(mine, None) or plan.next_step()


def _step_row(m: AppModel, plan: Plan, s: PlanStep, n: int, roles: set[str], pages: dict[str, Any]) -> None:
    """One step: its number, what it is, who does it, and the one button that starts it."""
    nxt = s is _next_for(plan, roles)
    who = WHO_WORD.get(s.who, s.who.split("@")[0])
    if s.who.lower() in {m.actor.name.lower(), *(g.lower() for g in m.actor.groups)}:
        who = "You"
    allowed = can_do(s, roles)
    detail = " · ".join(x for x in ("" if s.done or nxt else STATE_WORD.get(s.state, ""), s.detail) if x)
    side = "Done" if s.done else "You" if allowed and nxt else who
    cls = "done" if s.done else "next" if nxt else ""
    mark = '<span class="gmi">check</span>' if s.done else str(n)
    with st.container(
        horizontal=True,
        horizontal_alignment="distribute",
        vertical_alignment="center",
        key=f"prow_plan_{n}",
    ):
        st.markdown(
            f'<div class="goal-step"><span class="goal-n {cls}" aria-hidden="true">{mark}</span>'
            f'<div><div class="need-title">{E(s.title)}{" · AI drafts" if s.uses_ai else ""}</div>'
            f'<div class="gaia-meta">{E(detail)}</div></div><span class="goal-who">{E(side)}</span></div>',
            unsafe_allow_html=True,
        )
        if s.action is None or s.done:
            return
        if st.button(
            s.action.label if allowed else f"Ask {who}",
            key=f"intent_step_{plan.goal.goal_id or 'draft'}_{s.id}",
            disabled=not allowed or s.action.screen not in pages,
            type="primary" if nxt and allowed else "secondary",
        ):
            handoff.go(s.action.screen, s.action.handoff, pages, plan.goal.goal_id)


# --- focus --------------------------------------------------------------------------------------------------
def set_focus(m: AppModel, goal_id: str | None) -> None:
    st.session_state["focus_goal_id"] = goal_id
    st.session_state["lens_off"] = False
    loaded = st.session_state.get("intent_goal")
    if goal_id and (loaded is None or loaded.goal_id != goal_id):
        st.session_state.pop("intent_goal", None)
        st.session_state.pop("_intent_gone", None)
    with contextlib.suppress(goals_svc.GoalsUnavailable):
        goals_svc.touch_focus(m.g.store, goal_id, m.actor.name)


def focus_switcher(m: AppModel) -> None:
    """Sidebar: which shared goal this person is working on. Display only (D-095)."""
    store = m.g.store
    if not goals_svc.available(store):
        return
    rows = goals_svc.list_goals(store)
    if "focus_goal_id" not in st.session_state:
        st.session_state["focus_goal_id"] = goals_svc.last_focus(store, m.actor.name)
    ids = [None, *[str(r["goal_id"]) for r in rows]]
    titles = {str(r["goal_id"]): str(r["title"]) for r in rows}
    cur = st.session_state.get("focus_goal_id")
    if cur and cur not in titles:
        st.session_state["focus_goal_id"] = cur = None
        st.toast("The goal you were focused on was archived.")
    if len(ids) == 1:
        return
    st.markdown('<div style="height:10px"></div>', unsafe_allow_html=True)
    pick = st.selectbox(
        "Focus",
        ids,
        index=ids.index(cur),
        format_func=lambda i: "All work" if i is None else titles[i],
    )
    if pick != cur:
        set_focus(m, pick)
        st.rerun()


# --- focus lens ---------------------------------------------------------------------------------------------
def lens(m: AppModel) -> tuple[str, set[str]] | None:
    """(goal title, names in focus) or None. Names cover the goal's tables plus the mapping targets and
    pipelines built from them, since queue items name those (D-095). Display only; never limits actions."""
    from gaia.ui.screens import _run

    gid = st.session_state.get("focus_goal_id")
    if not gid or st.session_state.get("lens_off"):
        return None
    run = _run()
    if run.get("lens_for") == gid:
        out: tuple[str, set[str]] | None = run.get("lens")
        return out
    row = goals_svc.get(m.g.store, gid)
    out = None
    if row and row.get("status") == "active":
        cat = catalog(m)
        goal, _ = goals_svc.to_goal(row, cat)
        tables = {t for o in goal.objects for t in cat.tables_of(o)}
        names = set(tables)
        for related in (cat.project_assets, cat.pipeline_assets):
            for key, assets in related.items():
                if tables & set(assets):
                    names |= {key, *assets}
        out = (goal.title, names)
    run["lens_for"], run["lens"] = gid, out
    return out


def lens_banner(m: AppModel, shown: int, total: int, what: str, key: str) -> None:
    """Always say what the lens hides, with a way out (spec 8.3)."""
    f = lens(m)
    if f is None:
        ss = st.session_state
        if (
            ss.get("focus_goal_id")
            and ss.get("lens_off")
            and st.button("Show only my goal again", key=f"lens_on_{key}", type="tertiary")
        ):
            ss["lens_off"] = False
            st.rerun()
        return
    c = st.columns([5, 1.4], vertical_alignment="center")
    hidden = total - shown
    c[0].markdown(
        f'<div class="intent-lens">Focused on <b>{E(f[0])}</b> · showing {shown} of {total} {E(what)}'
        + (f" · {hidden} elsewhere" if hidden else "")
        + "</div>",
        unsafe_allow_html=True,
    )
    if c[1].button("Show everything", key=f"lens_off_{key}", type="tertiary", icon=":material/visibility:"):
        st.session_state["lens_off"] = True
        st.rerun()
