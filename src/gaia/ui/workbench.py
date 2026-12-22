"""The list beside its detail (D-176): pick a draft on the left, read why and decide on the right."""

from __future__ import annotations

import html
import json
from collections.abc import Callable
from typing import Any

import streamlit as st

from gaia.domain.keys import approval_problem, checks_of, columns_of
from gaia.ui import screens as ui
from gaia.ui.model import AppModel

MEANING_TYPES = ["table_meaning", "table_description", "table_key", "column_meaning"]
PAGE = 8
PERSONAL = {"yes": "Personal data.", "likely": "Likely personal data.", "possible": "May be personal data."}
e = html.escape


def _loads(v: Any) -> list[Any]:
    out = json.loads(v) if isinstance(v, str) and v else v
    return out if isinstance(out, list) else []


def describe(r: dict[str, Any]) -> dict[str, Any]:
    """What one waiting draft says, in the words of the list: name, technical name, table, text."""
    t = str(r["item_type"])
    table = ui._short(r.get("asset_id"))
    label = str(r.get("table_label") or table)
    d: dict[str, Any] = {"mono": table, "table": "", "text": str(r.get("description") or ""), "edits": True}
    if t == "column_meaning":
        col = str(r.get("column_name") or "")
        d |= {"name": str(r.get("business_name") or col), "mono": col, "table": table}
    elif t == "table_meaning":
        d["name"] = str(r.get("business_name") or table)
    elif t == "table_description":
        d["name"] = f"Description of {label}"
    else:  # table_key
        cols, d["edits"] = ", ".join(columns_of(r)), False
        if r.get("kind") == "primary":
            d |= {"name": f"{cols} identifies each row", "text": approval_problem(r) or ui.KEY_EFFECT}
        else:
            d |= {
                "name": f"{label} points to {ui._short(r.get('ref_asset'))}",
                "mono": cols,
                "table": table,
                "text": ui.orphan_note(checks_of(r)),
            }
    return d


def _personal(r: dict[str, Any]) -> str:
    pii = str(r.get("pii") or "none")
    if pii in ("", "none"):
        return ""
    return (
        f'<span class="gaia-chip {"mid" if pii != "possible" else ""}">{e(ui.PII_LABEL.get(pii, pii))}</span>'
    )


def _note(text: str, icon: str = "shield") -> str:
    return f'<div class="gaia-note"><span class="gmi" aria-hidden="true">{icon}</span><div>{text}</div></div>'


def meanings_review(m: AppModel, key: str, *, only: set[str] | None = None) -> None:
    rows, in_focus = ui._waiting_rows(m, MEANING_TYPES, key, only=only)
    if not rows:
        ui._undo_strip(m, key)
        ui._nothing_waiting(in_focus)
        return
    rows, closer = ui._sure_banner(m, rows, key, None, in_focus)
    if not _from_side(key):
        ui._undo_strip(m, key)
    _list_and_side(m, rows, key, closer)


def _from_side(key: str) -> bool:
    """Whether the last decision was made in the side panel, which then says it."""
    return bool((st.session_state.get(f"{key}_undo") or {}).get("side"))


@st.fragment
def _list_and_side(m: AppModel, rows: list[dict[str, Any]], key: str, closer: bool) -> None:
    """Picking, filtering and paging redraw only this part, from the rows already read."""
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
            tables = sorted({str(r.get("asset_id") or "") for r in rows})
            if ss.get(f"{key}_table") not in ("", *tables):
                ss.pop(f"{key}_table", None)
            table = tools.selectbox(
                "Table",
                ["", *tables],
                key=f"{key}_table",
                format_func=lambda a: ui._short(a) if a else "All tables",
                label_visibility="collapsed",
                width=190,
            )
        shown = [(r, describe(r)) for r in rows if not table or r.get("asset_id") == table]
        if words := (text or "").lower().split():
            shown = [
                (r, d)
                for r, d in shown
                if all(w in f"{d['name']} {d['mono']} {d['table']} {d['text']}".lower() for w in words)
            ]
        n = len(shown)
        what = f"need{'s' if n == 1 else ''} a closer look" if closer else "waiting"
        title.markdown(
            f'<div class="panel-title">{n:,} {what}</div>', unsafe_allow_html=True, width="content"
        )
        pages = max(1, -(-n // PAGE))
        page = min(int(ss.get(f"{key}_page", 0)), pages - 1)
        here = shown[page * PAGE : (page + 1) * PAGE]
        cur = _current(here, key)
        if not here:
            with st.container(key=f"prow_{key}_none"):
                st.markdown("Nothing matches. Clear the filter to see the rest.")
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


def _current(here: list[tuple[dict[str, Any], dict[str, Any]]], key: str) -> int | None:
    """The picked row; once it's decided, the one that took its place."""
    if not here:
        return None
    ss = st.session_state
    ids = [str(r["item_id"]) + r["item_type"] for r, _ in here]
    if ss.get(f"{key}_sel") in ids:
        return ids.index(ss[f"{key}_sel"])
    return min(int(ss.get(f"{key}_at", 0)), len(here) - 1)


def _rows(here: list[tuple[dict[str, Any], dict[str, Any]]], cur: int | None, key: str) -> None:
    def pick(rid: str, i: int) -> None:
        st.session_state[f"{key}_sel"], st.session_state[f"{key}_at"] = rid, i

    with st.container(key=f"thead_{key}"):
        st.markdown(
            '<div class="row3"><div>Meaning</div><div>Draft description</div><div>Personal data</div></div>',
            unsafe_allow_html=True,
        )
    for i, (r, d) in enumerate(here):
        rid = str(r["item_id"]) + r["item_type"]
        with st.container(key=f"pick_{'on_' if i == cur else ''}{key}_{i}"):
            st.markdown(
                f'<div class="row3"><div><b>{e(d["name"])}</b><span class="mono">{e(d["mono"])}</span></div>'
                f'<div class="txt">{e(d["text"])}</div><div>{_personal(r)}</div></div>',
                unsafe_allow_html=True,
            )
            st.button(f"Open {d['name']}", key=f"{key}_pick_{i}", on_click=pick, args=(rid, i))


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
    t, iid = str(r["item_type"]), str(r["item_id"])
    thr = m.g.cfg.review.bulk_approve_min_confidence
    where = " · ".join(e(x) for x in (d["mono"], d["table"]) if x)
    st.markdown(
        f'<div class="side-title"><b>{e(d["name"])}</b>{ui._conf_chip(r.get("confidence"), thr)}</div>'
        f'<span class="mono">{where}</span>',
        unsafe_allow_html=True,
    )
    wid = f"{key}_text_{t}_{iid}_{r['version']}"
    may = m.review.may(m.actor, r, t, "approve") and not m.read_only()
    text = d["text"]
    if d["edits"] and may:
        text = st.text_area("Description", d["text"], key=wid, height=112, max_chars=1000)
    else:
        st.markdown(
            f'<div class="gaia-label">{"Description" if d["edits"] else "What it means"}</div>'
            f'<div class="txt">{e(d["text"])}</div>',
            unsafe_allow_html=True,
        )
    why = [str(x) for x in (r.get("rationale"), *_loads(r.get("evidence_json"))) if x][:5]
    if why:
        st.markdown(
            '<div class="gaia-label">Why Gaia thinks so</div><ul class="gaia-list">'
            + "".join(f"<li>{e(x[:1].upper() + x[1:])}</li>" for x in why)
            + "</ul>",
            unsafe_allow_html=True,
        )
    if r.get("question_for_owner"):
        st.markdown(
            _note(f"<b>Question</b><br>{e(str(r['question_for_owner']))}", "help"), unsafe_allow_html=True
        )
    if said := PERSONAL.get(str(r.get("pii") or "")):
        hide = (
            " Governance can hide it from people who don't need it." if "governance" in m.installed() else ""
        )
        st.markdown(_note(said + hide), unsafe_allow_html=True)
    if may:
        _buttons(m, r, d, text, key, at)
    elif not m.read_only():
        who = r.get("assigned_to") or (
            "the table's owner" if r.get("assigned_role") == "owner" else "an engineer"
        )
        st.markdown(
            f'<div class="gaia-meta">Waiting for {e(str(who))} to decide.</div>', unsafe_allow_html=True
        )
    if st.button("Open the full page", key=f"{key}_open", type="tertiary"):
        ui._open_item(t, iid)


def _buttons(m: AppModel, r: dict[str, Any], d: dict[str, Any], text: str, key: str, at: int) -> None:
    t, iid = str(r["item_type"]), str(r["item_id"])

    def decided(remember: Callable[[], None]) -> None:
        remember()
        st.session_state[f"{key}_undo"]["side"] = True
        st.session_state[f"{key}_at"] = at
        st.session_state.pop(f"{key}_sel", None)
        ui._recheck_due(t)
        ui._run().clear()
        st.rerun()

    changed = d["edits"] and text.strip() != d["text"].strip()
    with st.container(key=f"decide2_{key}", horizontal=True):
        if st.button(
            "Save and approve" if changed else "Approve",
            key=f"{key}_ok",
            type="primary",
            icon=":material/check:",
            width="stretch",
            disabled=d["edits"] and not text.strip(),
        ) and ui._guard(m.approve, t, iid, edits={"description": text.strip()} if changed else None):
            said = "Approved with your changes" if changed else "Approved"
            decided(lambda: ui._remember(key, f"{said}: {d['name']}.", [(t, iid, int(r["version"]))]))
        with st.popover("Reject", width=116):
            reason = st.text_input("Why is it wrong?", key=f"{key}_why_{t}_{iid}")
            if st.button("Reject it", key=f"{key}_no") and ui._guard(m.reject, t, iid, reason):
                decided(lambda: ui._remember_rejected(key, r))
