"""Rules that make no sense for their table are never put in front of a person (live round 3)."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.domain import rule_words
from gaia.domain.contracts import DraftedRule
from gaia.services.quality import failing, origin, problem_words
from gaia.services.quality.advice import recommend
from gaia.services.quality.baseline import Draft
from gaia.services.quality.drafting import Keys, cannot_be_right, points_elsewhere
from gaia.services.quality.executor import RuleResult
from gaia.services.quality.sense import SET_ASIDE, Compared, contradicts, senseless, set_aside
from gaia.ui import rule_rows


def _rule(kind: str, column: str | None = None, **params: Any) -> DraftedRule:
    return DraftedRule(id="r", type=kind, column=column, params=params, rationale="why", confidence=0.9)


NEVER_EARLY = _rule("column_comparison", left="actual_at", op=">=", right="planned_at")


def _said(op: str, columns: tuple[str, str] = ("actual_at", "planned_at"), both: bool = False) -> Compared:
    signs = {"<=": {"<", "="}, ">=": {">", "="}, ">": {">"}, "<": {"<"}}[op]
    return Compared("On time", columns, frozenset(signs), both)


@pytest.mark.parametrize(
    ("said", "against"),
    [
        (_said("<="), True),  # on time is at or before the plan, which the rule calls an error
        (_said(">=", ("planned_at", "actual_at")), True),  # the same, written the other way round
        (_said(">="), False),  # says what the rule says
        (_said(">", both=True), True),  # late is after the plan, so the others are on time and not wrong
        (_said("<=", ("actual_at", "billed_at")), False),  # about another column
    ],
)
def test_a_rule_never_calls_wrong_what_a_business_rule_counts_as_normal(
    said: Compared, against: bool
) -> None:
    assert bool(contradicts(NEVER_EARLY, [said])) is against
    same = _rule("custom_sql", row_condition="`actual_at` >= planned_at")
    assert bool(contradicts(same, [said])) is against


def test_no_new_rows_in_a_table_of_bad_rows_is_good_news() -> None:
    fresh = _rule("freshness", timestamp_column="set_at", max_age_hours=30)
    for name in ("orders_quarantine", "orders_key_check", "Order_Rejects", "bad_rows"):
        assert set_aside(name) and senseless(fresh, name, [], []) == SET_ASIDE, name
    for name in ("orders", "project_check_ins", "object_rejection_reasons"):
        assert not set_aside(name), name
    assert set_aside("anything", ["id", "_gaia_quarantined_at"])
    assert senseless(_rule("not_null", "id"), "orders_quarantine", [], []) is None


def _result(rule: DraftedRule, share: float) -> tuple[Draft, RuleResult]:
    return Draft(rule, [], "ai"), RuleResult("r", 1, rule, 1000, int(1000 * share), share)


def test_gaia_never_asks_about_a_draft_it_would_recommend_rejecting() -> None:
    assert "how the data normally is" in str(cannot_be_right(*_result(NEVER_EARLY, 0.33), 0.2))
    assert cannot_be_right(*_result(NEVER_EARLY, 0.05), 0.2) is None
    # a wider list or range may be right, and Gaia offers that instead
    assert cannot_be_right(*_result(_rule("range", "n", min=0, max=5), 0.33), 0.2) is None


def test_a_reference_points_from_the_many_to_the_one() -> None:
    """A driver without a trip is no error. A trip without a known driver is."""
    every = _rule("referential", "driver_id", ref_asset="c.s.trips", ref_column="driver_id")
    for of in ({"c.s.trips": ["trip_id"]}, {}):  # also when nobody knows the key of the other table
        why = points_elsewhere(every.model_copy(deep=True), Keys(["driver_id"], {}, of))
        assert "points here" in str(why)
    known = _rule("referential", "driver_id", ref_asset="c.s.drivers", ref_column="driver_id")
    assert points_elsewhere(known, Keys(["trip_id"], {}, {"c.s.drivers": ["driver_id"]})) is None


def test_what_speaks_against_a_rule_comes_before_its_counts() -> None:
    row = {"rule_type": "freshness", "dryrun_rows_failed": 1, "dryrun_rows_checked": 1, "rationale": ""}
    got = recommend(row, against=SET_ASIDE)
    assert got and got.verdict == "reject" and "on a good day none arrive" in got.says


# The list of what fails, and the words about it ---------------------------------------------------------------
def test_what_is_most_serious_comes_first_and_copies_stand_together() -> None:
    def r(table: str, rule: str, bad: int) -> dict[str, Any]:
        return {"rule_id": f"{table}:{rule}", "asset_id": table, "rows_failed": bad}

    rules = {
        "c.erp.orders:zip": {"rule_type": "pattern", "severity": "warn"},
        "c.erp_dev.orders:zip": {"rule_type": "pattern", "severity": "error"},
        "c.erp.orders:state": {"rule_type": "accepted_values", "severity": "error"},
        "c.crm.orders:state": {"rule_type": "accepted_values", "severity": "error"},
        "c.erp.trips:late": {"rule_type": "freshness", "severity": "error"},
        "c.erp.trips:sql": {"rule_type": "custom_sql", "severity": "error"},
    }
    rows = [
        r(rid.rsplit(":", 1)[0], rid.rsplit(":", 1)[1], n)
        for rid, n in zip(rules, (90, 5, 7, 9, 1, 0), strict=True)
    ]
    weights = {
        rid: failing.weight(x, rules[rid], broken=rid.endswith("sql"))
        for x in rows
        if (rid := str(x["rule_id"]))
    }
    got = [[str(x["rule_id"])[2:] for x in some] for some in failing.grouped(rows, rules, weights)]
    assert got == [
        ["erp.trips:late"],  # a table nobody loads
        ["crm.orders:state"],  # another system, not a copy
        ["erp.orders:state"],
        ["erp.orders:zip", "erp_dev.orders:zip"],  # as serious as its worst copy, the table in use first
        ["erp.trips:sql"],  # says nothing about the data
    ]


def test_codes_in_a_text_get_the_name_people_use() -> None:
    names = {"dt1": "Order Date", "note": "Remark", "amt": "Amount"}
    said = rule_words.with_names("DT1 is more likely wrong. Correct DT1. The note is fine. c.s.DT1", names)
    assert said == "Order Date (DT1) is more likely wrong. Correct Order Date. The note is fine. c.s.DT1"


def test_a_heading_says_what_the_column_is() -> None:
    names = {"dt2": "Ship Date", "order_no": "Order No"}
    assert rule_rows.head("DT2", names) == "Ship Date (DT2)"
    assert rule_rows.head("DT2 becomes", names) == "Ship Date (DT2) becomes"
    assert rule_rows.head("ORDER_NO", names) == "ORDER_NO"  # it already says so


def test_the_words_of_an_engineer_never_reach_a_person() -> None:
    for text in (
        "0.0 baseline median fail_rate",
        "Check the ETL pipeline",
        "erp2.sales.ord_line failed",
        "The upstream job",
    ):
        assert not problem_words.plain(text), text
    for text in ("Blanks in ZIP Code jumped from 1% to 20% in the latest load.", "It is 1.0% now."):
        assert problem_words.plain(text) == text


def test_a_late_table_says_since_when() -> None:
    found = {"evaluated_at": "2026-12-20T12:00:00+00:00", "metric_value": 48.0}
    assert (
        problem_words.late("Order Lines", found) == "Order Lines has had no new data since Dec 18, 12:00 UTC"
    )
    row = {"asset_id": "c.erp.ord_line", "detail_json": "{}", "rows_failed": 1}
    note = origin.note(
        row,
        "x",
        late="Order Lines has had no new data since Dec 18",
        expected="New data should arrive daily.",
    )
    assert "no new data since Dec 18. New data should arrive daily." in note and "row" not in note


def test_a_changed_list_is_named_again_when_it_was_named_before() -> None:
    old = {"rule_type": "accepted_values", "column_name": "st", "origin": "ai"}
    new = {**old, "params_json": '{"values": ["A", "I", "X"]}'}
    old |= {"params_json": '{"values": ["A", "I"]}', "description": "Status is always A or I."}
    assert rule_words.offer(old, new) == "Status is always A, I or X."
    hidden = {**old, "description": "Status is always one of 2 allowed values."}
    assert "3 allowed values" in rule_words.offer(hidden, new)
