"""The formula of a business rule is tried on the tables before anyone can approve it, looked at a second time, and
shown with rows of both sides. The tables are made up per test."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_corrections import _app, _item_screen, _words, not_personal, world  # noqa: F401

from gaia.jobs.core import job_profile, job_setup
from gaia.llm.backends.base import ChatResult
from gaia.services import items, rule_counts, rule_look
from gaia.services.quality.can_run import RuleCantRun

STOPS = """SELECT id AS stop_id, IF(id % 4 = 0, 'PICKUP', 'DELIVERY') AS kind, id % 10 AS truck_no,
  timestampadd(MINUTE, CAST(id % 50 AS INT), TIMESTAMP'2026-03-02 09:00:00') AS arrived_at,
  TIMESTAMP'2026-03-02 09:30:00' AS planned_at FROM range(200)"""
TRUCKS = "SELECT id AS truck_no, IF(id < 3, 'OLD', 'NEW') AS age FROM range(10)"


class Says:
    """A model that gives the next of the answers written for a prompt."""

    name = "fake"

    def __init__(self, **answers: list[Any]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    def chat(self, *, purpose: str, user: str, **_: Any) -> ChatResult:
        self.asked.append((purpose, user))
        return ChatResult(json.dumps(self.answers[purpose].pop(0)), 1, 1, "fake")

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0]] * len(texts)


def _start(w: Any) -> tuple[Any, str, str]:
    stops, trucks = w.table("ops.stops", STOPS), w.table("ops.trucks", TRUCKS)
    m = w.start()
    not_personal(m, stops)
    not_personal(m, trucks)
    job_profile(m.g)
    return m, stops, trucks


def _drafted(name: str, words: str, sql: str, table: str, *columns: str, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "statement": words,
        "rule_type": "classification",
        "expression_sql": sql,
        "about_table": table,
        "inputs": [{"name": c.split(".")[-1], "column": c if "." in c else f"{table}.{c}"} for c in columns],
        "rationale": "r",
        "confidence": 0.95,
    } | more


def _link(m: Any, a: str, b: str, column: str, status: str) -> None:
    row = {"key_id": f"k-{column}", "asset_id": a, "kind": "foreign", "columns_json": json.dumps([column])}
    row |= {"ref_asset": b, "ref_columns_json": json.dumps([column]), "status": status, "checks_json": "{}"}
    m.g.store.delete("gaia_table_keys", {"key_id": row["key_id"]})
    m.g.store.insert("gaia_table_keys", [row | {"version": 1, "is_current": True}])


def _row(sql: str, table: str, *columns: str, kind: str = "classification") -> dict[str, Any]:
    d = _drafted("x", "w", sql, table, *columns)
    return {"rule_id": "x", "asset_id": table, "rule_type": kind, "expression_sql": sql} | {
        "inputs_json": json.dumps(d["inputs"])
    }


def test_every_kind_of_formula_is_run(world) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    late = rule_counts.count(m.g, _row("{arrived_at} > {planned_at}", stops, "arrived_at", "planned_at"))
    assert late and (late.rows, late.matching, late.error) == (200, 76, "")
    case = "CASE WHEN {truck_no} > 5 THEN 'high' ELSE 'low' END"
    groups = rule_counts.count(m.g, _row(case, stops, "truck_no"))
    assert groups and dict(groups.groups) == {"low": 120, "high": 80} and groups.kinds == 2
    over = "{truck_no} > AVG({truck_no}) OVER (PARTITION BY {kind})"
    got = rule_counts.count(m.g, _row(over, stops, "truck_no", "kind"))
    assert got and not got.error and 0 < got.matching < 200
    assert not rule_counts.count(m.g, _row("SUM({truck_no})", stops, "truck_no", kind="derivation")).error  # type: ignore[union-attr]

    for sql, says in [
        ("CASE WHEN datediff('day', {arrived_at}, {planned_at}) > 1 THEN 'a' ELSE 'b' END", ""),
        ("CASE WHEN {arrived_at} > 5 AND nofunction({planned_at}) THEN 'a' END", ""),
        ("SUM({arrived_at}) > {planned_at}", "one value for all rows"),
    ]:
        bad = rule_counts.count(m.g, _row(sql, stops, "arrived_at", "planned_at"))
        assert bad and bad.error and says in bad.error and "Traceback" not in bad.error
        with pytest.raises(RuleCantRun, match="can't run, so the rule wasn't approved"):
            rule_counts.check(m.g, _row(sql, stops, "arrived_at", "planned_at"))


def test_two_tables_need_an_approved_link(world) -> None:  # noqa: F811
    m, stops, trucks = _start(world)
    both = _row("{kind} = 'PICKUP' AND {age} = 'OLD'", stops, "kind", f"{trucks}.age")
    said = rule_counts.count(m.g, both)
    assert said and "reads stops and trucks, and Gaia knows no approved link" in said.error
    _link(m, stops, trucks, "truck_no", "proposed")
    waiting = rule_counts.count(m.g, both)
    assert waiting and "A link on truck_no waits for a decision" in waiting.error
    _link(m, stops, trucks, "truck_no", "approved")
    got = rule_counts.count(m.g, both)
    assert got and not got.error and got.table == stops and (got.rows, got.matching) == (200, 20)

    # a query in brackets: rows of the other table are only found by the link
    sql = f"EXISTS (SELECT 1 FROM {stops} s WHERE s.truck_no = {{truck_no}} AND s.kind = 'PICKUP')"
    with_link = rule_counts.count(m.g, _row(sql, trucks, "truck_no"))
    assert with_link and not with_link.error and (with_link.rows, with_link.matching) == (10, 5)
    without = rule_counts.count(m.g, _row(sql.replace("{truck_no}", "{age}"), trucks, "age"))
    assert without and "belong to those of trucks by truck_no" in without.error
    unknown = rule_counts.count(
        m.g, _row("EXISTS (SELECT 1 FROM no.such)" + " AND {age} = 'OLD'", trucks, "age")
    )
    assert unknown and "isn't one of the tables Gaia knows" in unknown.error


def test_a_formula_that_cant_run_goes_back_once_and_is_never_approved(world, monkeypatch) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    m.g.cfg.review.second_opinion = False
    bad = _drafted(
        "Late stop", "A stop is late.", "datediff('day', {planned_at}, {arrived_at}) > 0", stops, "arrived_at", "planned_at"
    )  # fmt: skip
    good = bad | {"expression_sql": "{arrived_at} > {planned_at}"}
    m.g.llm_backend = Says(business_rules=[{"rules": [bad]}, {"rules": [good]}])
    (rid,) = m.draft_business_rules("typed", "A stop is late.").proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert row["expression_sql"] == "{arrived_at} > {planned_at}" and row["asset_id"] == stops
    assert "wrote the formula a second time" in row["evidence_json"]
    told = m.g.llm_backend.asked[1][1]
    assert "what_went_wrong" in told and "datediff" in told.lower()

    # wrong twice: it is kept with the reason, the words can be approved and the formula can't
    m.g.llm_backend = Says(business_rules=[{"rules": [bad | {"name": "Bad"}]}, {"rules": [bad]}])
    (rid,) = m.draft_business_rules("typed", "A stop is late.").proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert row["confidence"] <= 0.3 and "The formula can't run" in json.loads(row["evidence_json"])[0]
    m.approve("business_rule", rid)
    with pytest.raises(RuleCantRun, match="can't run, so the rule wasn't approved"):
        m.approve("business_rule", rid)
    at = _app(m, monkeypatch, _item_screen, ("business_rule", rid))
    assert any("can't run, so it can't be approved yet" in w.value for w in at.warning)
    assert all(b.disabled for b in at.button if b.label.startswith("Approve"))
    # a formula that runs is approved, one that doesn't isn't let in by an edit or a change either
    edit = {"expression_sql": "{arrived_at} > {planned_at}"}
    done = m.approve("business_rule", rid, edits=edit)
    if done["status"] != "approved":  # new SQL is its own approval
        done = m.approve("business_rule", rid)
    assert done["status"] in ("approved", "published")
    with pytest.raises(RuleCantRun):
        m.change_item("business_rule", rid, {"expression_sql": bad["expression_sql"]}, "x")
    inputs = [{"name": c, "column": f"{stops}.{c}"} for c in ("arrived_at", "planned_at")]
    with pytest.raises(ValueError, match="can't run, so nothing was saved"):
        m.propose_business_rule("Mine", "Late.", "filter", bad["expression_sql"], inputs)


def test_what_the_second_look_finds_is_asked_with_an_answer(world, monkeypatch) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    words = "A delivery is late when it arrives after the planned time."
    late = _drafted("Late delivery", words, "{arrived_at} > {planned_at}", stops, "arrived_at", "planned_at")
    finds = {
        "verdict": "disagree",
        "counts_too": "Pickups count too.",
        "question": "Should only deliveries count?",
        "answer": "Yes, the words are about deliveries.",
        "expression_sql": "{kind} = 'DELIVERY' AND {arrived_at} > {planned_at}",
        "inputs": [{"name": c, "column": f"{stops}.{c}"} for c in ("kind", "arrived_at", "planned_at")],
    }
    m.g.llm_backend = Says(business_rules=[{"rules": [late]}], rule_second_look=[finds])
    (rid,) = m.draft_business_rules("typed", words).proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert row["confidence"] == rule_look.DOUBTED
    sent = m.g.llm_backend.asked[1][1]
    assert (
        '"rows_that_match": 76' in sent and "PICKUP" in sent
    )  # rows of both sides, with columns it left out

    at = _app(m, monkeypatch, _item_screen, ("business_rule", rid))
    said = _words(at)
    assert "Should only deliveries count?" in said and "Pickups count too." in said
    assert "76 of 200 rows of ops.stops match this rule now" in said and "Some that don't" in said
    assert "With it, 58 of 200 rows match" in said
    next(b for b in at.button if b.label == "Yes, change the formula").click().run()
    assert not at.exception, at.exception
    row = items.get_current(m.g.store, "business_rule", rid)
    assert "DELIVERY" in row["expression_sql"] and row["statement"] == words and m.rule_question(row) is None

    # no: the formula stays, and it isn't asked again
    m.g.llm_backend = Says(
        business_rules=[{"rules": [late | {"name": "Other"}]}],
        rule_second_look=[finds | {"expression_sql": "{kind} <> 'PICKUP' AND {arrived_at} > {planned_at}"}],
    )
    m.g.store.delete("gaia_business_rules", {"rule_id": rid})
    (rid,) = m.draft_business_rules("typed", words).proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert m.rule_question(row) is not None
    m.answer_rule_question(rid, False)
    again = items.get_current(m.g.store, "business_rule", rid)
    assert again["expression_sql"] == "{arrived_at} > {planned_at}" and m.rule_question(again) is None


def test_a_second_look_that_counts_the_same_rows_asks_nothing(world) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    old = _drafted("Pickup", "A pickup.", "{kind} = 'PICKUP'", stops, "kind")
    same = {"verdict": "disagree", "question": "Only pickups?", "counts_too": "x"}
    same |= {"expression_sql": "{kind} <> 'DELIVERY'", "inputs": old["inputs"]}
    m.g.llm_backend = Says(business_rules=[{"rules": [old]}], rule_second_look=[same])
    (rid,) = m.draft_business_rules("typed", "A pickup.").proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert m.rule_question(row) is None and row["confidence"] == 0.95


def test_words_and_sql_that_differ_are_said_once(world) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    d = _drafted("Busy pickup", "The truck no of a pickup is over 5.", "{kind} = 'PICKUP'", stops, "kind")
    m.g.llm_backend = Says(business_rules=[{"rules": [d]}], rule_second_look=[{"verdict": "agree"}])
    (rid,) = m.draft_business_rules("typed", d["statement"]).proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert "the SQL never looks at it" in " ".join(m.rule_doubts(row)["why"])  # nobody asked about it
    assert "the SQL never looks at it" in row["evidence_json"] and row["confidence"] <= 0.6

    m.g.store.delete("gaia_business_rules", {"rule_id": rid})
    m.g.store.delete("gaia_second_opinions", {"item_id": rid})
    asks = {
        "verdict": "unsure",
        "question": "Does the number of the truck count?",
        "leaves_out": "The number.",
    }
    m.g.llm_backend = Says(business_rules=[{"rules": [d]}], rule_second_look=[asks])
    (rid,) = m.draft_business_rules("typed", d["statement"]).proposed
    row = items.get_current(m.g.store, "business_rule", rid)
    assert m.rule_question(row) is not None and m.rule_doubts(row) is None
    assert "the SQL never looks at it" not in row["evidence_json"]
    m.answer_rule_question(rid, False)  # settled: the same point doesn't come back in other words
    assert m.rule_question(row) is None and m.rule_doubts(row) is None


def test_the_rows_a_filter_over_two_tables_leaves_out(world) -> None:  # noqa: F811
    m, stops, trucks = _start(world)
    _link(m, stops, trucks, "truck_no", "approved")
    row = _row("{kind} = 'PICKUP' AND {age} = 'OLD'", stops, "kind", f"{trucks}.age", kind="filter")
    asset, sql = rule_counts.left_out(m.g, row) or ("", "")
    rows = m.g.engine.sql(sql)
    assert asset == stops and len(rows) == 180 and "gaia_v" not in rows[0] and "age" not in rows[0]
    over = "{truck_no} >= AVG({truck_no}) OVER (PARTITION BY {kind})"
    _, sql = rule_counts.left_out(m.g, _row(over, stops, "truck_no", "kind", kind="filter")) or ("", "")
    rows = m.g.engine.sql(sql)
    assert len(rows) == 200 - rule_counts.count(m.g, _row(over, stops, "truck_no", "kind")).matching  # type: ignore[union-attr]
    assert set(rows[0]) == {"stop_id", "kind", "truck_no", "arrived_at", "planned_at"}


def test_example_rows_are_masked(world) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    m.g.store.update("gaia_column_meanings", {"pii": "likely"}, {"asset_id": stops, "column_name": "stop_id"})
    row = _row("{stop_id} > 150 AND {kind} = 'PICKUP'", stops, "stop_id", "kind") | {"status": "proposed"}
    got = m.rule_rows(row)
    assert got["yes"] and got["no"] and got["hidden"].get("stop_id")
    assert {str(r["stop_id"]) for r in (*got["yes"], *got["no"])} <= {"9", "99", "999"}  # its shape


def test_an_input_nobody_declared_is_the_column_of_that_name(world) -> None:  # noqa: F811
    m, stops, _ = _start(world)
    m.g.cfg.review.second_opinion = False
    d = _drafted("Pickup", "A pickup.", "{kind} = 'PICKUP' AND {truck_no} > 2", stops, "kind")
    m.g.llm_backend = Says(business_rules=[{"rules": [d], "left_out": ["Happy: no table has a score."]}])
    out = m.draft_business_rules("typed", "A pickup.")
    row = items.get_current(m.g.store, "business_rule", out.proposed[0])
    assert {i["column"] for i in json.loads(row["inputs_json"])} == {f"{stops}.kind", f"{stops}.truck_no"}
    assert out.skipped == ["Happy: no table has a score."]


def test_the_glossary_shows_the_other_names_of_a_term(world, monkeypatch) -> None:  # noqa: F811
    m, _, _ = _start(world)
    job_setup(m.g, "semantics")
    m.save_term("Stop", "A place a truck halts.", "halt; drop")

    def terms() -> None:
        from gaia.ui import browse

        browse.glossary()

    assert "Also called halt, drop" in _words(_app(m, monkeypatch, terms))
