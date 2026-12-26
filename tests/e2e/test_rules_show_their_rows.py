"""Whoever decides on a rule sees which rows break it first, can find them, and reads what Gaia recommends and why.
The tables are made up per test."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_corrections import (  # noqa: F401
    VIEWER,
    _app,
    _item_screen,
    _words,
    not_personal,
    rule,
    world,
)

from gaia.jobs.core import job_profile
from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.services.quality import correct
from gaia.services.quality.drafting import AlreadyThere
from gaia.services.review import approvable_together
from gaia.ui.model import AppModel

SALES = """SELECT concat('S', 1000 + id) AS sale_no, IF(id < 3, 'X', 'A') AS state_code, CAST(id * 10 AS INT) AS amount,
  CASE WHEN id < 5 THEN CAST(id * 10 AS INT) * 1.5 + IF(id = 0, 1.0, 0.0) ELSE 0.0 END AS refund FROM range(200)"""


def _review_screen() -> None:
    from gaia.ui import screens, workbench

    workbench.review(screens._model(), ["dq_rule"], "rq")


def _wait(m: Any, t: str, kind: str, column: str, params: dict[str, Any], says: str = "") -> str:
    out = m.write_rule(t, kind, column, params, "error", says)
    assert out["proposed"] == 1, out
    return str(out["rule_id"])


def _drafted(m: Any, rid: str, confidence: float, **more: Any) -> None:
    """As if Gaia had drafted it."""
    row = {"confidence": confidence, "origin": "ai", "proposed_by": "ai:x", "assigned_role": "engineer"}
    m.g.store.update("gaia_dq_rules", row | {"status": "proposed"} | more, {"rule_id": rid})


def _start(w: Any) -> Any:
    """Gaia has read the tables, so it knows which columns it may show."""
    m = w.start()
    job_profile(m.g)
    return m


def _tables(at: Any) -> list[Any]:
    return [d.value for d in at.dataframe]


def test_rows_lead_to_the_row_and_hidden_values_say_why(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.sold", SALES)
    m = _start(world)
    not_personal(m, t)
    rid = _wait(m, t, "accepted_values", "state_code", {"values": ["A"]})
    got = m.failing_rows(rid)
    assert got["rows_failed"] == 3 and {r["sale_no"] for r in got["samples"]} == {"S1000", "S1001", "S1002"}
    assert got["hidden"] == {}

    # what an earlier version kept: five times the same value. The rows are looked up again
    old = json.dumps([{"state_code": "X"}] * 3)
    m.g.store.update("gaia_dq_rules", {"dryrun_samples_json": old}, {"rule_id": rid})
    m.g.extras.pop("rule_rows", None)
    assert {r["sale_no"] for r in m.failing_rows(rid)["samples"]} == {"S1000", "S1001", "S1002"}
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    assert any({"sale_no", "state_code"} <= set(d.columns) and len(d) == 3 for d in _tables(at))
    assert "The rows that break it." in _words(at) and "1.5% of rows would break it (3 of 200)" in _words(at)

    # the key is personal: its values never show, the page says why, and other columns stand beside it
    m.g.store.update("gaia_column_meanings", {"pii": "likely"}, {"asset_id": t, "column_name": "sale_no"})
    m.g.extras.pop("rule_rows", None)
    got = m.failing_rows(rid)
    assert got["hidden"].get("sale_no", "personal") == "personal"
    assert "S100" not in json.dumps(got["samples"]) and any(
        k not in ("sale_no", "state_code") for k in got["samples"][0]
    )
    # someone who may not see values sees none, on any way in
    seen = AppModel(m.g, VIEWER).failing_rows(rid)
    assert seen["samples"] == [] and seen["withheld"]


def test_the_card_shows_the_rows_and_a_recommendation_before_anyone_approves(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.sold", SALES)
    m = _start(world)
    not_personal(m, t)
    wrong = _wait(m, t, "range", "amount", {"min": 100})  # 5%: ten small sales
    fine = _wait(m, t, "not_null", "sale_no", {})
    bad = _wait(m, t, "custom_sql", "", {"row_condition": "state_code = 'A'"}, "The state is A")
    usual = _wait(m, t, "range", "amount", {"min": 0, "max": 1980})  # one sale is just above
    silly = _wait(m, t, "custom_sql", "", {"row_condition": "refund > 0"}, "Every sale has a refund")
    for x in (wrong, fine, bad, usual, silly):
        _drafted(m, x, 0.95)
    _drafted(
        m, usual, 0.95, origin="baseline"
    )  # a limit the model only took from today's values is never widened

    # Approve all: only what no row breaks
    row = items.get_current(m.g.store, "dq_rule", bad)
    assert not approvable_together("dq_rule", row, 0.9)
    assert m.bulk_approve("dq_rule", [bad]).skipped[bad].startswith("rows break it today")

    assert m.rule_advice(fine) is None
    assert (
        m.rule_advice(bad)["verdict"] == "approve"
        and "98.5% of the rows follow it" in m.rule_advice(bad)["says"]
    )
    assert m.rule_advice(silly)["verdict"] == "reject"
    better = m.rule_advice(usual)
    assert better["verdict"] == "change" and json.loads(better["edits"]["params_json"])["max"] == 1990

    at = _app(m, monkeypatch, _review_screen)
    said = _words(at)
    assert "Gaia is sure about one quality rule" in said and "Rows break 4 other rules today" in said
    assert "rows break it" in said and "3 rows break it" in said
    assert "Gaia recommends" in said and _tables(at)  # the first one is one that rows break, with its rows
    # the recommended change is one click, and the sentence keeps its words
    at.session_state["rq_sel"] = usual + "dq_rule"
    at.run()
    next(b for b in at.button if b.label == "Widen the range and approve").click().run()
    assert not at.exception, at.exception
    row = items.get_current(m.g.store, "dq_rule", usual)
    assert row["status"] == "approved" and row["dryrun_rows_failed"] == 0 and "1,990" in row["description"]


def test_a_persons_words_and_the_rows_are_there_before_a_change_is_saved(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.sold", SALES)
    m = _start(world)
    not_personal(m, t)
    rid = _wait(m, t, "custom_sql", "", {"row_condition": "amount >= 15"}, "A sale is at least 15")
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    said = _words(at)
    assert "Written by a person" in said and "100% confident" not in said and "Who wrote it and why" in said
    next(x for x in at.text_input if x.label == "Condition (SQL)").set_value("amount >= 30").run()
    box = next(x for x in at.text_input if x.label == "What the rule says now")
    assert box.value == "A sale is at least 30"  # their own words with the new number
    box.set_value("Nobody buys for less than 30").run()
    next(b for b in at.button if b.label == "Save and approve").click().run()
    assert not at.exception, at.exception
    row = items.get_current(m.g.store, "dq_rule", rid)
    assert row["status"] == "approved" and row["description"] == "Nobody buys for less than 30"

    # the same rule, changed again once it is approved: rows and count come before saving
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    assert "Last check:** none yet" in _words(at)
    next(x for x in at.text_input if x.label == "Condition (SQL)").set_value("amount >= 40").run()
    assert "2.0% of rows would break it (4 of 200)" in _words(at)
    assert any("sale_no" in d.columns and len(d) == 4 for d in _tables(at))
    assert items.get_current(m.g.store, "dq_rule", rid)["version"] == row["version"]  # nothing saved yet
    box = next(x for x in at.text_input if x.label == "What the rule says now")
    assert box.value == "Nobody buys for less than 40"
    next(b for b in at.button if b.label == "Save change").click().run()
    assert not at.exception, at.exception
    now = items.get_current(m.g.store, "dq_rule", rid)
    assert now["description"] == "Nobody buys for less than 40" and "The rule is approved" in (
        m.after_note or "The rule is approved"
    )

    # History says what changed, the page what the last check found
    job_run(m.g)
    d = m.item("dq_rule", rid)
    last = d["changes"][int(now["version"])]
    assert {c["field"] for c in last} == {"params_json", "description"}
    assert d["latest"]["rows_failed"] == 4 and not d["latest"]["earlier"]
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    assert "**Last check, " in _words(at) and "2.0% of rows break it (4 of 200)" in _words(at)
    hist = next(d for d in _tables(at) if "What changed" in d.columns)
    assert hist["What changed"].iloc[0] == "First version" and "was" in hist["What changed"].iloc[-1]
    # nobody without the right to see values reads them in History
    theirs = AppModel(m.g, VIEWER).item("dq_rule", rid)["changes"][int(now["version"])]
    assert all("now" not in c for c in theirs if c["field"] == "params_json")


def test_a_fixed_ratio_is_a_wrong_calculation_and_not_two_swapped_columns(world) -> None:  # noqa: F811
    t = world.table("sales.sold", SALES)
    m = _start(world)
    rid = rule(m, t, "column_comparison", "", {"left": "refund", "op": "<=", "right": "amount"})
    job_run(m.g)
    got = m.dq_corrections([rid])[rid]
    assert "refund is 1.5 times amount in 4 of the 5 failing rows" in got["why_not"]
    assert "swapped" not in got["why_not"]
    # the message for the owner says the same, and which rows
    note = m.owner_note(rid)
    assert "no single place" not in note and "1.5 times amount" in note and "sale_no: S100" in note
    # a column that is hidden here isn't in the message: it says how to find the rows instead
    m.g.store.update("gaia_column_meanings", {"pii": "likely"}, {"asset_id": t, "column_name": "sale_no"})
    m.g.extras.pop("rule_rows", None)
    note = m.owner_note(rid)
    assert "sale_no is left out here" in note and "S100" not in note and "WHERE" in note


def test_a_correction_shows_its_rows_before_it_is_approved(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.sold", SALES)
    m = _start(world)
    rid = rule(m, t, "accepted_values", "state_code", {"values": ["A"]})
    job_run(m.g)
    made = m.propose_correction(rid, "replace", {"map": {"X": "A"}})
    cid = made["correction_id"]
    rows = m.item("dq_correction", cid)["rows"]
    assert {r["sale_no"] for r in rows} == {"S1000", "S1001", "S1002"}
    assert all((r["state_code"], r["Becomes"]) == ("X", "A") for r in rows)
    at = _app(m, monkeypatch, _item_screen, ("dq_correction", cid))
    assert "The rows it changes" in _words(at)
    assert not AppModel(m.g, VIEWER).item("dq_correction", cid).get("rows")
    # hidden in the table, hidden here, on both sides
    m.g.store.update("gaia_column_meanings", {"pii": "likely"}, {"asset_id": t, "column_name": "sale_no"})
    m.g.extras.pop("rule_rows", None)
    assert "S100" not in json.dumps(m.item("dq_correction", cid)["rows"])
    assert correct.rows_of(m.g, items.get_current(m.g.store, "dq_correction", cid))


def test_rules_without_a_result_are_counted_and_the_rest_of_the_list_is_reached(world, monkeypatch) -> None:  # noqa: F811
    a = world.table("sales.sold", SALES)
    b = world.table("sales.other", "SELECT id, id * 2 AS qty FROM range(10)")
    m = _start(world)
    rule(m, a, "not_null", "sale_no", {})
    rule(m, b, "not_null", "qty", {})
    assert m.unchecked_rules() == {a: 1, b: 1}
    job_run(m.g, assets=[a])
    assert m.unchecked_rules() == {b: 1}

    def fix() -> None:
        from gaia.ui import screens, steps

        steps.quality_fix(screens._model())

    said = _words(_app(m, monkeypatch, fix))
    assert "Every rule checked so far passes" in said and "Every rule passes" not in said
    assert "1 approved rule hasn’t been checked yet" in said

    # one table is done, and the person was on another step in between
    _wait(m, b, "not_null", "id", {})
    at = _app(m, monkeypatch, _review_screen)
    at.session_state["_kept_fields"] = {"rq_table": a}
    at.run()
    assert "Nothing is waiting in sales.sold" in _words(at)
    at.button(key="rq_everything").click().run()
    assert not at.exception, at.exception
    assert "Nothing is waiting in" not in _words(at) and "1 waiting" in _words(at)


def test_a_sentence_finds_its_table_and_a_rule_that_is_there_is_opened(world, monkeypatch) -> None:  # noqa: F811
    a = world.table("sales.sold", SALES)
    b = world.table("hr.people", "SELECT id, 'x' AS team, date'2020-01-01' AS hire_date FROM range(9)")
    m = _start(world)
    not_personal(m, a)
    not_personal(m, b)
    got = m.rule_table_for("The refund is never more than the amount")
    assert got["table"] == a and "it has" in got["why"] and "refund" in got["why"]
    assert m.rule_table_for("Everything must be fine")["table"] is None
    m.draft_rule(b, "hire_date is never in the future")
    with pytest.raises(AlreadyThere) as x:
        m.draft_rule(b, "hire_date is never in the future")
    assert m.review.get("dq_rule", x.value.rule_id)["rule_type"] == "not_future"

    def draft() -> None:
        from gaia.ui import screens, steps

        steps._own_rule(screens._model())

    at = _app(m, monkeypatch, draft)
    at.text_input(key="own_words").set_value("The refund is never more than the amount").run()
    assert at.session_state["own_t"] == a and "Gaia picked this table because" in _words(at)
    at.text_input(key="own_words").set_value("The hire date is never in the future").run()
    assert at.session_state["own_t"] == b  # a new sentence is about another table

    # by hand, with a column that isn't there: the error alone, no "Done."
    def write() -> None:
        from gaia.ui import screens

        screens._write_rule(screens._model())

    at = _app(m, monkeypatch, write)
    at.selectbox(key="wr_t").select(a).run()
    at.selectbox(key="wr_k").select("custom_sql").run()
    at.text_input(key=f"wr_custom_sql_{a}_sql").set_value("nothere > 1").run()
    at.button(key="wr_go").click().run()
    assert at.error and not at.success
    at.text_input(key=f"wr_custom_sql_{a}_sql").set_value("amount >= 20").run()
    at.button(key="wr_go").click().run()
    assert not at.exception, at.exception
    assert "Today 2 of 200 rows (1.0%) break it." in _words(at) and any(b.key == "wr_open" for b in at.button)
