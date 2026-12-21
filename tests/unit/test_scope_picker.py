"""Settings, Scope: which patterns the table picker shows, and the live count (D-158)."""

from __future__ import annotations

from gaia.ui.model import scope_picks, tables_in

TREE = {"sales": {"crm": ["accounts", "contacts"], "erp": ["orders"]}, "hr": {"core": ["people"]}}


def test_picker_shapes_and_the_rest_stay_typed() -> None:
    picks, other = scope_picks(
        ["sales.*", "hr.*.*", "sales.crm.*", "Sales.ERP.Orders", "*", "sales.c*.*", "a.b"]
    )
    assert picks == ["sales.*", "hr.*", "sales.crm.*", "sales.erp.orders"]
    assert other == ["*", "sales.c*.*", "a.b"]


def test_count_follows_include_and_exclude() -> None:
    assert tables_in(TREE, ["sales.*"], []) == 3
    assert tables_in(TREE, ["sales.crm.*", "hr.core.people"], []) == 3
    assert tables_in(TREE, ["*"], ["sales.crm.*"]) == 2
    assert tables_in(TREE, [], []) == 0
