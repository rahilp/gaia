"""A definition and an official KPI that says the same condition in its own formula: the reader is told of both."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.services import business_rules as br

TABLE = "c.crm.people"
INPUT = '[{"name": "status", "term": "Status", "column": "c.crm.people.STATE_CD"}]'


class _Store:
    def __init__(self, formula: str, table: str = TABLE) -> None:
        self.kpis: list[dict[str, Any]] = []
        self.save(formula, "published", table)

    def save(self, formula: str, status: str, table: str = TABLE) -> None:
        for k in self.kpis:
            k["is_current"] = False
        self.kpis.append(
            {
                "kpi_id": "k", "name": "Active people", "source_asset": table, "expression_sql": formula,
                "status": status, "version": len(self.kpis) + 1, "is_current": True,
            }
        )  # fmt: skip

    def table_exists(self, _: str) -> bool:
        return True

    def select(self, table: str, where: Any = None, **_: Any) -> list[dict[str, Any]]:
        return [k for k in self.kpis if all(k.get(c) == v for c, v in (where or {}).items())]


def _rule(sql: str, status: str = "approved") -> dict[str, Any]:
    return {
        "rule_id": "r", "name": "Active", "statement": "State A counts.", "rule_type": "classification",
        "expression_sql": sql, "inputs_json": INPUT, "status": status,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("rule", "formula", "same"),
    [
        ("{status} = 'A'", "COUNT(DISTINCT ID) FILTER (WHERE STATE_CD = 'A')", True),
        ("{status} = 'A'", "COUNT(DISTINCT CASE WHEN state_cd IN ('A') AND x > 1 THEN ID END)", True),
        ("{status} IN ('F', 'A')", "COUNT_IF(STATE_CD IN ('A', 'F'))", True),
        ("{status} = 'A'", "COUNT_IF(STATE_CD IN ('A', 'F'))", False),
        ("{status} = 'A'", "COUNT_IF(STATE_CD = 'a')", False),
        ("{status} = 'A'", "COUNT(*)", False),
        ("{status} = 'A'", "COUNT_IF(RULE('r'))", False),  # it uses the rule, which is counted already
    ],
)
def test_the_same_condition_is_found_however_it_is_written(rule: str, formula: str, same: bool) -> None:
    got = br.same_condition(_Store(formula), [_rule(rule)])  # type: ignore[arg-type]
    assert got == ({"r": ["Active people"]} if same else {})


def test_only_an_approved_rule_about_the_kpis_own_table() -> None:
    formula = "COUNT_IF(STATE_CD = 'A')"
    assert not br.same_condition(_Store(formula, "c.pos.people"), [_rule("{status} = 'A'")])  # type: ignore[arg-type]
    assert not br.same_condition(_Store(formula), [_rule("{status} = 'A'", "proposed")])  # type: ignore[arg-type]


def test_the_certified_formula_counts_while_a_change_waits() -> None:
    store, rule = _Store("COUNT_IF(STATE_CD = 'A')"), _rule("{status} = 'A'")
    store.save("COUNT(*)", "proposed")
    assert br.same_condition(store, [rule]) == {"r": ["Active people"]}  # type: ignore[arg-type]
    store.save("COUNT(*)", "published")
    assert not br.same_condition(store, [rule])  # type: ignore[arg-type]


def test_it_is_said_in_words() -> None:
    from gaia.ui.screens import same_condition_said

    assert same_condition_said(["Active <b>"]) == "Active &lt;b&gt; has the same condition in its own formula"
    assert "and 1 more have the same condition in their own formula" in same_condition_said(list("abcd"))
