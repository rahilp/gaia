"""The failed KPI card: Gaia's fix is approved with one button, or Gaia is asked to look for one (D-164)."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest


def _card(fix: dict) -> None:
    from types import SimpleNamespace

    import streamlit as st

    from gaia.ui import screens

    calls = st.session_state.setdefault("calls", [])
    m = SimpleNamespace(
        actor=SimpleNamespace(name="cfo@x.example"),
        accept_kpi_fix=lambda kid: calls.append(("accept", kid)) or {},
        find_kpi_fix=lambda kid: calls.append(("find", kid)) or {},
        kpi_columns=lambda asset: {"D": "Order Date (D)"},
        can_run_jobs=lambda: False,
        g=SimpleNamespace(
            extras=st.session_state.setdefault("extras", {}),
            cfg=SimpleNamespace(publish=SimpleNamespace(mode="auto_on_approve")),
        ),
    )
    screens._kpi_repair(m, {"kpi_id": "k1", "source_asset": "a.b.c", "fix": fix, "repairable": True})


def _run(fix: dict) -> AppTest:
    at = AppTest.from_function(_card, args=(fix,), default_timeout=60).run()
    assert not at.exception, at.exception
    return at


def test_a_fix_is_approved_with_one_button() -> None:
    at = _run({"expression_sql": "SUM(X)", "dimensions": ["D"], "rationale": "r", "same_number": True})
    assert any("same number" in c.value for c in at.caption) and not at.warning
    at.button(key="kfix_k1").click().run()
    assert not at.exception, at.exception
    assert at.session_state["calls"] == [("accept", "k1")]


def test_a_fix_nothing_could_be_compared_with_warns() -> None:
    at = _run({"expression_sql": "SUM(X)", "dimensions": [], "rationale": "r", "same_number": False})
    assert "couldn't compare" in at.warning[0].value


def test_gaia_is_asked_for_a_fix_and_its_question_is_shown() -> None:
    assert _run({}).button(key="kfind_k1").label == "Fix it for me"
    at = _run({"question": "Which column?", "tried": [{}, {}]})
    assert at.info[0].value == "Gaia tried 1 fix. Which column?"
    at.button(key="kfind_k1").click().run()
    assert not at.exception, at.exception
    assert at.session_state["calls"] == [("find", "k1")]
