"""Which rows a KPI's formula counts, and another KPI about the same thing that counts others."""

from __future__ import annotations

from typing import Any

from gaia.services.semantics.counted import beside, parts, says

NAMES = {"wait": "Waiting Minutes", "kind": "Visit Kind"}
ALL, SOME = "AVG(wait)", "AVG(wait) FILTER (WHERE kind = 'Repair' AND wait > 0)"


def _kpi(name: str, sql: str, status: str = "approved", asset: str = "c.s.visits") -> dict[str, Any]:
    return {"kpi_id": name, "name": name, "source_asset": asset, "expression_sql": sql, "status": status}


def test_the_condition_is_found_however_it_is_written() -> None:
    want = {"wait > 0"}
    for sql in (
        "AVG(wait) FILTER (WHERE wait > 0)",
        "AVG(CASE WHEN wait > 0 THEN wait END)",
        "SUM(CASE WHEN wait > 0 THEN wait ELSE 0 END)",
        "COUNT_IF(wait > 0)",
    ):
        assert {p.where for p in parts(sql)} == want, sql
    assert parts("AVG(CASE WHEN wait > 0 THEN wait ELSE 0 END)")[0].where == ""  # its zeros count
    assert parts("not sql (") == []


def test_without_the_right_to_see_values_only_the_words_are_said() -> None:
    assert says(None, "c.s.visits", SOME, NAMES, count=False) == [  # type: ignore[arg-type]
        "Only rows where Visit Kind is Repair and Waiting Minutes is more than 0 count."
    ]


def test_another_kpi_that_counts_other_rows_is_named() -> None:
    def said(name: str, sql: str, *others: dict[str, Any]) -> str:
        got = beside(name, "c.s.visits", sql, others, NAMES)
        return got[1] if got else ""

    text = said("Average wait at a repair", SOME, _kpi("Average delay", ALL))
    assert "“Average delay” is about nearly the same thing and counts differently" in text
    assert "That one: Average Waiting Minutes. This one: Average Waiting Minutes where" in text
    assert "was rejected" in said("Average wait", SOME, _kpi("Average waiting", ALL, "rejected"))
    assert "drafted a moment ago" in said("Average wait", SOME, _kpi("Average wait time", ALL, "draft"))
    assert not said("Average wait", SOME, _kpi("Average wait", SOME))  # the same formula
    assert not said("Average wait", SOME, _kpi("Average wait", ALL, asset="c.s.other"))
    assert not said("Average wait", SOME, _kpi("Number of visits", "COUNT(*)"))
