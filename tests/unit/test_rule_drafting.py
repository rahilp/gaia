"""Drafting business rules from notes: what the model really answers becomes usable rules (Rahil, Dec 23)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from gaia.domain.business_rules import BusinessRule, RuleInput, tidy_inputs
from gaia.domain.config import LLMConfig
from gaia.domain.contracts import BusinessRulesResponse, KPIDraftResponse
from gaia.domain.scrub import plain_error
from gaia.llm.backends.base import ChatResult
from gaia.llm.gateway import AIFailed, Gateway
from gaia.llm.templates import RenderedPrompt
from gaia.services.mapping.target_draft import _type
from gaia.services.rule_drafting import _column_lookup


def _rule(name: str, **kw: Any) -> dict[str, Any]:
    return {
        "name": name,
        "statement": "Status A means active.",
        "rule_type": "classification",
        "expression_sql": "{Customer Status} = 'A'",
        "inputs": [{"name": "Customer Status", "term": "Customer Status", "column": "c.s.cust.STATUS"}],
        "rationale": "r",
        "confidence": 0.9,
    } | kw


class Says:
    name = "fake"

    def __init__(self, *answers: Any) -> None:
        self.answers = [a if isinstance(a, str) else json.dumps(a) for a in answers]

    def chat(self, **_: Any) -> ChatResult:
        return ChatResult(self.answers.pop(0), 1, 1, "fake")


def _gateway(*answers: Any) -> Gateway:
    return Gateway(Says(*answers), None, LLMConfig())  # type: ignore[arg-type]


PROMPT = RenderedPrompt(purpose="business_rules", version=2, system="s", user="u")


@pytest.mark.parametrize(
    ("drafted", "sql", "name", "want"),
    [
        ("Customer Status", "{Customer Status} = 'A'", "customer_status", "{customer_status} = 'A'"),
        ("{status}", "{status} = 'A'", "status", "{status} = 'A'"),
        ("customer status", "{Customer Status} = 'A'", "customer_status", "{customer_status} = 'A'"),
        ("cust.STATUS", "{cust.STATUS} = 'A'", "cust_status", "{cust_status} = 'A'"),
        ("2nd name", "{2nd name} IS NULL", "c_2nd_name", "{c_2nd_name} IS NULL"),
        ("zip", "{zip} RLIKE '^[0-9]{5}$'", "zip", "{zip} RLIKE '^[0-9]{5}$'"),
    ],
)
def test_input_names_the_model_writes_are_made_usable(drafted: str, sql: str, name: str, want: str) -> None:
    got, inputs = tidy_inputs(sql, [(drafted, "t", None)])
    assert got == want and [i.name for i in inputs] == [name]


def test_two_inputs_that_tidy_to_the_same_name_stay_apart() -> None:
    sql, inputs = tidy_inputs("{a b} = {a-b}", [("a b", None, "x"), ("a-b", None, "y")])
    assert sql == "{a_b} = {a_b_2}" and [(i.name, i.column) for i in inputs] == [("a_b", "x"), ("a_b_2", "y")]


def test_an_undeclared_input_with_spaces_is_a_problem() -> None:
    rule = BusinessRule(
        name="n", statement="s", rule_type="filter", expression_sql="{Customer Status} = 'A'", inputs=[]
    )
    assert "Customer Status" in rule.problems()[0]


def test_one_bad_item_does_not_cost_the_others() -> None:
    answer = {"rules": [_rule("Active"), _rule("Bad", rule_type="lookup"), _rule("Former")]}
    g = _gateway(answer, answer)
    resp = g.complete_json("business_rules", PROMPT, BusinessRulesResponse)
    assert [r.name for r in resp.rules] == ["Active", "Former"] and g.last_dropped == 1


@pytest.mark.parametrize("answer", ["no json", {"rules": [_rule("Bad", confidence=7)]}, {"other": 1}])
def test_nothing_usable_still_fails(answer: Any) -> None:
    with pytest.raises(AIFailed):
        _gateway(answer, answer).complete_json("business_rules", PROMPT, BusinessRulesResponse)


def test_a_validation_error_reads_in_plain_words() -> None:
    with pytest.raises(ValidationError) as e:
        RuleInput(name="Customer Status")
    assert plain_error(e.value) == (
        "Input names use only letters, numbers and underscores, and start with a letter, like member_status."
    )
    with pytest.raises(ValidationError) as e2:
        KPIDraftResponse.model_validate({"dimensions": 3})
    assert "pydantic" not in plain_error(e2.value) and "input_value" not in plain_error(e2.value)


def test_a_column_is_found_by_its_short_name_only_when_one_table_fits() -> None:
    find = _column_lookup(["c.crm.a.STATUS", "c.erp.b.STATUS", "c.erp2.b.STATUS"])
    assert find("a.status") == "c.crm.a.STATUS" and find("`c`.`crm`.`a`.`STATUS`") == "c.crm.a.STATUS"
    assert find("b.STATUS") is None and find("STATUS") is None and find("") is None


@pytest.mark.parametrize(
    ("drafted", "want"),
    [
        ("VARCHAR(50)", "string(50)"),
        ("numeric(18, 2)", "decimal(18,2)"),
        ("array<string>", "string"),
        ("INTEGER", "int"),
        ("date", "date"),
        (None, "string"),
        ("money", "string"),
        ("bigint(20)", "bigint"),
    ],
)
def test_a_drafted_column_type_never_fails_the_target(drafted: str | None, want: str) -> None:
    assert _type(drafted) == want


def test_notes_become_rules_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.services import rule_drafting as rd

    good = _rule("Active customer")
    unknown = _rule("Made up", inputs=[{"name": "x", "column": "c.s.nope.X"}])
    g = SimpleNamespace(
        store=SimpleNamespace(
            select=lambda *a, **k: [], insert=lambda *a, **k: None, table_exists=lambda *_: False
        ),
        # asked once more about the made-up column, it makes the same one up again
        gateway=lambda **_: _gateway({"rules": [good, unknown]}, {"rules": [unknown]}),
        llm_backend=SimpleNamespace(name="fake"),
        engine=SimpleNamespace(
            table_name=lambda ref: str(ref), sql=lambda q: [{"n": 10, "v": 4, "p0": 4, "b0": 0}]
        ),
        cfg=SimpleNamespace(review=SimpleNamespace(second_opinion=False)),
    )
    saved: list[BusinessRule] = []
    monkeypatch.setattr(rd, "_columns", lambda *_: [{"ref": "c.s.cust.STATUS"}])
    monkeypatch.setattr(rd.items, "get_current", lambda *_: None)
    monkeypatch.setattr(rd.items, "audit", lambda *a, **k: None)
    monkeypatch.setattr("gaia.services.ownership.reviewer_for", lambda *_: None)
    monkeypatch.setattr(
        rd, "propose_rule", lambda store, rule, **k: saved.append(rule) or {"rule_id": rule.name}
    )
    stats = rd.draft_rules(g, origin="workshop_notes", text="A = active", assets=["c.s.cust"])  # type: ignore[arg-type]
    assert stats.proposed == ["Active customer"] and not stats.errors
    assert saved[0].expression_sql == "{customer_status} = 'A'"
    assert saved[0].inputs[0].column == "c.s.cust.STATUS"
    assert stats.skipped == ["Made up: Gaia doesn't know the column c.s.nope.X"]


def test_a_rule_for_a_table_the_code_never_reads_says_so() -> None:
    from gaia.services.rule_drafting import _not_in_code

    rule = BusinessRule(
        name="Kept",
        statement="Rows that aren't void.",
        rule_type="filter",
        expression_sql="{s} <> 'VOID'",
        inputs=[RuleInput(name="s", term="Status", column="c.erp.cust.STATUS")],
    )
    code = "SELECT * FROM pos.txn_hdr WHERE STATUS <> 'VOID'"
    assert "doesn't mention cust." in _not_in_code("existing_code", code, rule)
    assert not _not_in_code("existing_code", code.replace("txn_hdr", "CUST"), rule)
    assert not _not_in_code("workshop_notes", code, rule)


@pytest.mark.parametrize(
    ("statement", "sql", "want"),
    [
        (
            "Completed trips must have a driver and a truck.",
            "{trip_status} = 'Completed' AND {driver} IS NOT NULL AND {truck} IS NOT NULL",
            "CASE WHEN {trip_status} = 'Completed' THEN NOT {driver} IS NULL AND NOT {truck} IS NULL ELSE TRUE END",
        ),
        (
            "An invoice needs a due date when its state is open or late.",
            "({state} IN ('open', 'late')) AND {due} > '2020-01-01'",
            "CASE WHEN ({state} IN ('open', 'late')) THEN {due} > '2020-01-01' ELSE TRUE END",
        ),
        (
            "When an order is Shipped, it has a ship date.",
            "{status} = 'Shipped' AND {ship_date} <> ''",
            "CASE WHEN {status} = 'Shipped' THEN {ship_date} <> '' ELSE TRUE END",
        ),
        (
            "Completed trips must have a driver or a carrier.",
            "{status} = 'Completed' AND ({driver} > 0 OR {carrier} > 0)",
            "CASE WHEN {status} = 'Completed' THEN ({driver} > 0 OR {carrier} > 0) ELSE TRUE END",
        ),
        # what every row must be isn't which rows the rule is about
        ("Every order must be in EUR and have a customer.", "{cur} = 'EUR' AND {cust} IS NOT NULL", None),
        ("Completed trips must have a driver.", "{status} <> 'Completed' OR {driver} IS NOT NULL", None),
        ("Completed trips must have a driver.", "{status} = 'C' AND {driver} IS NOT NULL", None),
        ("Completed trips must", "{status} = 'Completed' AND (", None),
    ],
)
def test_a_rule_about_some_rows_holds_for_all_others(statement: str, sql: str, want: str | None) -> None:
    from gaia.domain.business_rules import true_elsewhere

    assert true_elsewhere(statement, sql) == want


def test_only_a_check_is_corrected_and_not_what_says_which_rows_count() -> None:
    from gaia.services.rule_drafting import _for_its_rows

    kw: dict[str, Any] = {
        "name": "x",
        "statement": "Completed trips must have a driver.",
        "expression_sql": "{status} = 'Completed' AND {driver} IS NOT NULL",
        "inputs": [RuleInput(name="status"), RuleInput(name="driver")],
    }
    assert not _for_its_rows(BusinessRule(rule_type="filter", **kw))
    check = BusinessRule(rule_type="validation", **kw)
    assert _for_its_rows(check) and str(check.expression_sql).endswith("ELSE TRUE END")
