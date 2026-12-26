"""The rows that break a rule, drawn the same way everywhere: before someone approves it, while they change it, and
after a check.

A person must be able to find the row, so its key or other columns stand beside the bad value. A value they may not
see says that it is hidden, and the line below says why. Rows that look the same here are one line with a count.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from typing import Any

import streamlit as st

from gaia.ui import screens as ui

e = html.escape
HOW_MANY = "Rows with this value"
SHAPED = ("pattern", "max_length")  # the shape of a hidden value says what is wrong with it


def head(col: str, names: Mapping[str, str] | None) -> str:
    """A column's heading: what people call it, with the name it has in the table behind it."""
    raw = col.removesuffix(" becomes")
    name = (names or {}).get(raw.lower()) or ""
    if not name or re.sub(r"[\W_]", "", name).lower() == re.sub(r"[\W_]", "", raw).lower():
        return col
    return f"{name} ({raw}){col[len(raw) :]}"


def _cell(k: str, v: Any, hidden: Mapping[str, str], shape_of: str) -> str:
    if v is None or v == "":
        return "(blank)"
    if k not in hidden:
        return str(v)
    return f"Hidden, written like {v}" if k.lower() == shape_of else "Hidden"


def lines(got: Mapping[str, Any], rule: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The rows as they are shown. ``got``: samples, and which of their columns are hidden."""
    hidden, names = got.get("hidden") or {}, got.get("names")
    shape_of = str(rule.get("column_name") or "").lower() if rule.get("rule_type") in SHAPED else ""
    counted = rule.get("rule_type") in ("unique", "unique_combination")
    seen: dict[tuple[tuple[str, str], ...], int] = {}
    for r in got.get("samples") or []:
        shown = tuple(
            (HOW_MANY if counted and k == "n" else head(str(k), names), _cell(str(k), v, hidden, shape_of))
            for k, v in r.items()
        )
        seen[shown] = seen.get(shown, 0) + 1
    again = any(n > 1 for n in seen.values())
    return [{**dict(shown), **({"Rows like this": n} if again else {})} for shown, n in seen.items()]


def _names(cols: list[str]) -> str:
    return cols[0] if len(cols) == 1 else f"{', '.join(cols[:-1])} and {cols[-1]}"


def why_hidden(hidden: Mapping[str, str], names: Mapping[str, str] | None = None) -> str:
    out = []
    hidden = {head(c, names): why for c, why in hidden.items()}
    if personal := [c for c, why in hidden.items() if why == "personal"]:
        verb = "is hidden because it looks" if len(personal) == 1 else "are hidden because they look"
        out.append(f"{_names(personal)} {verb} like personal data.")
    if unsure := [c for c, why in hidden.items() if why != "personal"]:
        it = "it is" if len(unsure) == 1 else "they are"
        out.append(
            f"It isn't known whether {_names(unsure)} {'is' if len(unsure) == 1 else 'are'} personal, "
            f"so {it} hidden."
        )
    return " ".join(out)


def caption(got: Mapping[str, Any], rule: Mapping[str, Any]) -> str:
    n, bad = len(got.get("samples") or []), int(got.get("rows_failed") or 0)
    hidden = got.get("hidden") or {}
    if rule.get("rule_type") in ("unique", "unique_combination"):
        said = "Each line is a value that more than one row has."
    elif bad > n:
        said = f"{n:,} of the {bad:,} rows that break it."
    else:
        said = "The row that breaks it." if n == 1 else "The rows that break it."
    alike = n > len(lines(got, rule))
    return " ".join(
        x
        for x in (
            said,
            "Some rows look the same here because the values that differ are hidden."
            if alike and hidden
            else "",
            why_hidden(hidden, got.get("names")),
        )
        if x
    )


def draw(got: Mapping[str, Any], rule: Mapping[str, Any], *, says: bool = True) -> None:
    """The rows and the line about them. Nothing when the rule has no single rows to show."""
    if held := got.get("withheld"):
        st.info(str(held), icon=":material/visibility_off:")
        return
    if not got.get("samples"):
        return
    ui._own_rows(lines(got, rule))
    if says:
        st.markdown(f'<div class="gaia-meta">{e(caption(got, rule))}</div>', unsafe_allow_html=True)


def changed_rows(
    rows: list[dict[str, Any]], hidden: Mapping[str, str], total: int, names: Mapping[str, str] | None = None
) -> None:
    """Some of the rows a correction changes, so that whoever approves it knows which they are."""
    if not rows:
        return
    n = len(rows)
    says = f"{n:,} of the {total:,} rows it changes" if total > n else "The rows it changes"
    st.markdown(f"**{says}:**")
    ui._own_rows([{head(str(k), names): _cell(str(k), v, hidden, "") for k, v in r.items()} for r in rows])
    if hidden:
        st.markdown(f'<div class="gaia-meta">{e(why_hidden(hidden, names))}</div>', unsafe_allow_html=True)
