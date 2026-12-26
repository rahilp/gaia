"""A line the purpose left open belongs to its words, wherever it stands on the page."""

from __future__ import annotations

import time

import pytest
from streamlit.testing.v1 import AppTest


@pytest.fixture(autouse=True)
def _own_run(monkeypatch) -> None:
    """The page puts its own ``_run`` in place: the next test file gets the real one back."""
    from gaia.ui import screens as ui

    monkeypatch.setattr(ui, "_run", ui._run)


def _page() -> None:
    import time
    from types import SimpleNamespace as NS

    import streamlit as st

    from gaia.ui import screens as ui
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
    ui._run = lambda: NS(clear=lambda: None)  # type: ignore[assignment]
    workbench._open_conditions(s.m, "p", "k")


def test_a_drafted_filter_settles_only_the_line_it_was_asked_for() -> None:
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


def test_one_sentence_can_set_two_conditions() -> None:
    from gaia.services.mapping.conditions import clauses, split

    two = "Active members only, with their sales since 2025"
    assert split(two) == ["Active members only", "with their sales since 2025"]
    assert clauses(f"One row per member, {two}.") == split(two)
    for one in (
        "Only orders paid in EUR and USD",
        "Leave out returns and orders before 2024",
        "Members, their stores and their plan",
        "Leave out test, demo and training stores",
    ):
        assert split(one) == [one]
    assert split("Leave out returns and only use card payments") == [
        "Leave out returns",
        "only use card payments",
    ]


def test_the_question_of_the_form_fits_the_words() -> None:
    at = AppTest.from_function(_page, default_timeout=30).run()
    assert {x.label for x in at.text_input} == {"What should this filter do?"}


def _strip_page() -> None:
    from types import SimpleNamespace as NS

    from gaia.ui import build

    said = [{"words": "Active members only", "why": ""}, {"words": "sales since 2025", "why": ""}]
    build.still_open(NS(open_conditions=lambda _p: said), "p", "build", 1)  # type: ignore[arg-type]
    build.still_open(NS(open_conditions=lambda _p: []), "p", "none")  # type: ignore[arg-type]


def test_the_build_steps_say_what_is_still_open() -> None:
    at = AppTest.from_function(_strip_page, default_timeout=30).run()
    assert not at.exception
    text = " ".join(x.value for x in at.markdown)
    assert "“Active members only”; “sales since 2025”" in text and "1 choice is still waiting" in text
    at.button[0].click().run()
    assert at.session_state["wizard_mapping"] == 2 and len(at.button) == 1
