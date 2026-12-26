"""The rows an approval leaves out, shown before it happens (D-254).

Every button goes through ``screens._guard``: when what it does would leave rows out that this person hasn't seen, the
model raises ``LookFirst`` with those rows instead of doing it, and this window shows them. Its own button does the
same thing again, which then goes through."""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitAPIException

from gaia.services.leftout import LookFirst, Seen
from gaia.services.mapping.regroup import NotGrouped, Regroup

e = html.escape


OUT_WORDS = (
    "If you approve, these rows won't be in the result. They stay in the table they come from. "
    "If one of them should count, close this and change it first."
)


FAIL_WORDS = (
    "**Most rows fail this today.** They are loaded all the same, and only counted. When most rows fail, the check or "
    "the code is usually wrong. To look at that first, close this. To keep these rows out, choose Keep it aside."
)


def blank_words(main: str) -> str:
    """For a filter on a joined table that keeps every main row."""
    return (
        f"If you approve, every row of {e(main)} stays in the new table. What comes from the rows below is left blank. "
        "To leave the rows out of the new table too, close this and add a filter for that."
    )


def look(x: LookFirst, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    try:
        (_deleted if x.deletes else _left_out)(x, fn, args, kwargs)
    except StreamlitAPIException:  # pressed in a window: one can't open over another, so it takes its place
        st.session_state["_look_next"] = (x, fn, args, kwargs)
        st.rerun()


def waiting() -> None:
    """The window for something pressed in another window, which is closed now."""
    if held := st.session_state.pop("_look_next", None):
        look(*held)


@st.dialog("Look at these rows first", width="large")
def _left_out(x: LookFirst, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    blanks = bool(x.parts) and all(p.blanks for p in x.parts)
    if x.parts:
        st.markdown(blank_words(x.parts[0].blanks) if blanks else OUT_WORDS)
        rows_of(x.parts)
    if x.fails:
        st.markdown(FAIL_WORDS)
        rows_of(x.fails, "fails")
    _go(
        x,
        "Leave these values blank and approve"
        if blanks
        else "Leave these rows out and approve"
        if x.parts
        else "Approve it anyway",
        "Approved.",
        fn,
        args,
        kwargs,
    )


@st.dialog("Rows that will be deleted", width="large")
def _deleted(x: LookFirst, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    st.markdown("These failed a check and were set aside. Deleting them can't be undone.")
    rows_of(x.parts)
    _go(x, "Delete these rows", "Gaia deletes them after the next load.", fn, args, kwargs)


@st.dialog("Rows this leaves out", width="large")
def again(parts: list[Seen]) -> None:
    """For something approved earlier: the same rows, with nothing to decide."""
    if any(p.total or p.rows is None for p in parts):
        rows_of(parts)
    else:
        st.markdown("It leaves out no row of today's data.")


def rows_of(parts: list[Seen], key: str = "all") -> None:
    for i, p in enumerate(parts):
        if p.rows is None:
            st.warning(p.why)
            continue
        n = f"{p.total:,} row{'' if p.total == 1 else 's'}"
        some = f". Here are the first {len(p.rows):,}" if len(p.rows) < p.total else ""
        st.markdown(
            f'<div class="swname">{e(p.why)}</div><div class="gaia-meta">{n}{some}</div>'
            + (f"<div>{e(p.common)}</div>" if p.common else ""),
            unsafe_allow_html=True,
        )
        st.dataframe(
            pd.DataFrame(p.rows), hide_index=True, width="stretch", height=min(320, 38 + 35 * len(p.rows))
        )
        if p.query:
            all_rows(p.query, f"look_{key}_{i}")
    said = (
        "Personal data is masked."
        if all(p.masked for p in parts)
        else "Personal data is not masked right now."
    )
    st.markdown(f'<div class="gaia-meta">{said}</div>', unsafe_allow_html=True)


def all_rows(query: str, key: str) -> None:
    """Masked rows can look alike, and only the first ones are listed: the query shows them all, and to each
    person only what their own access in Databricks allows (D-260)."""
    with st.container(key=key), st.expander("Query for all of them with their real values"):
        st.markdown(
            '<div class="gaia-meta">Run this in the SQL editor in Databricks. You see what your own access '
            "there allows.</div>",
            unsafe_allow_html=True,
        )
        st.code(query, language="sql", wrap_lines=True)


def regroup(x: NotGrouped, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    _regroup(x, fn, args, kwargs)


@st.dialog("This doesn't fit how the rows are grouped", width="large")
def _regroup(x: NotGrouped, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    regroup_words(x.fix)
    _go(x, "Save it and change the grouping", "Saved, and the grouping changed with it.", fn, args, kwargs)


def regroup_words(fix: Regroup) -> None:
    """What is wrong with the grouping and what Gaia suggests, for each column that doesn't fit."""
    names = [c.column for c in fix.changes]
    one = len(names) == 1
    st.markdown(
        f"Each row of {e(fix.entity)} is made from a group of source rows. A column has to be the same in all rows "
        f"of a group, or be worked out over them. {e(' and '.join(names))} {'is' if one else 'are'} neither, so "
        "Gaia couldn't write the code."
    )
    said = []
    for c in fix.changes:
        what = f"group the rows by {c.column} too" if c.group else f"work out {c.column} over each group"
        if c.group and c.was:
            what = f"group the rows by the new {c.column}, in place of the old one"
        said.append(f"<div><b>Gaia suggests to {e(what)}:</b><br><code>{e(c.sql)}</code></div>")
    st.markdown("".join(said), unsafe_allow_html=True)


def _go(
    x: LookFirst | NotGrouped,
    label: str,
    done: str,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    from gaia.ui import screens as ui

    with st.container(horizontal=True):
        if st.button(label, type="primary", key="look_ok"):
            with x.agreed():
                out = ui._guard(fn, *args, **kwargs)
            if out is not None:
                ui._run().clear()
                ui._forget_undo()  # it would still name the decision before this one
                st.toast(done, icon=":material/check_circle:")
                st.rerun()
        if st.button("Cancel", key="look_no"):
            st.rerun()
