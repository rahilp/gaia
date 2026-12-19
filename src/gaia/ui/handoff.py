"""One-shot pre-fill from the intent plan to a screen (spec 7.3). Positions the user; never runs or saves."""

from __future__ import annotations

from typing import Any

import streamlit as st

KEY = "_handoff"


def go(screen: str, payload: dict[str, Any], pages: dict[str, Any], goal_id: str | None = None) -> None:
    st.session_state[KEY] = {"screen": screen, "kw": dict(payload), "goal": goal_id}
    if screen in pages:
        st.switch_page(pages[screen])


def take(screen: str) -> dict[str, Any] | None:
    """The payload meant for this screen, once. Each screen validates it against its own options."""
    h = st.session_state.get(KEY)
    if not h or h.get("screen") != screen:
        return None
    del st.session_state[KEY]
    kw: dict[str, Any] = h.get("kw") or {}
    return kw
