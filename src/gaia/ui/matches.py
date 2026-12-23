"""Match records (D-211): the same thing recorded in different systems. What Gaia suggests, the rules people
approve, and the pairs only a person can decide."""

from __future__ import annotations

import html
from types import SimpleNamespace
from typing import Any

import streamlit as st

from gaia.domain.matching import SIMILAR_KINDS, MatchPlan, approval_problem
from gaia.services.matching.draft import FAILED, LATER
from gaia.ui import handoff, job_status
from gaia.ui import screens as ui
from gaia.ui.browse import chip, html_table, mono, panel_head
from gaia.ui.layout import button_row
from gaia.ui.model import DONE, MATCH_JOB, WAITING, AppModel
from gaia.ui.steps import job_panel, meta, nothing, text, title, totals

e = html.escape

KINDS = {
    "id": "Number or code",
    "name": "Name",
    "email": "Email",
    "phone": "Phone",
    "date": "Date",
    "number": "Amount",
    "text": "Text",
}
VERDICT = {
    "same": ("Same", "hi"),
    "similar": ("Similar", "mid"),
    "different": ("Different", "lo"),
    "missing": ("Not in both", ""),
}
SAME_RULE, ASK_RULE = "Same, without asking", "Ask a person"


def page() -> None:
    m = ui._model()
    seen = m.matches()
    by = {str(s["row"]["set_id"]): s for s in seen["sets"]}
    goal = ui._from_goal("Match records")
    if goal["_fresh"] and goal.get("match_set"):
        st.session_state["match_set"] = str(goal["match_set"])
    current = str(st.session_state.get("match_set") or "")
    if current in by:
        s = by[current]
        head = ui._header(
            f"Match {s['row']['name']}", e(str(s["row"].get("description") or "")), leaf=str(s["row"]["name"])
        )
        if head.button("All matches", key="match_back", icon=":material/arrow_back:"):
            st.session_state.pop("match_set", None)
            st.rerun()
        _detail(m, s)
        return
    ui._header(
        "Match records",
        "The same thing is often recorded differently in each system. Gaia suggests how to recognize it, and "
        "your team decides.",
    )
    job_panel(
        m,
        MATCH_JOB,
        "Find what to match",
        "Gaia looks through your tables for things that more than one of them lists, whatever your business "
        "tracks, and drafts rules to match them. It tries every rule on your data first.",
        "Look now",
        "Nothing is written until someone approves the rules.",
        params={"force": "true"},  # someone who asks wants another look, also when no table changed
    )
    _sets(m, seen["sets"])
    _rest(m, seen)
    if not m.read_only() and m.can_run_jobs() and len(tables := m.match_tables()) > 1:
        _missed(m, tables)


def detail(m: AppModel, set_id: str) -> None:
    """The same, on the review page."""
    s = next((x for x in m.matches()["sets"] if str(x["row"]["set_id"]) == set_id), None)
    if s is not None:
        _detail(m, s)


# --- the list ----------------------------------------------------------------------------------------------
def _state(s: dict[str, Any]) -> tuple[str, str]:
    row = s["row"]
    if row.get("publish_error"):
        return "Couldn't update", "lo"
    if row["status"] in WAITING:
        return "Rules to review", "mid"
    if row["status"] in DONE:
        return ("In use", "hi") if row.get("written_at") else ("Being written", "mid")
    return ui.ITEM_STATUS.get(str(row["status"]), str(row["status"])), ""


def _said(s: dict[str, Any]) -> str:
    g = s["checks"].get("groups") or {}
    if not g:
        return "Gaia is still counting."
    return f"{g['across']:,} are in more than one system"


def _sets(m: AppModel, sets: list[dict[str, Any]]) -> None:
    with st.container(key="panel_rows_matchsets"):
        panel_head("matchsets", "Things to match")
        if not sets:
            nothing("matchsets", "Nothing yet. What Gaia finds shows here with the rules it suggests.")
            return
        with st.container(key="thead_matchsets"):
            st.markdown(
                '<div class="rowk"><div>What</div><div>Systems</div><div>Found</div><div>Status</div></div>',
                unsafe_allow_html=True,
            )
        for s in sets:
            row, sid = s["row"], str(s["row"]["set_id"])
            ask = f"<br>{s['open']:,} for a person to decide" if s["open"] else ""
            with st.container(key=f"pick_match_{sid}"):
                st.markdown(
                    f'<div class="rowk"><b>{e(str(row["name"]))}</b>'
                    f"<span>{e(', '.join(dict.fromkeys(x.system or ui._short(x.asset) for x in s['plan'].sources)))}</span>"
                    f"<span>{_said(s)}{ask}</span><span>{chip(*_state(s))}</span></div>",
                    unsafe_allow_html=True,
                )
                if st.button(f"Open {row['name']}", key=f"match_{sid}"):
                    st.session_state["match_set"] = sid
                    st.rerun()


def _rest(m: AppModel, seen: dict[str, Any]) -> None:
    things = seen["things"]
    if n := len(seen["silent"]):
        names = ", ".join(ui._short(a) for a in seen["silent"][:5]) + (" and others" if n > 5 else "")
        meta(
            f"Gaia got no answer from the AI model about {n} table{'' if n == 1 else 's'} ({e(names)}). "
            "Look now asks again, or name what they list under <b>Did Gaia miss something?</b>"
        )
    if not things:
        if seen["looked"] and not seen["silent"] and not seen["sets"]:
            meta(
                "Gaia looked and found nothing that more than one table lists. It looks again when tables change."
            )
        return
    with st.expander(f"Nothing to match, or not drafted yet ({len(things)})"):
        for t in things:
            left, right, hand = st.columns([5, 1, 1.3], vertical_alignment="center")
            tables = ", ".join(ui._short(x["table"]) for x in t["tables"])
            left.markdown(
                f"**{ui.md_plain(t['name'])}** · {ui.md_plain(t['reason'] or '')}  \n:gray[{ui.md_plain(tables)}]"
            )
            again = t["outcome"] in (LATER, FAILED) or len(t["tables"]) > 1
            if again and m.can_run_jobs():
                label = "Draft rules" if t["outcome"] in (LATER, FAILED) else "Try again"
                if right.button(label, key=f"mdraft_{t['thing_id']}"):
                    _run_for(m, str(t["thing_id"]), f"Draft rules for {t['name']}")
            mine = len(t["tables"]) > 1 and not m.read_only()
            if (
                mine
                and m.may_decide_match([x["table"] for x in t["tables"]])
                and hand.button("Write the rules", key=f"mhand_{t['thing_id']}", help="If you know better.")
                and (sid := ui._guard(m.start_match_by_hand, str(t["thing_id"]))) is not None
            ):
                st.session_state["match_set"] = sid
                st.rerun()


def _missed(m: AppModel, tables: list[str]) -> None:
    with st.expander("Did Gaia miss something?"):
        text("Say what it is and which tables have it. Gaia drafts the rules and tries them on your data.")
        name = st.text_input("What is it?", key="madd_name", placeholder="What your business calls them")
        about = st.text_input("In one sentence (optional)", key="madd_about")
        picked = st.multiselect("Tables that have it", tables, format_func=ui._short, key="madd_tables")
        if st.button("Draft rules", key="madd_go", disabled=not name.strip() or len(picked) < 2):
            tid = ui._guard(m.add_match, name, about, picked)
            if tid is not None:
                _run_for(m, tid, f"Draft rules for {name.strip()}")


def _run_for(m: AppModel, target: str, label: str) -> None:
    run = ui._guard(lambda: (m.start_job(MATCH_JOB, {"project": target}, again=True),))
    if run is not None:
        job_status.started(run[0], label)


# --- one set of rules --------------------------------------------------------------------------------------
def _detail(m: AppModel, s: dict[str, Any]) -> None:
    ro = m.read_only()
    row, checks = s["row"], s["checks"]
    sid = str(row["set_id"])
    waiting = row["status"] in WAITING
    if row.get("publish_error"):
        st.error(
            f"Gaia couldn't update the table, so it stays as it was: {ui._err(str(row['publish_error']))}",
            icon=":material/error:",
        )
    if g := checks.get("groups"):
        totals(
            [
                (f"{row['name']} in more than one system", g["across"], "item"),
                (f"{row['name']} in one system only", max(0, g["things"] - g["across"]), "record"),
                ("Unclear, for a person to decide", s["open"], "pair"),
            ]
        )
    if s["news"]:
        st.info(str(s["news"]), icon=":material/table_view:")
    left, side = st.columns([2, 1], gap="medium")
    with side.container(key="panel_side"):
        _decision(m, s, ro)
    with left:
        if s["in_use"] is None or waiting:
            _rules(m, s, ro)
        if s["plan"].rules:
            _pairs(m, s, ro)
        if not (s["in_use"] is None or waiting):
            _rules(m, s, ro)
        with st.container(key=f"fold_mhist_{sid}"), st.expander("Why Gaia suggests this, and its history"):
            for x in ui._model().item("match_set", sid)["evidence"]:
                st.markdown(f"- {ui.md_plain(x)}")
            ui._history(m.item("match_set", sid))
    job_status.watch(m, {MATCH_JOB: {"project": sid}})


def _approve(m: AppModel, sid: str, note: str) -> None:
    if ui._guard(m.approve, "match_set", sid, note=note or None) is None:
        return
    if m.can_run_jobs():  # the job starts by itself anyway; this only makes it sooner
        ui._try(lambda: m.start_job(MATCH_JOB, {"project": sid}, again=True))
    ui._run().clear()
    st.rerun()


def _decision(m: AppModel, s: dict[str, Any], ro: bool) -> None:
    row, checks, sid = s["row"], s["checks"], str(s["row"]["set_id"])
    waiting = row["status"] in WAITING
    target = str(row.get("target_object") or "")
    decides = waiting and not ro and s["may"]
    title("Your decision" if decides else "Decision" if waiting else "The result")
    job = job_status.state(m, MATCH_JOB, {"project": sid})
    if waiting:
        if row.get("question_for_owner"):
            st.info(str(row["question_for_owner"]), icon=":material/help:")
        problem = approval_problem(row)
        if not problem and not target:
            problem = (
                "Choose where Gaia writes tables first: Settings, Modules, Mapping, Write mapped tables to."
            )
        if problem:
            st.warning(problem, icon=":material/warning:")
        elif target:
            for w in checks.get("warnings") or []:
                st.warning(str(w), icon=":material/help:")
            text(
                f"<b>Are these the right rules for telling when two records are the same?</b> {e(_result(s))}"
            )
            later = " You can answer the unclear pairs before or after." if s["open"] else ""
            text(
                f"If you approve, Gaia writes the answer to {mono(ui._short(target))} and updates it every day. "
                f"Your own tables don't change.{later}"
            )
        if s["in_use"] is not None:
            meta("The table keeps the rules approved before until you approve these.")
        if ro:
            return
        if not s["may"]:
            meta("Someone with the owner or engineer role on all of these tables decides.")
            return
        note = st.text_input("Note (needed to reject)", key=f"mnote_{sid}")
        bar = button_row(f"match_{sid}")
        if bar.button("Approve", type="primary", key=f"mok_{sid}", disabled=bool(problem)):
            _approve(m, sid, note)
        rejected = bar.button(
            "Reject",
            key=f"mno_{sid}",
            disabled=not note.strip(),
            help="Say why in the note first. Nothing is written, and you can still change the rules later.",
        )
        if rejected and ui._guard(m.reject, "match_set", sid, note) is not None:
            ui._run().clear()
            st.rerun()
        unchecked = checks.get("plan_hash") != s["plan"].plan_hash() and m.can_run_jobs()
        if unchecked and s["plan"].rules and bar.button("Check now", key=f"mchk_{sid}", disabled=job.busy):
            _run_for(m, sid, "Check the rules")
        job_status.busy_note(job)
        return
    if s["in_use"] is not None and target:
        if row.get("written_at"):
            text(
                f"The matches are in {mono(target)}. To use them, join your tables to it on "
                f"{mono('source_key')}: records with the same {mono('match_id')} are the same."
            )
        else:
            text(f"The rules are approved. Gaia is writing the matches to {mono(target)}.")
        if row.get("written_at"):
            meta(f"Updated {e(ui._near(row['written_at']))}. {e(job_status.by_itself(m, MATCH_JOB))}")
            if m.can_create_mapping_project() and st.button(
                "Combine them into one table", type="primary", key=f"muse_{sid}", icon=":material/merge:"
            ):
                combine(row, s["plan"], target)
        if s["undelivered"]:
            n = s["undelivered"]
            meta(
                f"{n} answer{' is' if n == 1 else 's are'} not in the table yet. "
                f"{'It goes' if n == 1 else 'They go'} in with the next update."
            )
        if m.can_run_jobs() and not ro:
            if st.button("Update now", key=f"mupd_{sid}", disabled=job.busy):
                _run_for(m, sid, "Update the matches")
            job_status.busy_note(job)
    if not ro:
        ui._decided(m, "match_set", sid, row, [])


def combine(row: dict[str, Any], plan: Any, target: str) -> None:
    """Start a mapping with the matched tables and the matches as its sources (D-218)."""
    name = str(row["name"])
    sources = list(dict.fromkeys([*(x.asset for x in plan.sources), target]))
    handoff.go(
        "Mapping workbench",
        {
            "quiet": True,
            "new_project": True,
            "sources": sources,
            "name": f"One table of {name}"[:80],
            "goal": f"One row for each of the {name}, whichever system it comes from. Records with the same match_id in "
            f"{target} are the same one: join each source to it on source_key.",
        },
        ui._pages(),
    )


def _result(s: dict[str, Any]) -> str:
    """What the rules do to this company's records, in one sentence."""
    g = s["checks"].get("groups") or {}
    if not g:
        return ""
    n = int(g["across"])
    found = f"On your data they find {n:,} match{'' if n == 1 else 'es'} between systems"
    return f"{found} and leave {s['open']:,} unclear." if s["open"] else f"{found}."


# --- the rules ---------------------------------------------------------------------------------------------
def rule_words(r: Any) -> str:
    says = [f"{p.field} is {'the same' if p.how == 'exact' else 'similar'}" for p in r.parts]
    return " and ".join(says)


def _rules(m: AppModel, s: dict[str, Any], ro: bool) -> None:
    row, plan, checks, sid = s["row"], s["plan"], s["checks"], str(s["row"]["set_id"])
    counted = {str(r["rule"]): r for r in checks.get("rules") or []}
    with st.container(key="panel_match_rules"):
        title("When are two records the same?")
        if not plan.rules:
            text("No rules yet. Say below what two records have in common when they are the same.")
        for r in plan.rules:
            c = counted.get(r.label(), {})
            found = (
                f"joins {c['records']:,} records without asking anyone"
                if r.outcome == "same" and "records" in c
                else ""
            )
            if c.get("compared"):
                found += f", {c['agree'] / c['compared']:.0%} of them agree on something else too"
            word = chip("Same", "hi") if r.outcome == "same" else chip("Ask a person", "mid")
            st.markdown(
                f'<div class="panel-text">{word} when {e(rule_words(r))}'
                + (f'<div class="gaia-meta">{e(found[:1].upper() + found[1:])}.</div>' if found else "")
                + "</div>",
                unsafe_allow_html=True,
            )
        for note in checks.get("notes") or []:
            meta(e(str(note)))
        title("Which tables")
        size = {x["asset"]: x for x in checks.get("sources") or []}
        st.markdown(
            html_table(
                ["System", "Table", "Told apart by", "Records"],
                [
                    [e(x.system), mono(ui._short(x.asset)), mono(", ".join(x.key)), f"{size[x.asset]['records']:,}" if x.asset in size else ""]
                    for x in plan.sources
                ],
                right=(3,),
            ),
            unsafe_allow_html=True,
        )  # fmt: skip
        if not ro and s["may"]:
            with st.expander("Change the rules or columns", expanded=not plan.rules):
                _editor(m, row, plan, sid)


def _editor(m: AppModel, row: dict[str, Any], plan: MatchPlan, sid: str) -> None:
    key = f"me_{sid}_{row['version']}"
    new: dict[str, Any] = {"sources": [], "fields": [], "rules": []}
    st.markdown("**Columns that tell records apart, in each table**")
    options: dict[str, list[str]] = {}
    used = {x.asset for x in plan.sources}
    others = [a for a in m.match_tables() if a not in used]
    rows, below = st.container(), st.container()  # the tables they have come first, and one more below them
    more = (
        below.multiselect("Add a table", others, format_func=ui._short, key=f"{key}_more", placeholder="None")
        if others
        else []
    )
    sources: list[Any] = [*plan.sources, *(SimpleNamespace(asset=a, system="", key=[]) for a in more)]
    for i, x in enumerate(sources):
        options[x.asset] = list(dict.fromkeys([*x.key, *m.match_columns(x.asset)]))
        a, b, c = rows.columns([1.2, 2, 0.6], vertical_alignment="bottom")
        system = a.text_input(
            ui._short(x.asset), x.system, key=f"{key}_s{i}", help="What people call the system"
        )
        cols = b.multiselect("Key", options[x.asset], x.key, key=f"{key}_k{i}", max_selections=4)
        if not c.checkbox("Leave out", key=f"{key}_x{i}"):
            new["sources"].append({"asset": x.asset, "system": system, "key": cols})
    kept = {x["asset"] for x in new["sources"]}
    st.markdown("**What they have in common**")
    n_fields = len(plan.fields) + int(st.session_state.get(f"{key}_nf", 0))
    for i in range(n_fields):
        f = plan.fields[i] if i < len(plan.fields) else None
        with st.container(border=True):
            a, b = st.columns([2, 1])
            name = a.text_input("Name", f.name if f else "", key=f"{key}_fn{i}")
            kind = b.selectbox(
                "Kind", list(KINDS), list(KINDS).index(f.kind if f else "text"),
                format_func=lambda k: KINDS[k], key=f"{key}_fk{i}",
            )  # fmt: skip
            cols_by = {}
            for col, x in zip(st.columns(min(3, len(sources))) * len(sources), sources, strict=False):  # fmt: skip
                was = (f.columns.get(x.asset) if f else None) or []
                got = col.multiselect(
                    ui._short(x.asset), list(dict.fromkeys([*was, *options[x.asset]])), was,
                    key=f"{key}_fc{i}_{x.asset}", placeholder="Not in this table",
                    help="Several columns are read as one value, like a first and a last name.",
                )  # fmt: skip
                if got and x.asset in kept:
                    cols_by[x.asset] = got
        if name.strip() and cols_by:
            new["fields"].append({"name": " ".join(name.split()), "kind": kind, "columns": cols_by})
    if st.button("Add something they have in common", key=f"{key}_addf"):
        st.session_state[f"{key}_nf"] = int(st.session_state.get(f"{key}_nf", 0)) + 1
        st.rerun()
    st.markdown("**Rules**")
    conditions: dict[str, dict[str, str]] = {}
    for x in new["fields"]:
        conditions[f"{x['name']} is the same"] = {"field": x["name"], "how": "exact"}
        if x["kind"] in SIMILAR_KINDS:
            conditions[f"{x['name']} is similar"] = {"field": x["name"], "how": "similar"}
    for i in range(len(plan.rules) + 1):
        r = plan.rules[i] if i < len(plan.rules) else None
        was = [f"{p.field} is {'the same' if p.how == 'exact' else 'similar'}" for p in r.parts] if r else []
        a, b = st.columns([3, 1.2], vertical_alignment="bottom")
        picked = a.multiselect(
            f"Rule {i + 1}" if r else "Another rule", list(conditions), [w for w in was if w in conditions],
            key=f"{key}_r{i}", placeholder="Choose what has to agree", max_selections=4,
        )  # fmt: skip
        says = b.selectbox(
            "Then", [SAME_RULE, ASK_RULE], 0 if r and r.outcome == "same" else 1, key=f"{key}_ro{i}"
        )
        if picked:
            new["rules"].append(
                {"parts": [conditions[p] for p in picked], "outcome": "same" if says == SAME_RULE else "ask"}
            )
    ignore = st.text_input(
        "Words that mean there is no value",
        ", ".join(plan.ignore),
        key=f"{key}_ig",
        help="Records aren't matched on these. Add the ones your systems use.",
    )
    new["ignore"] = [w.strip() for w in ignore.split(",") if w.strip()]
    target = st.text_input(
        "Write the matches to", str(row.get("target_object") or ""), key=f"{key}_t", placeholder="catalog.schema.table"
    )  # fmt: skip
    note = st.text_input("Why the change (optional)", key=f"{key}_n")
    meta("Gaia tries the new rules on your data. Then someone approves them.")
    if st.button("Save and check", type="primary", key=f"{key}_save"):
        if any(not x["key"] for x in new["sources"]):
            st.error("Choose at least one column that tells records apart in every table.")
        elif ui._guard(m.save_match_plan, sid, new, target=target, note=note or None) is not None:
            if m.can_run_jobs():
                ui._try(lambda: m.start_job(MATCH_JOB, {"project": sid}, again=True))
            ui._run().clear()
            st.rerun()


# --- the pairs ---------------------------------------------------------------------------------------------
def _pairs(m: AppModel, s: dict[str, Any], ro: bool) -> None:
    sid = str(s["row"]["set_id"])
    kinds = {"open": f"To decide ({s['open']:,})", "joined": "Joined by the rules", "decided": f"Decided ({s['decided']:,})"}  # fmt: skip
    with st.container(key="panel_match_pairs"):
        title("Are these two records the same?")
        which = st.segmented_control(
            "Which pairs", list(kinds), default="open" if s["open"] else "joined",
            format_func=lambda k: kinds[k], key=f"mwhich_{sid}", label_visibility="collapsed",
        ) or "open"  # fmt: skip
        rows = m.match_pairs(sid, ["same", "different"] if which == "decided" else which)
        if not rows:
            meta(
                {
                    "open": "Nothing to decide.",
                    "joined": "The rules join nothing on their own yet.",
                    "decided": "Nobody has decided a pair yet.",
                }[which]
            )
            return
        total = int(s["checks"].get("unclear") or 0)
        if which == "open" and total > len(rows) + s["decided"]:
            meta(f"{total:,} pairs are unclear in all. These are the {len(rows):,} likeliest.")
        if which == "joined":
            meta(
                "The least convincing ones first. If one is wrong, say so, and Gaia keeps those records apart."
            )
        at_key = f"mat_{sid}_{which}"
        at = min(int(st.session_state.get(at_key, 0)), len(rows) - 1)
        p = rows[at] if which != "joined" else rows[::-1][at]
        _pair(m, s, p)
        if not ro and s["may"] and which != "decided":
            meta(
                "<b>Same</b> gives both one match ID. <b>Different</b> keeps them apart, whatever the rules say. "
                "Not sure? Leave it, and nothing changes."
                if which == "open"
                else "<b>Different</b> takes them apart, whatever the rules say. If they are right, do nothing."
            )
        bar, end = button_row(f"mpair_{sid}", right=True)
        pid = str(p["pair_id"])
        if not ro and s["may"]:
            if which == "decided":
                word = "the same" if p["status"] == "same" else "different"
                bar.markdown(f"{ui.md_plain(str(p['decided_by']))} said they are {word}.")
                if bar.button("Take it back", key=f"mundo_{pid}"):
                    _answer(m, pid, "open")
            else:
                if which == "open" and bar.button("Same", type="primary", key=f"msame_{pid}"):
                    _answer(m, pid, "same")
                if bar.button("Different", key=f"mdiff_{pid}"):
                    _answer(m, pid, "different")
        elif not s["may"]:
            bar.markdown(":gray[An owner or engineer of both tables decides.]")
        end.markdown(f":gray[{at + 1:,} of {len(rows):,}]")
        if len(rows) > 1 and end.button("Skip" if which == "open" else "Next", key=f"mnext_{sid}_{which}"):
            st.session_state[at_key] = (at + 1) % len(rows)
            st.rerun()


def _answer(m: AppModel, pid: str, answer: str) -> None:
    if ui._try(m.decide_match, pid, answer):
        ui._run().clear()
        st.rerun()


def _pair(m: AppModel, s: dict[str, Any], p: dict[str, Any]) -> None:
    try:
        d = m.match_pair_values(str(s["row"]["set_id"]), str(p["pair_id"]))
    except (KeyError, ValueError) as err:
        st.info(ui._err(err))
        return
    words = {r.label(): rule_words(r) for r in s["plan"].rules}
    why = words.get(str(p["reason"]), str(p["reason"]))
    text(f"{'Gaia asks because' if p['kind'] == 'ask' else 'Joined because'} {e(why)}.")
    withheld = d.get("withheld")

    def cell(f: dict[str, Any], side: str) -> str:
        return e("; ".join(f.get(side) or [])) or '<span class="gaia-meta">blank</span>'

    body = []
    if not withheld:
        body.append(["Key", mono(d["keys"][0]), mono(d["keys"][1]), ""])
    for f in d["fields"]:
        seen = [] if withheld else [cell(f, "left"), cell(f, "right")]
        said = chip(*VERDICT[f["verdict"]])
        # Two hidden values can look alike and still differ, so the table says where the difference is
        if f.get("masked") and f["verdict"] != "same" and f.get("left") and f.get("left") == f.get("right"):
            said += ' <span class="gaia-meta">The hidden parts differ</span>'
        body.append([e(f["name"]), *seen, said])
    heads = [x or ui._short(a) for x, a in zip(d["systems"], d["assets"], strict=True)]
    st.markdown(html_table(["", *([] if withheld else heads), "They are"], body), unsafe_allow_html=True)
    if withheld:
        meta(e(str(withheld)))
    if d.get("unsure"):
        _unsure(m, str(p["pair_id"]), d["unsure"])


def _unsure(m: AppModel, pid: str, columns: list[dict[str, Any]]) -> None:
    """Values hidden only because nobody has said whether the column is personal: a person can settle that."""
    st.info(
        "Some values are hidden because Gaia can't tell whether these columns hold personal data. If one doesn't, "
        "approve its meaning with personal data set to none, and its values show here.",
        icon=":material/visibility_off:",
    )
    if m.read_only():
        return
    with st.container(horizontal=True, key=f"unsure_{pid}"):
        for c in columns:
            if c["meaning_id"] and st.button(f"Review {c['column']}", key=f"unsure_{pid}_{c['column']}"):
                ui._open_item("column_meaning", str(c["meaning_id"]))
