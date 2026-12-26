"""What the last read through quality rules, KPIs and business rules found: each of these went wrong before."""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace as N
from typing import Any

import pytest

from gaia.domain.assets import AssetRef
from gaia.domain.business_rules import true_elsewhere
from gaia.domain.enums import ActorType, Status
from gaia.services import items
from gaia.services.quality import correct, drafting, problem_words
from gaia.services.quality.correct_sql import Correction
from gaia.services.semantics import decide, today

T = "c.s.orders"


# --- a correction a person turned down ---------------------------------------------------------------------------
def _swap(near: list[float]) -> dict[str, Any]:
    fix = Correction("swap", "ship_dt", {"with": "order_dt", "op": ">=", "near": near}, "timestamp")
    draft = correct.Draft(fix, "Swap", "Swap 3 rows.", "seen", 0.85)
    res: Any = N(rule_id=f"{T}:x", version=1, rows_checked=100)
    row = correct._row(AssetRef.parse(T), res, draft, correct.Trial(3, 0, [], 3, 0), by=correct.GAIA)
    return {**row, "correction_id": items.new_id()}


def _offer(store: Any, near: list[float]) -> bool:
    g: Any = N(store=store)
    return correct._propose(g, _swap(near), actor=correct.GAIA, actor_type=ActorType.SERVICE)


@pytest.mark.parametrize("before_this_version", [False, True])
def test_a_swap_a_person_turned_down_stays_down_when_new_rows_move_the_usual_range(
    store: Any, before_this_version: bool
) -> None:
    g: Any = N(store=store)
    assert _offer(store, [3600.0, 86400.0])
    (row,) = correct._for_rule(g, f"{T}:x", items.WAITING)
    items.set_status(store, "dq_correction", row, Status.REJECTED, actor="ann", actor_type=ActorType.USER)
    if before_this_version:  # its hash was made with the range in it
        store.update(correct.TABLE, {"fix_hash": "made another way"}, {"correction_id": row["correction_id"]})
    assert not _offer(store, [3600.0, 86460.0])
    assert [r["status"] for r in store.select(correct.TABLE)] == ["rejected"]


def test_a_waiting_swap_keeps_its_numbers_and_the_range_they_were_counted_with_together(store: Any) -> None:
    g: Any = N(store=store)
    assert _offer(store, [3600.0, 86400.0]) and not _offer(store, [3600.0, 86460.0])
    (row,) = correct._for_rule(g, f"{T}:x", items.WAITING)
    assert json.loads(row["params_json"])["near"] == [3600.0, 86460.0] and int(row["version"]) == 1


# --- percentages -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("sql", "value", "said"),
    [
        # 100 is only a number that rows are compared with
        ("SUM(CASE WHEN weight > 100 THEN rev ELSE 0 END) / SUM(rev)", 0.12, "12.0%"),
        ("SUM(CASE WHEN weight > 100 THEN rev ELSE 0 END) / NULLIF(SUM(rev), 0)", 0.12, "12.0%"),
        ("SUM(CASE WHEN kg * 100 > 5 THEN rev END) / SUM(rev)", 0.12, "12.0%"),
        ("SUM(rev) FILTER (WHERE weight >= 100) / SUM(rev)", 0.12, "12.0%"),
        # plain ratios
        ("SUM(a) / SUM(b)", 0.35, "35.0%"),
        ("1 - SUM(cost) / SUM(rev)", 0.2, "20.0%"),
        ("COUNT_IF(late_min > 15) / COUNT(*)", 0.35, "35.0%"),
        ("SUM(a * 100) / SUM(b * 100)", 0.35, "35.0%"),
        # in percent already
        ("100.0 * SUM(CASE WHEN s = 'x' THEN 1 ELSE 0 END) / COUNT(*)", 0.4, "0.4%"),
        ("100.0 * COUNT(CASE WHEN s = 'x' THEN 1 END) / COUNT(*)", 0.4, "0.4%"),
        ("SUM(CASE WHEN s = 'x' THEN 1 ELSE 0 END) * 100 / COUNT(*)", 0.4, "0.4%"),
        ("ROUND(100 * SUM(rev - cost) / SUM(rev), 1)", 0.7, "0.7%"),
        ("SUM(a) / SUM(b) * 100", 0.7, "0.7%"),
        ("SUM(a) / (SUM(b) / 100)", 0.7, "0.7%"),
        ("SUM(a) / SUM(b) / 0.01", 0.7, "0.7%"),
        ("AVG(CASE WHEN late_min > 15 THEN 100 ELSE 0 END)", 0.5, "0.5%"),
        ("100 - 100 * SUM(cost) / SUM(rev)", 0.5, "0.5%"),
        ("CASE WHEN SUM(b) > 100 THEN 100 * SUM(a) / SUM(b) END", 0.5, "0.5%"),
    ],
)
def test_a_percentage_is_right_for_a_ratio_and_for_a_formula_in_percent(
    sql: str, value: float, said: str
) -> None:
    assert today.say(value, "Error rate", sql, "%") == said
    assert today.say(value, "Errors", sql, "%") == said
    if said == f"{value}%":  # its name alone doesn't multiply it once more either
        assert today.say(value, "Error rate", sql) == str(value)


# --- the unit of a changed formula -------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("unit", "new", "said", "want"),
    [
        ("USD", "COUNT(*)", None, "rows"),
        ("USD", "COUNT(*)", "USD", "rows"),  # the form sends the unit nobody touched
        (None, "COUNT(*)", "USD", "rows"),
        ("USD", "COUNT(*)", "loads", "loads"),  # someone said what it is
        ("US dollars", "SUM(rev) FILTER (WHERE city = 'x')", None, "US dollars"),  # still an amount
    ],
)
def test_a_new_formula_does_not_keep_the_unit_of_the_old_one(
    store: Any, unit: str | None, new: str, said: str | None, want: str
) -> None:
    store.insert(
        "gaia_column_meanings",
        [{"asset_id": T, "column_name": "rev", "unit": "USD", "status": "approved", "is_current": True, "version": 1}],
    )  # fmt: skip
    g: Any = N(store=store)
    row = {"source_asset": T, "expression_sql": "SUM(rev)", "unit": unit}
    assert decide.unit_after(g, row, new, said)["unit"] == want


def test_the_review_page_works_out_the_unit_of_a_changed_formula_too(store: Any) -> None:
    from gaia.services.review import ReviewService

    rv = ReviewService(store)
    rv.formula_check = lambda row, sql: sql
    rv.unit_after = lambda row, sql: decide.unit_after(N(store=store), row, sql)  # type: ignore[arg-type]
    row = {"source_asset": T, "expression_sql": "SUM(rev)", "unit": "USD"}
    assert rv._formula_works(row, {"expression_sql": "COUNT(*)"})["unit"] == "rows"
    assert rv._formula_works(row, {"expression_sql": "COUNT(*)", "unit": "loads"})["unit"] == "loads"


# --- drafts Gaia takes back --------------------------------------------------------------------------------------
def _draft(store: Any, rid: str, note: str | None) -> None:
    row = {"rule_id": rid, "asset_id": T, "column_name": "city", "rule_type": "not_null", "params_json": "{}"}
    row |= {"severity": "warn", "description": "City is filled in", "origin": "ai", "status": "needs_owner"}
    row |= {"dryrun_rows_checked": 100, "dryrun_rows_failed": 90, "dryrun_fail_rate": 0.9, "confidence": 0.6}
    row |= {"evidence_json": "[]", "proposed_by": "ai:x", "proposed_at": items.now(), "review_note": note}
    row |= {"assigned_role": "owner", "assigned_to": "ann"}
    items.add_version(store, "dq_rule", None, row, actor="x", actor_type=ActorType.SERVICE, action="propose")


def test_a_rule_someone_was_asked_about_is_not_taken_back(store: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(drafting, "_known", lambda g, a: (None, N(), []))
    monkeypatch.setattr(drafting, "no_longer_asked", lambda *a: None)
    _draft(store, f"{T}:asked", items.asked_note(None, "rahil", "ann", "Can city be empty?"))
    _draft(store, f"{T}:nobody", None)
    g: Any = N(store=store, cfg=N(quality=N(max_dryrun_fail_rate=0.2)))
    assert drafting.tidy_waiting(g) == 1
    now = {r["rule_id"]: r for r in store.select("gaia_dq_rules", {"is_current": True})}
    assert now[f"{T}:asked"]["status"] == "needs_owner" and "Can city" in now[f"{T}:asked"]["review_note"]
    assert now[f"{T}:nobody"]["status"] == "superseded"


# --- an open problem and today's numbers -------------------------------------------------------------------------
RULE = {
    "rule_type": "not_null",
    "column_name": "city",
    "params_json": "{}",
    "description": "City is filled in",
}


def _said(monkeypatch: Any, summary: str, **found: Any) -> problem_words.Said:
    monkeypatch.setattr(problem_words, "whom", lambda g, a, me="": "Ask Ann")
    inc = {
        "asset_id": T,
        "kind": "rule_flip",
        "run_id": "r1",
        "baseline_value": 0.0,
        "detected_value": 0.0024,
    }
    g: Any = None
    return problem_words.say(g, {**inc, "summary": summary}, table="Orders", rule=RULE, found=found)


OPENED = "12 of 5,000 rows in Orders break a rule: City is filled in."


def test_a_problem_says_the_numbers_of_the_newest_check(monkeypatch: Any) -> None:
    got = _said(monkeypatch, OPENED, run_id="r2", rows_failed=300, rows_checked=5000, passed=0)
    assert got.title.startswith("300 of 5,000 rows in Orders") and got.measured[1][1].startswith(
        "300 of 5,000"
    )
    got = _said(monkeypatch, OPENED, run_id="r2", rows_failed=0, rows_checked=5000, passed=1)
    assert got.over and "0 of" not in got.title and "12" not in got.title and "City is filled in" in got.title
    # words without numbers can't get old, and the ones it was opened with are right for that check
    words = "City is empty in many new orders"
    assert _said(monkeypatch, words, run_id="r2", rows_failed=300, rows_checked=5000).title == words
    words = "0.2% of the orders have no city"
    assert _said(monkeypatch, words, run_id="r1", rows_failed=12, rows_checked=5000).title == words


@pytest.mark.parametrize(
    "found",
    [
        {"rows_failed": 0, "rows_checked": 0, "passed": 0, "samples_json": '{"error": "no access"}'},
        {"rows_failed": 0, "rows_checked": 5000, "passed": 0, "samples_json": '{"error": "no access"}'},
        {"rows_failed": None, "rows_checked": 5000, "passed": 0},
    ],
)
def test_a_check_without_a_count_never_says_none_break_it(monkeypatch: Any, found: dict[str, Any]) -> None:
    got = _said(monkeypatch, OPENED, run_id="r2", **found)
    assert got.title == OPENED.rstrip(".") or got.title == OPENED
    assert got.measured[1][1] == "0.2%"


# --- when A then B, and A as a part of what must be ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("statement", "sql", "changed"),
    [
        (
            "The status of a closed order must be 'Closed' and it must have an end date.",
            "{status} = 'Closed' AND {ended} IS NOT NULL",
            False,
        ),
        (
            "Every closed order must have status Closed and an end date.",
            "{status} = 'Closed' AND {ended} IS NOT NULL",
            False,
        ),
        (
            "When an order is closed, its status is Closed and it has an end date.",
            "{status} = 'Closed' AND {ended} IS NOT NULL",
            False,
        ),
        ("Completed trips must have a driver.", "{status} = 'Completed' AND {driver} IS NOT NULL", True),
        (
            "Shipped orders must have a shipped weight.",
            "{status} = 'Shipped' AND {weight} > 0",
            True,
        ),
        ("A trip needs a driver when it is completed.", "{status} = 'Completed' AND {driver} > 0", True),
    ],
)
def test_what_a_row_must_be_is_not_which_rows_the_rule_is_about(
    statement: str, sql: str, changed: bool
) -> None:
    assert bool(true_elsewhere(statement, sql)) is changed


def test_a_rule_whose_sql_was_written_again_says_that_other_rows_do_not_break_it() -> None:
    from gaia.services.business_rules import _changed
    from gaia.services.rule_drafting import OTHER_ROWS

    row = {"rule_type": "validation", "statement": "old", "expression_sql": "{b} > 0", "evidence_json": "[]"}
    sql = "CASE WHEN {a} = 'x' THEN {b} > 0 ELSE TRUE END"
    ev = _changed(row, {"statement": "new", "expression_sql": sql}, "ann", True)
    assert OTHER_ROWS in ev
    back = {**row, "expression_sql": sql, "evidence_json": json.dumps(ev)}
    assert OTHER_ROWS not in _changed(back, {"expression_sql": "{b} > 0"}, "ann", True)


# --- the table of a typed rule -------------------------------------------------------------------------------------
def test_a_column_whose_meaning_was_turned_down_is_still_a_column(store: Any) -> None:
    from gaia.ui.model import AppModel

    rule_sql = inspect.unwrap(AppModel.rule_sql)

    def meaning(asset: str, status: str, name: str) -> dict[str, Any]:
        return {"asset_id": asset, "column_name": "total", "business_name": name, "status": status} | {
            "is_current": True,
            "version": 1,
        }

    store.insert(
        "gaia_column_meanings",
        [meaning("c.s.orders", "rejected", "Wrong name"), meaning("c.s.invoices", "approved", "Total")],
    )
    store.insert(
        "gaia_profiles",
        [{"asset_id": "c.s.refunds", "column_name": "back", "profiled_at": items.now(), "run_id": "r"}],
    )
    m: Any = N(g=N(store=store), assets=lambda: ["c.s.orders", "c.s.invoices", "c.s.refunds"])
    (x,) = rule_sql(m, "total > 5").inputs
    assert not x.sure and {"c.s.orders.total", "c.s.invoices.total"} <= set(x.options)
    (x,) = rule_sql(m, "orders.total > 5").inputs
    assert x.sure and x.column == "c.s.orders.total" and x.term is None
    (x,) = rule_sql(m, "back > 5").inputs  # read, and nobody has said yet what it means
    assert x.sure and x.column == "c.s.refunds.back"


def test_the_checks_say_how_many_drafts_they_took_back() -> None:
    from gaia.ui.steps import took_back

    assert took_back({}) == took_back({"taken_back": 0}) == ""
    assert took_back({"taken_back": 1}).endswith("took back 1 drafted rule that no longer fits your data.")
    assert took_back({"taken_back": 3}).endswith("took back 3 drafted rules that no longer fit your data.")
