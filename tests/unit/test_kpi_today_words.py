"""What a KPI's number says, and what exact copies of rows do to it."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.services.semantics import today


@pytest.mark.parametrize(
    ("sql", "share"),
    [
        ("COUNT_IF(refund > 0) / COUNT(*)", True),
        ("SUM(CASE WHEN refund > 0 THEN 1 ELSE 0 END) * 1.0 / COUNT(*)", True),
        ("AVG(CASE WHEN late THEN 1 ELSE 0 END)", True),
        ("SUM(revenue) / COUNT(*)", False),
        ("COUNT(*) / COUNT(DISTINCT shop)", False),
        ("SUM(amt)", False),
    ],
)
def test_a_share_is_known_by_its_formula(sql: str, share: bool) -> None:
    assert today.is_share(sql) is share


def test_a_share_shows_as_a_percentage_whatever_it_is_called() -> None:
    assert today.say(0.07774, "Transactions with a refund", "COUNT_IF(r > 0) / COUNT(*)") == "7.8%"
    assert today.say(0.557, "On-Time Flag Rate") == "55.7%"
    assert today.say(977140.27, "Revenue", "SUM(amt)") == "977,140.27"


@pytest.mark.parametrize(
    ("sql", "value", "said"),
    [
        ("SUM(discount_pct) / COUNT(*)", 12.5, "12.5%"),
        ("SUM(discount_pct * qty) / SUM(qty)", 12.5, "12.5%"),
        ("AVG(discount_pct)", 12.5, "12.5%"),
        ("1 - SUM(cost) / SUM(amt)", 0.35, "35.0%"),
        ("SUM(cost) / SUM(amt)", 0.35, "35.0%"),
        ("(SUM(amt) - SUM(cost)) / SUM(amt)", 1.2, "120.0%"),
        ("100 * SUM(cost) / SUM(amt)", 35, "35%"),
    ],
)
def test_a_percentage_is_never_a_hundred_times_off(sql: str, value: float, said: str) -> None:
    assert today.say(value, "Margin", sql, "%") == said
    assert today.say(value, "Margin", sql, "% of sales") == f"{said} of sales"


def test_copies_say_how_many_and_the_number_without_them() -> None:
    g: Any = SimpleNamespace(store=SimpleNamespace(table_exists=lambda t: False))
    seen = {"values": {"k": 977140.27}, "without": {"k": 972632.38}, "copies": 40, "rows": 8080}
    said = today.copies_said(g, "d.pos.txn_hdr", seen, "k", "Revenue", "SUM(amt)")
    assert "40 of the 8,080 rows are exact copies" in said and "972,632.38, not 977,140.27" in said
    assert "Gaia recommends" in said
    same = {**seen, "without": {"k": 977140.27}}
    assert today.copies_said(g, "d.pos.txn_hdr", same, "k", "Revenue", "SUM(amt)") == ""


def test_a_second_version_of_an_official_kpi_is_found() -> None:
    late = "AVG(CASE WHEN on_time THEN 1 ELSE 0 END)"
    kpis: Any = [{"name": "On-time delivery rate", "source_asset": "c.o.e", "expression_sql": late}]
    assert today.same_as_official("On-Time Flag Rate", "c.o.e", kpis) is kpis[0]
    assert today.same_as_official("On-Time Flag Rate", "c.o.other", kpis) is None
    assert today.same_as_official("Total Detention Minutes", "c.o.e", kpis) is None


def test_a_change_outside_gaia_is_shown_in_words() -> None:
    m = {"name": "x", "expr": "SUM(a)", "comment": "All of it. Certified 2026-12-26. Owner: a@x."}
    assert today.outside_words(json.dumps(m)) == "Formula: SUM(a)\nMeaning: All of it."
    assert today.outside_words("A comment on a column") == "A comment on a column"
    assert today.outside_words(None) == ""


def test_what_is_next_for_copies_follows_how_far_the_table_is():
    from types import SimpleNamespace

    from gaia.services.semantics.today import COPIES_NEXT, copies_next

    kept = {"gaia_dq_corrections": [], "gaia_dq_rules": []}
    store = SimpleNamespace(table_exists=lambda t: True, select=lambda t, where=None: kept[t])
    g = SimpleNamespace(store=store)
    assert copies_next(g, "c.s.t") == ("draft", "")
    kept["gaia_dq_rules"] = [{"rule_id": "r", "status": "needs_owner"}]
    assert copies_next(g, "c.s.t") == ("rule", "r")
    kept["gaia_dq_rules"] = [{"rule_id": "r", "status": "approved"}]
    assert copies_next(g, "c.s.t") == ("run", "r")
    for status, step in (("rejected", "again"), ("proposed", "approve"), ("published", "use")):
        kept["gaia_dq_corrections"] = [{"correction_id": "c", "status": status}]
        assert copies_next(g, "c.s.t") == (step, "c") and step in COPIES_NEXT


def test_a_hundred_is_a_hundred_however_it_is_written() -> None:
    for hundred in ("100", "100.0", "100.00", "1e2"):
        assert today.say(0.4, "Late rate", f"{hundred} * SUM(a) / SUM(b)") == "0.4", hundred
        in_case = f"AVG(CASE WHEN late THEN {hundred} ELSE 0.00 END)"
        assert today.say(0.4, "Late rate", in_case) == "0.4", hundred
    assert today.say(0.4, "Late rate", "SUM(a) / SUM(b) / 0.010") == "0.4"
    assert today.say(0.4, "Late rate", "SUM(a) / SUM(b)") == "40.0%"
