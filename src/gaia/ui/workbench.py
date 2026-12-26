"""The list beside its detail (D-176): pick a draft on the left, read why and decide on the right."""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import threading
import zlib
from collections import Counter
from collections.abc import Callable
from functools import partial
from typing import Any, Literal

import pandas as pd
import streamlit as st

from gaia.domain.governance import STRATEGIES
from gaia.domain.keys import UNTIL_FIXED, columns_of, missing_part
from gaia.domain.keys import approval_problem as key_problem
from gaia.domain.nested import parts_of
from gaia.services import snapshot
from gaia.services.review import approvable_together, asks_if_personal, rows_break_it
from gaia.ui import address, asks, desk, evidence_words, job_status, need, questions, redraw, rule_rows
from gaia.ui import screens as ui
from gaia.ui.layout import bring_into_view
from gaia.ui.model import AppModel, needs_answer, question

MEANING_TYPES = ["table_meaning", "table_description", "table_key", "column_meaning"]
PAGE = 8
PERSONAL = {"yes": "Personal data.", "likely": "Likely personal data.", "possible": "May be personal data."}
PERSONAL_CHIP = {"yes": "Personal data", "likely": "Likely personal", "possible": "Maybe personal"}
e = html.escape


def _loads(v: Any) -> list[Any]:
    out = json.loads(v) if isinstance(v, str) and v else v
    return out if isinstance(out, list) else []


def rule_columns(r: dict[str, Any]) -> list[str]:
    """The columns of a quality rule about more than one, as its settings name them."""
    p = _settings(r)
    named = [p.get("left") or r.get("column_name"), p.get("right")] if p.get("right") else p.get("columns")
    return [str(x) for x in named or [] if x]


def describe(r: dict[str, Any]) -> dict[str, Any]:
    """One waiting draft as the list shows it. ``name``, ``mono`` and ``body`` are HTML; ``text`` is what a
    person may reword right here (None: nothing)."""
    t = str(r["item_type"])
    table = ui._short(r.get("asset_id"))
    title, sub, body, facts = ui._card_parts(r)
    d: dict[str, Any] = {"name": title, "mono": " · ".join(sub), "body": body, "facts": facts, "text": None}
    if t in ("column_meaning", "table_meaning", "table_description"):
        col = str(r.get("column_name") or "")
        d |= {"mono": " · ".join(e(x) for x in (col, table) if x), "text": str(r.get("description") or "")}
        d["facts"] = [e(str(r["grain"]).capitalize())] if r.get("grain") else []
    elif t == "table_key":
        cols = e(", ".join(columns_of(r)))
        d["mono"] = " · ".join(x for x in (cols, e(table)) if x)
        if r.get("kind") == "primary":
            d["name"] = f"Key of {e(str(r.get('table_label') or table))}: {cols}"
            d["mono"] = e(table)
    elif t == "dq_rule":
        kind = str(r.get("rule_type") or "")
        col = str(r.get("column_name") or "")
        several = [] if col and kind != "column_comparison" else rule_columns(r)
        listed = " and ".join(x for x in (", ".join(several[:-1]), several[-1]) if x) if several else ""
        about = listed or str(r.get("column_label") or col or r.get("table_label") or table)
        d["name"] = e(f"{ui.RULE_KIND.get(kind, kind.replace('_', ' ').capitalize())}: {about}")
        d["mono"] = " · ".join(e(x) for x in (col, table) if x)
        d["body"] = title
        d["facts"] = facts[1:]  # the first says what the chip says
    elif t == "mapping" and not body:
        d["body"] = HOW.get(str(r.get("transform_type")), "")
    elif not body and facts:
        d["body"], d["facts"] = facts[0], facts[1:]
    return d


def _tag(r: dict[str, Any]) -> str:
    """The one flag a row carries."""
    if needs_answer(str(r["item_type"]), r) or asks_if_personal(str(r["item_type"]), r):
        return '<span class="gaia-chip mid">Needs your answer</span>'
    if r["item_type"] == "dq_rule":
        word, cls = {"error": ("Error", "lo"), "warn": ("Warning", "mid")}.get(
            str(r.get("severity")), ("Note", "")
        )
        bad = int(r.get("dryrun_rows_failed") or 0)
        whole = r.get("rule_type") in ("freshness", "row_count_change")
        breaks = "Breaks it" if whole else f"{bad:,} row{' breaks' if bad == 1 else 's break'} it"
        return f'<span class="gaia-chip {cls}">{word}</span>' + (
            f'<span class="gaia-chip lo">{breaks}</span>' if bad else ""
        )
    if r["item_type"] == "map_join" and r.get("fan_out"):
        return '<span class="gaia-chip lo">Repeats rows</span>'
    if r["item_type"] == "column_meaning":
        word = "disagrees" if (r.get("second_opinion") or {}).get("verdict") == "disagree" else "wasn't sure"
        doubt = f'<span class="gaia-chip lo">Second model {word}</span>' if ui._doubted(r) else ""
        return doubt + _personal(r)
    return ""


def _heads(types: set[str], flagged: bool = True) -> tuple[str, str, str]:
    if types == {"dq_rule"}:
        return "Rule", "What must be true", "If it fails"
    if types <= set(MEANING_TYPES):
        return "What it is about", "Draft description", "Look out for" if flagged else ""
    return "Item", "What Gaia drafted", ""


def _personal(r: dict[str, Any]) -> str:
    pii = str(r.get("pii") or "none")
    if pii in ("", "none"):
        return ""
    return f'<span class="gaia-chip {"mid" if pii != "possible" else ""}">{e(PERSONAL_CHIP.get(pii, pii))}</span>'


PERSONAL_ANSWER = {"Personal": "likely", "Not personal": "none"}


def personal_answer(row: dict[str, Any], key: str) -> str | None:
    """Ask whether a column Gaia couldn't judge is personal (D-216). Nothing is picked beforehand: "Not
    personal" shows the column's values. Returns the ``pii`` to approve with, None until someone answers."""
    pick = st.radio(
        "Is this personal data?",
        list(PERSONAL_ANSWER),
        index=None,
        horizontal=True,
        key=key,
    )
    said = {
        None: "Answer this to approve.",
        "Personal": "The values stay hidden.",
        "Not personal": "Gaia can show and use the values after it next reads the table.",
    }[pick]
    st.markdown(f'<div class="gaia-meta">{said}</div>', unsafe_allow_html=True)
    return PERSONAL_ANSWER[pick] if pick else None


def _note(text: str, icon: str = "shield", good: bool = False) -> str:
    return f'<div class="gaia-note{" ok" if good else ""}"><span class="gmi" aria-hidden="true">{icon}</span><div>{text}</div></div>'


def meanings_review(m: AppModel, key: str, *, only: set[str] | None = None) -> None:
    review(m, MEANING_TYPES, key, only=only)


def review(m: AppModel, types: list[str], key: str, **narrow: Any) -> None:
    """The list and the picked draft beside it. ``narrow``: who, how sure and which tables
    (``ui._waiting_rows``)."""
    ui._keep(f"{key}_find", f"{key}_table")
    rows, in_focus = ui._waiting_rows(m, types, key, **narrow)
    asks = "column_meaning" in types
    if asks:
        ui._gaia_approved_strip(m, key)
    if not rows:
        ui._undo_strip(m, key)
        if asks:
            questions.panel(m, [], key, in_focus)
        ui._nothing_waiting(m, in_focus)
        return
    tables = sorted({str(r["asset_id"]) for r in rows if r.get("asset_id")})
    if (picked := _filters(key)[0]) and not any(_in(r, picked) for r in rows):
        _finished(m, key, picked, len(rows))
        return
    if "dq_rule" in types:  # what rows break today needs a person most, so it comes first
        rows = sorted(rows, key=lambda r: not (r["item_type"] == "dq_rule" and rows_break_it(r)))
    rows, closer = ui._sure_banner(m, rows, key, in_focus, within=_within(rows, key, tables))
    if not _from_side(key):
        ui._undo_strip(m, key)
    if asks:  # one question for the columns asked the same thing; the list keeps the rest (D-217)
        rows = questions.panel(m, rows, key, in_focus)
        if not rows:
            return
    _list_and_side(m, rows, key, closer, tables)


def _finished(m: AppModel, key: str, picked: str, left: int) -> None:
    """The table someone was working through is done. The list doesn't move on to the other tables by itself: the
    button that approves many would then approve theirs (D-262)."""

    def everything() -> None:
        for x in ("table", "page", "at", "sel"):
            st.session_state.pop(f"{key}_{x}", None)
        # kept for when someone comes back to the list, which would pick the finished table again
        st.session_state.get("_kept_fields", {}).pop(f"{key}_table", None)

    ui._undo_strip(m, key)
    with st.container(key=f"panel_{key}_finished"):
        st.markdown(
            f'<div class="panel-title">Nothing is waiting in {e(_picked_name(picked).removeprefix("all of "))} any '
            "more</div>",
            unsafe_allow_html=True,
        )
        st.button(f"Show the other {left:,}", key=f"{key}_everything", on_click=everything)


def _filters(key: str) -> tuple[str, str]:
    ss = st.session_state
    return str(ss.get(f"{key}_table") or ""), str(ss.get(f"{key}_find") or "").strip()


def _groups(tables: list[str]) -> list[str]:
    """Catalogs and schemas to pick as a whole, written ``catalog.*`` and ``catalog.schema.*``: only where that
    leaves something out and takes more than one table (D-250)."""
    out = []
    for depth in (1, 2):
        held = Counter(".".join(t.split(".")[:depth]) for t in tables if t.count(".") == 2)
        if len(held) > 1:
            out += [f"{g}.*" for g, n in sorted(held.items()) if n > 1]
    return out


def _in(r: dict[str, Any], picked: str) -> bool:
    asset = str(r.get("asset_id") or "")
    return not picked or (asset.startswith(picked[:-1]) if picked.endswith(".*") else asset == picked)


def _picked_name(picked: str) -> str:
    return f"all of {picked[:-2]}" if picked.endswith(".*") else ui._short(picked)


def _matches(r: dict[str, Any], table: str, text: str) -> bool:
    if not _in(r, table):
        return False
    words = text.lower().split()
    if not words:
        return True
    plain = f"{_plain(describe(r))} {str(r.get('asset_id') or '').lower()}"
    return all(w in plain for w in words)


def _within(rows: list[dict[str, Any]], key: str, tables: list[str]) -> tuple[set[str], str] | None:
    """The drafts the list's filter shows, for the button that approves many of them (D-227)."""
    table, text = _filters(key)
    st.session_state[f"{key}_applied"] = (table, text)
    if not table and not text:
        return None
    said = f"in {_picked_name(table).removeprefix('all of ')}" if table and not text else "that match"
    return {str(r["item_id"]) for r in rows if _matches(r, table, text)}, said


def _plain(d: dict[str, Any]) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", f"{d['name']} {d['mono']} {d['text'] or d['body']}")).lower()


def _from_side(key: str) -> bool:
    """Whether the last decision was made in the side panel, which then says it."""
    return bool((st.session_state.get(f"{key}_undo") or {}).get("side"))


@st.fragment
def _list_and_side(
    m: AppModel, rows: list[dict[str, Any]], key: str, closer: bool, tables: list[str] | None = None
) -> None:
    """Picking, filtering and paging redraw only this part, from the rows already read."""
    with snapshot.page(m.g.store, "list", key, m.actor.name):  # its own when only this part is redrawn
        _draw_list_and_side(m, rows, key, closer, tables)


def _draw_list_and_side(
    m: AppModel, rows: list[dict[str, Any]], key: str, closer: bool, tables: list[str] | None = None
) -> None:
    ss = st.session_state
    left, right = st.columns([2.1, 1], gap="medium")
    with left.container(key=f"panel_rows_{key}"):
        with st.container(
            key=f"panelhead_{key}",
            horizontal=True,
            vertical_alignment="center",
            horizontal_alignment="distribute",
        ):
            title = st.empty()
            tools = st.container(horizontal=True, width="content", vertical_alignment="center")
            text = tools.text_input(
                "Filter",
                key=f"{key}_find",
                placeholder="Filter",
                label_visibility="collapsed",
                icon=":material/search:",
                width=172,
            )
            if tables is None:
                tables = sorted({str(r["asset_id"]) for r in rows if r.get("asset_id")})
            groups = _groups(tables)
            now = str(ss.get(f"{key}_table") or "")
            if now and now not in (
                *groups,
                *tables,
            ):  # one table of the group is left, or the questions hold the rest
                groups = [*groups, now]
            table = (
                ""
                if len(tables) < 2 and not now
                else tools.selectbox(
                    "Table",
                    ["", *groups, *tables],
                    key=f"{key}_table",
                    format_func=lambda a: (
                        _picked_name(a).capitalize()
                        if a.endswith(".*")
                        else ui._short(a)
                        if a
                        else "All tables"
                    ),
                    label_visibility="collapsed",
                    width=190,
                )
            )
        if (was := ss.get(f"{key}_applied")) is not None and was != _filters(key):
            ss[f"{key}_page"] = ss[f"{key}_at"] = 0  # a new filter starts at its first page
            st.rerun()  # the button above that approves many follows the filter (D-227)
        shown = [(r, describe(r)) for r in rows if _matches(r, table, text or "")]
        n = len(shown)
        what = "to check one by one" if closer else "waiting"
        title.markdown(
            f'<div class="panel-title">{n:,} {what}</div>', unsafe_allow_html=True, width="content"
        )
        pages = max(1, -(-n // PAGE))
        page = min(int(ss.get(f"{key}_page", 0)), pages - 1)
        here = shown[page * PAGE : (page + 1) * PAGE]
        cur = _current(here, key)
        if not here:
            with st.container(key=f"prow_{key}_none"):
                st.markdown(
                    ("No other draft matches." if closer else "Nothing matches.")
                    + " Clear the filter to see the rest."
                )
        else:
            _rows(here, cur, key)
            _foot(n, page, pages, len(here), key)
    with right.container(key="panel_side"):
        if _from_side(key):
            ui._undo_strip(m, key)
        if cur is None:
            st.markdown(
                '<div class="gaia-meta">Pick a draft on the left to read it.</div>', unsafe_allow_html=True
            )
        else:
            _side(m, *here[cur], key=key, at=cur)
    if ss.pop(f"{key}_picked", False):
        _show_side()
    if ss.pop(f"{key}_left", False) and cur is not None:  # back from the item's own page: to the same place
        bring_into_view(f"pick_on_{key}_{cur}")
    address.update()


def _show_side() -> None:
    """On a phone the draft is under the list, out of sight: go there when a row is picked."""
    # the time makes each one new to the browser, which runs a script once
    st.html(
        f"<script>/* {dt.datetime.now().timestamp()} */ if (window.innerWidth <= 768) setTimeout(() => "
        "document.querySelector('.st-key-panel_side')?.scrollIntoView({block: 'start', behavior: 'smooth'}), 150);"
        "</script>",
        unsafe_allow_javascript=True,
    )


def _current(here: list[tuple[dict[str, Any], dict[str, Any]]], key: str) -> int | None:
    """The picked row; once it's decided, the one that took its place."""
    if not here:
        return None
    ss = st.session_state
    ids = [str(r["item_id"]) + r["item_type"] for r, _ in here]
    if ss.get(f"{key}_sel") in ids:
        return ids.index(ss[f"{key}_sel"])
    return min(int(ss.get(f"{key}_at", 0)), len(here) - 1)


def _name(d: dict[str, Any]) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", d["name"]))


FOLD = re.compile(r'<details class="fold".*?</details>', re.S)  # in the side panel, where it has room


def _rows(here: list[tuple[dict[str, Any], dict[str, Any]]], cur: int | None, key: str) -> None:
    def pick(rid: str, i: int) -> None:
        st.session_state[f"{key}_sel"], st.session_state[f"{key}_at"] = rid, i
        st.session_state[f"{key}_picked"] = True

    with st.container(key=f"thead_{key}"):
        a, b, c = _heads({str(r["item_type"]) for r, _ in here}, any(_tag(r) for r, _ in here))
        st.markdown(
            f'<div class="row3"><div>{a}</div><div>{b}</div><div>{c}</div></div>', unsafe_allow_html=True
        )
    for i, (r, d) in enumerate(here):
        rid = str(r["item_id"]) + r["item_type"]
        with st.container(key=f"pick_{'on_' if i == cur else ''}{key}_{i}"):
            st.markdown(
                f'<div class="row3"><div><b>{d["name"]}</b><span class="mono">{d["mono"]}</span></div>'
                f'<div class="txt">{e(d["text"]) if d["text"] else FOLD.sub("", d["body"])}</div><div>{_tag(r)}</div></div>',
                unsafe_allow_html=True,
            )
            st.button(f"Open {_name(d)}", key=f"{key}_pick_{i}", on_click=pick, args=(rid, i))


def _foot(n: int, page: int, pages: int, here: int, key: str) -> None:
    def go(to: int) -> None:
        st.session_state[f"{key}_page"], st.session_state[f"{key}_at"] = to, 0
        st.session_state.pop(f"{key}_sel", None)

    with st.container(
        key=f"tfoot_{key}", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        first = page * PAGE + 1
        st.markdown(
            f'<div class="gaia-meta">{first}–{first + here - 1} of {n:,}</div>',
            unsafe_allow_html=True,
            width="content",
        )
        if pages > 1:
            nav = st.container(horizontal=True, width="content", key=f"small_{key}_pages")
            if page:
                nav.button("Previous page", key=f"{key}_prev", on_click=go, args=(page - 1,))
            if page < pages - 1:
                nav.button("Next page", key=f"{key}_next", on_click=go, args=(page + 1,))


def _side(m: AppModel, r: dict[str, Any], d: dict[str, Any], *, key: str, at: int) -> None:
    from gaia.ui.model import INLINE_APPROVE

    t, iid = str(r["item_type"]), str(r["item_id"])
    thr = m.g.cfg.review.bulk_approve_min_confidence
    doubted = m.rule_doubts(r) if t == "business_rule" else None
    if doubted and doubted["verdict"] != "approve":  # it was drafted before Gaia looked at it like this
        r = {**r, "confidence": min(float(r.get("confidence") or 0), 0.6)}
    st.markdown(
        f'<div class="side-title"><b>{d["name"]}</b>{ui._sure_chip(r, thr)}</div>'
        f'<span class="mono">{d["mono"]}</span>',
        unsafe_allow_html=True,
    )
    if alone := ui.alone_why(t, r, thr):
        st.markdown(f'<div class="gaia-meta">{e(alone)}</div>', unsafe_allow_html=True)
    may = m.review.may(m.actor, r, t, "approve") and not m.read_only()
    if asked := asks.asked_by_someone(r, m.actor.name):
        st.markdown(asked, unsafe_allow_html=True)
    advice = _advice(m, r) if t == "dq_rule" else None
    if advice:
        r = {**r, "advice": advice["says"]}
    if t == "mapping" and not r.get("grouping_sql"):
        r = {**r, **m.source_choices(r)}
    if ask := asks.ask_for(t, r, question(t, r)):
        st.markdown(asks.head(ask), unsafe_allow_html=True)
    here = may and (t in INLINE_APPROVE or (t == "business_rule" and m.rule_approvals(r)["can_approve"]))
    text = d["text"]
    # where Gaia can't choose between two names, each has its own button instead
    named = (
        here
        and t in ("column_meaning", "table_meaning")
        and not (t == "column_meaning" and asks.other_name(r))
    )
    called = _name_field(m, r, key) if named else None
    if text is not None and here:
        field = f"{key}_text_{t}_{iid}_{r['version']}"
        start = ui._yours(t, iid, r["version"]).get("description") or text
        # kept while another draft is open (D-227)
        text = ui._typed_in(st.text_area, "Description", start, key=field, height=112, max_chars=1000)
    elif text or d["body"]:
        label = (
            "Description"
            if text
            else "What must be true"
            if t in ("dq_rule", "business_rule")
            else "What Gaia drafted"
        )
        st.markdown(
            f'<div class="gaia-label">{label}</div><div class="side-text">{e(text) if text else d["body"]}</div>',
            unsafe_allow_html=True,
        )
    # the question has its own box below
    if facts := [x for x in d["facts"] if x and not x.startswith(("Question:", "Would fail "))]:
        st.markdown(
            '<div class="gaia-meta">' + "<br>".join(facts) + "</div>",
            unsafe_allow_html=True,
        )
    if t == "dq_rule":
        condition = str(_settings(r).get("row_condition") or "")
        if condition and condition not in html.unescape(d["body"] or "") and m.can_view_values(r["asset_id"]):
            st.code(condition, language="sql", wrap_lines=True)
        if rows_break_it(r):  # before the buttons: nobody decides on rows they haven't seen
            rule_rows.draw(m.failing_rows(iid), r)
    if t == "table_key":
        ui.key_rows(m, r, key)
    if doubted:
        advice = doubted
    if t == "business_rule":  # what speaks against it, what Gaia asks, and some of its rows
        ui._rule_today(m, r)
    if here:  # before the evidence: the decision stays in sight without scrolling
        _buttons(m, r, d, text, key, at, advice, called)
    # what spoke for the draft before the rows were counted would argue against the recommendation above
    against = (advice or {}).get("verdict") == "reject"
    reason = "" if against else str(r.get("rationale") or "")
    # the facts say the dry run in words
    given = [x for x in _loads(r.get("evidence_json")) if not str(x).startswith("dry run:")]
    if t == "table_description":
        given = evidence_words.table_lines(given)
    said_above = [html.unescape(re.sub(r"<[^>]+>", " ", str(d["body"] or "")))] if t == "table_key" else []
    why = evidence_words.lines([reason, *given], *(html.unescape(str(x)) for x in d["facts"]), *said_above)
    if why:
        st.markdown(
            _bullets(ui.why_title(t, r), [x[:1].upper() + x[1:] for x in why[:5]]), unsafe_allow_html=True
        )
    if (op := r.get("second_opinion")) and op.get("verdict") in ui.SECOND_OPINION:
        words, icon = ui.SECOND_OPINION[str(op["verdict"])]
        why_op = f"<br>{e(str(op['reason']))}" if op.get("reason") else ""
        if op["verdict"] != "agree":
            why_op += f"<br>{e(ui.doubt_says(op, r.get('confidence')))}"
        st.markdown(_note(f"<b>{words}</b>{why_op}", icon, op["verdict"] == "agree"), unsafe_allow_html=True)
    if here and t in MEANING_TYPES and text is not None and ui.a_guess(r):
        st.markdown(_note(ui.GUESS_SAYS, "help"), unsafe_allow_html=True)
    if said := PERSONAL.get(str(r.get("pii") or "")):
        hide = (
            " Governance can hide it from people who don't need it." if "governance" in m.installed() else ""
        )
        st.markdown(_note(said + hide), unsafe_allow_html=True)
    if not may and not m.read_only():
        st.markdown(asks.waits_for(r, m.is_me), unsafe_allow_html=True)
        ui.answer_form(m, t, iid, r)
    with st.container(key=f"sidefoot_{key}", horizontal=True, horizontal_alignment="distribute"):
        inline = here or not may
        if st.button(
            "All evidence and history" if inline else "Open to decide",
            key=f"{key}_open",
            type="tertiary" if inline else "primary",
        ):
            st.session_state[f"{key}_sel"], st.session_state[f"{key}_at"] = iid + t, at
            st.session_state[f"{key}_left"] = True
            ui._open_item(t, iid)
        if (
            not m.read_only()
            and t
            in (
                "column_meaning",
                "table_meaning",
                "table_description",
                "dq_rule",
                "mapping",
            )
            and m.can_pass_on(t, r)
        ):
            with st.popover("Ask someone else", type="tertiary"):
                _ask(m, r, d, key, at)


def _name_field(m: AppModel, r: dict[str, Any], key: str) -> str:
    """The name, to change right here, with Gaia's other guess and a word about tables that have it already."""
    t, iid, was = str(r["item_type"]), str(r["item_id"]), str(r.get("business_name") or "")
    field = f"{key}_name_{t}_{iid}_{r['version']}"

    def use(name: str) -> None:
        st.session_state[field] = name

    start = ui._yours(t, iid, r["version"]).get("business_name") or was
    name = ui._typed_in(st.text_input, "Name", start, key=field, max_chars=120)
    if t == "table_meaning":
        others, better = m.tables_called(str(r["asset_id"]), name)
        if others:
            st.markdown(
                f'<div class="gaia-meta">{e(", ".join(ui._short(o) for o in others[:3]))} '
                f"{'has' if len(others) == 1 else 'have'} this name too, so people can't tell them apart.</div>",
                unsafe_allow_html=True,
            )
            st.button(f"Use “{better}”", key=f"{field}_better", on_click=use, args=(better,))
        return name
    other = next(
        (
            x
            for a in _loads(r.get("alternatives_json"))
            if isinstance(a, dict) and (x := str(a.get("business_name") or "")) and x.lower() != name.lower()
        ),
        "",
    )
    if other and name == was and r.get("status") == "needs_owner":
        st.button(f"Use “{other}”", key=f"{field}_other", on_click=use, args=(other,))
    return name


def _ask(m: AppModel, r: dict[str, Any], d: dict[str, Any], key: str, at: int) -> None:
    t, iid = str(r["item_type"]), str(r["item_id"])
    asset = str(r.get("asset") or "")
    who, ask, send = ui.ask_form(m, f"{key}_ask_{t}_{iid}", [asset], str(m.owner_of(asset).reviewer or ""))
    fn = m.reassign if r.get("status") == "needs_owner" else m.send_to_owner
    if send and ui._guard(fn, t, iid, who, ask or None) is not None:
        _decided(
            r, key, at, lambda: ui._remember(key, f"Sent to {who}: {_name(d)}. It waits for them now.", [])
        )


def _decided(r: dict[str, Any], key: str, at: int, remember: Callable[[], None]) -> None:
    """Say it in the panel, then open the draft that takes this one's place."""
    remember()
    ss = st.session_state
    ss[f"{key}_undo"]["side"] = True
    ss[f"{key}_at"] = at
    ss.pop(f"{key}_sel", None)
    ui._recheck_due(str(r["item_type"]))
    ui._run().clear()
    st.rerun()


def _settings(r: dict[str, Any]) -> dict[str, Any]:
    try:
        got = json.loads(r.get("params_json") or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _advice(m: AppModel, r: dict[str, Any]) -> dict[str, Any] | None:
    if not rows_break_it(r):
        return None
    with st.spinner("Looking at the rows that break it…"):
        return m.rule_advice(str(r["item_id"]))


def _buttons(
    m: AppModel,
    r: dict[str, Any],
    d: dict[str, Any],
    text: str | None,
    key: str,
    at: int,
    advice: dict[str, Any] | None = None,
    called: str | None = None,
) -> None:
    """``advice``: what Gaia recommends for a rule that rows break. Its button is the coloured one. ``called``: the
    name as it stands in its box."""
    t, iid = str(r["item_type"]), str(r["item_id"])
    changed = text is not None and text.strip() != str(d["text"]).strip()
    edits: dict[str, Any] = {"description": str(text).strip()} if changed else {}
    if called is not None and called.strip() != str(r.get("business_name") or "").strip():
        changed = True
        edits["business_name"] = called.strip()
    unanswered = False
    rk = f"{key}_{t}_{iid}_{r['version']}"  # so a second click on a draft that is decided does nothing
    problem = key_problem(r) if t == "table_key" else None  # said above the buttons (D-257)
    if asks_if_personal(t, r):
        pii = personal_answer(r, f"{key}_pii_{t}_{iid}_{r['version']}")
        unanswered = pii is None
        edits |= {} if pii is None else {"pii": pii}
    if t == "map_join":
        ui._join_fixed(m, iid)
    if (ask := asks.ask_for(t, r)) and not (t == "map_join" and r.get("fan_out")):
        st.markdown(asks.outcome(ask), unsafe_allow_html=True)
    if ui._is_copies(t, r):
        if said := ui._copies_decision(m, r, key, st.container(key=f"decide2_{key}", horizontal=True)):
            _decided(r, key, at, lambda: None)
        return
    outside = asks.keep_or_put_back(ask)
    other = asks.other_name(r) if t == "column_meaning" else ""
    better = (advice or {}).get("edits")
    if (
        better
        and st.button(
            ui.better_words(r),
            key=f"{rk}_better",
            type="primary",
            icon=":material/check:",
            width="stretch",
        )
        and (res := ui._guard(m.approve, t, iid, edits=better))
    ):
        now = ui._approved_words(res, True, _name(d)).replace("with your changes", "as Gaia recommends")
        _decided(
            r,
            key,
            at,
            lambda: ui._remember(key, now, [(t, iid, int(r["version"]))]),
        )
    # one under the other when the answer is a name: side by side they were cut off after "Use"
    names = "names_" if other or r.get("others") else ""
    with st.container(key=f"decide2_{names}{key}", horizontal=True):
        if t == "map_join" and r.get("fan_out"):  # can't be approved: Gaia tries first (D-160)
            if m.can_run_jobs() and st.button(
                "Fix it for me",
                key=f"{key}_fix",
                type="primary",
                width="stretch",
                disabled=desk.going(m, f"fix_join_{iid}"),
            ):
                ui._fix_join(m, iid)
        elif problem:
            if st.button(
                "Set aside for now",
                key=f"{rk}_later",
                type="primary",
                width="stretch",
                help="It leaves this list. Gaia suggests it again once a check finds the data allows it.",
            ) and ui._guard(m.reject, t, iid, UNTIL_FIXED):
                _decided(
                    r,
                    key,
                    at,
                    lambda: ui._remember_rejected(key, r, f"Set aside until the data is fixed: {_name(d)}."),
                )
        elif st.button(
            f"Use “{r['business_name']}”"
            if other
            else "Save and approve"
            if changed
            else outside.yes
            if outside
            else ui._count_words(str(r["grouping_sql"]))
            if r.get("grouping_sql")
            else f"Use {r['recommends']}"
            if r.get("recommends")
            else "Approve",
            key=f"{rk}_ok",
            type="secondary"
            if better or (advice or {}).get("verdict") in ("reject", "change")
            else "primary",
            icon=":material/check:",
            width="stretch",
            disabled=unanswered
            or (text is not None and not text.strip() and (t != "table_meaning" or bool(d["text"])))
            or (called is not None and not called.strip())
            or (  # already being approved with the others
                desk.going(m, f"approve_{key}")
                and approvable_together(t, r, m.g.cfg.review.bulk_approve_min_confidence)
            ),
        ) and (res := ui._guard(m.approve, t, iid, edits=edits or None)):
            said = ui._approved_words(res, bool(changed), _name(d))
            left = m.review.get(t, iid) if t == "business_rule" else {}
            half = left.get("status") in WAITING
            if half and m.rule_approvals(left)["can_approve"]:
                said = f"The words are approved. Next, its SQL waits in this list: {_name(d)}."
            elif half:
                said = f"The words are approved. An engineer checks its SQL next: {_name(d)}."
            _decided(
                r,
                key,
                at,
                lambda: ui._remember(
                    key,
                    said,
                    [] if half else [(t, iid, int(r["version"]))],
                ),
            )
        if (
            other
            and st.button(
                f"Use “{other}”",
                key=f"{rk}_name2",
                icon=":material/check:",
                width="stretch",
                disabled=text is not None and not text.strip(),
            )
            and ui._guard(m.approve, t, iid, edits={**edits, "business_name": other})
        ):
            gone = [(t, iid, int(r["version"]))]
            _decided(r, key, at, partial(ui._remember, key, f"Approved with the name {other}.", gone))
        for use in r.get("others") or []:
            if st.button(
                f"Use {use['column']}", key=f"{rk}_use_{use['column']}", width="stretch"
            ) and ui._guard(m.approve, t, iid, edits={"transform_expr": use["sql"]}):
                gone = [(t, iid, int(r["version"]))]
                name = f"Approved with {use['column']}: {_name(d)}."
                _decided(r, key, at, partial(ui._remember, key, name, gone))
        if outside:  # an answer, not a mistake to explain
            if st.button(outside.no, key=f"{rk}_no", width="stretch") and ui._guard(
                m.reject, t, iid, f"{outside.no}."
            ):
                said = f"The approved text goes back to Databricks: {_name(d)}."
                _decided(r, key, at, partial(ui._remember, key, said, []))
            return
        no: Literal["primary", "secondary"] = (
            "primary" if (advice or {}).get("verdict") == "reject" else "secondary"
        )
        with st.popover("Reject", width=116, type=no):
            reason = ui._typed_in(
                st.text_input, "Why is it wrong?", ui.reject_reason(advice), key=f"{rk}_why"
            )
            if need.button("Reject it", key=f"{rk}_no", needs=reason) and ui._guard(m.reject, t, iid, reason):
                _decided(r, key, at, lambda: ui._remember_rejected(key, r, f"Rejected: {_name(d)}."))


# Mapping: the join drawn, then the target table line by line ------------------------------------------------
OTHER_MAPPING = ["map_branch", "map_filter", "map_aggregation", "map_precedence", "ref_table"]
HOW = {
    "direct": "Copied as is",
    "rename": "Copied as is",
    "cast": "Changed to the right type",
    "concat": "Put together from several columns",
    "split": "Part of the value",
    "lookup": "Looked up",
    "constant": "The same value on every row",
    "default": "Copied, with a value for blanks",
    "conditional": "Depends on a condition",
    "standardize": "Written one way",
    "convert": "Converted",
    "parse": "Read out of the text",
    "code_map": "Codes turned into names",
    "unmapped": "No source found yet",
}
WAITING = ("proposed", "needs_owner")


def _table_name(asset: Any) -> str:
    return str(asset or "").split(".")[-1]


def mapping_review(m: AppModel, pid: str, key: str, others: int = 0) -> None:
    """One project's joins, drawn with what they do to the rows, and its target table (D-176)."""
    from gaia.ui import build

    _settle_pressed(m, pid, key)
    w = m.mapping_workbench(pid)
    if job_status.state(m, "gaia-map-propose", {"project": pid}).busy:
        # one system's columns are drafted before the next one's, and their keys last: approved now, half a table
        # looks whole and its keys keep a form that the finished draft changes (D-240)
        job_status.watch(m, {"gaia-map-propose": {"project": pid}})
        st.info(
            "Gaia is still working out these mappings. They show up here together when they're ready. "
            "You can leave this page.",
            icon=":material/hourglass_top:",
        )
        if not any(x["status"] in ("approved", "published") for x in w["mappings"]):
            return
    elif not w["mappings"] and (problems := m.propose_status(pid).get("problems")):
        bar = build.strip(
            f"{key}_unmapped",
            f"<b>Gaia couldn't match any column yet.</b> {e(ui._err(str(problems[0])))}",
        )
        if bar.button("Go to Propose mappings", key=f"{key}_unmapped_go", type="tertiary"):
            st.session_state["wizard_mapping"] = 1
            st.rerun()
    if job_status.state(m, "gaia-map-codegen", {"project": pid}).busy:
        job_status.watch(m, {"gaia-map-codegen": {"project": pid}})  # its code is the next thing to look at
    sources = set(_loads(m.project(pid).get("sources_json")))
    rows, in_focus = ui._waiting_rows(m, ["mapping", "map_join", *OTHER_MAPPING], key)
    mine = [
        r
        for r in rows
        if r.get("project_id") == pid or (r["item_type"] == "ref_table" and r.get("source_asset") in sources)
    ]
    if (
        any(missing_part(r) for r in mine if r["item_type"] == "map_branch")
        and m.can_create_mapping_project()
        and not m.read_only()
    ):
        card = m.key_card(pid)  # ``fix_key`` asks it, right below
        mine = [r for r in mine if (r["item_type"], r["item_id"]) != ("map_branch", card)]
    joins = [r for r in mine if r["item_type"] == "map_join"]
    build.fix_key(m, pid, key)
    _open_conditions(m, pid, key)
    _without_join(m, pid, key)
    ui._sure_banner(m, [r for r in mine if r["item_type"] == "mapping"], key, in_focus, look_first=False)
    ui._undo_strip(m, key)
    for r in sorted(
        joins, key=lambda r: not (r.get("fan_out") or json.loads(r.get("fix_json") or "{}").get("summary"))
    ):
        _join(m, r, w["mappings"], key)
    done = [j for j in w["joins"] if j["status"] not in (*WAITING, "rejected", "retired")]
    _target(m, pid, w, key)
    if rest := [t for t in OTHER_MAPPING if any(r["item_type"] == t for r in mine)]:
        st.markdown('<div class="gaia-section">Other choices for this table</div>', unsafe_allow_html=True)
        ids = {(r["item_type"], r["item_id"]) for r in mine}
        ui._review_list(m, rest, f"{key}_other", keep=lambda r: (r["item_type"], r["item_id"]) in ids)
    else:  # the last one was just decided, and its list, which would say so, is gone
        ui._undo_strip(m, f"{key}_other")
    if out := [r for r in w["choices"] if r["item_type"] == "map_filter"]:
        _leaves_out(out, key)
    if picked := [r for r in w["choices"] if r["item_type"] != "map_filter"]:
        with st.expander(f"Other approved choices ({len(picked)})"):
            for r in picked:
                _approved_choice(r, key)
    if done:
        with st.expander(f"Approved join{'s' if len(done) > 1 else ''} ({len(done)})"):
            for j in done:
                d = _join_detail(j)
                st.markdown(_join_picture(j, d, w["mappings"]), unsafe_allow_html=True)
                if st.button("Open the full page", key=f"{key}_openjoin_{j['join_id']}", type="tertiary"):
                    ui._open_item("map_join", str(j["join_id"]))
    if others:
        st.markdown(
            f'<div class="gaia-meta">{others:,} more {"is" if others == 1 else "are"} waiting in other projects. '
            "Pick another project at the top.</div>",
            unsafe_allow_html=True,
        )


def _press(key: str, t: str, iid: str, version: int, said: str) -> None:
    """An Approve in this table was pressed. Kept until it is done: a second press right after it starts the page
    again, and the first one was lost."""
    line = st.session_state.setdefault(f"{key}_pressed", [])
    if all(x[1] != iid for x in line):
        line.append((t, iid, version, said))


def _settle_pressed(m: AppModel, pid: str, key: str) -> None:
    """Do what was pressed, one drawing of the page at a time. A second press draws the page again while the first
    approval is still being saved: both then approved the same mapping, and one was told that someone else had."""
    ss = st.session_state
    turn = ss.setdefault(f"{key}_turn", threading.Lock())
    if not ss.get(f"{key}_pressed") and not ss.get(f"{key}_decided"):
        return
    with turn:
        with snapshot.fresh():  # what this drawing read before it was its turn is old
            w = m.mapping_workbench(pid)
        joins = [{**j, "item_type": "map_join", "item_id": j["join_id"]} for j in w["joins"]]
        _decide_pressed(m, w, joins, key)


def _decide_pressed(m: AppModel, w: dict[str, Any], joins: list[dict[str, Any]], key: str) -> None:
    ss = st.session_state
    line = ss.get(f"{key}_pressed") or []
    done = ss.setdefault(f"{key}_decided", [])
    if not line and not done:
        return
    now = {str(x["mapping_id"]): x for x in w["mappings"]} | {str(j["item_id"]): j for j in joins}
    while line:
        t, iid, version, said = line[0]
        row = now.get(iid) or {}
        if row.get("status") not in WAITING:  # decided already, by the run that this one cut short
            if row.get("status") == "approved" and all(d[1] != iid for d in done):
                done.append((t, iid, version, said))
            line.pop(0)
            continue
        if row.get("version") not in (None, version):  # another draft was written in the meantime
            line.pop(0)
            what = row.get("target_column") or "This join"
            st.warning(
                f"{what} changed while you were looking, so it isn't approved yet. Here is the new draft."
            )
            continue
        ok = ui._guard(m.approve, t, iid)
        line.pop(0)
        if ok is None:  # it says why, or shows the rows to look at first
            break
        done.append((t, iid, version, said))
    if done:
        ss[f"{key}_decided"] = []
        ui._remember(key, " ".join(d[3] for d in done), [(d[0], d[1], d[2]) for d in done])
        for t in {d[0] for d in done}:
            ui._recheck_due(t)
        ui._run().clear()
        st.rerun()


def _open_conditions(m: AppModel, pid: str, key: str) -> None:
    """What the purpose says about the rows and nothing here does. It stays until someone answers it."""
    from gaia.ui.build import strip

    may = m.can_run_jobs() and not m.read_only()
    for x in m.open_conditions(pid):
        n = zlib.crc32(x["words"].encode())  # by its words: the lines move up when one is answered
        bar = strip(
            f"{key}_cond_{n}",
            f"<b>The purpose says: {e(x['words'])}.</b> No filter does this yet. {e(x['why'])}",
        )
        if not may:
            continue
        with bar.popover("Add a filter for it"):
            ui._row_filter_form(m, pid, f"rfc_{n}", x["words"])
        if (
            bar.button("It's fine as it is", key=f"{key}_cond_ok_{n}")
            and ui._guard(m.settle_condition, pid, x["words"]) is not None
        ):
            ui._run().clear()
            st.rerun()


def _without_join(m: AppModel, pid: str, key: str) -> None:
    """The source tables no join leads to. Gaia said nothing about them, and their columns just had no source."""
    from gaia.ui.build import strip

    main, alone = m.tables_without_join(pid)
    may = m.can_run_jobs() and not m.read_only()
    for asset in alone:
        name = _table_name(asset)
        bar = strip(
            f"{key}_nojoin_{zlib.crc32(asset.encode())}",
            f"<b>{e(name)} isn't joined to anything yet.</b> Nothing can be read from it until a join links it to "
            f"{e(_table_name(main))}, or to a table that is joined to {e(_table_name(main))}."
            + (" If you know which columns hold the same key, add the join." if may else ""),
        )
        if may:
            with bar.popover("Add the join"):
                _join_form(m, pid, [a for a in m.project_sources(pid) if a != asset], main, asset, key)


def _join_form(m: AppModel, pid: str, others: list[str], main: str, asset: str, key: str) -> None:
    k = f"{key}_nj_{zlib.crc32(asset.encode())}"
    left = st.selectbox(
        "Join it to",
        others,
        index=others.index(main) if main in others else 0,
        format_func=ui._short,
        key=f"{k}_to",
    )
    a = st.selectbox(
        f"Key column of {_table_name(left)}", m.join_columns(left), index=None, key=f"{k}_l_{left}"
    )
    b = st.selectbox(f"The same key in {_table_name(asset)}", m.join_columns(asset), index=None, key=f"{k}_r")
    st.caption("Gaia tries it on your data and shows how many rows match, before you approve it.")
    if (
        st.button("Measure and add", type="primary", key=f"{k}_go", disabled=not (a and b))
        and ui._guard(m.add_join, pid, left, asset, [(a, b)]) is not None
    ):
        ui._recheck_due("map_join")
        ui._run().clear()
        st.toast(
            "The join is added. After you approve it, press Propose mappings again to fill columns from it.",
            icon=":material/check_circle:",
        )
        st.rerun()


def add_up(m: AppModel, x: dict[str, Any], key: str) -> None:
    """The button for Gaia's advice to add a value up in a table of its own first."""
    from gaia.services.mapping.summed import advised

    if not (said := advised(x)) or not m.can_create_mapping_project() or m.read_only():
        return
    if (
        st.button(f"Draft the table that adds up {said['column']}", key=f"{key}_addup_{x['mapping_id']}")
        and (made := ui._guard(m.add_up_first, str(x["mapping_id"]))) is not None
    ):
        ui._run().clear()
        st.session_state["np_made"] = made["project_id"]
        st.session_state["wizard_mapping"] = 1
        st.toast(
            f"{made['name']} is its own mapping project now. Once its table is built, choose it as a source here in "
            f"place of {_table_name(said['table'])}."
            + (" Its row filters are drafted there. Approve them first." if made.get("filters") else ""),
            icon=":material/check_circle:",
        )
        st.switch_page(ui._pages()["Mapping workbench"])


def _leaves_out(rows: list[dict[str, Any]], key: str) -> None:
    """The filters in force. They take rows out of the new table, so they stay in sight (D-260)."""
    with st.container(key=f"panel_rows_{key}_out"):
        with st.container(key=f"panelhead_{key}_out"):
            st.markdown(
                '<div class="panel-title">Rows this table leaves out</div>'
                '<div class="panel-sub">Open one to see the rows, change it or retire it.</div>',
                unsafe_allow_html=True,
            )
        for r in rows:
            _approved_choice(r, key)


def _approved_choice(r: dict[str, Any], key: str) -> None:
    t, iid = str(r["item_type"]), str(r["item_id"])
    d = describe(r)
    more = "".join(f'<div class="gaia-meta">{x}</div>' for x in [d["body"], *d["facts"]] if x)
    with st.container(
        key=f"prow_{key}_did_{iid}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(f"<b>{d['name']}</b>{more}", unsafe_allow_html=True, width="stretch")
        if st.button("Open", key=f"{key}_did_open_{iid}"):
            ui._open_item(t, iid)


COPIES_SAID = ". The repeated rows are exact copies, so it makes no difference which one is kept."


def _join_detail(r: dict[str, Any]) -> dict[str, Any]:
    fix = json.loads(r.get("fix_json") or "{}")
    imp = json.loads(r.get("row_impact_json") or "{}")
    before, left = int(fix.get("rows_before") or 0), int(imp.get("left_rows") or 0)
    after = int(imp.get("inner_join_rows" if r.get("join_type") == "inner" else "left_join_rows") or 0)
    return {
        "left": left,
        "after": after,
        "before": before,
        "unmatched": int(imp.get("dropped_by_inner") or 0),
        "fan_out": bool(r.get("fan_out")),
        "fixed": bool(fix.get("summary")) and not r.get("fan_out") and before > left,
        "summary": str(fix.get("summary") or ""),
        "copies": bool(fix.get("copies")),
        "unfixed": fix.get("unfixed"),
        "options": fix.get("options") or [],
        "keys": _loads(r.get("keys_json")),
        "measured": bool(imp),
        "changes": str(imp.get("changes") or ""),
    }


def _join_picture(r: dict[str, Any], d: dict[str, Any], mappings: list[dict[str, Any]]) -> str:
    """Two tables with their keys and the columns this project takes, and the line between them."""
    lt, rt = str(r.get("left_asset")), str(r.get("right_asset"))
    used: dict[str, list[str]] = {lt: [], rt: []}
    for x in mappings:
        for ref in _loads(x.get("source_refs_json")):
            asset, col = ".".join(parts_of(ref)[:3]), ".".join(parts_of(ref)[3:])
            if asset in used and col not in used[asset]:
                used[asset].append(col)
    flt = str(r.get("join_filter_sql") or "")

    def table(asset: str, keys: list[str], sub: str) -> str:
        low = {k.lower() for k in keys}
        rest = [c for c in used[asset] if c.lower() not in low]
        if asset == rt and flt.startswith(f"{_table_name(rt)}."):  # the column the fix looks at comes first
            col = flt.split(".", 1)[1].split(" ", 1)[0]
            rest = [col, *(c for c in rest if c != col)]
        return (
            f'<div class="join-tbl"><header><b>{e(ui._short(asset))}</b>{e(sub)}</header>'
            + "".join(f'<div class="key"><span>{e(k)}</span><i>key</i></div>' for k in keys)
            + "".join(f"<div>{e(c)}</div>" for c in rest[:3])
            + (f'<div class="more">{len(rest) - 3} more</div>' if len(rest) > 3 else "")
            + "</div>"
        )

    lk, rk = [str(k[0]) for k in d["keys"]], [str(k[1]) for k in d["keys"]]
    many = d["fan_out"] or d["fixed"]
    matched = d["left"] - d["unmatched"]
    right_sub = (
        "Several rows for some" if many else f"Matches {matched:,} of {d['left']:,}" if d["measured"] else ""
    )
    on = (
        "on both keys"
        if len(lk) == 2
        else f"on {len(lk)} keys"
        if len(lk) > 2
        else "on one key"
        if lk
        else ""
    )
    left_sub = f"{d['left']:,} rows" if d["measured"] else ""
    return (
        f'<div class="join-pic">{table(lt, lk, left_sub)}'
        f'<div class="join-line"><b>{e(str(r.get("join_type") or "").capitalize())} join</b>{on}</div>'
        f"{table(rt, rk, right_sub)}</div>"
    )


def _join_cards(r: dict[str, Any], d: dict[str, Any]) -> str:
    def card(label: str, chip: str, cls: str, n: int, text: str) -> str:
        return (
            f'<div class="join-card"><div><span>{label}</span><span class="gaia-chip {cls}">{chip}</span></div>'
            f"<b>{n:,} rows</b>{text}</div>"
        )

    left = e(ui._short(r.get("left_asset")))
    if not d["measured"]:
        return '<div class="join-cards"><div class="join-card">Not measured yet.</div></div>'
    blank = (
        f"{d['unmatched']:,} have no match and are "
        + ("left out" if r.get("join_type") == "inner" else "kept")
        if d["unmatched"]
        else "Every row finds its match"
    )
    if d["fan_out"]:
        ok = [o for o in d["options"] if o.get("kind") != "aggregate"]
        return (
            '<div class="join-cards">'
            + card(
                "As drafted",
                "Repeats rows",
                "lo",
                d["after"],
                f"{d['after'] - d['left']:,} more than {left} has",
            )
            + '<div class="join-card"><div><span>What could fix it</span></div>'
            + (
                '<ul class="gaia-list">' + "".join(f"<li>{e(str(o['summary']))}</li>" for o in ok) + "</ul>"
                if ok
                else "Gaia hasn't looked for a fix yet."
            )
            + "</div></div>"
        )
    if d["fixed"]:
        return (
            '<div class="join-cards">'
            + card(
                "As drafted",
                "Repeats rows",
                "lo",
                d["before"],
                f"{d['before'] - d['left']:,} more than {left} has",
            )
            + card(
                "With Gaia's fix",
                "One row stays one row",
                "hi",
                d["after"],
                e(d["summary"]) + (COPIES_SAID if d["copies"] else ""),
            )
            + "</div>"
        )
    same = d["after"] == d["left"]
    return (
        '<div class="join-cards">'
        + card(f"In {left}", "Before", "", d["left"], "")
        + card(
            "After the join",
            "One row stays one row" if same else "Fewer rows",
            "hi" if same else "mid",
            d["after"],
            blank,
        )
        + "</div>"
    )


def _join(m: AppModel, r: dict[str, Any], mappings: list[dict[str, Any]], key: str) -> None:
    jid, d = str(r["item_id"]), _join_detail(r)
    left, right = ui._short(r.get("left_asset")), ui._short(r.get("right_asset"))
    if d["fan_out"] or d["fixed"]:
        title = f"This join would repeat rows of {left}"
        sub = str(r.get("rationale") or "")
        if d["fan_out"]:
            sub = f"Some rows match several rows of {right}. It can't be approved like this."
            if d["unfixed"]:
                sub += f" Gaia couldn't fix it: {d['unfixed']}"
    else:
        title, sub = f"Joining {left} to {right}", str(r.get("rationale") or "")
    may = m.review.may(m.actor, r, "map_join", "approve") and not m.read_only()
    ui._join_fixed(m, jid)
    with st.container(key=f"panel_{key}_join_{jid}"):
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="top"):
            st.markdown(
                f'<div class="panel-title">{e(title)}</div><div class="panel-sub">{e(sub)}</div>',
                unsafe_allow_html=True,
                width="stretch",
            )
            act = st.container(horizontal=True, width="content")
            if may:
                with act.popover("Reject"):
                    why = ui._typed_in(st.text_input, "Why is it wrong?", key=f"{key}_why_{jid}")
                    if need.button("Reject it", key=f"{key}_no_{jid}", needs=why) and ui._guard(
                        m.reject, "map_join", jid, why
                    ):
                        ui._remember_rejected(key, r, f"Rejected: {title}.")
                        _again("map_join")
            if m.can_run_jobs():
                # keyed by version: a new measurement is a new join to look at, not to change again
                with act.popover("Change the join", key=f"{key}_change_{jid}_{r['version']}"):
                    _change_join(m, r, d, key)
            if d["fan_out"]:
                if m.can_run_jobs() and act.button(
                    "Fix it for me",
                    key=f"{key}_fix_{jid}",
                    type="primary",
                    disabled=desk.going(m, f"fix_join_{jid}"),
                ):
                    ui._fix_join(m, jid)
            elif may:
                act.button(
                    "Use Gaia's fix" if d["fixed"] else "Approve",
                    key=f"{key}_ok_{jid}",
                    type="primary",
                    on_click=_press,
                    args=(key, "map_join", jid, int(r["version"]), "Join approved."),
                )
            elif not may and not m.read_only():
                act.markdown('<div class="gaia-meta">Waiting for an engineer.</div>', unsafe_allow_html=True)
        if may and not d["fan_out"] and (ask := asks.ask_for("map_join", r)):
            st.markdown(asks.head(ask), unsafe_allow_html=True)
        if d["changes"]:
            st.warning(d["changes"], icon=":material/warning:")
        st.markdown(
            f'<div class="join">{_join_picture(r, d, mappings)}{_join_cards(r, d)}</div>',
            unsafe_allow_html=True,
        )


def _again(item_type: str) -> None:
    ui._recheck_due(item_type)
    ui._run().clear()
    st.rerun()


def _filter_example(r: dict[str, Any]) -> str:
    """A filter on a column the joined table has: the join's own, so a copy of the example runs."""
    pairs = [x for x in _loads(r.get("keys_json")) if isinstance(x, list) and len(x) > 1]
    return f"{_table_name(r.get('right_asset'))}.{pairs[0][1]} IS NOT NULL" if pairs else ""


def _change_join(m: AppModel, r: dict[str, Any], d: dict[str, Any], key: str) -> None:
    jid = str(r["item_id"])
    for o in d["options"]:
        if o.get("kind") == "aggregate" or o.get("summary") == d["summary"]:
            continue
        rate = f" ({float(o['match_rate']):.0%} of rows match)" if o.get("match_rate") is not None else ""
        if (
            st.button(
                f"{o['summary']}{rate}", key=f"{key}_opt_{o.get('id', o['kind'])}_{jid}", width="stretch"
            )
            and ui._guard(m.revise_join, jid, fix=o.get("id", o["kind"])) is not None
        ):
            _again("map_join")
    adv = m.join_advice(r)
    imp = json.loads(r.get("row_impact_json") or "{}")
    jt = st.radio(
        "Which rows stay",
        ["left", "inner"],
        index=1 if r.get("join_type") == "inner" else 0,
        format_func=lambda t: ui._join_choice_label(adv, t, imp),
        key=f"{key}_jt_{jid}",
    )
    for k in ("why", "note", "other_table"):
        if adv.get(k):
            st.caption(ui.shell._plain(str(adv[k])))
    flt = st.text_input(
        f"Only join these rows of {_table_name(r.get('right_asset'))} (SQL, optional)",
        str(r.get("join_filter_sql") or ""),
        placeholder=_filter_example(r),
        key=f"{key}_jf_{jid}",
    )
    st.caption("Gaia measures the rows again before you approve.")
    if (
        st.button("Measure again", key=f"{key}_jm_{jid}")
        and ui._guard(m.revise_join, jid, join_type=jt, join_filter_sql=flt) is not None
    ):
        _again("map_join")


# What the step that groups the rows does to a column, by how its SQL starts
GROUPED = (
    ("SUM(", "Added up"),
    ("COUNT(", "Counted"),
    ("AVG(", "Averaged"),
    ("MAX(CASE WHEN", "Taken from the matching row"),
    ("MAX_BY(", "Taken from one row"),
    ("MAX(", "The largest value"),
)


def _grouped(w: dict[str, Any]) -> dict[str, str]:
    """Target column -> what grouping the rows does to it. A column Gaia fills there has no source of its own,
    and would read as having nothing (D-269)."""
    out: dict[str, str] = {}
    for a in w.get("grouping") or []:
        for x in _loads(a.get("aggregates_json")):
            expr = str(x.get("expr") or "").upper()
            word = next((said for start, said in GROUPED if expr.startswith(start)), "Worked out")
            out[str(x.get("target_column") or "").lower()] = f"{word} when rows are grouped"
    return out


def _unjoined(w: dict[str, Any]) -> set[str]:
    """The tables of the project whose join was turned down: a column can't come from one of them."""
    ends = {
        s: {str(j["right_asset"]) for j in w["joins"] if (j["status"] == "rejected") is s}
        for s in (True, False)
    }
    return ends[True] - ends[False]


def _how(x: dict[str, Any], main: str, grouped: str = "", unjoined: set[str] | None = None) -> str:
    t, expr = str(x.get("transform_type") or ""), str(x.get("transform_expr") or "")
    refs = [".".join(str(r).split(".")[:3]) for r in _loads(x.get("source_refs_json"))]
    if t == "unmapped" and x.get("status") in ("approved", "published"):
        return "Stays empty"
    if unjoined and (off := next((r for r in refs if r in unjoined), None)):
        return f"From {e(_table_name(off))}, but its join was rejected"
    if grouped and t in ("direct", "rename", "cast", "unmapped", "derive"):
        return e(grouped)
    if t in ("direct", "rename", "lookup") and refs and main and refs[0] != main:
        return f"From the joined {e(_table_name(refs[0]))}"
    if t == "constant" and expr:
        return f'{e(HOW[t])}: <span class="mono">{e(expr)}</span>'
    if t in HOW and t not in ("conditional", "concat"):
        return e(HOW[t])
    return f'<span class="mono clip" title="{e(expr)}">{e(expr or HOW.get(t, t))}</span>'


def _target(m: AppModel, pid: str, w: dict[str, Any], key: str) -> None:
    """The table being built: each column, where it comes from, how, and whether it's agreed."""
    entities = list(dict.fromkeys(str(t["target_entity"]) for t in w["targets"]))
    by: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for x in w["mappings"]:
        by.setdefault((str(x["target_entity"]), str(x["target_column"])), []).append(x)
    lefts = [str(j["left_asset"]) for j in w["joins"]]
    grain, grouped, gone = _grain(m, pid), _grouped(w), _unjoined(w)
    for n, entity in enumerate(entities):
        with st.container(key=f"panel_rows_{key}_target_{n}"):
            with st.container(
                key=f"panelhead_{key}_target_{n}",
                horizontal=True,
                horizontal_alignment="distribute",
                vertical_alignment="center",
            ):
                st.markdown(
                    f'<div class="panel-title">{e(entity)}</div>'
                    + (f'<div class="panel-sub">{e(grain)}</div>' if grain else ""),
                    unsafe_allow_html=True,
                    width="content",
                )
                if n == 0 and m.can_run_jobs():
                    with st.popover("Add a row filter"):
                        ui._row_filter_form(m, pid)
            with st.container(key=f"thead_{key}_target_{n}"):
                st.markdown(
                    '<div class="row5"><div>Target column</div><div>Comes from</div><div>How</div>'
                    "<div>Status</div></div>",
                    unsafe_allow_html=True,
                )
            for t in (t for t in w["targets"] if str(t["target_entity"]) == entity):
                found = by.get((entity, str(t["target_column"]))) or [{}]
                for x in found:
                    does = "" if len(found) > 1 else grouped.get(str(t["target_column"]).lower(), "")
                    _target_row(m, t, x, lefts[0] if lefts else "", len(found) > 1, key, does, gone)
                    if x.get("status") in WAITING:
                        add_up(m, x, key)


def _grain(m: AppModel, pid: str) -> str:
    import yaml

    try:
        doc = yaml.safe_load(str(m.project(pid).get("target_model_yaml") or "")) or {}
    except yaml.YAMLError:
        return ""
    if not isinstance(doc, dict):
        return ""
    text = str(doc.get("grain") or doc.get("description") or "").strip()
    return text[:1].upper() + text[1:]


def _target_row(
    m: AppModel,
    t: dict[str, Any],
    x: dict[str, Any],
    main: str,
    several: bool,
    key: str,
    grouped: str = "",
    unjoined: set[str] | None = None,
) -> None:
    mid = str(x.get("mapping_id") or "")
    waiting = x.get("status") in WAITING
    refs = [".".join(parts_of(r)[2:]) for r in _loads(x.get("source_refs_json"))]
    counted = x.get("transform_type") == "unmapped" and grouped
    # COUNT(*) reads the rows and no column of them
    written = x.get("transform_type") != "unmapped" and bool(str(x.get("transform_expr") or "").strip())
    agreed_blank = x.get("transform_type") == "unmapped" and x.get("status") in ("approved", "published")
    none = "No column needed" if written or counted else "No column" if agreed_blank else "Nothing yet"
    tag = '<span class="keytag">key</span>' if t.get("is_business_key") else ""
    frm = (
        f'<br><span class="gaia-meta">from {e(str(x["branch_id"]).rsplit(":", 1)[-1])}</span>'
        if several
        else ""
    )
    status = str(x.get("status") or "")
    chip = {"approved": ("Approved", "hi"), "published": ("Built", "hi"), "rejected": ("Rejected", "lo")}
    word, cls = ("Waiting", "mid") if waiting else chip.get(status, ("Not mapped yet", ""))
    who = f' title="For {e(str(x["assigned_to"]))}"' if x.get("assigned_to") else ""
    # an open question stands here too: behind Details, a bare Approve would answer it unread
    asked = str(x.get("question_for_owner") or "") if waiting else ""
    asked = f'<div class="gaia-meta">{e(asked)}</div>' if asked else ""
    with st.container(
        key=f"trow_{key}_{mid or t['target_column']}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            f'<div class="row5"><div><span class="mono ink">{e(str(t["target_column"]))}</span>{tag}{frm}</div>'
            f'<div class="mono">{"<br>".join(e(r) for r in refs) or none}</div>'
            f"<div>{_how(x, main, grouped, unjoined) if x else ''}</div>"
            f'<div><span class="gaia-chip {cls}"{who}>{word}</span></div></div>' + asked,
            unsafe_allow_html=True,
            width="stretch",
        )
        act = st.container(
            horizontal=True,
            width=200,
            horizontal_alignment="right",
            key=f"small_{key}_{mid or t['target_column']}",
        )
        if not mid:
            return
        # nothing fills it: agreed for a column that may be blank, and a question for one that may not
        blank = x.get("transform_type") == "unmapped"
        needed = t.get("required") or t.get("is_business_key")
        # what grouping the rows fills it with: approving saves that SQL, so the count isn't thrown away
        filled = m.grouping_sql(x) if blank and grouped else ""
        may = waiting and (bool(filled) or not (blank and (needed or grouped))) and not m.read_only()
        may = may and m.review.may(m.actor, x, "mapping", "approve")
        thr = m.g.cfg.review.bulk_approve_min_confidence
        # a question with two columns to choose from isn't answered by a bare Approve
        choose = bool(may and not filled and m.source_choices(x))
        may = may and not choose
        said = "Choose the column" if choose else "Details" if waiting else "Change"
        if act.button(said, key=f"{key}_open_{mid}", type="tertiary"):
            ui._open_item("mapping", mid)
        if may:
            act.button(
                ui._count_words(filled) if filled else "Leave it empty" if blank else "Approve",
                key=f"{key}_ok_{mid}",
                disabled=desk.going(m, f"approve_{key}")
                and approvable_together("mapping", {"item_type": "mapping", **x}, thr),
                on_click=_press,
                args=(
                    key,
                    "mapping",
                    mid,
                    int(x["version"]),
                    f"{t['target_column']} {'stays empty' if blank and not filled else 'approved'}.",
                ),
            )


# Governance: the queue, and one change with what each side sees --------------------------------------------
QUEUE = 5


def access_review(m: AppModel, key: str, **narrow: Any) -> None:
    """Access changes, one at a time: who sees what before and after, then the decision (D-176)."""
    rows, in_focus = ui._waiting_rows(m, ["gov_control"], key, **narrow)
    said = st.session_state.get(f"{key}_said")
    ss = st.session_state
    pressed = ss.pop(f"{key}_pressed", None)
    if not rows:
        if pressed:
            _not_saved(pressed)
        elif said:
            _said(said, key)
        ui._nothing_waiting(m, in_focus)
        return
    ids = [str(r["item_id"]) for r in rows]
    at = (
        ids.index(ss[f"{key}_sel"])
        if ss.get(f"{key}_sel") in ids
        else min(int(ss.get(f"{key}_at", 0)), len(ids) - 1)
    )

    if pressed and pressed[0] != ids[at]:
        # it left the list between the page being drawn and the click, so the button that was pressed is gone
        _not_saved(pressed)

    def pick(i: int) -> None:
        ss[f"{key}_sel"], ss[f"{key}_at"] = ids[i], i
        ss.pop(f"{key}_said", None)

    def more() -> None:
        ss[f"{key}_shown"] = shown + 2 * QUEUE

    shown = max(int(ss.get(f"{key}_shown", QUEUE)), at + 1)
    # said here, not after the click on Approve, and with the way there
    missing = m.access_changes_need() if m.can_approve_access() and not m.read_only() else None
    if missing:
        from gaia.ui.build import strip

        needs = missing if "tag" in missing else missing.replace(" (Settings → Modules → Governance)", "")
        bar = strip(
            f"{key}_first",
            f"<b>{e(needs)}</b> You can read these changes now, and approve them once that is chosen.",
        )
        # the tag is the one choice that isn't in that step, but in Settings
        if m.is_admin() and "tag" not in missing and bar.button("Choose it now", key=f"{key}_choose"):
            ss["wizard_governance"] = 0
            st.switch_page(ui._pages()["Governance"])
    left, right = st.columns([1, 2.85], gap="medium")
    with left.container(key=f"panel_rows_{key}"):
        n = len(rows)
        with st.container(key=f"panelhead_{key}", vertical_alignment="center"):
            st.markdown(
                f'<div class="panel-title">{n:,} change{"" if n == 1 else "s"} to review</div>',
                unsafe_allow_html=True,
            )
            if (
                n > 1
                and not missing
                and not m.read_only()
                and m.can_approve_access()
                and st.button("Approve several", key=f"{key}_several")
            ):
                _several(m, key)
        for i, r in enumerate(rows[:shown]):
            c = float(r.get("confidence") or 0)
            sure = (
                f'<span class="gaia-chip">{"By a person" if str(r["proposed_by"]).startswith("user:") else "Put back"}</span>'
                if ui.access_from(r)
                else f'<span class="gaia-chip {ui._conf_word(c)[1]}">{ui._conf_word(c)[0].split()[0]}</span>'
            )
            with st.container(key=f"pick_{'on_' if i == at else ''}{key}_{i}"):
                st.markdown(
                    f'<div class="rowq"><div><b>{e(str(r.get("title") or ""))}</b><span class="mono">'
                    f"{e(ui._short(r.get('asset_id')))}</span></div>{sure}</div>",
                    unsafe_allow_html=True,
                )
                st.button(f"Open {r.get('title')}", key=f"{key}_pick_{i}", on_click=pick, args=(i,))
        if n > shown:
            with st.container(key=f"more_{key}"):
                st.button(f"Show {n - shown} more", key=f"{key}_more", on_click=more, type="tertiary")
    with right:
        if said:  # not the next change: its Approve button would be where this one's was just pressed
            _said(said, key)
            st.button("Go to the next one", key=f"{key}_next", on_click=pick, args=(at,))
            return
        _access_change(m, ids[at], key, at)


def _not_saved(pressed: tuple[str, str]) -> None:
    st.warning(
        f"Nothing was saved for {pressed[1]}. Gaia was updating it at that moment. It comes back to this list in a few "
        "seconds: open it and decide again.",
        icon=":material/warning:",
    )


def _warned(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Each warning of the ticked changes once, whole, with the changes it is about when it isn't all of them."""
    about: dict[str, list[str]] = {}
    for r in rows:
        for w in r["warnings"]:
            about.setdefault(w, []).append(f"{r['title']} in {ui._short(r['asset'])}")
    out = []
    for w, whose in sorted(about.items(), key=lambda x: len(x[1])):
        more = f" and {len(whose) - 3:,} more" if len(whose) > 3 else ""
        out.append((w, f" ({', '.join(whose[:3])}{more})" if len(whose) < len(rows) else ""))
    return out


def _same_ending(said: list[str]) -> tuple[list[str], str]:
    """What each row says without the last sentences that are in every one of them, and those sentences: they hide
    what differs."""
    parts = [re.split(r"(?<=\.) (?=[A-Z])", x) for x in said]
    n = 0
    while len(said) > 1 and all(len(p) > n + 1 for p in parts) and len({p[-1 - n] for p in parts}) == 1:
        n += 1
    if not n:
        return said, ""
    return [" ".join(p[:-n]) for p in parts], " ".join(parts[0][-n:])


@st.dialog("Approve several changes", width="large", on_dismiss=redraw.closed(endings=("_pickmany",)))
def _several(m: AppModel, key: str) -> None:
    rows = m.controls_to_approve()
    if not rows:
        st.markdown("Gaia is still checking these against the tables. Try again in a few minutes.")
        return
    st.markdown(
        "Tick the ones to approve. To tick all of them, move the mouse to the top left corner of the list and tick the box there. Nobody's data is changed or removed: "
        "this decides who sees the real values."
    )
    says, same = _same_ending([str(r["summary"]) for r in rows])
    if same:
        st.markdown(f"For all of these: {ui._plain(same)}")
    picked = st.dataframe(
        pd.DataFrame(
            [
                {
                    "Change": r["title"],
                    "Table": r["asset"],
                    "How sure": f"{int(r['sure'] * 100 + 1e-6)}%" if r["sure"] is not None else "Asked for",
                    "Who sees what after this": words,
                }
                for r, words in zip(rows, says, strict=True)
            ]
        ),
        hide_index=True,
        width="stretch",
        row_height=76,  # room for the whole sentence, which wraps
        column_config={
            "Change": st.column_config.TextColumn(width="small"),
            "Table": st.column_config.TextColumn(width="medium"),
            "How sure": st.column_config.TextColumn(width="small"),
            "Who sees what after this": st.column_config.TextColumn(width="large"),
        },
        height=min(460, 38 + 76 * len(rows)),
        on_select="rerun",
        selection_mode="multi-row",
        key=f"{key}_pickmany",
    )
    chosen = [rows[i] for i in picked["selection"]["rows"] if i < len(rows)]
    ids = [r["id"] for r in chosen]
    n = len(ids)
    if warned := _warned(chosen):
        items = "".join(f"<li>{e(w)}{e(where)}</li>" for w, where in warned)
        st.markdown(_note(f"<b>Before you approve</b><ul>{items}</ul>", "warning"), unsafe_allow_html=True)
    else:
        st.markdown(
            '<div class="gaia-meta">What to know before you approve shows here for the ones you tick.</div>',
            unsafe_allow_html=True,
        )
    if not st.button(
        f"Approve {n:,} change{'' if n == 1 else 's'}" if n else "Approve",
        type="primary",
        disabled=not n,
        key=f"{key}_many_ok",
    ):
        return
    bar = st.progress(0.0, "Approving…")
    out = ui._guard(m.approve_controls, ids, lambda i, of: bar.progress(i / of, f"Approved {i:,} of {of:,}"))
    if out is None:
        return
    done, left = out
    said = f"{len(done):,} approved. Gaia applies them in a few minutes."
    if left:
        said += f" {len(left):,} still wait: {next(iter(left.values()))}"
    st.session_state[f"{key}_said"] = said
    ui._run().clear()
    ui._done(said)


def _said(text: str, key: str) -> None:
    with st.container(key=f"okstrip_{key}"):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;{e(text)}', unsafe_allow_html=True
        )


def _bullets(title: str, lines: list[str]) -> str:
    return (
        f'<div><div class="gaia-label">{e(title)}</div><ul class="gaia-list">'
        + "".join(f"<li>{e(x)}</li>" for x in lines)
        + "</ul></div>"
    )


def _access_change(m: AppModel, cid: str, key: str, at: int) -> None:
    from gaia.services.governance import control_of

    d = m.item("gov_control", cid)
    row, c = d["row"], d["control"]
    col, conf = str(row.get("column_name") or ""), float(row.get("confidence") or 0)
    by_person = str(row.get("proposed_by") or "").startswith("user:")
    ui._crumb(col or str(row.get("title") or ""))
    with st.container(key="panel_rows_gv_detail"):
        with st.container(key=f"pad_{key}"):
            where = " · ".join(e(x) for x in (col, str(row.get("asset_id") or "")) if x)
            st.markdown(
                f'<div class="side-title big"><b>{e(str(row.get("title") or ""))}</b>'
                + (
                    f'<span class="gaia-chip">Asked for by {e(c["proposer"])}</span></div>'
                    if by_person
                    else f'<span class="gaia-chip">{ui.access_from(row)}</span></div>'
                    if ui.access_from(row)
                    else f'<span class="gaia-chip {ui._conf_word(conf)[1]}">{ui._conf_word(conf)[0]}</span></div>'
                )
                + f'<span class="mono">{where}</span>',
                unsafe_allow_html=True,
            )
            if ask := asks.ask_for("gov_control", row):
                st.markdown(asks.head(ask), unsafe_allow_html=True)
            ui._sees(row, c)
            impact = c["impact"]
            why = [re.sub(r" \([a-z_]+=[a-z_]+\)", "", str(x)) for x in d["evidence"] if x]
            # a person's reason is in the box above already
            two = [_bullets("Why Gaia suggests it", why)] if any(why) and not (by_person and ask) else []
            if impact.get("days") is not None:
                two.append(_bullets(f"Who read it in the last {impact['days']} days", _readers(impact)))
            if two:
                st.markdown(f'<div class="two">{"".join(two)}</div>', unsafe_allow_html=True)
            if impact.get("warnings"):
                items = "".join(f"<li>{e(str(w))}</li>" for w in impact["warnings"])
                st.markdown(
                    _note(f"<b>Before you approve</b><ul>{items}</ul>", "warning"), unsafe_allow_html=True
                )
            if row["operation"] == "apply" and (home := control_of(row).function_schema):
                st.markdown(
                    f'<div class="gaia-meta">The {"mask" if row["kind"] == "mask" else "filter"} is a function that Gaia '
                    f"keeps in the schema <b>{e(home)}</b>. Don't delete that schema: the table can't be read without "
                    "it.</div>",
                    unsafe_allow_html=True,
                )
            if c["unchecked"]:
                if row.get("publish_error"):
                    st.error(
                        f"Gaia couldn't check this against the table: {ui._err(str(row['publish_error']))}"
                    )
                else:
                    ui._still_checking(m)
            elif row.get("publish_error"):
                st.error(ui._err(str(row["publish_error"])))
            if c["statements"]:
                with st.expander("See the exact SQL Gaia runs"):
                    st.code(";\n\n".join(c["statements"]) + ";", language="sql", wrap_lines=True)
            if st.button("Open the full page", key=f"{key}_open", type="tertiary"):
                ui._open_item("gov_control", cid)
        if not m.read_only():
            with st.container(key=f"tfoot_{key}"):
                _decide_access(m, row, c, key, at)


def _readers(impact: dict[str, Any]) -> list[str]:
    readers = impact.get("readers")
    if readers is None:
        return ["Gaia couldn't read who uses this table."]
    if not readers:
        return ["Nobody."]
    more = int(impact.get("readers_total") or 0) - len(readers)
    return [str(x) for x in readers] + ([f"{more:,} more"] if more > 0 else [])


def _other_mask(m: AppModel, row: dict[str, Any], c: dict[str, Any], key: str) -> None:
    """Hide the column another way without turning the suggestion down first."""
    cid, col = str(row["control_id"]), str(row["column_name"])
    p = json.loads(str(row.get("params_json") or "{}"))
    now = str(p.get("strategy") or "")
    ways = m.mask_ways(str(row["asset_id"]), col)
    with st.popover("Hide it another way"):
        pick = st.radio(  # a list would cut the longer ones off
            "What others see",
            ways,
            index=ways.index(now) if now in ways else None,
            format_func=lambda x: ui.STRATEGY_LABEL[x] + (" (now)" if x == now else ""),
            key=f"{key}_how_{cid}",
        )
        if st.button("Change it", key=f"{key}_how_ok", disabled=not pick or pick == now) and pick:
            values: dict[str, Any] = {"column": col, "strategy": pick}
            if p.get("groups_from") == "chosen":
                values["groups"] = p.get("clear_groups") or []
            # Gaia's own reasons stay with it: the way it is hidden is all that changed
            said = [str(row.get("rationale") or "")]
            if not ui.access_from(row):
                said += c["evidence"]
            why = " ".join(f"{x.rstrip('.')}." for x in said if x) or "Hidden another way"
            if ui._guard(m.propose_control, "mask", str(row["asset_id"]), values, why) is not None:
                ui._run().clear()
                ui._done(f"Changed. Others will see {STRATEGIES[pick]}. Approve it when Gaia has checked it.")


def _decide_access(m: AppModel, row: dict[str, Any], c: dict[str, Any], key: str, at: int) -> None:
    cid, title = str(row["control_id"]), str(row.get("title") or "")

    def press() -> None:
        st.session_state[f"{key}_pressed"] = (cid, title)

    def decided(text: str) -> None:
        ss = st.session_state
        ss[f"{key}_said"], ss[f"{key}_at"] = text, at
        ss.pop(f"{key}_sel", None)
        ui._run().clear()
        ui._done(text)  # seen wherever the page is scrolled to; the strip at the top stays

    if not c["can_approve"]:
        mine = c["proposer"] == m.actor.name
        who = (
            ", ".join(c["approvers"])
            or "nobody else yet. An admin adds them in Settings, under Users and roles"
        )
        st.markdown(
            f'<div class="gaia-meta">{"You proposed this, so someone else approves it" if mine else "Someone who approves access decides this"}: '
            f"{e(who)}.</div>",
            unsafe_allow_html=True,
        )
        if mine:
            with st.popover("Withdraw it"):
                why = ui._typed_in(st.text_input, "Why?", key=f"{key}_wd_{cid}")
                if need.button("Withdraw", key=f"{key}_wdgo_{cid}", needs=why, on_click=press) and ui._guard(
                    m.reject, "gov_control", cid, why
                ):
                    decided(f"Withdrawn: {title}.")
        return
    with st.container(horizontal=True, vertical_alignment="center"):
        if row["kind"] == "mask" and row["operation"] == "apply" and not c["unchecked"]:
            _other_mask(m, row, c, key)
        note = ui._typed_in(
            st.text_input,
            "Note",
            key=f"{key}_note_{cid}",
            placeholder="Add a note (optional)",
            label_visibility="collapsed",
            width="stretch",
        )
        with st.popover("Reject"):
            why = ui._typed_in(st.text_input, "Why is it wrong?", key=f"{key}_why_{cid}")
            if need.button("Reject it", key=f"{key}_no_{cid}", needs=why, on_click=press) and ui._guard(
                m.reject, "gov_control", cid, why
            ):
                decided(m.where_rejected(cid, title))
        # the id is in every key: a press must never count for the change that took this one's place
        if st.button(
            "Approve and apply",
            key=f"{key}_ok_{cid}",
            type="primary",
            disabled=c["unchecked"] or bool(c["needs"]),
            help=c["needs"],
            on_click=press,
        ):
            with st.spinner("Applying…"):
                out = ui._guard(m.approve, "gov_control", cid, note=note or None)
            if out is not None:
                now = (m.review.get("gov_control", cid) or {}).get("status")
                decided(
                    {
                        "published": f"Done: {title}. It is off now, and it is listed under Taken off in the step Watch for changes."
                        if row["operation"] == "remove"
                        else f"In place: {title}. To take it off again, open it under Kept in place, in the step Watch for changes, and propose removing it.",
                        "approved": f"Approved: {title}. Gaia applies it in a few minutes.",
                        "rejected": f"Not applied: {title}. "
                        + str((m.review.get("gov_control", cid) or {}).get("publish_error") or "")
                        + " It is under Turned down, where you can propose it again.",
                    }.get(str(now), f"The table changed since, so this came back to you: {title}.")
                )
    st.markdown(
        '<div class="gaia-meta">Gaia reads the table again first. If it changed since, this comes back to you '
        "instead.</div>",
        unsafe_allow_html=True,
    )
