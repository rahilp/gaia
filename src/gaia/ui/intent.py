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
from gaia.domain.scrub import scrub_error
from gaia.services.intent import goals as goals_svc
from gaia.services.intent.catalog import Catalog, build_catalog
from gaia.services.intent.interpret import interpret
from gaia.services.intent.plan import Plan, PlanStep, build_plan, can_do
from gaia.ui import handoff, mention_input

if TYPE_CHECKING:
    from gaia.ui.model import AppModel

MAX_PER_HOUR = 20
MAX_STEPS = 12
STATE_WORD = {
    "done": ("✓", "Done"),
    "ready": ("●", "Ready"),
    "waiting": ("◔", "Waiting"),
    "needs": ("!", "Needs a step first"),
    "unavailable": ("–", "Not available"),
    "optional": ("○", "Optional"),
}
SOURCE_WORD = {"model": "AI", "keyword": "Keywords", "slash": "You chose", "manual": "You chose"}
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


def _examples(cat: Catalog) -> list[str]:
    schemas = [o for o in cat.objects if o.kind == "schema" and o.in_scope]
    tables = [o for o in cat.objects if o.kind == "table" and o.in_scope]
    out: list[str] = []
    if schemas:
        out.append(f"Document what the tables in @{schemas[0].label} mean")
    if tables:
        out.append(f"Check data quality on @{tables[0].label}")
    if len(tables) >= 2:
        out.append(f"/build a clean table from @{tables[0].label} and @{tables[1].label}")
    return out[:3]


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
        ex = _examples(cat)
        if ex and not st.session_state.get("intent_goal"):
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
                st.session_state["intent_goal"] = _interpret(m, cat, text)
        _saved_goals(m, cat)
    goal: Goal | None = st.session_state.get("intent_goal")
    focused = st.session_state.get("focus_goal_id")
    if (
        goal is None
        and focused
        and (row := goals_svc.get(m.g.store, focused))
        and row.get("status") == "active"
    ):
        goal, gone = goals_svc.to_goal(row, cat)
        st.session_state["intent_goal"] = goal
        st.session_state["_intent_gone"] = gone
    if goal is not None:
        _goal_card(m, cat, goal)


def _no_tables(m: AppModel) -> None:
    """Say exactly what's missing before a goal can be planned, with the one button that fixes it."""
    if not m.g.cfg.scope.include:
        st.caption("Nothing to plan yet. An admin chooses which schemas Gaia covers in Settings → Tables.")
        return
    running = {str(r["job"]) for r in m.running_jobs()}
    if running & {"gaia-core-discover", "gaia-core-profile"}:
        st.caption(
            "Gaia is finding your tables now. This takes a few minutes; refresh the page when it's done."
        )
        return
    st.caption(
        "Gaia hasn't found your tables yet. Find and describe tables runs every night; "
        + (
            "start it now to plan a goal today."
            if m.can_run_jobs()
            else "an engineer or admin can start it now."
        )
    )
    if m.can_run_jobs() and st.button(
        "Find and describe tables", type="primary", icon=":material/play_arrow:"
    ):
        with st.spinner("Starting…"):
            started = m.start_job("gaia-core-discover")
        if started:
            st.toast("Started. Refresh in a few minutes.")
        else:
            st.error("Couldn't start it: the job isn't deployed, or the app isn't allowed to run it.")


def _saved_goals(m: AppModel, cat: Catalog) -> None:
    rows = goals_svc.list_goals(m.g.store)
    if not rows:
        return
    st.markdown('<div class="intent-sub">Team goals</div>', unsafe_allow_html=True)
    row = st.container(horizontal=True, gap="small", key="g-sm-goals")
    for r in rows[:4]:
        label = f"{_md_escape(str(r['title']))} · {_type_label(str(r['goal_type']))}"
        if row.button(label, key=f"intent_open_{r['goal_id']}"):
            goal, gone = goals_svc.to_goal(r, cat)
            st.session_state["intent_goal"] = goal
            st.session_state["_intent_gone"] = gone
            st.rerun()
    if len(rows) > 4:
        st.caption(f"{len(rows) - 4} more in the Focus list in the sidebar.")


def _md_escape(text: str) -> str:
    """Button labels render Markdown; goal titles are free text."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~<>:$])", r"\\\1", text)


def _type_label(value: str) -> str:
    try:
        return GOALS[GoalType(value)].label
    except (ValueError, KeyError):
        return "Goal"


def _goal_card(m: AppModel, cat: Catalog, goal: Goal) -> None:
    note = st.session_state.pop("_intent_note", None)
    gone = st.session_state.pop("_intent_gone", [])
    with st.container(border=True, key="goalcard_goal"):
        top = st.columns([3, 2], vertical_alignment="center")
        top[0].markdown(
            f'<div class="intent-eyebrow">Gaia understood</div>'
            f'<div class="intent-title">{E(goal.summary or goal.title or goal.text)}</div>',
            unsafe_allow_html=True,
        )
        badge = SOURCE_WORD.get(goal.source, "AI")
        check = " · Please check" if goal.source == "model" and goal.confidence < 0.7 else ""
        top[1].markdown(
            f'<div class="intent-badges"><span class="intent-pill">{E(badge)}{check}</span>'
            + (
                f'<span class="intent-pill">Team goal · {E(goal.owner)}</span>'
                if goal.goal_id
                else '<span class="intent-pill draft">Draft</span>'
            )
            + "</div>",
            unsafe_allow_html=True,
        )
        if note:
            st.caption(note)
        types = [t for t in GoalType if t != GoalType.UNCLEAR]
        c1, c2 = st.columns([1, 2])
        idx = types.index(goal.goal_type) if goal.goal_type in types else None
        pick = c1.selectbox(
            "Kind of goal",
            types,
            index=idx,
            format_func=lambda t: GOALS[t].label,
            key=f"intent_type_{goal.goal_id or 'draft'}_{goal.goal_type.value}",
            placeholder="Pick one",
        )
        if pick is not None and pick != goal.goal_type:
            goal.goal_type = pick
            goal.clarification = None
            st.rerun()
        kept = c2.multiselect(
            "What it covers",
            goal.objects,
            default=goal.objects,
            format_func=_obj_label,
            key=f"intent_objs_{goal.goal_id or 'draft'}_{len(goal.objects)}_{hash(tuple(o.ref for o in goal.objects))}",
        )
        if [o.ref for o in kept] != [o.ref for o in goal.objects]:
            goal.objects = list(kept)
            st.rerun()
        for name, options in list(goal.ambiguous.items()):
            choice = st.radio(
                f"Which “{name}”?",
                options,
                index=None,
                format_func=_obj_label,
                horizontal=True,
                key=f"intent_amb_{name}",
            )
            if choice is not None:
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
                "Not in scope yet: "
                + ", ".join(E(o.label) for o in goal.out_of_scope)
                + ". The plan starts by adding them."
            )
        if goal.goal_type == GoalType.UNCLEAR:
            st.info(goal.clarification or "Pick the kind of goal above.")
            return
        _actions(m, goal)
    plan = build_plan(m.g, cat, goal)
    _plan_card(m, plan)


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


def _actions(m: AppModel, goal: Goal) -> None:
    store = m.g.store
    if not goals_svc.available(store):
        st.caption("Saving goals needs Core setup to run once more. Ask an admin.")
        return
    actor = m.actor.name
    admin = m.is_admin()
    mine = not goal.goal_id or goal.owner == actor or admin
    row = st.container(horizontal=True, gap="small")
    c1 = c2 = c3 = row
    gid = goal.goal_id or "draft"
    if mine and c1.button(
        "Save changes" if goal.goal_id else "Save as team goal",
        key=f"intent_save_{gid}",
        icon=":material/bookmark_add:",
    ):
        try:
            goal.goal_id = goals_svc.save(store, goal, actor, admin=admin)
        except ValueError as e:
            st.error(scrub_error(e))
            return
        goal.owner = goal.owner or actor
        st.toast("Saved. Everyone can see this goal.")
        st.rerun()
    focused = st.session_state.get("focus_goal_id")
    if (
        goal.goal_id
        and focused != goal.goal_id
        and c2.button("Focus on this", key=f"intent_focus_{gid}", icon=":material/center_focus_strong:")
    ):
        set_focus(m, goal.goal_id)
        st.rerun()
    if goal.goal_id and mine and c3.button("Archive", key=f"intent_archive_{gid}", icon=":material/archive:"):
        goals_svc.archive(store, goal.goal_id, actor, admin=admin)
        if focused == goal.goal_id:
            set_focus(m, None)
        st.session_state.pop("intent_goal", None)
        st.toast("Archived.")
        st.rerun()
    if not goal.goal_id:
        c2.button(
            "Clear",
            key="intent_clear",
            on_click=lambda: st.session_state.pop("intent_goal", None),
            type="tertiary",
        )


def _plan_card(m: AppModel, plan: Plan) -> None:
    from gaia.ui.screens import _pages

    roles = _role_names(m)
    with st.container(border=True, key="goalcard_plan"):
        nxt = plan.next_step()
        st.markdown(
            f'<div class="intent-eyebrow">The plan · {plan.done} of {plan.counted} steps done</div>'
            f'<div class="intent-title">{E("All done" if plan.complete else (nxt.title if nxt else "Waiting on others"))}</div>'
            f'<div class="gaia-why">{E(_scope_line(plan))}</div>',
            unsafe_allow_html=True,
        )
        for w in plan.warnings:
            st.caption(w)
        done = [s for s in plan.steps if s.done]
        rest = [s for s in plan.steps if not s.done]
        if done:
            with st.expander(f"{len(done)} step{'s' if len(done) != 1 else ''} already done"):
                for s in done:
                    _step_row(m, plan, s, roles, _pages())
        show_all = st.session_state.get("intent_all_steps", False)
        for s in rest if show_all else rest[:MAX_STEPS]:
            _step_row(m, plan, s, roles, _pages())
        if len(rest) > MAX_STEPS and not show_all:
            st.button(
                "Show all steps",
                key="intent_all",
                on_click=lambda: st.session_state.update(intent_all_steps=True),
            )


def _scope_line(plan: Plan) -> str:
    n = len(plan.tables)
    return f"Covers {n} table{'s' if n != 1 else ''}" + (" (too many to list)" if plan.summary_only else "")


def _step_row(m: AppModel, plan: Plan, s: PlanStep, roles: set[str], pages: dict[str, Any]) -> None:
    icon, word = STATE_WORD.get(s.state, ("·", s.state))
    who = WHO_WORD.get(s.who, s.who)
    c1, c2 = st.columns([5, 2], vertical_alignment="center")
    c1.markdown(
        f'<div class="intent-step {E(s.state)}"><span class="intent-dot" aria-hidden="true">{icon}</span>'
        f'<div><div class="intent-stitle">{E(s.title)}{" · AI drafts" if s.uses_ai else ""}</div>'
        f'<div class="intent-sdetail">{E(word)} · {E(s.detail)} · {E(who)}</div></div></div>',
        unsafe_allow_html=True,
    )
    if s.action is None or s.done:
        return
    key = f"intent_step_{plan.goal.goal_id or 'draft'}_{s.id}"
    allowed = can_do(s, roles)
    if c2.container(horizontal=True, horizontal_alignment="right").button(
        s.action.label if allowed else f"Ask {who}",
        key=key,
        disabled=not allowed or s.action.screen not in pages,
        type="primary" if s is plan.next_step() and allowed else "secondary",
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
