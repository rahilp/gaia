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


def test_a_page_can_watch_several_jobs() -> None:
    def page() -> None:
        from gaia.ui import redraw

        redraw.listen()
        redraw.listen()

    assert not AppTest.from_function(page, default_timeout=30).run().exception


def test_joins_come_in_the_same_order_whatever_order_the_tables_are_in() -> None:
    from gaia.services.mapping.sqlbuild import join_path

    joins = [{"left_asset": "a.b.main", "right_asset": f"a.b.{x}"} for x in ("one", "two", "three", "four")]
    said = [str(j["right_asset"]) for j in joins]
    every = [join_path(joins, "a.b.main", dict.fromkeys(x)) for x in (said, said[::-1])]  # type: ignore[arg-type]
    assert every[0] == every[1] and len(every[0]) == 4
