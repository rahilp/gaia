"""Which rows a KPI's formula counts, and another KPI about the same thing that counts others."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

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
    # the names say already how they differ, or they are two things
    amount = {"amount": "Amount"}
    paid, back = "SUM(amount) FILTER (WHERE kind = 'P')", "SUM(amount) FILTER (WHERE kind = 'R')"
    assert beside("Paid revenue", "c.s.visits", paid, [_kpi("Refunded amount", back)], amount) is None
    assert (
        beside("Late order amount", "c.s.visits", paid, [_kpi("Order amount", "SUM(amount)")], amount) is None
    )
    assert (
        beside("Order amount", "c.s.visits", "SUM(amount)", [_kpi("Late order amount", paid)], amount) is None
    )
    assert not said("Cancelled orders", "COUNT_IF(kind = 'C')", _kpi("Orders", "COUNT(*)"))
    per = [_kpi("Average amount per customer", "SUM(amount) / COUNT(DISTINCT who)")]
    assert beside("Average order value", "c.s.visits", "SUM(amount) / COUNT(*)", per, amount) is None
    assert beside(
        "Total revenue", "c.s.visits", paid, [_kpi("Revenue", back)], amount
    )  # one name, two numbers


class _Ten:
    """Ten visits: 2 late, 8 done, 4 with a wait of which one is 0."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE t (id, late, kind, amount, wait)")
        for i in range(10):
            kind, wait = "D" if i < 8 else "C", i if i < 4 else None
            self.db.execute("INSERT INTO t VALUES (?, ?, ?, 10, ?)", (i, int(i < 2), kind, wait))

    def table_name(self, _: Any) -> str:
        return "t"

    def sql(self, q: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute(q.replace("`", '"').replace("TRY_CAST", "CAST"))]


ALL_TEN = "Another part looks at all 10 rows of the table."
LATE_PART = "One part counts only rows where late is 1: 2 of 10 (20.0%)."
DONE = "Only rows where Visit Kind is D count: 8 of 10 (80.0%). The other 2 rows are left out."


@pytest.mark.parametrize(
    ("sql", "want"),
    [
        ("COUNT_IF(late = 1) / COUNT(*)", [LATE_PART, ALL_TEN]),
        ("SUM(CASE WHEN late = 1 THEN 1 ELSE 0 END) / COUNT(*)", [LATE_PART, ALL_TEN]),
        ("SUM(IF(late = 1, 1, 0)) / COUNT(*)", [LATE_PART, ALL_TEN]),
        ("COUNT(DISTINCT CASE WHEN kind = 'D' THEN id END)", [DONE]),
        ("SUM(amount) FILTER (WHERE kind = 'D') / COUNT_IF(kind = 'D')", [DONE]),
        ("COUNT(*)", ["It looks at all 10 rows of the table."]),
        (
            "COUNT(wait)",
            ["It looks at all 10 rows of the table.", "6 rows without Waiting Minutes are left out."],
        ),
        (
            "SUM(amount) / COUNT(wait)",
            ["It looks at all 10 rows of the table.", "One part leaves out 6 rows without Waiting Minutes."],
        ),
        # what can't be said for sure isn't said
        ("SUM(CASE WHEN kind = 'D' THEN amount WHEN kind = 'C' THEN 0 END)", []),
        ("AVG(NULLIF(wait, 0))", []),
        ("AVG(wait - amount)", []),
        ("COUNT_IF(late = 1) / APPROX_COUNT_DISTINCT(id)", []),
    ],
)
def test_what_is_said_about_the_rows_is_true(sql: str, want: list[str]) -> None:
    assert sorted(says(SimpleNamespace(engine=_Ten()), "c.s.visits", sql, NAMES)) == sorted(want)  # type: ignore[arg-type]
