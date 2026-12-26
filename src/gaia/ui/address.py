"""What a page shows, kept in its address, so that a reload, a bookmark and the browser's Back open the same tab,
filters and page of the list. Tables does the same for its table (D-263)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import streamlit as st

from gaia.ui import layout

_KEY = "_address"
State = dict[str, str]  # address part -> its value; one that is as it starts out is left out


def opened(page: str, now: Callable[[], State]) -> State | None:
    """Call before the page draws a field. ``now``: what the page's fields say at this moment. Returns what to put
    in them when someone came with an address, reloaded or went Back, and None when they stay as they are."""
    ss = st.session_state
    was: dict[str, Any] = ss.get(_KEY) or {}
    said = {str(k): str(v) for k, v in st.query_params.items()}
    here = was.get("page") == page and ss.get("_page_drawn", page) == page
    ss[_KEY] = {"page": page, "said": said, "now": now, "on": True, "new": not here and not said}
    if not here:  # from the menu there is no address: what the session kept stays
        return said or None
    # a field that was changed just now counts more than an address the browser hasn't updated yet
    return said if said != was["said"] and now() == was["said"] else None


def update(*, quiet: bool = False) -> None:
    """Call once the fields are drawn, also when only a part of the page was drawn again. ``quiet``: what the page
    opens with is no step of its own for the browser's Back."""
    a = st.session_state.get(_KEY) or {}
    if not a.get("on"):
        return
    state = {k: v for k, v in a["now"]().items() if v}
    a["said"] = state
    if quiet:
        new = a.pop("new", False)
        layout.name_address(str(a["page"]), state if new else None)
        if new:
            return
    if state != {str(k): str(v) for k, v in st.query_params.items()}:
        st.query_params.from_dict(state)


def leave() -> None:
    """Before another page is drawn: its parts don't write this address."""
    if a := st.session_state.get(_KEY):
        a["on"] = False
