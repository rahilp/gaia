"""A new KPI: the right table is recommended before anything is calculated, and nothing is left of the one before."""

from __future__ import annotations

import inspect
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from gaia.ui.matches import _matches_nothing
from gaia.ui.model import AppModel

FUEL, LOADS, SITES = "c.fleet.fuel", "c.sales.loads", "c.sales.sites"
COLUMNS = {
    FUEL: ["fuel_id", "gallons", "total_cost", "city"],
    LOADS: ["load_id", "revenue", "weight"],
    SITES: ["site_id", "revenue", "city"],
}


def _rows(table: str, where: Any = None) -> list[dict[str, Any]]:
    if table == "gaia_assets":
        return [{"asset_id": a, "row_count_est": n} for a, n in ((FUEL, 900), (LOADS, 500), (SITES, 5))]
    return [
        {"asset_id": a, "column_name": c, "business_name": None, "status": "approved"}
        for a, cols in COLUMNS.items()
        for c in cols
    ]


class Fake:
    """What the form asks of the app, without a store."""

    actor = SimpleNamespace(name="admin@x.example")
    review = SimpleNamespace(may=lambda *a: True)

    def __init__(self) -> None:
        self.g = SimpleNamespace(extras={}, store=SimpleNamespace(select=_rows))
        self.drafted: list[tuple[str, str]] = []
        self.added: list[str] = []

    kpi_fit = inspect.unwrap(AppModel.kpi_fit)

    def kpi_tables(self) -> list[str]:
        return list(COLUMNS)

    def read_only(self) -> bool:
        return False

    def suggest_kpis(self) -> list[dict[str, str]]:
        return []

    def table_names(self) -> dict[str, str]:
        return {}

    def can_view_values(self, asset: str) -> bool:
        return True

    def kpi_columns(self, asset: str) -> dict[str, str]:
        return {c: c for c in COLUMNS[asset]}

    def kpi_value(self, asset: str, sql: str) -> float:
        return 0.3176

    def draft_kpi(self, name: str, asset: str, words: str) -> dict[str, Any]:
        self.drafted.append((name, asset))
        twice = self.kpi_copies(asset, "SUM(revenue)", name)
        return {
            "expression_sql": "SUM(revenue)",
            "definition": "All of it.",
            "dimensions": [],
            "value": 12.0,
            "copies": twice,
        }

    def kpi_copies(self, asset: str, sql: str, name: str = "") -> str:
        return "40 of the 540 rows are exact copies" if "revenue" in sql else ""

    def kpi_like(self, name: str, asset: str, sql: str = "") -> dict[str, Any] | None:
        return {"name": "Load revenue"} if name == "Revenue of loads" else None

    def kpi_words(self, asset: str, sql: str) -> str:
        return "The average of gallons."

    def define_kpi(self, name: str, asset: str, *a: Any, **k: Any) -> dict[str, Any]:
        self.added.append(asset)
        return {"kpi_id": "k"}


def _page() -> None:
    import sys

    from gaia.ui import build, redraw

    redraw.drawn(lambda: build._by_hand(sys.modules["fake_kpi_model"].m))


@pytest.fixture()
def fake(monkeypatch):
    from gaia.ui import screens

    mod: Any = ModuleType("fake_kpi_model")
    mod.m = Fake()
    monkeypatch.setitem(sys.modules, "fake_kpi_model", mod)
    monkeypatch.setattr(screens, "_run", lambda: SimpleNamespace(clear=lambda: None))
    return mod.m


def _say(at: AppTest) -> str:
    return " ".join(x.value for x in at.markdown)


def _press(at: AppTest, label: str) -> AppTest:
    return next(b for b in at.button if b.label == label).click().run()


def test_the_likeliest_table_first_and_the_others_named():
    fit = Fake().kpi_fit("Revenue per load Total revenue divided by the number of loads", FUEL)
    assert fit["missing"] == ["revenue", "load"]
    assert [x["asset"] for x in fit["tables"]] == [LOADS, SITES]  # a tie no longer means a blank
    assert Fake().kpi_fit("Fuel cost", FUEL)["missing"] == []
    assert Fake().kpi_fit("Happiness", FUEL) == {"tables": [], "missing": []}


def test_a_table_that_does_not_fit_is_said_before_anything_is_calculated(fake):
    at = AppTest.from_function(_page).run()
    assert not at.exception
    at.selectbox(key="nkpi_asset").set_value(FUEL).run()  # as the KPI before it left it
    at.text_input(key="nkpi_name").set_value("Revenue per load").run()
    at.text_area(key="nkpi_words").set_value("Total revenue divided by the number of loads").run()
    assert "Gaia finds nothing about revenue" in _say(at) and "sales.loads" in _say(at)
    _press(at, "Draft it")
    assert fake.drafted == []
    next(b for b in at.button if b.label.startswith("Use ")).click().run()
    assert at.selectbox(key="nkpi_asset").value == LOADS and "Gaia finds nothing" not in _say(at)
    _press(at, "Draft it")
    assert fake.drafted == [("Revenue per load", LOADS)]
    assert at.text_area(key="nkpi_sql").value == "SUM(revenue)" and "12.00" in _say(at)

    _press(at, "Add KPI")
    assert fake.added == [LOADS]
    at.run()
    assert at.selectbox(key="nkpi_asset").value is None and at.text_input(key="nkpi_name").value == ""


def test_a_person_may_keep_their_table_and_check_their_own_formula(fake):
    at = AppTest.from_function(_page).run()
    at.selectbox(key="nkpi_asset").set_value(FUEL).run()
    at.text_input(key="nkpi_name").set_value("Revenue share").run()
    _press(at, "Draft it")
    assert "how it is calculated" in at.warning[0].value and "a name" not in at.warning[0].value
    at.text_area(key="nkpi_words").set_value("Revenue of loads").run()
    _press(at, "Keep this table")
    assert "Gaia finds nothing" not in _say(at)
    _press(at, "Write the formula")
    at.text_area(key="nkpi_sql").set_value("AVG(gallons)").run()
    _press(at, "See what it comes to today")
    assert "31.8%" in _say(at)
    _press(at, "Start over")
    assert at.selectbox(key="nkpi_asset").value is None and at.text_area(key="nkpi_words").value == ""


def test_copies_and_a_second_official_kpi_are_said_before_adding(fake):
    at = AppTest.from_function(_page).run()
    at.text_input(key="nkpi_name").set_value("Revenue of loads").run()
    at.text_area(key="nkpi_words").set_value("All revenue of loads").run()
    _press(at, "Draft it")
    warned = " ".join(w.value for w in at.warning)
    assert "40 of the 540 rows are exact copies" in warned and "Load revenue" in warned


def test_gaia_recommends_the_table_when_nobody_chose_one(fake):
    at = AppTest.from_function(_page).run()
    at.text_input(key="nkpi_name").set_value("Revenue per load").run()
    at.text_area(key="nkpi_words").set_value("Total revenue by number of loads").run()
    assert at.selectbox(key="nkpi_asset").value == LOADS
    assert "Gaia recommends this table" in _say(at) and "sales.sites could fit too" in _say(at)
    at.text_input(key="nkpi_name").set_value("Fuel").run()
    at.text_area(key="nkpi_words").set_value("Total cost of gallons").run()
    assert at.selectbox(key="nkpi_asset").value == FUEL  # nobody chose the other one


def test_rules_that_match_nothing_are_better_rejected():
    row = {"proposed_by": "ai:x", "status": "needs_owner", "question_for_owner": ""}
    s: Any = {
        "row": row,
        "plan": SimpleNamespace(rules=[]),
        "checks": {"groups": {"across": 0}, "unclear": 1774},
    }
    assert "1,774 pairs" in _matches_nothing(s)
    assert _matches_nothing({**s, "checks": {"groups": {"across": 3}, "unclear": 1774}}) == ""
    assert _matches_nothing({**s, "checks": {"groups": {"across": 0}, "unclear": 4}}) == ""
    assert _matches_nothing({**s, "row": {**row, "proposed_by": "user:me"}}) == ""


def test_a_formula_error_names_the_column_that_was_meant():
    from gaia.services.semantics.sql import _no_column, _one_number
    from gaia.services.sqlsafe import parse_one

    said = _no_column(parse_one("SUM(total_costs)"), {"total_cost", "city"})
    assert said == "This table has no column called total_costs. Did you mean total_cost?"
    assert _no_column(parse_one("SUM(zzz)"), {"total_cost"}) == "This table has no column called zzz."
    assert "AVG(total_cost)" in _one_number(parse_one("total_cost"))


def test_a_formula_changed_by_hand_offers_new_words_for_its_meaning(fake):
    at = AppTest.from_function(_page).run()
    at.text_input(key="nkpi_name").set_value("Revenue of the loads").run()
    at.text_area(key="nkpi_words").set_value("All revenue of loads").run()
    _press(at, "Draft it")
    at.text_area(key="nkpi_sql").set_value("AVG(weight)").run()
    assert any("still describe the one before" in w.value for w in at.warning)
    _press(at, "Use these words")
    assert at.text_area(key="nkpi_def").value == "The average of gallons."
    assert not any("still describe" in w.value for w in at.warning)
