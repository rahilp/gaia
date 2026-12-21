"""The guided steps on a module page: every step but the open one is a button (D-159)."""

from __future__ import annotations

import pytest


def _page() -> None:
    import streamlit as st

    from gaia.ui.model import Step
    from gaia.ui.screens import _wizard

    steps = [
        Step("a", "Describe", True, "1 project"),
        Step("b", "Propose", True, "14 mappings"),
        Step("c", "Review", False, "1 waiting"),
        Step("d", "Build", False, "Not run yet"),
    ]
    _wizard("demo", steps, {s.key: (lambda k=s.key: st.caption(f"panel {k}")) for s in steps})


def _open(at) -> str:
    return next(c.value for c in at.caption if c.value.startswith("panel "))


def test_jump_to_any_step_in_one_click() -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    at = testing.AppTest.from_function(_page, default_timeout=60).run()
    assert _open(at) == "panel c"  # the first step that isn't done
    jumps = {b.key: b.label for b in at.button if "_go_" in str(b.key)}
    assert jumps == {
        "wizard_demo_go_a": "Go to step 1: Describe",
        "wizard_demo_go_b": "Go to step 2: Propose",
        "wizard_demo_go_d": "Go to step 4: Build",
    }
    at.button(key="wizard_demo_go_a").click().run()
    assert _open(at) == "panel a"
    at.button(key="wizard_demo_go_d").click().run()
    assert _open(at) == "panel d"
    at.button(key="wizard_demo_back").click().run()
    assert _open(at) == "panel c"
    assert not at.exception
