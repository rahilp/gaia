"""A line the purpose left open belongs to its words, wherever it stands on the page."""

from __future__ import annotations

import time
from types import SimpleNamespace as NS
from typing import Any

from streamlit.testing.v1 import AppTest

from gaia.ui import screens


def _page() -> None:
    import time
    from types import SimpleNamespace as NS

    import streamlit as st

    from gaia.ui import workbench

    s = st.session_state
    if "m" not in s:
        left = s.left = [{"words": "first condition", "why": ""}, {"words": "second condition", "why": ""}]
        settled = s.settled = []

        def settle(pid: str, words: str, how: str = "fine") -> None:
            settled.append((words, how))
            left[:] = [x for x in left if x["words"] != words]

        def draft(pid: str, asset: str, words: str) -> dict[str, str]:
            time.sleep(1.5)
            return {"d": words}

        s.m = NS(
            g=NS(extras={}),
            actor=NS(name="a"),
            can_run_jobs=lambda: True,
            read_only=lambda: False,
            open_conditions=lambda p: list(left),
            settle_condition=settle,
            draft_row_filter=draft,
            project=lambda p: {"sources_json": '["c.s.t"]'},
        )
    workbench._open_conditions(s.m, "p", "k")


def test_a_drafted_filter_settles_only_the_line_it_was_asked_for(monkeypatch: Any) -> None:
    monkeypatch.setattr(screens, "_run", lambda: NS(clear=lambda: None))  # taken back after the test
    at = AppTest.from_function(_page, default_timeout=30).run()
    assert not at.exception
    draft = next(b for b in at.button if b.label == "Write the filter")
    draft.click().run()
    fine = next(b for b in at.button if b.label == "It's fine as it is")
    fine.click().run()
    time.sleep(2)
    at.run()
    assert not at.exception
    assert {w for w, _ in at.session_state.settled} == {"first condition"}
    assert [x["words"] for x in at.session_state.left] == ["second condition"]
