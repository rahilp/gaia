"""A rule a model wrote is checked before anyone is asked about it: is it wrong, or is the data? The tables are made
up per test."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_corrections import _app, _item_screen, _words, not_personal, world  # noqa: F401
from test_rules_show_their_rows import _drafted, _start, _wait

from gaia.domain.business_rules import BusinessRule, RuleInput
from gaia.jobs.quality import job_run
from gaia.services import items, rule_drafting
from gaia.services.business_rules import propose_rule
from gaia.services.quality import drafting, fix

pytestmark = pytest.mark.spark

# 200 invoices: half are open and have no payer; is_early follows its condition, but for two rows
SQL = """SELECT concat('I', id) AS invoice_no, IF(id < 100, 'Open', 'Closed') AS state_code,
  IF(id < 100, NULL, concat('P', id % 7)) AS payer_code,
  TIMESTAMP'2026-01-01 10:00:00' AS due_ts,
  TIMESTAMP'2026-01-01 10:00:00' + make_interval(0, 0, 0, 0, 0, CAST(id % 40 AS INT) - 10, 0) AS paid_ts,
  (id % 40 - 10 <= 0) <> (id IN (3, 5)) AS is_early FROM range(200)"""


def _biz(m: Any, t: str, name: str, statement: str, kind: str, sql: str, sure: float = 0.95) -> str:
    names = {"paid": "paid_ts", "due": "due_ts"}
    rule = BusinessRule(
        name=name,
        statement=statement,
        rule_type=kind,  # type: ignore[arg-type]
        expression_sql=sql,
        inputs=[RuleInput(name=k, term=k, column=f"{t}.{v}") for k, v in names.items()],
    )
    return str(propose_rule(m.g.store, rule, actor="user:x", confidence=sure)["rule_id"])


def _row(m: Any, rid: str) -> dict[str, Any]:
    return m.review.get("business_rule", rid)


def test_a_rule_about_some_rows_is_offered_corrected(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.inv", SQL)
    m = _start(world)
    not_personal(m, t)
    params = {"row_condition": "state_code = 'Closed' AND payer_code IS NOT NULL"}
    rid = _wait(m, t, "custom_sql", "", params, "Closed invoices must have a payer")
    _drafted(m, rid, 0.9)
    got = m.rule_advice(rid)
    assert got["verdict"] == "change" and "100 rows that break it now are about something else" in got["says"]
    better = json.loads(got["edits"]["params_json"])["row_condition"]
    assert better.endswith("ELSE TRUE END")
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    assert "Gaia recommends changing it first" in _words(at)
    m.approve("dq_rule", rid, edits=got["edits"])
    assert m.review.get("dq_rule", rid)["dryrun_rows_failed"] == 0


def test_an_approved_one_gets_the_same_suggestion(world) -> None:  # noqa: F811
    t = world.table("sales.inv", SQL)
    m = _start(world)
    params = {"row_condition": "state_code = 'Closed' AND payer_code IS NOT NULL"}
    rid = _wait(m, t, "custom_sql", "", params, "Closed invoices must have a payer")
    m.approve("dq_rule", rid)
    job_run(m.g, assets=[t])
    (f,) = fix.open_for(m.g, [rid])[rid]
    assert f["after_failed"] == 0 and "Check only the rows the rule is about" in f["summary"]


def test_sql_that_leaves_out_what_the_words_say_is_never_sure(world) -> None:  # noqa: F811
    from gaia.domain.assets import AssetRef
    from gaia.domain.contracts import DraftedRule
    from gaia.services.quality.baseline import Draft

    t = world.table("sales.inv", SQL)
    m = _start(world)
    asset = AssetRef.parse(t)

    def draft(slug: str, words: str) -> dict[str, Any]:
        r = DraftedRule(id=slug, type="custom_sql", column=None, params={"row_condition": "invoice_no <> 'X'"}, description=words, rationale="", confidence=0.95)  # fmt: skip
        return drafting.propose(
            m.g, asset, m.g.collector.describe(asset), [Draft(r, [], "ai")], proposed_by="ai:x", owner="o", stats=drafting.DraftStats()
        )[0]  # fmt: skip

    row = draft("a", "The payer code is filled in for every invoice no")
    assert row["confidence"] == 0.6 and "the SQL never looks at it" in row["evidence_json"]
    m.g.store.delete("gaia_dq_rules", {"rule_id": row["rule_id"]})
    assert draft("b", "The invoice no is not 'X'")["confidence"] == 0.95


def test_a_check_many_rows_break_and_two_rules_that_disagree(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.inv", SQL)
    m = _start(world)
    late = _biz(m, t, "Late invoice", "An invoice is late when it is paid more than 15 minutes after it is due.", "classification", "TIMESTAMPDIFF(MINUTE, {due}, {paid}) > 15", 0.8)  # fmt: skip
    fine = _biz(m, t, "On-time invoice", "An invoice is on time when it is paid at or before it is due.", "validation", "{paid} <= {due}")  # fmt: skip
    got = m.rule_doubts(_row(m, fine))
    said = " ".join(got["why"])
    assert (
        got["verdict"] == "reject"
        and "don't follow it today" in said
        and "“Late invoice” covers the opposite case" in said
    )
    assert "0 to 15 minutes apart count for neither" in said
    other = m.rule_doubts(_row(m, late))
    # what lies between two opposites can be meant, so it is said on both cards and neither goes for it
    assert "keeping" not in said and "Check that this is intended" in " ".join(other["why"])
    assert other["verdict"] == "approve"
    very = _biz(m, t, "Very late invoice", "An invoice is very late when it is paid 20 minutes after it is due.", "classification", "{paid} > {due} + INTERVAL 20 MINUTES")  # fmt: skip
    assert m.rule_doubts(_row(m, very)) is None
    m.reject("business_rule", very, "only for this test")
    # rows that count for both: one has to go, the same one on both cards
    early = _biz(m, t, "On-time invoice rule", "On time: up to 20 minutes after it is due.", "classification", "{paid} <= {due} + INTERVAL 20 MINUTES", 0.7)  # fmt: skip
    both, kept = m.rule_doubts(_row(m, early)), m.rule_doubts(_row(m, late))
    assert both[
        "verdict"
    ] == "reject" and "keeping “Late invoice”, because it has higher confidence" in " ".join(both["why"])
    assert "Gaia recommends keeping this one" in " ".join(kept["why"]) and kept["verdict"] == "approve"
    m.reject("business_rule", early, "only for this test")
    at = _app(m, monkeypatch, _item_screen, ("business_rule", fine))
    assert any("don't follow it today" in w.value for w in at.warning)
    # one of them goes: the other has nothing against it any more
    m.reject("business_rule", fine, "not what we meant")
    assert m.rule_doubts(_row(m, late)) is None


def test_a_drafted_check_that_names_a_flag_compares_it(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("sales.inv", SQL)
    m = _start(world)
    not_personal(m, t)
    rule = BusinessRule(
        name="Is early check",
        statement="The is early flag is right when it is paid at or before it is due.",
        rule_type="validation",
        expression_sql="{paid} <= {due}",
        inputs=[RuleInput(name="paid", column=f"{t}.paid_ts"), RuleInput(name="due", column=f"{t}.due_ts")],
    )
    said, doubted = rule_drafting._look_again(m.g, rule, 0.95)
    assert rule.expression_sql == "{is_early} = ({paid} <= {due})" and "compares it" in said[0]
    assert not doubted and rule.inputs[-1].column == f"{t}.is_early"
    assert items.dumps(said)
