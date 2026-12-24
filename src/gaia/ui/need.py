"""A button that needs something typed first (D-228).

A disabled button eats the click that leaves the text box: the text arrives, the button wakes up, and the person has
to click again. So the button stays on, and says what is missing when it is.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

WHY = "Say why first. The reason is kept in the audit log."


def button(label: str, *, needs: Any, say: str = WHY, on: Any = st, **kw: Any) -> bool:
    """True when clicked with everything there. ``needs``: a text, or anything that is false while missing."""
    if not on.button(label, **kw):
        return False
    if needs.strip() if isinstance(needs, str) else needs:
        return True
    on.warning(say, icon=":material/edit:")
    return False
