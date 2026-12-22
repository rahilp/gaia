"""Put a field back to its starting value, in the browser too.

Deleting a widget's key from session state resets it for Python only: the browser keeps showing what was typed, because
a value is sent to it only when the script sets one. So a forgotten field is drawn once to learn its starting value,
which the next run then sets.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import streamlit as st

_WAITING, _SET = "_redraw", "_redraw_set"


def forget(keys: Iterable[str] = (), *, prefixes: tuple[str, ...] = ()) -> None:
    """Draw these fields again from their starting values, on the next run (this one already drew them)."""
    ss = st.session_state
    known = [str(k) for k in ss if not str(k).startswith("_")]
    which = {str(k) for k in keys} | ({k for k in known if k.startswith(prefixes)} if prefixes else set())
    was = ss.get(_WAITING) or {}
    ss[_WAITING] = {**was, **{k: ss[k] for k in known if k in which}}


def drawn(page: Callable[[], None]) -> None:
    """Draw ``page``, and once more if forgotten fields in it still show something else."""
    ss = st.session_state
    for k, v in (ss.pop(_SET, None) or {}).items():
        ss[k] = v
    waiting: dict[str, Any] = dict(ss.get(_WAITING) or {})
    for k in waiting:
        if k in ss:
            del ss[k]
    page()
    if not waiting:
        return
    for k in waiting:
        ss[_WAITING].pop(k, None)
    stale = {k: ss[k] for k, old in waiting.items() if k in ss and _field(k, ss[k]) and ss[k] != old}
    if stale:
        ss[_SET] = stale
        st.rerun()


def _field(key: str, value: Any) -> bool:
    """Whether the script may set it: a button can't be set. Its kind is known to Streamlit only."""
    try:
        from streamlit.runtime.state import get_session_state

        inner = get_session_state()._state
        meta = inner.get_widget_metadata(inner.get_widget_id_from_key(key) or key)
        if meta is not None:
            return "trigger" not in str(meta.value_type) and meta.value_type not in (
                "bytes_value",
                "file_uploader_state_value",
            )
    except Exception:  # another Streamlit version: leave out what could be a button
        pass
    return isinstance(value, str | int | float | list) and not isinstance(value, bool)
