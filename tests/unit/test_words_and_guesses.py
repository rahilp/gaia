"""Small things people read or start from: found on the live walk-through (2026-12-25)."""

from __future__ import annotations

import pytest

from gaia.domain.business_rules import BusinessRule


@pytest.mark.parametrize(
    ("sql", "wrong"),
    [("STATE = '<state>'", True), ("CODE IN ('<masked>', 'A')", True), ("a < b AND c > 'x'", False), ("s = '<unknown>'", False), ("s = 'A'", False)],
)  # fmt: skip
def test_a_rule_drafted_from_a_value_nobody_saw_says_so(sql: str, wrong: bool) -> None:
    rule = BusinessRule(
        name="State", rule_type="filter", statement="Only one state counts.", expression_sql=sql
    )
    assert any("isn't a value" in p for p in rule.problems()) is wrong


def test_the_table_of_a_new_rule_comes_from_its_words() -> None:
    pytest.importorskip("streamlit")
    from types import SimpleNamespace

    from gaia.ui.model import AppModel

    rows = [
        {"asset_id": "c.sales.orders", "column_name": "ship_dt", "business_name": "Ship date"},
        {"asset_id": "c.hr.people", "column_name": "hire_dt", "business_name": "Hire date"},
    ]
    me = SimpleNamespace(g=SimpleNamespace(store=SimpleNamespace(select=lambda *a, **k: rows)))
    both = ["c.sales.orders", "c.hr.people"]
    assert AppModel._table_said(me, "Orders without a ship date are open", both) == "c.sales.orders"  # type: ignore[arg-type]
    assert AppModel._table_said(me, "Everything must be fine", both) is None  # type: ignore[arg-type]


def test_a_label_from_before_a_decision_leaves_the_match_open(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("streamlit")
    from gaia.ui import matches

    state = {"match_set": "a", "k": "trucks: rules to review"}
    monkeypatch.setattr(matches.st, "session_state", state)
    matches._pick({"a": {}, "b": {}}, "k")
    assert state["match_set"] == "a"
    state["k"] = "b"
    matches._pick({"a": {}, "b": {}}, "k")
    assert state["match_set"] == "b"


def test_a_kpi_can_be_added_from_the_step_with_nothing_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    from gaia.ui import build

    monkeypatch.setattr(build.ui, "_undo_strip", lambda *a, **k: None)

    def page() -> None:
        from types import SimpleNamespace

        import streamlit as st

        from gaia.ui import build

        m = SimpleNamespace(kpi_tables=lambda: ["c.sales.orders"], read_only=lambda: False)
        build.kpi_choose(m, {"candidates": [], "turned_down": []})  # type: ignore[arg-type]
        st.text(f"step {st.session_state.get('wizard_semantics')}")

    at = testing.AppTest.from_function(page).run(timeout=30)
    at.button(key="kpi_to_hand").click().run(timeout=30)
    assert not at.exception
    assert at.text[-1].value == "step 2"
