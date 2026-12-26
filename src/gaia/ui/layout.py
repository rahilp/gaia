"""Shared layout helpers for the UI."""

from __future__ import annotations

import json
import re
import time
from typing import Literal, overload

import streamlit as st
from streamlit.delta_generator import DeltaGenerator

ROW_PREFIX = "g-btnrow-"  # theme.py styles rows by this key prefix


@overload
def button_row(key: str, *, right: Literal[False] = False) -> DeltaGenerator: ...
@overload
def button_row(key: str, *, right: Literal[True]) -> tuple[DeltaGenerator, DeltaGenerator]: ...
def button_row(key: str, *, right: bool = False) -> DeltaGenerator | tuple[DeltaGenerator, DeltaGenerator]:
    """A row of buttons sized to their labels, a fixed small gap apart, from the left; wraps on phones.

    With ``right=True`` returns ``(left, right)``: the right group sits at the far end of the row,
    for actions that aren't the main decision.
    """
    row = st.container(
        horizontal=True,
        gap="small",
        vertical_alignment="center",
        horizontal_alignment="distribute" if right else "left",
        key=f"{ROW_PREFIX}{key}",
    )
    if not right:
        return row
    left, end = (
        row.container(
            horizontal=True,
            gap="small",
            vertical_alignment="center",
            width="content",
            key=f"{ROW_PREFIX}{key}-{s}",
        )
        for s in ("l", "r")
    )
    return left, end


def run_script(key: str, body: str) -> None:
    """Run a script in the browser. Its element is hidden, or it would leave a gap in the page."""
    with st.container(key=f"script_{key}"):
        st.html(f"<script>{body}</script>", unsafe_allow_javascript=True)


def name_address(page: str, parts: dict[str, str] | None) -> None:
    """Put ``parts`` in the address of the page someone has just come to, so that a reload opens the same thing. Not as
    ``st.query_params`` does it: that adds a step to the browser's Back that shows nothing. Call it on every draw,
    with None when there is nothing to name, or what is below it moves."""
    said = json.dumps(parts).replace(
        "<", "\\u003c"
    )  # a table's name can hold anything, also the end of a script
    run_script(
        "address",
        f"/* {time.time()} */ if (location.pathname.endsWith({json.dumps('/' + page)}) && !location.search) "
        f"history.replaceState(history.state, '', location.pathname + '?' + new URLSearchParams({said}));"
        if parts
        else "",
    )


def bring_into_view(key: str, *, phone_only: bool = False) -> None:
    """Scroll to the container ``key`` when the click that changed it left it out of sight."""
    drawn = re.sub(r"[^\w-]", "-", key, flags=re.ASCII)  # as Streamlit writes a key in the page
    # the time makes each one new to the browser, which runs a script once
    run_script(
        f"view_{key}",
        f"/* {time.time()} */ if ({json.dumps(not phone_only)} || window.innerWidth <= 768) setTimeout(() => {{"
        f"const el = document.querySelector({json.dumps('.st-key-' + drawn)}); if (!el) return;"
        # a popover or dialog shows only part of itself, so what is inside the window can still be cut off
        'const box = el.closest(\'[data-testid="stPopoverBody"], [role="dialog"]\')?.getBoundingClientRect();'
        "const at = el.getBoundingClientRect(); if (at.top >= (box ? box.top : 60) "
        "&& at.bottom <= Math.min(window.innerHeight, box ? box.bottom : Infinity)) return;"
        "el.scrollIntoView({block: 'start', behavior: 'smooth'});"
        # a page that is still being drawn stops a smooth scroll: then go there at once
        "setTimeout(() => { if (Math.abs(el.getBoundingClientRect().top - at.top) < 5) "
        "el.scrollIntoView({block: 'start'}); }, 900); }, 250);",
    )
