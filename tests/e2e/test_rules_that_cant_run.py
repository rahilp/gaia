"""A quality rule that can't run is never approved, a correction typed by hand says what is wrong with a value, and
what people decided can be found again."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_corrections import (  # noqa: F401
    _app,
    _item_screen,
    _words,
    not_personal,
    rule,
    world,
)

from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.services.quality.can_run import RuleCantRun
from gaia.services.quality.correct import NotCorrectable

LOADS = (
    "SELECT id, id * 10 AS revenue, IF(id < 8, 904, IF(id < 10, 777, 101 + id % 3)) AS loc FROM range(100)"
)
STORES = "SELECT 101 + id AS store_no, concat('Store ', id) AS name FROM range(4)"


def _rule_row(m: Any, rid: str) -> dict[str, Any]:
    return dict(items.get_current(m.g.store, "dq_rule", rid) or {})


def _wrong(name: str) -> dict[str, str]:
    return {"params_json": json.dumps({"row_condition": f"{name} > 0"})}


def test_every_way_to_approve_refuses_a_rule_that_cant_run_and_names_the_column(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.loads", LOADS)
    m = world.start()
    not_personal(m, t)
    out = m.write_rule(
        t, "custom_sql", "", {"row_condition": "revenue >= 0"}, "warn", "Revenue is never negative"
    )
    assert out["proposed"] == 1, out
    (rid,) = [str(r["rule_id"]) for r in m.g.store.select("gaia_dq_rules", {"is_current": True})]

    # edit and approve
    with pytest.raises(RuleCantRun, match=r"no column revenew\. Did you mean revenue"):
        m.approve("dq_rule", rid, edits=_wrong("revenew"))
    row = _rule_row(m, rid)
    assert row["status"] == "proposed" and row["version"] == 1 and "revenue >= 0" in row["params_json"]
    assert "no column revenew" in m.try_change(rid, _wrong("revenew"))["error"]

    # the same on the page: refused beside the button, and what was typed is still in the box
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    box = next(x for x in at.text_input if x.label == "Condition (SQL)")
    box.set_value("revenew > 0").run()
    next(b for b in at.button if b.label == "Save and approve").click().run()
    assert not at.exception, at.exception
    assert any("isn't approved" in x.value and "revenew" in x.value for x in at.error)
    assert next(x for x in at.text_input if x.label == "Condition (SQL)").value == "revenew > 0"
    assert _rule_row(m, rid)["status"] == "proposed"
    assert not any(x.label == "Column" for x in at.text_input)  # it isn't about one column

    # several at once, for a rule whose column left the table after it was drafted
    m.g.store.update("gaia_dq_rules", _wrong("revenew") | {"confidence": 1.0}, {"rule_id": rid})
    m.g.store.update("gaia_dq_rules", {"assigned_role": "engineer"}, {"rule_id": rid})
    res = m.bulk_approve("dq_rule", [rid])
    assert res.approved == [] and "no column revenew" in res.skipped[rid]
    with pytest.raises(RuleCantRun, match="revenew"):  # and one by one, unchanged
        m.approve("dq_rule", rid)

    # put right, it is approved, and its words, numbers and evidence are about the new condition
    m.approve("dq_rule", rid, edits=_wrong("revenue"))
    row = _rule_row(m, rid)
    assert row["status"] == "approved" and row["dryrun_rows_failed"] == 1 and "1 of 100 rows" in m.after_note

    # a change to an approved rule
    m.after_note = ""
    with pytest.raises(RuleCantRun, match="revenew"):
        m.change_item("dq_rule", rid, _wrong("revenew"))
    assert _rule_row(m, rid)["version"] == row["version"]
    m.change_item("dq_rule", rid, {"params_json": json.dumps({"row_condition": "revenue > 100"})})
    row = _rule_row(m, rid)
    assert "revenue > 100" in row["description"] and row["dryrun_rows_failed"] == 11
    assert "11 of 100 rows" in m.after_note

    # a rule written by hand with a column that isn't there
    bad = m.write_rule(t, "custom_sql", "", {"row_condition": "revenew > 0"}, "warn", "")
    assert bad["proposed"] == 0 and bad["errors"] == [
        "The table loads has no column revenew. Did you mean revenue?"
    ]


def test_an_approved_rule_that_cant_run_says_so_and_a_good_condition_clears_it(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.loads", LOADS)
    m = world.start()
    rid = rule(m, t, "custom_sql", "", {"row_condition": "revenue >= 0"})
    broken = _wrong("revenew") | {  # as the version before this one could leave it
        "description": "Every row meets this condition: revenew > 0",
        "dryrun_rows_checked": 0,
        "dryrun_rows_failed": 0,
        "dryrun_fail_rate": 0.0,
        "evidence_json": json.dumps(["dry run: could not run (The table loads has no column revenew.)"]),
    }
    m.g.store.update("gaia_dq_rules", broken, {"rule_id": rid})
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    said = _words(at)
    assert "would fail" not in said and any(
        "checks nothing" in x.value and "revenew" in x.value for x in at.warning
    )
    assert m.decided_rules()[0]["cant_run"]
    m.change_item("dq_rule", rid, _wrong("revenue"))
    row = _rule_row(m, rid)
    assert "revenew" not in row["description"] and "could not run" not in row["evidence_json"]
    assert not m.decided_rules()[0]["cant_run"]


def test_a_typed_value_is_checked_first_and_what_is_left_counts_down(world, monkeypatch) -> None:  # noqa: F811
    t, s = world.table("sales.loads", LOADS), world.table("sales.stores", STORES)
    m = world.start()
    not_personal(m, s)
    rule(m, t, "not_null", "loc", {})
    rid = rule(m, t, "referential", "loc", {"ref_asset": s, "ref_column": "store_no"})
    job_run(m.g)
    o = m.correction_options(rid)
    assert o["accepted"] == ["101", "102", "103", "104"]  # the valid stores, to choose from
    for typed, says in (
        ("zzz", "^zzz isn't a number"),
        ("12.5", "whole numbers"),
        ("999", "^999 isn't in stores"),
        ("999999", "^999999 isn't in stores"),
    ):
        with pytest.raises(NotCorrectable, match=says):
            m.propose_correction(rid, "replace", {"map": {"904": typed}})
    made = m.propose_correction(rid, "replace", {"map": {"904": "104"}})
    assert "10 rows fail the rule now. With this correction 2 still would" in made["evidence_json"]
    at = _app(m, monkeypatch, _item_screen, ("dq_correction", made["correction_id"]))
    assert "Written by a person" in _words(at) and "100% confident" not in _words(at)
    assert m.failing_rules() == 1 and m.rules_to_fix() == {rid}
    next(b for b in at.button if b.label == "Approve").click().run()  # its page asks nothing more
    assert at.session_state["fix_first"] == made["correction_id"]

    # before the next check
    got = m.dq_corrections([rid])[rid]
    assert got["left"] == 2 and got["why_not"].startswith("2 rows still fail")
    at = _app(m, monkeypatch)
    at.session_state["fix_first"] = made["correction_id"]
    at.run()
    assert "Approved: Correct loc in loads." in _words(at) and "2 rows still fail the rule, which" in _words(
        at
    )
    said = _words(at)
    assert ">2 of 100 (2.0%)</span>" in said and "10 rows fail in the table as it was loaded" in said
    # after it, the same count, and the words are about what is left
    job_run(m.g)
    got = m.dq_corrections([rid])[rid]
    assert got["left"] == 2 and "1 value in loc" in got["why_not"]
    made = m.propose_correction(rid, "replace", {"map": {"777": "103"}})
    m.approve("dq_correction", made["correction_id"])
    assert m.dq_corrections([rid])[rid]["left"] == 0 and m.failing_rules() == 0
    assert m.rules_to_fix() == set()  # what the list by table counts, so it adds up to the step
    said = _words(_app(m, monkeypatch))
    assert "Nothing is left to fix, 1 is corrected" in said and "None left" in said


def test_a_typed_value_has_to_obey_a_rule_about_the_value_itself(world) -> None:  # noqa: F811
    t = world.table(
        "sales.x", "SELECT CAST(id - 2 AS DECIMAL(6,2)) AS qty, date'2026-01-01' AS d FROM range(9)"
    )
    m = world.start()
    rid = rule(m, t, "range", "qty", {"min": 0})
    with pytest.raises(NotCorrectable, match=r"^-5 breaks this rule too"):
        m.propose_correction(rid, "replace", {"map": {"-1.00": "-5"}})
    made = m.propose_correction(rid, "replace", {"map": {"-1.00": "1"}})
    assert made["after_failed"] == 1


def test_decided_rules_can_be_found_opened_and_brought_back(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.loads", LOADS)
    m = world.start()
    rule(m, t, "not_null", "loc", {})
    gone = rule(m, t, "not_null", "revenue", {})
    m.retire_item("dq_rule", gone, "Not needed")
    m.write_rule(t, "not_null", "id", {}, "warn", "Load number is always there")
    no = next(str(r["rule_id"]) for r in m.g.store.select("gaia_dq_rules", {"status": "proposed"}))
    m.reject("dq_rule", no, "Not true")
    assert sorted(r["status"] for r in m.decided_rules()) == ["approved", "rejected", "retired"]

    from gaia.ui import screens

    opened: list[Any] = []
    monkeypatch.setattr(screens, "_open_item", lambda *a, **k: opened.append((a, k)))
    from streamlit.testing.v1 import AppTest

    def get() -> Any:
        return m.g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)

    def screen() -> None:
        from gaia.ui import screens, steps

        steps.decided_rules(screens._model())

    at = AppTest.from_function(screen, default_timeout=180)
    at.session_state["act_as"] = m.g.admin_principal()
    at.session_state["decided_rules"] = True
    at.run()
    assert not at.exception, at.exception
    assert "loc not_null" in _words(at) and "Load number" not in _words(at)
    at.selectbox(key="dr_kind").select("Rejected").run()
    at.text_input(key="dr_find").set_value("load number").run()
    assert "Load number is always there" in _words(at)
    at.button(key=f"dr_open_{no}").click().run()
    assert opened[-1][0] == ("dq_rule", no)
    m.reopen_item("dq_rule", no)
    assert _rule_row(m, no)["status"] in ("proposed", "needs_owner")


def test_tables_are_found_by_a_columns_name(world) -> None:  # noqa: F811
    t = world.table("sales.loads", LOADS)
    world.table("sales.stores", STORES)
    m = world.start()
    not_personal(m, t)
    assert m.columns_like(["reven"]) == {t: "revenue"} and m.columns_like([]) == {}
