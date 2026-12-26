"""What a fresh reviewer ran into in the merged app: a choice read twice, a question that lost its answers, and words
that fit an admin only."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest
from test_review_service import ENG, _meaning, rv  # noqa: F401

from gaia.domain import Actor
from gaia.domain.business_rules import readable
from gaia.services import items
from gaia.ui import asks, workbench

TWO = '[{"business_name": "Load Time", "confidence": 0.5}]'


@pytest.mark.parametrize("edits", [None, {"business_name": "Load Time"}])
@pytest.mark.parametrize("role", ["engineer", "owner"])
def test_undo_brings_a_question_back_as_the_question(store, rv, edits, role) -> None:  # noqa: F811
    store.insert(
        "gaia_roles",
        [
            {
                "principal": ENG.name,
                "principal_type": "user",
                "role": "owner",
                "scope_pattern": "*",
                "created_by": "t",
                "created_at": items.now(),
            }
        ],
    )
    m = _meaning(store, status="needs_owner", role=role)
    store.update("gaia_column_meanings", {"alternatives_json": TWO}, {"meaning_id": m["meaning_id"]})
    rv.approve("column_meaning", m["meaning_id"], ENG, edits=edits)
    back = rv.undo("column_meaning", m["meaning_id"], ENG, version=1)
    assert back["status"] == "needs_owner" and asks.other_name(back) == "Load Time"


def test_undo_leaves_an_ordinary_draft_a_draft(store, rv) -> None:  # noqa: F811
    m = _meaning(store)
    rv.approve("column_meaning", m["meaning_id"], ENG)
    assert rv.undo("column_meaning", m["meaning_id"], ENG, version=1)["status"] == "proposed"


def _rule(kind: str, params: str, column: str | None = None) -> str:
    row = {
        "item_type": "dq_rule",
        "rule_type": kind,
        "column_name": column,
        "params_json": params,
        "asset_id": "c.s.orders",
        "description": "x",
    }
    return str(workbench.describe(row)["name"])


def test_a_rule_about_several_columns_names_them() -> None:
    assert _rule("column_comparison", '{"left": "SHIP_DT", "op": ">=", "right": "ORD_DT"}') == (
        "Compare columns: SHIP_DT and ORD_DT"
    )
    assert _rule("column_comparison", '{"right": "ORD_DT"}', "SHIP_DT").endswith("SHIP_DT and ORD_DT")
    assert _rule("unique_combination", '{"columns": ["A", "B", "C"]}') == "Unique together: A, B and C"
    assert _rule("not_null", "{}", "A") == "Required: A"


def test_a_formula_shows_columns_and_no_braces() -> None:
    inputs = '[{"name": "amt", "column": "c.s.t.AMT"}, {"name": "status"}]'
    assert readable("{amt} > 0 AND {status} RLIKE '^A{2}$'", inputs) == "AMT > 0 AND status RLIKE '^A{2}$'"
    assert readable(None, None) == ""


@pytest.fixture()
def fake(monkeypatch):
    from gaia.ui import screens

    mod: Any = ModuleType("fake_people_model")
    monkeypatch.setitem(sys.modules, "fake_people_model", mod)
    monkeypatch.setattr(screens, "_run", lambda: SimpleNamespace(clear=lambda: None))
    monkeypatch.setattr(screens, "_guard", lambda fn, *a, **k: (fn(*a, **k), True)[1])
    return mod


class Problems:
    def __init__(self) -> None:
        self.inc = {"incident_id": "i1", "asset_id": "c.s.t", "status": "open", "assignee": "stewards@x"}
        self.log: list[str] = []

    def problem_words(self, inc: Any, when: Any) -> Any:
        return SimpleNamespace(title="Blanks", cause="c", todo="t", over="", measured=[])

    def is_me(self, who: str) -> bool:
        return who == "admin@x"

    def can_fix(self, asset: str) -> bool:
        return True

    def reviewers(self) -> list[str]:
        return ["stewards@x", "other@x"]

    def assign_incident(self, iid: str, who: str) -> None:
        self.log.append(who)
        self.inc["assignee"] = who

    def set_incident(self, iid: str, status: str, reason: str | None = None) -> None:
        self.assign_incident(iid, "admin@x")
        self.inc["status"] = status


def _problem_page() -> None:
    import sys

    from gaia.ui import steps

    m = sys.modules["fake_people_model"].m
    steps._problem(m, dict(m.inc), {})


def test_taking_a_problem_on_doesnt_hand_it_back(fake) -> None:
    m = fake.m = Problems()
    at = AppTest.from_function(_problem_page).run()
    next(b for b in at.button if b.label == "I am looking into it").click().run()
    at.run()
    assert not at.exception and m.log == ["admin@x"]
    assert "You are looking into it" in " ".join(x.value for x in at.markdown)
    next(x for x in at.selectbox if x.label == "Assign to").set_value("other@x").run()
    at.run()
    assert m.log == ["admin@x", "other@x"]


def test_home_counts_only_the_rules_this_person_can_decide(store) -> None:
    from gaia.domain.enums import Role
    from gaia.services.review import ReviewService
    from gaia.ui.model import AppModel

    def add(rid: str, asset: str, agreed: str | None) -> None:
        row = {
            "rule_id": rid,
            "name": rid,
            "statement": "s",
            "rule_type": "filter",
            "expression_sql": "a > 1",
            "asset_id": asset,
            "status": "needs_owner",
            "statement_approved_by": agreed,
            "version": 1,
            "is_current": True,
        }
        store.insert("gaia_business_rules", [items.existing(store, "gaia_business_rules", row)])

    add("mine", "cat.crm.t", None)
    add("its-sql", "cat.crm.t", "someone@x")

    def count(*roles: Role) -> int:
        m = AppModel.__new__(AppModel)
        m.g, m.actor = SimpleNamespace(store=store), Actor(name="me@x")
        m.review = ReviewService(store)
        m.review.roles_for = lambda *a, **k: set(roles)
        m.read_only = lambda: False
        return m._rules_to_decide()

    assert [count(Role.OWNER), count(Role.ENGINEER), count(Role.ADMIN), count(Role.VIEWER)] == [1, 1, 2, 0]


def test_who_can_see_values_is_said_in_words() -> None:
    from gaia.ui import model

    for said in (model.VALUES_WITHHELD, model.CODE_WITHHELD):
        assert "data_viewer" not in said and "an engineer, an admin" in said
