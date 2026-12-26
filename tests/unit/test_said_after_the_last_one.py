"""The last decision on a step opens the next step, which says what was decided (D-265)."""

from __future__ import annotations


def _page() -> None:
    from types import SimpleNamespace

    import streamlit as st

    from gaia.ui import screens as ui

    ss = st.session_state
    ui._start_due = lambda m: None
    ui._model = lambda: None
    ui._just_started = lambda: None
    ui._crumb = lambda t: None

    def choose() -> None:
        ui._undo_strip(None, "x")
        if st.button("Decide", key="go"):
            ss["done"] = True
            ui._remember("x", "Revenue is official.", [("kpi_candidate", "k", 1)])
            st.rerun()

    def publish() -> None:
        ui._undo_strip(None, "x")  # the list there says it too, as the KPI library does
        st.write("the next step")

    steps = [
        SimpleNamespace(key="choose", title="Choose", status="", done=bool(ss.get("done"))),
        SimpleNamespace(key="publish", title="Publish", status="", done=False),
    ]
    ui._wizard("t", steps, {"choose": choose, "publish": publish})


def test_the_next_step_says_what_was_decided_and_offers_undo() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_page, default_timeout=60).run()
    at.button(key="go").click().run()
    assert not at.exception
    page = " ".join(x.value for x in at.markdown)
    assert "the next step" in page and page.count("Revenue is official.") == 1
    assert [b.label for b in at.button if b.label == "Undo"] == ["Undo"]
    at.button(key="wizard_t_go_choose").click().run()  # back where it was decided: said once there too
    assert " ".join(x.value for x in at.markdown).count("Revenue is official.") == 1
