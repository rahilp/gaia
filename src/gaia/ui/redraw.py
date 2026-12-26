"""Put a field back to its starting value, in the browser too.

Deleting a widget's key from session state resets it for Python only: the browser keeps showing what was typed, because
a value is sent to it only when the script sets one. So a forgotten field is drawn once to learn its starting value,
which the next run then sets.

And draw a page again by itself only when nobody is in the middle of something on it (``when_free``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import suppress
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


def closed(*prefixes: str, endings: tuple[str, ...] = ()) -> Callable[[], None]:
    """For ``st.dialog(on_dismiss=...)``: a window closed with its cross, Escape or a click beside it forgets what was
    typed and ticked in it, so it doesn't come back in the next one. Without it Streamlit keeps both, because closing
    a window doesn't run the page. What is dropped here is gone from the browser too, as this run doesn't draw it."""

    def drop() -> None:
        ss = st.session_state
        for k in [str(k) for k in ss]:
            if (prefixes and k.startswith(prefixes)) or (endings and k.endswith(endings)):
                del ss[k]

    return drop


def waiting() -> set[str]:
    """The fields that are about to start again."""
    return set(st.session_state.get(_WAITING) or ())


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


# Presses "Show it" as soon as no box is open and nobody is typing. A form that was typed in counts until it is sent.
_PRESS = """
(() => { const w = window; if (w.gaiaFresh) return;
document.addEventListener('input', ev => { const f = ev.target.closest && ev.target.closest('[data-testid="stForm"]');
  if (f) f.dataset.typed = '1'; }, true);
document.addEventListener('click', ev => { const b = ev.target.closest && ev.target.closest('[data-testid="stFormSubmitButton"]');
  const f = b && b.closest('[data-testid="stForm"]'); if (f) delete f.dataset.typed; }, true);
document.addEventListener('keydown', ev => { const f = ev.key === 'Enter' && ev.target.matches && ev.target.matches('input')
  && ev.target.closest('[data-testid="stForm"]'); if (f) delete f.dataset.typed; }, true);
const box = 'input:not([type=checkbox]):not([type=radio]), textarea, [contenteditable=true]';
let typing = null;  // the box somebody types in; done with Enter or a press of a button
document.addEventListener('input', ev => { if (ev.target.matches && ev.target.matches(box)) typing = ev.target; }, true);
document.addEventListener('keydown', ev => { if (ev.key === 'Enter' && ev.target.matches && ev.target.matches('input')) typing = null; }, true);
document.addEventListener('click', ev => { if (ev.target.closest && ev.target.closest('button')) typing = null; }, true);
const open = '[data-testid="stPopoverBody"], [data-testid="stDialog"], [role="dialog"], [role="listbox"], [data-typed]';
w.gaiaFresh = setInterval(() => { const b = document.querySelector('[class*="st-key-fresh_"] button');
  if (!b) return;
  const at = document.activeElement;
  if (document.querySelector(open) || (at && at === typing && at.matches(box))) return;
  b.click(); }, 300); })();
"""


def when_free(key: str, new: str, wait: bool = False) -> bool:
    """For a fragment that looks whether something changed: True when the page may be drawn again. Drawing it closes an
    open box and can lose the click or the text a person is busy with, so the browser asks for it as soon as no box
    is open and nobody types. Until then a line says what is ``new``, with a button for whoever doesn't want to wait.
    ``wait``: a draft is still being written, and its end draws the page."""
    if wait:
        return False
    with st.container(key=f"fresh_{key}", horizontal=True, vertical_alignment="center", width="content"):
        st.markdown(new, width="content")
        return st.button("Show it", key=f"freshgo_{key}", type="tertiary")


def listen() -> None:
    """The browser's half of ``when_free``. Drawn with the page, because it has to notice what is typed before. One
    page can watch several jobs, and one script serves them all."""
    from streamlit.errors import DuplicateWidgetID

    from gaia.ui.layout import run_script

    with suppress(DuplicateWidgetID):  # this run of the page has it already
        run_script("fresh", _PRESS)
