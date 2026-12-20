"""Shared layout helpers for the UI."""

from __future__ import annotations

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
