"""Match records (D-211): the same thing recorded in different systems. What Gaia suggests, the rules people
approve, and the pairs only a person can decide."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import time
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import streamlit as st

from gaia.domain.evidence import canonical_time
from gaia.domain.matching import (
    SIMILAR_KINDS,
    WHO,
    MatchPlan,
    advice,
    approval_problem,
    doubt_question,
    lean,
    one_of,
)
from gaia.domain.scrub import scrub_error
from gaia.services.matching.check import EXAMPLES
from gaia.services.matching.draft import FAILED, LATER, to_combine
from gaia.services.matching.show import own_number
from gaia.ui import desk, handoff, job_status, need
from gaia.ui import screens as ui
from gaia.ui.browse import _draw_foot, _page_foot, chip, html_table, mono, panel_head
from gaia.ui.layout import button_row
from gaia.ui.model import DONE, MATCH_JOB, WAITING, AppModel, Step
from gaia.ui.steps import job_panel, lines, meta, nothing, runs_when, text, title

log = logging.getLogger(__name__)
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
    "near": ("Nearly the same", "mid"),
    "missing": ("Can't compare", ""),
}
SAME_RULE, ASK_RULE = "Match them", "Ask a person"
YES, NO, UNSURE = "yes", "no", "unsure"  # what a person can say about a rule the data can't confirm


def page() -> None:
    m = ui._model()
    seen = m.matches()
    by = {str(s["row"]["set_id"]): s for s in seen["sets"]}
    goal = ui._from_goal("Match records")
    if goal["_fresh"]:
        show(goal.get("match_set"), goal.get("match_step"))
    current = str(st.session_state.get("match_set") or "")
    if current in by:
        s = by[current]
        head = ui._header(f"Match {s['row']['name']}", _purpose(s), leaf=_title(s["row"]["name"]))
        if len(by) > 1:
            head.selectbox(
                "Records",
                list(by),
                index=list(by).index(current),
                format_func=lambda x: f"{_title(by[x]['row']['name'])}: {_state(by[x])[0].lower()}",
                key=f"match_pick_{current}",
                on_change=lambda: _pick(by, f"match_pick_{current}"),
                label_visibility="collapsed",
                width=260,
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
        text(_purpose(s))
        _detail(m, s)


# --- the list ----------------------------------------------------------------------------------------------
def _state(s: dict[str, Any]) -> tuple[str, str]:
    row = s["row"]
    if _write_error(s):
        return "Couldn't update", "lo"
    if row["status"] in WAITING:
        return "Rules to review", "mid"
    if row["status"] in DONE:
        return ("In use", "hi") if row.get("written_at") else ("Being written", "mid")
    return ui.ITEM_STATUS.get(str(row["status"]), str(row["status"])), ""


def _said(s: dict[str, Any]) -> str:
    if s["off"]:
        return "These rules aren't used"
    g = s["checks"].get("groups") or {}
    if not g:
        return "Gaia is still counting."
    return f"{g['across']:,} are in more than one system"


def _sets(m: AppModel, sets: list[dict[str, Any]], *, elsewhere: bool = False) -> None:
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
            kept = row["status"] in WAITING and s["in_use"] is not None
            ask = f"<br>{s['open']:,} to answer" if s["open"] else ""
            if ask and s["unclear"] > s["open"]:
                ask += f", the likeliest of {s['unclear']:,} unclear pairs"
            with st.container(key=f"pick_match_{sid}"):
                st.markdown(
                    f'<div class="rowk"><b>{e(_title(row["name"]))}</b>'
                    f"<span>{e(', '.join(dict.fromkeys(x.system or ui._short(x.asset) for x in s['plan'].sources)))}</span>"
                    f"<span>{_said(s)}{ask}</span><span>{chip(*_state(s))}{'<br>The approved rules stay in use' if kept else ''}</span></div>",
                    unsafe_allow_html=True,
                )
                if st.button(f"Open {row['name']}", key=f"match_{sid}"):
                    st.session_state["match_set"] = sid
                    _go(sid, None)
                    if elsewhere:
                        ui._open_step("Match records")
                    st.rerun()


def waiting(m: AppModel, rows: list[dict[str, Any]]) -> None:
    """To review's tab for them: the same list as on this page, with only the ones that wait."""
    ids = {str(r["item_id"]) for r in rows}
    _sets(m, [s for s in m.matches()["sets"] if str(s["row"]["set_id"]) in ids], elsewhere=True)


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
                f"**{ui.md_plain(_title(t['name']))}** · {ui.md_plain(t['reason'] or '')}  \n:gray[{ui.md_plain(tables)}]"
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
        if need.button(
            "Draft rules",
            key="madd_go",
            needs=name.strip() and len(picked) > 1,
            say="Say what it is and pick at least two tables.",
        ):
            tid = ui._guard(m.add_match, name, about, picked)
            if tid is not None:
                _run_for(m, tid, f"Draft rules for {name.strip()}")


def _run_for(m: AppModel, target: str, label: str) -> None:
    run = ui._guard(lambda: (m.start_job(MATCH_JOB, {"project": target}, again=True),))
    if run is not None:
        job_status.started(run[0], label)


# --- one set of rules, one step at a time (D-219) ----------------------------------------------------------
def show(sid: str | None, step: int | None = None) -> None:
    """What the page opens on, for a button somewhere else: one match at a step, or the list."""
    if not sid:
        st.session_state.pop("match_set", None)
        return
    st.session_state["match_set"] = str(sid)
    _go(str(sid), step)


def _pick(by: dict[str, Any], key: str) -> None:
    """Open the picked match. The labels say where each one stands, and the browser sends the label: after a
    decision the old one names nothing, and the page stays where it is."""
    if (sid := st.session_state.get(key)) in by:
        show(sid)


def _go(sid: str, step: int | None) -> None:
    """Open one step, or with None the first that still needs someone."""
    if step is None:
        st.session_state.pop(f"wizard_match_{sid}", None)
    else:
        st.session_state[f"wizard_match_{sid}"] = step


def _purpose(s: dict[str, Any]) -> str:
    """Why this page exists, for someone who has never seen it."""
    systems = list(dict.fromkeys(x.system or ui._short(x.asset) for x in s["plan"].sources))
    named = " and ".join([", ".join(systems[:-1]), systems[-1]]) if len(systems) > 1 else "".join(systems)
    keep = (
        f"{named} each keep their own records"
        if len(systems) > 1
        else f"{named or 'Your tables'} can hold several records"
    )
    return e(
        f"{keep} of {s['row']['name']}. Gaia finds the ones that are the same, so reports and AI agents count each one once."
    )


def _brief(issue: str, ask: str) -> None:
    """What is wrong, and what this person is asked to do about it (HTML)."""
    st.markdown(
        f'<div class="match-brief"><div><span>The issue</span><p>{issue}</p></div>'
        f"<div><span>What you decide</span><p>{ask}</p></div></div>",
        unsafe_allow_html=True,
    )


def _steps(s: dict[str, Any]) -> list[Step]:
    row, waiting, may = s["row"], s["row"]["status"] in WAITING, s["may"]
    counted = bool(s["checks"].get("groups"))
    if not s["plan"].rules:
        rules = "No rules yet"
    elif not waiting:
        rules = ui.ITEM_STATUS.get(str(row["status"]), str(row["status"]))
        rules = "Approved" if row["status"] in DONE else rules
    elif s["checks"].get("plan_hash") != s["plan"].plan_hash():
        rules = "Gaia checks them first"
    elif approval_problem(row):
        rules = "Need a change"
    else:
        rules = "Waiting for you" if may else "Waiting for an owner or engineer"
    # found when the rules were counted, and not in the list: the rules of a change that was rejected replaced them
    again = not s["open"] and int(s["checks"].get("unclear") or 0) > s["decided"]
    again = again and not s.get("off")
    pairs = f"{s['open']:,} to answer" if s["open"] else "Nothing to answer" if counted else "None yet"
    pairs = "Gaia reads them again" if again else pairs
    written = (s["in_use"] or {}).get("written_at")  # changed rules that wait don't take the table away
    if s["in_use"] is None:
        use = "After the rules are approved"
    elif _write_error(s):
        use = "Couldn't be updated" if written else "Couldn't be written"
    else:
        use = f"Updated {ui._near(written)}" if written else "Gaia is writing the table"
    approved = row["status"] in DONE
    return [
        Step("rules", "Approve the rules", approved, rules),
        Step("pairs", "Answer unclear pairs", approved and not s["open"] and not again, pairs),
        Step("use", "Use the matches", bool(written) and not _write_error(s), use),
    ]


def _write_error(s: dict[str, Any]) -> str:
    """Why the last write failed. It is kept with the rules the table is built from, not with a change that waits."""
    return str((s["in_use"] or {}).get("publish_error") or "")


def _detail(m: AppModel, s: dict[str, Any]) -> None:
    ro = m.read_only()
    sid = str(s["row"]["set_id"])
    if err := _write_error(s):
        kept = (s["in_use"] or {}).get("written_at")
        said = "couldn't update the table, so it stays as it was" if kept else "couldn't write the table"
        st.error(f"Gaia {said}: {ui._err(err)}", icon=":material/error:")
    if s["news"]:
        st.info(str(s["news"]), icon=":material/table_view:")
    if not s["may"]:  # nothing on this page waits for this person, so it opens on what there is to see
        st.session_state.setdefault(f"wizard_match_{sid}", 2 if s["in_use"] is not None else 0)
    ui._wizard(
        f"match_{sid}",
        _steps(s),
        {
            "rules": lambda: _step_rules(m, s, ro),
            "pairs": lambda: _step_pairs(m, s, ro),
            "use": lambda: _step_use(m, s, ro),
        },
        open_=frozenset({"rules", "pairs", "use"}),
        moves=False,
    )
    job_status.watch(m, {MATCH_JOB: {"project": sid}})


def _refresh() -> None:
    ui._run().clear()
    st.rerun()


def _count(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


# --- step 1: the rules -------------------------------------------------------------------------------------
def _doubts(s: dict[str, Any]) -> list[tuple[int, Any, bool]]:
    """The rules Gaia asks about because the data can't confirm them: (its place, the rule, whether the records it
    finds differ in most other things). One answer settles all of a rule's pairs."""
    asked = str(s["row"].get("question_for_owner") or "")
    return [
        (i, r, off)
        for i, r in enumerate(s["plan"].rules)
        for off in (False, True)
        if r.outcome == "ask" and doubt_question(r.label(), off) in asked
    ]


def _settle(m: AppModel, s: dict[str, Any], said: dict[int, str]) -> None:
    """Change the rules by what a person said about them. Gaia counts them again before anyone approves."""
    sid, plan = str(s["row"]["set_id"]), s["plan"]
    rules = [
        r.model_copy(update={"outcome": "same"}) if said.get(i) == YES else r
        for i, r in enumerate(plan.rules)
        if said.get(i) != NO
    ]
    if not rules:
        what = " and ".join(rule_words(plan.rules[i]) for i in said)
        if ui._guard(m.reject, "match_set", sid, f"It isn't the same {_one(s)} just because {what}.") is None:
            return
        st.toast("Saved. Gaia matches nothing for these records.", icon=":material/check:")
        _refresh()
    new = plan.model_copy(update={"rules": rules})
    _save_and_check(m, sid, new, "Answered what Gaia asked about the rules")


def _ask_doubts(m: AppModel, s: dict[str, Any], doubts: list[tuple[int, Any, bool]]) -> bool:
    """One question for each rule the data can't confirm, and one button. True when the rest of the page may offer
    the usual approval instead, because every answer is "not sure" and so nothing changes."""
    sid, said = str(s["row"]["set_id"]), {}
    for i, r, off in doubts:
        total = int(s["checks"].get("unclear") or 0)
        alone = sum(x.outcome == "ask" for x in s["plan"].rules) == 1
        each = f"each of the {total:,} pairs" if alone and total > 1 else "each pair"
        words = {
            YES: "Yes, always. Gaia matches them all.",
            NO: "No. Gaia doesn't use this rule.",
            UNSURE: f"Not sure, or not always. A person answers {each}, one at a time.",
        }
        if off:  # they differ in most other things, so a yes would be stopped by the check
            del words[YES]
        answer, because = advice(s["plan"], r, s["checks"], off, s["decided"])
        text(
            f"Gaia recommends: <b>{'Yes, always' if answer == YES else 'the last answer, pair by pair'}</b>, because {e(because)}."
        )
        said[i] = st.radio(
            ui.md_plain(f"If {rule_words(r)}, is it always the same {_one(s)}?"), list(words), index=None,
            format_func=words.__getitem__, key=f"mdoubt_{sid}_{s['row']['version']}_{i}",
        )  # fmt: skip
        if (
            alone and total > 1 and (n := len(s["plan"].sources)) > 2
        ):  # or it reads like a count of the things
            meta(
                f"A pair is two records from different tables. One {e(_one(s))} that is in all {n} tables makes "
                f"{n * (n - 1) // 2} pairs, so there are more pairs than {e(_name(s))}."
            )
    if all(x == UNSURE for x in said.values()):
        return True
    bar = button_row(f"mdoubts_{sid}")
    if bar.button("Save my answer", type="primary", key=f"msaid_{sid}", disabled=not all(said.values())):
        _settle(m, s, {i: str(x) for i, x in said.items()})
    _change_button(bar, sid)
    return False


def _name(s: dict[str, Any]) -> str:
    """What the set matches, as inside a sentence: "members"."""
    name = str(s["row"]["name"])
    return name[:1].lower() + name[1:] if name[1:] == name[1:].lower() else name


def _title(name: Any) -> str:
    """A name at the start of a line: "store locations" -> "Store locations"."""
    text = str(name)
    return text[:1].upper() + text[1:] if text.split(" ")[0].islower() else text


def _one(s: dict[str, Any]) -> str:
    return one_of(str(s["row"]["name"]))


def spoken(field: str) -> str:
    """What Gaia compares, in words: ``customer_name`` is how its code spells it."""
    return field.replace("_", " ")


def rule_words(r: Any) -> str:
    says = [f"{spoken(p.field)} is {'the same' if p.how == 'exact' else 'similar'}" for p in r.parts]
    return " and ".join(says)


def _result(s: dict[str, Any], *, asking: bool = False) -> None:
    """What the rules do to this company's records. Everything is counted in records, so it adds up."""
    checks = s["checks"]
    g, sources = checks.get("groups") or {}, checks.get("sources") or []
    if not g:
        return
    n, matched = sum(int(x["records"]) for x in sources), int(g.get("records_across") or 0)
    if asking and not matched:  # what they do depends on the answer
        return
    st.markdown('<div class="match-sum">What they do on your data</div>', unsafe_allow_html=True)
    if not asking and (change := _against_today(s)):
        text(change)
    lines(
        [
            (f"Records in {'this table' if len(sources) == 1 else f'these {len(sources):,} tables'}", n),
            ("Match a record in another table", matched),
            ("Match nothing in another table", max(0, n - matched)),
        ]
    )
    # a row without an ID is no record, so the counts above leave it out without a word (D-243)
    for x in sources:
        if gone := int(x.get("blank") or 0):
            key = next((", ".join(k.key) for k in s["plan"].sources if k.asset == x["asset"]), "")
            text(
                f"<b>{_count(gone, 'row')}</b> of {int(x['rows']):,} in {e(ui._short(x['asset']))} "
                f"{'has' if gone == 1 else 'have'} no {e(key or 'ID')}, so the matches leave "
                f"{'it' if gone == 1 else 'them'} out. Under <b>Change the rules</b> you can choose another ID column."
            )
        if (same := int(x.get("shared") or 0)) > int(x["rows"]) // 2:
            key = next((", ".join(k.key) for k in s["plan"].sources if k.asset == x["asset"]), "")
            text(
                f"<b>{same:,}</b> of the {int(x['rows']):,} rows in {e(ui._short(x['asset']))} have the same {e(key)} "
                "as another row, so Gaia counts them as one record. If that's wrong, choose another ID column under "
                "<b>Change the rules</b>."
            )
    if s["open"] and not asking:
        one = s["open"] == 1
        text(
            f"Gaia isn't sure about <b>{_count(s['open'], 'more pair')}</b> of records. "
            f"Someone answers {'it' if one else 'them'} in step 2."
        )


def _doubtful(s: dict[str, Any]) -> list[int]:
    """The rules that match by themselves although the other details of many of their pairs differ. The advice at the
    top and the one under each rule both come from here."""
    counted = {str(r["rule"]): r for r in s["checks"].get("rules") or []}
    out = []
    for i, r in enumerate(s["plan"].rules):
        c = counted.get(r.label(), {})
        off = int(c.get("compared") or 0) - int(c.get("agree") or 0)
        if r.outcome == "same" and off > int(c.get("set_aside") or 0) and off > MUCH * int(c["compared"]):
            out.append(i)
    return out


def _with_a_person(s: dict[str, Any]) -> MatchPlan:
    """These rules, with a person answering the pairs of each doubtful one."""
    asks = _doubtful(s)
    rules = [
        r.model_copy(update={"outcome": "ask"}) if i in asks else r for i, r in enumerate(s["plan"].rules)
    ]
    return s["plan"].model_copy(update={"rules": rules})


def _in_use_plan(s: dict[str, Any]) -> MatchPlan | None:
    """The rules the table is built from while other ones wait, else None."""
    if s.get("in_use") is None or s["row"]["status"] not in WAITING:
        return None
    return MatchPlan.model_validate(_loads(s["in_use"].get("plan_json")))


def _nothing_new(s: dict[str, Any]) -> str:
    """Why Gaia recommends rejecting a change to rules in use: it changes nothing, or what is sound about it is
    what the table does already. Empty when neither is so."""
    now = _in_use_plan(s)
    if now is None or not s["plan"].rules:
        return ""
    same_table = str(s["row"].get("target_object") or "") == str(s["in_use"].get("target_object") or "")
    if same_table and now.plan_hash() == s["plan"].plan_hash():
        return "These are the rules that are in use already."
    if same_table and _doubtful(s) and now.plan_hash() == _with_a_person(s).plan_hash():
        return "The rules in use already ask a person about the doubtful pairs."
    return ""


def _against_today(s: dict[str, Any]) -> str:
    """What the waiting rules change about the table people use now (HTML)."""
    now, was = s["checks"].get("groups") or {}, s.get("written") or {}
    if _in_use_plan(s) is None or "records_across" not in was or "records_across" not in now:
        return ""

    def said(g: dict[str, Any]) -> str:
        n, things = int(g["records_across"]), int(g.get("across") or 0)
        return (
            f"<b>{_count(n, 'record')}</b> matched into {things:,} {e(_one(s) if things == 1 else _name(s))}"
        )

    more = int(now["records_across"]) - int(was["records_across"])
    change = f"{abs(more):,} {'more' if more > 0 else 'fewer'}" if more else "the same number"
    big = int(now.get("largest") or 0)
    most = f" The largest one holds {big:,} records." if big > max(2, int(was.get("largest") or 0)) else ""
    return f"The table has {said(was)} now. With these rules it would have {said(now)}: {change}.{most}"


MUCH = 0.1  # of the pairs a rule joins: with more of them differing in everything else, it isn't always true


def _matches_nothing(s: dict[str, Any]) -> str:
    """Why Gaia recommends rejecting its own draft: the rules join nothing, and a person would have to go through
    pairs that say little. Empty when they are worth approving."""
    checks = s["checks"]
    if (
        not str(s["row"].get("proposed_by") or "").startswith("ai:")
        or s["row"]["status"] not in WAITING
        or not checks.get("groups")
        or checks["groups"].get("across")
        or _doubts(s)
    ):
        return ""
    asks = int(checks.get("unclear") or 0)
    if 0 < asks <= FEW_PAIRS:
        return ""  # that many a person can answer
    return "These rules match nothing by themselves" + (
        f", and a person would have to answer {asks:,} pairs one by one." if asks else "."
    )


FEW_PAIRS = 50


def _others(s: dict[str, Any], rule: Any) -> str:
    """What says who a record is besides this rule, in brackets: " (customer name, email)"."""
    used = {p.field for p in rule.parts}
    names = [spoken(f.name) for f in s["plan"].fields if f.name not in used and f.kind != "id"]
    return f" ({', '.join(e(n) for n in names[:4])})" if names else ""


def _rule_lines(s: dict[str, Any], asked: Sequence[str] = ()) -> None:
    counted = {str(r["rule"]): r for r in s["checks"].get("rules") or []}
    doubtful = _doubtful(s)
    for i, r in enumerate(s["plan"].rules):
        c = counted.get(r.label(), {})
        found = ""
        if r.label() in asked:
            does, tone = "Gaia asks you above", "mid"
        elif r.outcome == "same":
            does, tone = "Gaia matches them", "hi"
        else:
            does, tone = "Gaia asks a person in step 2", "mid"
        if r.outcome == "same" and "records" in c:
            found = f"{_count(int(c['records']), 'record')} {'matches' if int(c['records']) == 1 else 'match'} this way."
            if (n := int(c.get("compared") or 0)) and c.get("sure", True):
                ok = int(c["agree"])
                of = "it" if n == 1 else "all of them" if ok == n else f"{ok:,} of them"
                if ok:
                    found += f" Gaia could check {_count(n, 'pair')} against other details, and {of} {'agrees' if n == 1 else 'agree'} there too."
            apart, off = int(c.get("set_aside") or 0), int(c.get("compared") or 0) - int(c.get("agree") or 0)
            if apart:
                found += (
                    f" Also, {_count(apart, 'pair')} {'agrees' if apart == 1 else 'agree'} on this, but not on what says who they are{_others(s, r)}. Gaia "
                    f"keeps {'it' if apart == 1 else 'them'} apart until a person answers in step 2."
                )
            if i in doubtful:
                found += (
                    f" In {off - apart:,} of the {int(c['compared']):,} pairs Gaia checked, the other details differ. Gaia "
                    f"recommends <b>{ASK_RULE}</b> for this rule."
                )
        st.markdown(
            f'<div class="panel-text"><b>If {e(rule_words(r))}</b>, {chip(does, tone)}'
            + (f'<div class="gaia-meta">{found}</div>' if found else "")
            + "</div>",
            unsafe_allow_html=True,
        )


def _step_rules(m: AppModel, s: dict[str, Any], ro: bool) -> None:
    row, plan, checks, sid = s["row"], s["plan"], s["checks"], str(s["row"]["set_id"])
    waiting = row["status"] in WAITING
    decides = waiting and not ro and s["may"]
    problem = approval_problem(row) if waiting else None
    target = str(row.get("target_object") or "")
    if waiting and not problem and not target:
        problem = "Choose where Gaia writes tables first: Settings, Modules, Mapping, Write mapped tables to."
    unchecked = checks.get("plan_hash") != plan.plan_hash()
    doubts = _doubts(s) if decides and not problem and not unchecked else []
    with st.container(key="panel_match_rules"):
        if decides:
            _ask_about_rules(m, s, row, problem, unchecked)
        else:
            title("How Gaia tells that two records are the same" if plan.rules else "There are no rules yet")
        settled = not doubts or _ask_doubts(
            m, s, doubts
        )  # the question first: the numbers below depend on it
        if doubts and settled:
            _decide_rules(m, sid, problem, unchecked, s["in_use"] is not None)
        if plan.rules:
            _rule_lines(s, [r.label() for _, r, _ in doubts])
            _result(s, asking=bool(doubts))
        if waiting and plan.rules and not problem:
            after = (
                f"After approval, Gaia writes the matches to a new table, {mono(ui._short(target))}, and keeps it up to date."
                if s["in_use"] is None
                else "Until these are approved, the table of matches keeps using the rules approved before."
            )
            text(f"{after} Your own tables never change. You can change the rules or stop using them later.")
        if decides and plan.rules and not doubts:
            why = "" if problem or unchecked else _matches_nothing(s) or _nothing_new(s)
            ask = None if problem or unchecked or why or not _doubtful(s) else _with_a_person(s)
            _decide_rules(m, sid, problem, unchecked, s["in_use"] is not None, why, ask)
        elif waiting and not ro and not s["may"]:
            meta("Someone with the owner or engineer role on all of these tables decides.")
        elif not waiting and not ro and row["status"] not in DONE:
            ui._decided(m, "match_set", sid, row, [])
        elif not waiting and row.get("reviewer"):
            did = {"rejected": "Rejected", "retired": "Retired"}.get(str(row["status"]), "Approved")
            meta(f"{did} by {e(str(row['reviewer']))}, {e(ui._near(row.get('reviewed_at')))}.")
        if not waiting and not ro and s["may"]:
            _change_button(st, sid)
    if not ro and s["may"]:
        must = not plan.rules or (decides and problem and not unchecked)  # nothing else to do here
        if must or st.session_state.get(f"medit_{sid}"):
            with st.container(key="panel_match_editor"):
                title("Change the rules" if plan.rules else "Write the rules")
                _editor(m, row, plan, sid)
    if plan.rules and waiting and not problem:
        _example(m, s, sid, doubts[0][1].label() if doubts else "")
    if plan.rules and not unchecked and checks.get("groups") and not s.get("off"):
        _every_group(m, s, sid)
    _about(m, s, sid)
    if not ro and s["may"] and row["status"] in DONE:
        with st.container(key=f"fold_mstop_{sid}"), st.expander("Stop using these rules"):
            ui._retire(m, "match_set", sid, row)


def _ask_about_rules(
    m: AppModel, s: dict[str, Any], row: dict[str, Any], problem: str | None, unchecked: bool
) -> None:
    """What is wrong and what this person decides, for each reason the rules can be waiting."""
    doubts = " ".join(str(w) for w in s["checks"].get("warnings") or [])
    by = str(row.get("proposed_by") or "")
    by_person = by.removeprefix("user:") if by.startswith("user:") else ""
    if not s["plan"].rules:
        title("When are two records the same?")
        _brief(
            "Gaia has no rules for these records, so it can't match them.",
            "What two records have in common when they are the same thing. Fill it in below, then press <b>Save and check</b>.",
        )
    elif unchecked:
        busy = job_status.state(m, MATCH_JOB, {"project": str(row["set_id"])}).busy
        title("Gaia is checking these rules" if busy else "These rules aren't checked yet")
        now = (
            "Nothing now."
            if busy
            else (
                "Nothing yet. Press <b>Check the rules now</b>."
                if m.can_run_jobs()
                else "Nothing yet. Gaia checks them by itself."
            )
        )
        _brief(
            "Gaia is trying the rules on your data, to see what they match."
            if busy
            else "Gaia hasn't tried these rules on your data, so nobody can tell what they would match.",
            f"{now} It takes a few minutes. Then you can approve them"
            + (", and this page changes by itself." if busy else "."),
        )
    elif problem:
        title("These rules need a change")
        _brief(
            e(problem),
            "What to change in the form below. "
            + (
                f"The simplest way: under <b>Rules</b>, choose <b>{ASK_RULE}</b> for that rule. "
                if "Let a person decide" in problem
                else ""
            )
            + "Then press <b>Save and check</b> at the end of the form. They can't be approved as they are.",
        )
    elif asked := _doubts(s):
        title("What makes two records the same?")
        rest = str(row.get("question_for_owner") or "")
        for _, r, off in asked:
            rest = rest.replace(doubt_question(r.label(), off), "")
        found = " ".join(
            f"Some records are the same in <b>{e(', '.join(spoken(p.field) for p in r.parts))}</b>, "
            + (
                "but differ in most other things."
                if off
                else "but nothing else in your tables confirms the match."
            )
            for _, r, off in asked
        )
        _brief(
            f"{found} Gaia can't tell whether they are the same {e(_one(s))}. {e(rest.strip())}",
            f"Answer the question{'' if len(asked) == 1 else 's'} below. Your answer counts for every pair at once, now "
            "and when new records arrive.",
        )
    elif why := _matches_nothing(s):
        title("Gaia recommends rejecting these rules")
        _brief(
            e(why) + " The rows of these tables may be events, such as sales or visits, and not a list of "
            f"{e(_name(s))}.",
            "Press <b>Reject</b> to stop asking about them. If you know what makes two of these records the same, change "
            "the rules instead.",
        )
        return
    elif why := _nothing_new(s):
        title("Gaia recommends rejecting these rules")
        _brief(
            e(why),
            "Press <b>Reject</b> to keep the rules in use as they are. To change something, press <b>Change the rules</b>.",
        )
        return
    elif by_person and doubts:
        title("Are these the right rules?")
        _brief(
            f"{'You said' if by_person == m.actor.name else e(by_person) + ' says'} that records that meet these "
            f"rules are the same {e(_one(s))}. Nothing else in your tables confirms it.",
            "Do the numbers and the example below look right? If yes, approve. If no, or if you aren't sure, change the "
            "rules or reject them.",
        )
    elif row.get("question_for_owner") or doubts:
        title("Are these the right rules?")
        _brief(
            e(doubts) or "Gaia can't confirm these rules from your data alone.",
            f"{e(str(row.get('question_for_owner') or 'Are records that meet these rules really the same ' + _one(s) + '?'))} "
            "If yes, approve. If no, or if you aren't sure, change the rules or reject them.",
        )
    else:
        title("Are these the right rules?")
        start = (
            f"{'You' if by_person == m.actor.name else e(by_person)} last changed the rules below."
            if by_person
            else f"Your systems don't say which of these records are the same {e(_one(s))}, so Gaia suggests the rules below."
        )
        _brief(
            f"{start} If they are wrong, different things would be counted as one.",
            f"Do records that meet these rules always mean the same {e(_one(s))}? If yes, approve the rules. If no, or if you "
            "aren't sure, change or reject them.",
        )
    if s["plan"].rules and not unchecked and not problem and not _doubts(s):
        _recommend_rules(s)


def _recommend_rules(s: dict[str, Any]) -> None:
    """What Gaia would do with rules nothing speaks against, and the counts behind it."""
    same = [r for r in s["checks"].get("rules") or [] if r.get("outcome") == "same"]
    seen, ok = (sum(int(r.get(k) or 0) for r in same) for k in ("compared", "agree"))
    if some := _doubtful(s):
        which = " and ".join(f"<b>{e(rule_words(s['plan'].rules[i]))}</b>" for i in some)
        text(
            f"Gaia recommends: <b>{ASK_FIRST}</b>. Where {which}, the other details of many pairs differ, so "
            "different things could be counted as one. The button changes the rules, Gaia counts again, and then you "
            "approve them."
        )
        return
    if s["checks"].get("warnings"):
        if not str(s["row"].get("proposed_by") or "").startswith("user:"):
            text(
                "Gaia recommends: <b>Change the rules</b> so that a person answers these pairs, because nothing else "
                "in your tables confirms them."
            )
            return
        because = "someone who knows the data said so, and nothing in the tables speaks against it"
    elif seen:
        because = f"in {ok:,} of the {seen:,} pairs it could check, other details agree too"
    elif same:
        because = "the values they compare are hardly ever the same by chance"
    else:
        because = "they match nothing by themselves. A person answers each pair they find"
    text(f"Gaia recommends: <b>Approve the rules</b>, because {e(because)}.")


def _change_button(where: Any, sid: str) -> None:
    """Opens the form under the rules, and closes it again."""
    key = f"medit_{sid}"
    if where.button("Close the form" if st.session_state.get(key) else "Change the rules", key=f"mchg_{sid}"):
        st.session_state[key] = not st.session_state.get(key)
        st.rerun()


ASK_FIRST = "Let a person answer the doubtful pairs"


def _save_and_check(m: AppModel, sid: str, plan: MatchPlan, note: str) -> None:
    if ui._guard(m.save_match_plan, sid, plan.model_dump(), note=note) is None:
        return
    if m.can_run_jobs():
        ui._try(lambda: m.start_job(MATCH_JOB, {"project": sid}, again=True))
    st.toast("Saved. Gaia counts what this matches, then you can approve it.", icon=":material/check:")
    _go(sid, 0)
    _refresh()


def _decide_rules(
    m: AppModel,
    sid: str,
    problem: str | None,
    unchecked: bool,
    in_use: bool,
    against: str = "",
    careful: MatchPlan | None = None,
) -> None:
    """``against``: why Gaia recommends rejecting them, which then needs no reason typed. ``careful``: the same rules
    with a person answering the doubtful pairs, when that is what Gaia recommends."""
    job = job_status.state(m, MATCH_JOB, {"project": sid})
    bar = button_row(f"match_{sid}")
    if (
        unchecked
        and m.can_run_jobs()
        and not job.busy
        and bar.button("Check the rules now", type="primary", key=f"mchk_{sid}")
    ):
        _run_for(m, sid, "Check the rules")
    if careful is not None and bar.button(ASK_FIRST, type="primary", key=f"mask_{sid}"):
        _save_and_check(m, sid, careful, "A person answers the doubtful pairs")
    if (
        not unchecked
        and not problem
        and bar.button(
            "Approve the rules",
            type="secondary" if against or careful is not None else "primary",
            key=f"mok_{sid}",
        )
    ):
        if ui._guard(m.approve, "match_set", sid, note=None) is None:
            return
        if m.can_run_jobs():  # the job starts by itself anyway; this only makes it sooner
            ui._try(lambda: m.start_job(MATCH_JOB, {"project": sid}, again=True))
        _go(sid, None)
        st.session_state.pop(f"medit_{sid}", None)
        st.toast("Rules approved. Gaia is writing the matches.", icon=":material/check:")
        _refresh()
    if unchecked or not problem:  # with a problem the form is open already
        _change_button(bar, sid)
    with bar.popover("Reject", type="primary" if against else "secondary"):
        note = st.text_input("What is wrong with them?", against, key=f"mnote_{sid}")
        kept = "The table keeps the rules approved before." if in_use else "Nothing is matched."
        meta(f"{kept} You can still change the rules later.")
        if (
            need.button("Reject the rules", key=f"mno_{sid}", needs=note)
            and ui._guard(m.reject, "match_set", sid, note) is not None
        ):
            st.session_state.pop(f"medit_{sid}", None)
            if in_use and m.can_run_jobs():  # the pairs of the rejected rules gave way to nothing yet
                ui._try(lambda: m.start_job(MATCH_JOB, {"project": sid}, again=True))
            st.toast(f"The rules are rejected. {kept}", icon=":material/check:")
            _refresh()
    if unchecked and job.busy:
        meta('<span class="cc-spin"></span> You can leave this page. Gaia keeps going.')
    else:
        job_status.busy_note(job)


def _example(m: AppModel, s: dict[str, Any], sid: str, asked: str = "") -> None:
    """Records the rules would join, least convincing first: what an approval really does. ``asked``: the rule Gaia
    asks about, whose pairs are what a yes would join."""
    if asked:
        rows = [p for p in m.match_pairs(sid, "open") if p["reason"] == asked]
    else:
        rows = m.match_pairs(sid, "joined")[::-1]
    if not rows:
        return
    at = int(st.session_state.get(f"mex_{sid}", 0)) % len(rows)
    with st.container(key="panel_match_example"):
        title(
            "Example: two records the question is about"
            if asked
            else "Example: two records these rules match"
        )
        meta(
            f"Example {at + 1:,} of {len(rows):,}. "
            + (
                "Your answer above counts for all of them."
                if asked
                else "It only shows what the rules do. There is nothing to answer here."
            )
        )
        hidden = _pair(m, s, rows[at], ask=False, show=0)
        if len(rows) > 1:
            bar = button_row(f"mex_{sid}")
            for label, by in (("Previous example", -1), ("Next example", 1)):
                if bar.button(label, key=f"mexn_{sid}_{by}"):
                    st.session_state[f"mex_{sid}"] = (at + by) % len(rows)
                    st.rerun()
        if hidden:
            _unsure(s, str(rows[at]["pair_id"]), hidden, 0)


GROUPS = 20  # on one page


def _every_group(m: AppModel, s: dict[str, Any], sid: str) -> None:
    """All records that become one with others, not only examples: what an approval joins is seen before it is."""
    ss, at = st.session_state, f"mgr_{sid}"
    answers = sorted((str(p["pair_id"]), str(p["status"])) for p in m.match_pairs(sid, ["same", "different"]))
    of = hashlib.md5(repr((s["row"]["version"], answers)).encode(), usedforsecurity=False).hexdigest()[:10]
    if (ss.get(at) or ("",))[0] != of:
        ss[at] = (of, None)  # other rules or answers make other groups
    skip = ss[at][1]

    def look(to: int) -> None:
        ss[at] = (of, to)

    with st.container(key="panel_match_groups"):
        title("Every group of records that becomes one")
        if skip is None:
            meta(
                "See each record that these rules and people's answers join, before anything is written. Looking changes "
                "nothing."
            )
            st.button("Show every group", key=f"mgro_{sid}", on_click=look, args=(0,))
            return
        work = f"match_groups_{sid}_{of}_{skip}"
        w = desk.get(m, work)
        if w is None or (w.error is not None and w.seen and time.time() - (w.ended or 0) > desk.SAID):
            says = "Gaia is putting the groups together…"
            desk.start(m, work, says, lambda _: m.match_groups(sid, GROUPS, skip))
            w = desk.get(m, work)
        if w is None or w.going or w.error is not None:
            desk.show(m, work)
            if w is not None and w.error is not None and st.button("Try again", key=f"mgra_{sid}"):
                desk.drop(m, work)
                st.rerun()
            return
        w.seen = True
        total, found = int(w.result["total"]), w.result["groups"]
        if not found:
            text("These rules make no group: every record stays on its own.")
            return
        meta(
            f"Group {skip + 1:,} to {skip + len(found):,} of {total:,}. The largest come first, then those whose "
            "records differ most. Records Gaia isn't sure about aren't in here: they stay apart until someone answers in "
            "step 2."
        )
        for x in found:
            _group(s, x)
        if any(not r["key"] for x in found for r in x["records"]):
            meta(
                "Gaia hides IDs that are or could be personal data. The code beside a hidden one is the start of the "
                "record_id in the table of matches, so you can still tell the records apart."
            )
        if total > GROUPS:
            bar = button_row(f"mgrp_{sid}")
            if skip:
                bar.button("Previous groups", key=f"mgrb_{sid}", on_click=look, args=(max(0, skip - GROUPS),))
            if skip + GROUPS < total:
                bar.button("Next groups", key=f"mgrn_{sid}", on_click=look, args=(skip + GROUPS,))


def _group(s: dict[str, Any], x: dict[str, Any]) -> None:
    def named(verdict: str) -> str:
        return ", ".join(e(spoken(f["name"])) for f in x["fields"] if f["verdict"] == verdict)

    words = {r.label(): rule_words(r) for r in s["plan"].rules}
    by = [e(words.get(r, r)) for r in x["rules"]] + ["a person said so"] * bool(x["by_person"])
    says = [f"<b>Joined because</b> {', and '.join(by)}." if by else ""]
    says += [f"<b>The same in all:</b> {same}." if (same := named("same")) else ""]
    says += [f"<b>Not the same in all:</b> {off}." if (off := named("different")) else ""]
    st.markdown(
        f'<div class="panel-text"><b>{x["at"]:,}. {len(x["records"]):,} records become one {e(_one(s))}</b></div>'
        + html_table(
            ["System", "Table", "Record ID"],
            [
                [
                    e(r["system"]),
                    mono(ui._short(r["asset"])),
                    mono(r["key"])
                    if r["key"]
                    else f'<span class="gaia-meta">Hidden, {e(r["rid"][:8])}</span>',
                ]
                for r in x["records"]
            ],
        )
        + f'<div class="gaia-meta">{" ".join(y for y in says if y)}</div>',
        unsafe_allow_html=True,
    )


def _about(m: AppModel, s: dict[str, Any], sid: str) -> None:
    checks = s["checks"]
    size = {x["asset"]: x for x in checks.get("sources") or []}
    with (
        st.container(key=f"fold_mhist_{sid}"),
        st.expander("The tables, why Gaia suggests this, and history"),
    ):
        st.markdown(
            html_table(
                ["System", "Table", "Key", "Records"],
                [
                    [e(x.system), mono(ui._short(x.asset)), mono(", ".join(x.key)), f"{size[x.asset]['records']:,}" if x.asset in size else ""]
                    for x in s["plan"].sources
                ],
                right=(3,),
            ),
            unsafe_allow_html=True,
        )  # fmt: skip
        item = m.item("match_set", sid)
        for x in [*(checks.get("notes") or []), *item["evidence"]]:
            st.markdown(f"- {ui.md_plain(str(x))}")
        ui._history(item)


def _editor(m: AppModel, row: dict[str, Any], plan: MatchPlan, sid: str) -> None:
    key = f"me_{sid}_{row['version']}"
    new: dict[str, Any] = {"sources": [], "fields": [], "rules": []}
    # The rules come first, as they are what people change most. Without any, what they are made of comes first.
    top = st.container() if plan.rules else None
    options: dict[str, list[str]] = {}
    used = {x.asset for x in plan.sources}
    others = [a for a in m.match_tables() if a not in used]
    common = st.container()
    st.markdown("**The column that identifies each record**")
    rows, below = st.container(), st.container()  # the tables they have come first, and one more below them
    more = (
        below.multiselect("Add a table", others, format_func=ui._short, key=f"{key}_more", placeholder="None")
        if others
        else []
    )
    closed: list[str] = []
    called: dict[str, Any] = {}

    def label(asset: str) -> Any:
        """A column as people call it, with its own name behind it."""
        names = called.setdefault(asset, m.column_names(asset))

        def say(c: str) -> str:
            name = names.get(c.lower())
            return f"{name} ({c})" if name and name.casefold() != c.casefold() else c

        return say

    sources: list[Any] = [*plan.sources, *(SimpleNamespace(asset=a, system="", key=[]) for a in more)]
    for i, x in enumerate(sources):
        there = m.match_columns(x.asset)
        if not there:
            closed.append(x.asset)
        options[x.asset] = list(dict.fromkeys([*x.key, *there]))
        a, b, c = rows.columns([1.2, 2, 0.6], vertical_alignment="bottom")
        system = a.text_input(
            ui._short(x.asset), x.system, key=f"{key}_s{i}", help="What people call the system"
        )
        cols = b.multiselect(
            "ID column", options[x.asset], x.key, key=f"{key}_k{i}", max_selections=4, select_all=False,
            format_func=label(x.asset),
        )  # fmt: skip
        if not c.checkbox("Leave out", key=f"{key}_x{i}"):
            new["sources"].append({"asset": x.asset, "system": system, "key": cols})
    if closed:
        with below:
            meta(
                f"Gaia can't show the columns of {mono(', '.join(ui._short(x) for x in closed))}, because it has no "
                "access here. An admin finds the script that gives access in Settings, Grants."
            )
    kept = {x["asset"] for x in new["sources"]}
    with common:
        st.markdown("**What they have in common**")
        n_fields = len(plan.fields) + int(st.session_state.get(f"{key}_nf", 0))
        for i in range(n_fields):
            f = plan.fields[i] if i < len(plan.fields) else None
            with st.container(border=True):
                a, b = st.columns([2, 1])
                name = a.text_input("Name", spoken(f.name) if f else "", key=f"{key}_fn{i}")
                if f and " ".join(name.split()) == spoken(f.name):
                    name = f.name  # only shown in words: the rules and the answers so far go by its own name
                kind = b.selectbox(
                    "Kind", list(KINDS), list(KINDS).index(f.kind if f else "text"),
                    format_func=lambda k: KINDS[k], key=f"{key}_fk{i}",
                )  # fmt: skip
                cols_by = {}
                for col, x in zip(st.columns(min(3, len(sources))) * len(sources), sources, strict=False):  # fmt: skip
                    was = (f.columns.get(x.asset) if f else None) or []
                    got = col.multiselect(
                        ui._short(x.asset), list(dict.fromkeys([*was, *options[x.asset]])), was,
                        key=f"{key}_fc{i}_{x.asset}", placeholder="Not in this table", format_func=label(x.asset),
                        help="Several columns are read as one value, like a first and a last name.",
                    )  # fmt: skip
                    if got and x.asset in kept:
                        cols_by[x.asset] = got
            if name.strip() and cols_by:
                new["fields"].append({"name": " ".join(name.split()), "kind": kind, "columns": cols_by})
        if st.button("Add something they have in common", key=f"{key}_addf"):
            st.session_state[f"{key}_nf"] = int(st.session_state.get(f"{key}_nf", 0)) + 1
            st.rerun()
    with top or common:
        st.markdown("**Rules**")
        conditions: dict[str, dict[str, str]] = {}
        for x in new["fields"]:
            conditions[f"{spoken(x['name'])} is the same"] = {"field": x["name"], "how": "exact"}
            if x["kind"] in SIMILAR_KINDS:
                conditions[f"{spoken(x['name'])} is similar"] = {"field": x["name"], "how": "similar"}
        for i in range(len(plan.rules) + 1):
            r = plan.rules[i] if i < len(plan.rules) else None
            was = (
                [f"{spoken(p.field)} is {'the same' if p.how == 'exact' else 'similar'}" for p in r.parts]
                if r
                else []
            )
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
                    {
                        "parts": [conditions[p] for p in picked],
                        "outcome": "same" if says == SAME_RULE else "ask",
                    }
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
            st.error("Choose the column that identifies each record, in every table.")
        elif ui._guard(m.save_match_plan, sid, new, target=target, note=note or None) is not None:
            if m.can_run_jobs():
                ui._try(lambda: m.start_job(MATCH_JOB, {"project": sid}, again=True))
            st.session_state.pop(f"medit_{sid}", None)
            _refresh()


# --- step 2: the pairs -------------------------------------------------------------------------------------
def _step_pairs(m: AppModel, s: dict[str, Any], ro: bool) -> None:
    sid = str(s["row"]["set_id"])
    every = m.match_pairs(sid, "open") if s["plan"].rules and not s.get("off") else []
    answers = not ro and s["may"]
    rows = _guessed(s, every, f"mat_{sid}")
    tried = answers and _save_the_click(m, rows, int(st.session_state.get(f"mat_{sid}", 0)))
    _find(every, rows, f"mat_{sid}", guess=True)
    with _pick_pair(m, s, rows, f"mat_{sid}"), st.container(key="panel_match_pairs"):
        if not rows and every:
            title("No pair like that")
            text("None of the pairs left has this best guess. Choose <b>All pairs</b> to see the others.")
        elif not rows:
            _no_pairs(s, sid)
        else:
            at = min(int(st.session_state.get(f"mat_{sid}", 0)), len(rows) - 1)
            p = rows[at]
            pid = str(p["pair_id"])
            title(f"Are these two records the same {_one(s)}?")
            most = (
                f" Gaia shows the {len(every):,} likeliest of {s['unclear']:,} unclear pairs."
                if s["unclear"] > len(every)
                else ""
            )
            meta(f"Pair {at + 1:,} of {len(rows):,}.{most}")
            if answers and s["in_use"] is None:
                meta(
                    "The rules aren't approved yet. You can answer now, and Gaia uses your answer once they are."
                )
            hidden = _pair(m, s, p, ask=answers, show=1)
            if answers:
                bar = button_row(f"mpair_{sid}")  # Gaia only says its guess, so neither button stands out
                blind = hidden is None
                if bar.button("Same", key=f"msame_{pid}", disabled=blind) and not tried:
                    _answer(m, pid, "same")
                if bar.button("Different", key=f"mdiff_{pid}", disabled=blind) and not tried:
                    _answer(m, pid, "different")
                if len(rows) > 1 and bar.button("Not sure, skip", type="tertiary", key=f"mnext_{sid}"):
                    st.session_state[f"mat_{sid}"] = (at + 1) % len(rows)
                    st.rerun()
                if blind:
                    text(
                        "<b>You can't answer this pair now,</b> because Gaia can't show you the two records. The reason "
                        "is above. Nothing is lost: the pair waits, and the two stay separate until someone answers."
                    )
                else:
                    meta(
                        "Your answer counts more than the rules. You can take it back later, under Look at other pairs. "
                        + ("Answer the pairs in any order you like. " if len(rows) > 1 else "")
                        + ("If you aren't sure, leave it: the two stay separate." if len(rows) == 1 else "A pair nobody answers stays separate.")
                    )  # fmt: skip
                    _all_at_once(m, s, p, rows)
                if hidden:
                    _unsure(s, pid, hidden, 1)
            else:
                meta("An owner or engineer of both tables answers this.")
                if len(rows) > 1 and st.button("Next pair", key=f"mnext_{sid}"):
                    st.session_state[f"mat_{sid}"] = (at + 1) % len(rows)
                    st.rerun()
    _other_pairs(m, s, sid, answers)


def _answered(m: AppModel, sid: str, since: Any) -> list[dict[str, Any]]:
    """What people answered after this moment: a count or a table made then doesn't know it yet."""
    at = canonical_time(since) or ""
    return [
        r
        for r in m.match_pairs(sid, ["same", "different"])
        if (canonical_time(r.get("decided_at")) or "") > at
    ]


PAIRS_SHOWN = 8
GUESSES = {"all": "All pairs", "same": "Best guess: Same", "different": "Best guess: Different"}


def _guess(s: dict[str, Any], p: dict[str, Any]) -> str:
    """Gaia's best guess about a pair, from what is stored about it: "same", "different" or ""."""
    said, two = _loads(p.get("verdicts_json")), [str(p["left_asset"]), str(p["right_asset"])]
    best = lean(
        (f.name, f.kind, said.get(f.name, "missing"))
        for f in s["plan"].fields
        if not own_number(s["plan"], f.name, two, s["checks"])
    )
    return best[0] if best else ""


def _guessed(s: dict[str, Any], rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    want = st.session_state.get(f"{key}_guess") or "all"
    return rows if want == "all" or len(rows) <= PAIRS_SHOWN else [p for p in rows if _guess(s, p) == want]


def _find(every: list[dict[str, Any]], rows: list[dict[str, Any]], key: str, *, guess: bool = False) -> None:
    """For a list of more than one page: which pairs to show, and a way to go straight to one."""
    if len(every) <= PAIRS_SHOWN:
        return
    ss = st.session_state

    def to_first() -> None:
        ss[key] = 0

    def go() -> None:
        if n := ss.get(f"{key}_goto"):
            ss[key] = min(int(n), len(rows)) - 1
        ss[f"{key}_goto"] = None

    bar = st.container(horizontal=True, vertical_alignment="bottom", key=f"find_{key}")
    if guess:
        bar.selectbox(
            "Show", list(GUESSES), format_func=GUESSES.__getitem__, key=f"{key}_guess", on_change=to_first,
            width=260,
        )  # fmt: skip
    if len(rows) > PAIRS_SHOWN:
        bar.number_input(
            "Go to pair", 1, None, None, 1, key=f"{key}_goto", on_change=go, width=160,
            placeholder=f"1 to {len(rows):,}",
        )  # fmt: skip


def _pick_pair(m: AppModel, s: dict[str, Any], rows: list[dict[str, Any]], key: str) -> Any:
    """The pairs to choose from, in any order, next to a place for the one that is open (D-227). The choice is kept
    in the session under ``key`` as its place in ``rows``."""
    if len(rows) < 2:
        return st.container()
    ss, sid = st.session_state, str(s["row"]["set_id"])
    at = min(int(ss.get(key, 0)), len(rows) - 1)
    if ss.get(f"{key}_seen") != at:  # moved on by an answer or a button: turn the list to it
        ss[f"{key}_seen"], ss[f"{key}_page"] = at, at // PAIRS_SHOWN
    start, end = _page_foot(key, len(rows), PAIRS_SHOWN)
    if not start <= at < end:  # someone turned the page: the open pair is the first one on it
        at = ss[key] = ss[f"{key}_seen"] = start
    systems = {x.asset: x.system or ui._short(x.asset) for x in s["plan"].sources}
    some = rows[start:end]
    kept: dict[str, Any] = ss.setdefault("_pair_labels", {})
    # names kept while masking was off, or for a role someone no longer has, are never drawn again
    seen_as = m.sees_values_as({str(p[f"{x}_asset"]) for p in some for x in ("left", "right")})
    page = f"{sid}:{seen_as}:{','.join(str(p['pair_id']) for p in some)}"
    if page not in kept:
        kept.clear()
        try:
            with st.spinner("Reading the records…"):
                kept[page] = m.match_pair_labels(sid, some)
        except Exception as ex:  # the list still works by number; opening a pair says what is wrong
            log.warning("names for the list of pairs could not be read: %s", scrub_error(ex, 300))
            kept[page] = {}
    names = kept[page]

    def pick(i: int) -> None:
        ss[key] = ss[f"{key}_seen"] = i

    listed, detail = st.columns([1, 1.9], gap="medium")
    with listed, st.container(key=f"panel_rows_{key}"):
        panel_head(key, f"{len(rows):,} pairs")
        for i, p in enumerate(some, start):
            left, right = names.get(str(p["pair_id"]), ("", ""))
            sides = [
                f"{e(systems.get(str(p[f'{x}_asset']), ui._short(p[f'{x}_asset'])))} {f'<b>{e(v)}</b>' if v else ''}"
                for x, v in (("left", left), ("right", right))
            ]
            said = _loads(p.get("verdicts_json"))
            same = [e(spoken(f.name)) for f in s["plan"].fields if said.get(f.name) in ("same", "similar")]
            two = [str(p["left_asset"]), str(p["right_asset"])]
            off = [
                e(spoken(f.name))
                for f in s["plan"].fields
                if f.kind in WHO and said.get(f.name) == "different"
                and not own_number(s["plan"], f.name, two, s["checks"])
            ]  # fmt: skip
            answer = {"same": chip("Same", "hi"), "different": chip("Different", "")}.get(
                str(p["status"]), ""
            )
            with st.container(key=f"pick_{'on_' if i == at else ''}{key}_{i}"):
                st.markdown(
                    f"<div>{i + 1}. {sides[0]}<br>{sides[1]} {answer}</div>"
                    f'<div class="gaia-meta">{"Same or similar: " + ", ".join(same) if same else "Nothing the same"}{". Different: " + ", ".join(off) if off else ""}</div>',
                    unsafe_allow_html=True,
                )
                st.button(f"Open pair {i + 1}", key=f"{key}_open_{i}", on_click=pick, args=(i,))
        if len(rows) > PAIRS_SHOWN:
            _draw_foot(key, len(rows), PAIRS_SHOWN)
    return detail.container()


def _loads(raw: Any) -> dict[str, Any]:
    try:
        got = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _all_at_once(m: AppModel, s: dict[str, Any], p: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """Many pairs with one reason are one question, so one answer can settle them."""
    i = next((i for i, r in enumerate(s["plan"].rules) if r.label() == p["reason"]), None)
    alike = sum(x["reason"] == p["reason"] for x in rows)
    if i is None or alike < 2:
        return
    r = s["plan"].rules[i]
    off = doubt_question(r.label(), True) in str(s["row"].get("question_for_owner") or "")
    if r.outcome != "ask" or off or any(x.how != "exact" for x in r.parts):
        return
    text(
        f"<b>Answer them all at once.</b> {alike:,} of these pairs are here for the same reason: {e(rule_words(r))}. If "
        "that always means the same thing, say so once. Gaia counts what it matches, and someone approves it in step 1."
    )
    used = {x.field for x in r.parts}
    against = 0
    for x in rows:
        said = [v for k, v in _loads(x.get("verdicts_json")).items() if k not in used and v != "missing"]
        against += bool(x["reason"] == p["reason"] and said and all(v == "different" for v in said))
    if against > MUCH * alike:
        text(
            f"<b>Gaia advises against it.</b> In {against:,} of these {alike:,} pairs everything else that Gaia can "
            "compare differs. Answer them one by one, or leave them: they stay separate."
        )
    if st.button("They are always the same", key=f"mall_{s['row']['set_id']}"):
        _settle(m, s, {i: YES})


def _no_pairs(s: dict[str, Any], sid: str) -> None:
    title("No unclear pairs")
    if s.get("off"):
        text("These rules aren't used, so nobody has to answer anything. Reopen them in step 1 to go on.")
    elif not s["checks"].get("groups"):
        text("Gaia finds them when it checks the rules on your data.")
    else:
        text("Gaia has nothing to ask about these records. If new data brings a pair it isn't sure about, it shows here and on Home.")  # fmt: skip
    if s["row"]["status"] in WAITING:
        st.button("Go to the rules", key=f"mgo_{sid}", on_click=_go, args=(sid, 0))
    elif s["in_use"] is not None:
        st.button("See how to use the matches", type="primary", key=f"mgo_{sid}", on_click=_go, args=(sid, 2))


def _other_pairs(m: AppModel, s: dict[str, Any], sid: str, answers: bool) -> None:
    """The pairs that need nobody: what the rules joined, and what people answered."""
    kinds = {"joined": "Matched by the rules", "decided": f"Answered by people ({s['decided']:,})"}
    with (
        st.container(key=f"fold_mother_{sid}"),
        st.expander("Look at other pairs", key=f"mother_{sid}", on_change="rerun") as box,
    ):
        if not box.open:  # reading two records is logged as a view, so nothing is read until someone looks
            return
        which = st.segmented_control(
            "Which pairs", list(kinds), default="joined", format_func=lambda k: kinds[k], key=f"mwhich_{sid}",
            label_visibility="collapsed",
        ) or "joined"  # fmt: skip
        rows = (
            m.match_pairs(sid, "joined")[::-1]
            if which == "joined"
            else sorted(
                m.match_pairs(sid, ["same", "different"]),
                key=lambda r: canonical_time(r.get("decided_at")) or "",
                reverse=True,
            )
        )
        if not rows:
            meta("The rules match nothing yet." if which == "joined" else "Nobody has answered a pair yet.")
            return
        key = f"mat_{sid}_{which}"
        said = st.empty()
        _find(rows, rows, key)
        place = _pick_pair(m, s, rows, key)  # it settles which pair is open
        at = min(int(st.session_state.get(key, 0)), len(rows) - 1)
        p = rows[at]
        pid = str(p["pair_id"])
        first = "The least convincing ones" if which == "joined" else "The newest answers"
        with said:
            some = (
                f" Gaia keeps only the {len(rows):,} least convincing of all the pairs the rules match."
                if which == "joined" and len(rows) >= EXAMPLES
                else ""
            )
            meta(f"Pair {at + 1:,} of {len(rows):,}. {first} come first.{some}")
    with place:
        _pair(m, s, p, ask=False)
        if which == "decided":
            word = "the same" if p["status"] == "same" else "different"
            text(f"{e(str(p['decided_by']))} said they are {word}.")
        bar = button_row(f"mpair_{sid}_{which}")
        if answers and which == "decided" and bar.button("Take the answer back", key=f"mundo_{pid}"):
            _answer(m, pid, "open", again=p["kind"] != "ask")
        if (
            answers
            and which == "joined"
            and bar.button("These are different, separate them", key=f"mdiff_{pid}")
        ):
            _answer(m, pid, "different")
        if len(rows) > 1 and bar.button("Next pair", type="tertiary", key=f"mnext_{sid}_{which}"):
            st.session_state[key] = (at + 1) % len(rows)
            st.rerun()


SAVED = {
    "same": "Saved: the same.",
    "different": "Saved: different.",
    "open": "The answer is taken back. Gaia asks about this pair again.",
}


def _answer(m: AppModel, pid: str, answer: str, again: bool = False) -> None:
    """``again``: the rules matched this pair by themselves before a person took it apart."""
    if ui._try(m.decide_match, pid, answer):
        back = "The answer is taken back. The rules match these two again."
        st.toast(back if again and answer == "open" else SAVED[answer], icon=":material/check:")
        _refresh()


def _save_the_click(m: AppModel, rows: list[dict[str, Any]], at: int) -> bool:
    """Save an answer that was just clicked before anything is drawn. The page is drawn again after it anyway, and
    drawing the answered pair once more reads both records from their tables. True when it couldn't be saved."""
    pid = str(rows[min(at, len(rows) - 1)]["pair_id"]) if rows else ""
    for key, answer in (("msame", "same"), ("mdiff", "different")):
        if pid and st.session_state.get(f"{key}_{pid}"):
            _answer(m, pid, answer)
            return True
    return False


def _why(s: dict[str, Any], p: dict[str, Any], fields: list[dict[str, Any]]) -> str:
    """Why this pair is here, from what was compared (HTML)."""

    def named(*verdicts: str) -> list[str]:
        return [f"<b>{e(spoken(f['name']))}</b>" for f in fields if f["verdict"] in verdicts]

    def join(xs: list[str]) -> str:
        return " and ".join([", ".join(xs[:-1]), xs[-1]] if len(xs) > 1 else xs)

    if p["kind"] != "ask":
        words = {r.label(): rule_words(r) for r in s["plan"].rules}
        return f"The rules match them because {e(words.get(str(p['reason']), str(p['reason'])))}."
    says = []
    for xs, word in (
        (named("same"), "the same"),
        (named("similar"), "similar"),
        (named("different"), "different"),
    ):
        if xs:
            says.append(f"{join(xs)} {'is' if len(xs) == 1 else 'are'} {word}")
    if not says:
        return "Gaia can't tell on its own."
    if near := named("near"):
        says.append(f"{join(near)} {'is' if len(near) == 1 else 'are'} nearly the same")
    elif not named("different"):
        says.append("there is nothing else to compare")
    return f"{', '.join(says[:-1])}{', but ' if len(says) > 1 else ''}{says[-1]}. That isn't enough for Gaia to be sure."


def _pair(
    m: AppModel, s: dict[str, Any], p: dict[str, Any], *, ask: bool, show: int | None = None
) -> list[tuple[str, str]] | None:
    """Two records side by side. ``ask``: this person is being asked, so they hear what the issue is and what to do.
    ``show``: the step to come back to from saying whether hidden values are personal data.
    Returns the hidden columns this person can settle, for ``_unsure``, or None when the records can't be shown."""
    try:
        d = m.match_pair_values(str(s["row"]["set_id"]), str(p["pair_id"]))
    except (KeyError, ValueError) as err:
        st.info(ui._err(err))
        return None
    first = _to_check(s, d) if show is not None and s["may"] and not m.read_only() else []
    if ask:
        _brief(
            _why(s, p, d["fields"]),
            f"Choose <b>Same</b> if they are one and the same {e(_one(s))}, and Gaia matches them, or <b>Different</b> if they aren't, "
            "and Gaia keeps them separate.",
        )
        if best := lean([(f["name"], f["kind"], f["verdict"]) for f in d["fields"] if not f["own"]]):
            text(
                f"Gaia’s best guess: <b>{'Same' if best[0] == 'same' else 'Different'}</b>, because {e(best[1])}."
            )
    else:
        text(_why(s, p, d["fields"]))
    withheld = d.get("withheld")

    def cell(f: dict[str, Any], side: str) -> str:
        if (f.get("hidden") or {}).get(side):
            return '<span class="gaia-meta">Hidden</span>'
        return e("; ".join(f.get(side) or [])) or '<span class="gaia-meta">Empty</span>'

    body = []
    if not withheld:
        keys = zip(d["keys"], d["keys_hidden"], strict=True)
        body.append(
            ["Record ID", *('<span class="gaia-meta">Hidden</span>' if h else mono(k) for k, h in keys), ""]
        )
    for f in d["fields"]:
        seen = [] if withheld else [cell(f, "left"), cell(f, "right")]
        word, tone = VERDICT[f["verdict"]]
        if p["kind"] != "ask" and f["verdict"] == "different":
            tone = ""  # the rules don't look at it, so it isn't a fault
        body.append([e(spoken(f["name"])), *seen, chip(word, tone)])
    heads = [x or ui._short(a) for x, a in zip(d["systems"], d["assets"], strict=True)]
    if len(set(heads)) == 1:  # two records of one system
        heads = [f"{h} ({n})" for h, n in zip(heads, ("first", "second"), strict=True)]
    st.markdown(
        html_table(["", *([] if withheld else heads), "Comparison"], body),
        unsafe_allow_html=True,
    )
    for system, asset, more in zip(heads, d["assets"], d.get("more") or [], strict=False):
        if more:
            names = m.column_names(asset)
            told = " · ".join(f"{e(names.get(c.lower(), c))}: {e(v)}" for c, v in more)
            meta(f"<b>Also in {e(system)}</b> {told}")
    if withheld:
        meta(e(str(withheld)))
    elif any(d["keys_hidden"]) or any(any((f.get("hidden") or {}).values()) for f in d["fields"]):
        meta(
            "Gaia compared the hidden values too. It hides personal data, and what looks like it or could be. An admin "
            "can show real values for a while under Settings, Privacy."
        )
        if ask and not any(d["keys_hidden"]):
            text("<b>Not sure?</b> Look both records up in your systems by their record ID.")
    return None if withheld else first


def _to_check(s: dict[str, Any], d: dict[str, Any]) -> list[tuple[str, str]]:
    """(what people call it, its meaning's id) for each column hidden in these two records only because nobody has
    called it personal or not personal yet."""
    systems = {x.asset: x.system or ui._short(x.asset) for x in s["plan"].sources}
    hidden = {(f["name"], a) for f in d["fields"] for x, a in zip(("left", "right"), d["assets"], strict=True) if (f.get("hidden") or {}).get(x)}  # fmt: skip
    out: dict[str, str] = {}
    for c in d.get("unsure") or []:
        asset, column, meaning = c["asset"], c["name"], c["meaning_id"]
        inside = (f"{column}.", f"{column}[")
        names = [
            f.name
            for f in s["plan"].fields
            if (f.name, asset) in hidden
            and any(x == column or x.startswith(inside) for x in f.columns.get(asset) or [])
        ]
        key = any(h and a == asset for h, a in zip(d["keys_hidden"], d["assets"], strict=True))
        if meaning and (names or key):
            out.setdefault(
                str(meaning), f"{names[0] if names else column} in {systems.get(asset, ui._short(asset))}"
            )
    return [(name, meaning) for meaning, name in out.items()]


def _unsure(s: dict[str, Any], pid: str, columns: list[tuple[str, str]], step: int) -> None:
    """Values hidden only because nobody has said whether the column is personal: a person can settle that. It is
    never the way to answer, as the other values may stay hidden."""
    text(
        "<b>Optional: show hidden values.</b> Gaia hides a column until someone says whether it is personal data. If "
        "you say it isn't, its values appear here, except any that look like a phone number or an email. You come back "
        "here either way."
    )
    bar = button_row(f"unsure_{pid}")
    for name, meaning in columns:
        if bar.button(f"Say if {name} is personal", key=f"unsure_{pid}_{meaning}"):
            sid = str(s["row"]["set_id"])
            st.session_state["match_set"] = sid
            _go(sid, step)
            ui._open_item(
                "column_meaning", meaning, back=("Match records", f"Back to Match {s['row']['name']}")
            )


def _will_change(answers: list[dict[str, Any]]) -> str:
    """What the next update does with the answers given since the last one."""
    same = sum(r["status"] == "same" for r in answers)
    other = len(answers) - same
    says = []
    if same:
        says.append(
            f"{_count(same, 'pair')} you said {'is' if same == 1 else 'are'} the same will share one ID"
        )
    if other:
        says.append(
            f"{_count(other, 'pair')} you said {'is' if other == 1 else 'are'} different will be kept apart"
        )
    return f" Then {' and '.join(says)}." if says else ""


def _goes_back(m: AppModel, sid: str, written: Any) -> str:
    """What the next update does about answers the table has and somebody took back."""
    from gaia.services.matching.sets import in_the_table

    at = canonical_time(written) or ""
    pairs = m.match_pairs(sid, ["open", "joined"])
    had = in_the_table(m.g, pairs, at)
    # what an answer changes shows only where the rules alone say something else
    kinds = [(r["kind"], had.get(str(r["pair_id"]))) for r in pairs]
    says = ""
    if n := kinds.count(("ask", "same")):
        says += (
            f" {_count(n, 'answer')} you took back no longer {'counts' if n == 1 else 'count'}: two records that share an "
            "ID only because of such an answer get separate IDs again."
        )
    if n := sum(k != "ask" and was == "different" for k, was in kinds):
        says += (
            f" {_count(n, 'pair')} you had separated will share one ID again, because the rules match them."
        )
    return says


# --- step 3: the table -------------------------------------------------------------------------------------
def _step_use(m: AppModel, s: dict[str, Any], ro: bool) -> None:
    row, sid = s["row"], str(s["row"]["set_id"])
    use = s["in_use"] or row
    target, written = str(use.get("target_object") or ""), use.get("written_at")
    with st.container(key="panel_match_use"):
        if s["in_use"] is None:
            title("Nothing to use yet")
            where = f" to {mono(ui._short(target))}" if target else ""
            text(f"Gaia writes the matches{where} once the rules are approved.")
            st.button("Go to the rules", key=f"mgo_{sid}", on_click=_go, args=(sid, 0))
            return
        job = job_status.state(m, MATCH_JOB, {"project": sid})
        if not written and _write_error(s):
            title("Gaia couldn't write the matches")
            who = "press Try again" if m.can_run_jobs() and not ro else "an engineer can try again"
            text(f"They should go to {mono(target)}. Once what the message above says is fixed, {who}.")
        elif not written:
            title("Gaia is writing the matches")
            text(f"They go to {mono(target)}. This page changes when they are ready.")
        else:
            title("Your matches are ready")
            now = s["in_use"] is row
            # while changed rules wait, their count isn't what the table holds
            g = (s["checks"].get("groups") if now else s["written"]) or {}
            if "across" in g:
                things, matched = int(g["across"]), int(g.get("records_across") or 0)
                rest = (
                    max(0, sum(int(x["records"]) for x in s["checks"].get("sources") or []) - matched)
                    if now
                    else 0
                )
                text(
                    f"<b>{_count(matched, 'record')}</b> turned out to be <b>{things:,} {e(_one(s) if things == 1 else _name(s))}</b> kept in more "
                    "than one table. The records of each one now share an ID."
                    + (
                        f" The other {_count(rest, 'record')} {'matches' if rest == 1 else 'match'} nothing in "
                        "another table."
                        if rest
                        else ""
                    )
                    if things
                    else "No record matches one in another table."
                )
            text(f"The result is in the table {mono(ui._short(target))}.")
            if s["open"]:
                text(
                    f"{_count(s['open'], 'unclear pair')} {'is' if s['open'] == 1 else 'are'} still kept separate. "
                    f"Answering in step 2 makes the result more complete."
                )
            if m.can_create_mapping_project():
                text(
                    "<b>What you can do next:</b> have Gaia combine your tables into one that lists each thing once. "
                    "This opens Mapping, where you check the new table before Gaia creates it. Your own tables never change."
                )
                if st.button(
                    "Combine them into one table", type="primary", key=f"muse_{sid}", icon=":material/merge:"
                ):
                    combine(m, row, s["plan"], target)
            when = runs_when(m, MATCH_JOB)
            by = f" Gaia updates it {e(when)}." if when and "own schedule" not in when else ""
            meta(f"Updated {e(ui._near(written))}.{by}")
        if n := s["undelivered"]:
            meta(
                f"{n:,} answer{' was' if n == 1 else 's were'} given or taken back since the table was written. "
                f"The next update takes {'it' if n == 1 else 'them'} in.{_will_change(_answered(m, sid, written))}{_goes_back(m, sid, written)}"
            )
        if m.can_run_jobs() and not ro:
            again: Any = (
                ("Try again", "primary") if _write_error(s) and not written else ("Update now", "secondary")
            )
            if st.button(again[0], type=again[1], key=f"mupd_{sid}", disabled=job.busy):
                _run_for(m, sid, "Update the matches")
            job_status.busy_note(job)
    if written:
        with st.container(key=f"fold_mteam_{sid}"), st.expander("For your data team: how to query it"):
            text(
                f"{mono(target)} has one row for each record: its system, its table, its key ({mono('source_key')}) and "
                f"a {mono('match_id')}. Join each of your tables to it on {mono('source_key')}, only for the rows "
                f"where {mono('source_table')} is that table. Records with the same {mono('match_id')} are the same thing."
            )


def combine(m: AppModel, row: dict[str, Any], plan: Any, target: str) -> None:
    """Start a mapping with the matched tables and the matches as its sources (D-218)."""
    name = str(row["name"])
    sources = list(dict.fromkeys([*to_combine(m.g, row, plan), target]))
    handoff.go(
        "Mapping workbench",
        {
            "quiet": True,
            "new_project": True,
            "sources": sources,
            "name": f"One table of {name}"[:80],
            "goal": f"One row for each of the {name}, whichever system it comes from. Records with the same match_id in "
            f"{target} are the same one: join each source to its own rows there (source_table) on source_key.",
        },
        ui._pages(),
    )
