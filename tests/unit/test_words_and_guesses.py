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
    from gaia.services.quality.which_table import find

    rows = [
        {"asset_id": "c.sales.orders", "column_name": "ship_dt", "business_name": "Ship date"},
        {"asset_id": "c.hr.people", "column_name": "hire_dt", "business_name": "Hire date"},
    ]
    both = ["c.sales.orders", "c.hr.people"]
    got = find("Orders without a ship date are open", both, rows)
    assert got.table == "c.sales.orders" and got.columns == ["Ship date"]  # and why
    assert find("Everything must be fine", both, rows).table is None
    # a table Gaia built repeats the columns of the one people load, which wins
    copy = [{**rows[0], "asset_id": "c.built.orders"}]
    three = [*both, "c.built.orders"]
    assert find("The ship date is never blank", three, rows + copy, ["c.built.orders"]).table == both[0]
    # two loaded tables that fit as well: the person picks, and Gaia names them
    fits = find("The ship date is never blank", three, rows + copy)
    assert fits.table is None and set(fits.others) == {"c.sales.orders", "c.built.orders"}
    # a table that fits better is picked, and the ones that nearly fit are named
    trips = [
        {"asset_id": f"c.ops.{t}", "column_name": "trip_id", "business_name": "Trip"}
        for t in ("trips", "fuel", "stops")
    ]
    every = find("Every trip has a dispatcher", ["c.ops.fuel", "c.ops.stops", "c.ops.trips"], trips)
    assert every.table == "c.ops.trips" and set(every.others) == {"c.ops.fuel", "c.ops.stops"}


def test_the_table_a_sentence_names_wins_and_so_does_one_with_that_rule() -> None:
    from gaia.services.quality.which_table import find

    tables = ["c.built.sales", "c.built.returns", "c.pos.txn_hdr"]
    rows = [
        {"asset_id": "c.built.sales", "column_name": "sale_no", "business_name": "Sale number"},
        {"asset_id": "c.built.returns", "column_name": "sale_no", "business_name": "Sale number"},
        {"asset_id": "c.built.returns", "column_name": "refund_no", "business_name": "Refund number"},
        {"asset_id": "c.built.sales", "column_name": "refund_no", "business_name": "Refund number"},
        {"asset_id": "c.pos.txn_hdr", "column_name": "RFND_AMT", "business_name": "Refund Amount"},
    ]
    names = {"c.pos.txn_hdr": "Till Receipts"}
    say = "A refund is never more than the sale"
    # named by its id, its table name, or what people call it
    for text in (f"{say} in pos.txn_hdr", f"In TXN_HDR, {say.lower()}", f"{say} on till receipts"):
        got = find(text, tables, rows, names=names)
        assert got.table == "c.pos.txn_hdr" and got.named, text
    # a rule that says nearly the same shows which table it is about
    rules = [("c.pos.txn_hdr", "Refund Amount is never more than Transaction Amount.")]
    got = find(say, tables, rows, names=names, rules=rules)
    assert got.table == "c.pos.txn_hdr" and got.rule and not got.others
    # another rule about the same thing says nothing
    other = find(say, tables, rows, rules=[("c.pos.txn_hdr", "Refund Amount is always filled in.")])
    assert other.table != "c.pos.txn_hdr" and not other.rule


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
