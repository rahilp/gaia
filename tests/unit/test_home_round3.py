"""What a first customer stumbled over on Home, To review, Tables, Jobs and Help (live round 3)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.domain.review import Role
from gaia.services import separation
from gaia.services.autopilot import diagnose
from gaia.services.intent.interpret import content_words
from gaia.ui import asks, evidence_words, workbench
from gaia.ui.browse import told_apart

AUDIT_ERROR = (
    "Traceback (most recent call last):\n  File x\nRuntimeError: Audit check failed: 1 problem. "
    "no outcome was recorded for a publish step. See Audit, Integrity."
)


def test_a_check_that_finds_something_in_the_audit_log_is_said_in_words() -> None:
    found = diagnose(AUDIT_ERROR)
    assert found.kind == "audit" and not found.retry
    assert found.cause.startswith("The check worked, and it found 1 problem in the audit log.")
    assert "Audit" in found.next_step and "Traceback" not in found.cause + found.next_step


def test_no_advice_sends_someone_to_the_page_they_are_on() -> None:
    assert "Open Jobs" not in diagnose("something nobody has seen").next_step


def _meaning(**more: Any) -> dict[str, Any]:
    return {"item_type": "column_meaning", "status": "needs_owner", "business_name": "Load Date", "column_name": "ld",
            "alternatives_json": json.dumps([{"business_name": "Loading Date"}]), **more}  # fmt: skip


def test_a_question_between_two_names_offers_both() -> None:
    assert asks.other_name(_meaning()) == "Loading Date"
    assert asks.other_name(_meaning(status="proposed")) == ""
    assert asks.other_name(_meaning(question_for_owner="What is it?")) == ""
    assert asks.other_name(_meaning(alternatives_json="[]")) == ""


def test_a_change_made_outside_asks_to_keep_it_or_put_the_approved_text_back() -> None:
    row = _meaning(
        proposed_by="drift:unity_catalog",
        status="proposed",
        description="New text",
        evidence_json=json.dumps(["approved value: 'Old text'"]),
    )
    ask = asks.keep_or_put_back(asks.ask_for("column_meaning", row))
    assert ask is not None and ask.yes == asks.KEEP and ask.no == asks.PUT_BACK
    assert asks.approved_text(row) == "Old text"
    assert asks.keep_or_put_back(asks.ask_for("column_meaning", _meaning(status="proposed"))) is None


@pytest.mark.parametrize(("who", "name"), [
    ("ada.love@acme.example", "Ada Love"), ("Rahil@acme.example", "Rahil"), ("data-owners", "data-owners"),
])  # fmt: skip
def test_an_address_is_shown_as_a_name(who: str, name: str) -> None:
    assert evidence_words.person(who) == name


def test_the_flags_column_shows_only_where_something_is_flagged() -> None:
    assert "Look out for" in str(workbench._heads({"column_meaning"}, True))
    assert "Look out for" not in str(workbench._heads({"column_meaning"}, False))


def test_tables_with_one_name_are_told_apart() -> None:
    tables = ["c.crm.customers", "c.erp.customers", "c.erp.orders", "d.dev.customers"]
    names = {"c.crm.customers": "Customers", "c.erp.customers": "customers", "d.dev.customers": "Customers"}
    assert told_apart(tables, names) == {
        "c.crm.customers": "Customers (crm)",
        "c.erp.customers": "customers (erp)",
        "c.erp.orders": "orders",
        "d.dev.customers": "Customers (dev)",
    }
    same_schema = ["c.crm.customers", "c.crm.customers_old"]
    assert set(told_apart(same_schema, dict.fromkeys(same_schema, "Customers")).values()) == {
        "Customers (customers)",
        "Customers (customers_old)",
    }


def test_late_and_on_time_are_about_the_same_thing() -> None:
    assert content_words("Find out why so many deliveries are late") & content_words(
        "On-time delivery rate"
    ) >= {"late"}


def test_an_admin_who_was_the_one_to_decide_passed_nobody_over(store: Any) -> None:
    from gaia.services import roles
    from gaia.services.review import ReviewService

    ada = Actor(name="ada@x")
    roles.grant(store, ada.name, "admin", actor="installer@x", reason="test")
    rv = ReviewService(store)
    row = {"status": "needs_owner", "assigned_role": "owner", "asset": "c.s.t", "asset_id": "c.s.t"}
    of = {
        w: rv._approval(ada, {**row, "assigned_to": w}, "column_meaning", "approve")
        for w in (ada.name, "bo@x")
    }
    assert not of[ada.name].override and of["bo@x"].override
    assert separation.override_for("approve", {Role.ADMIN}, Role.OWNER, row).override


def test_the_next_item_stays_within_the_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.ui import screens

    state: dict[str, Any] = {
        "item_list": [("mapping", "a"), ("kpi", "k"), ("mapping", "b"), ("mapping", "c")]
    }
    monkeypatch.setattr(screens, "st", SimpleNamespace(session_state=state))
    waits = [{"item_type": "mapping", "item_id": x} for x in ("a", "c", "z")]
    m: Any = SimpleNamespace(queue=lambda: waits, next_waiting=lambda *_: ("mapping", "z"))
    assert screens._next_item(m, "mapping", "a") == ("mapping", "c")  # b is decided, k is another kind
    assert screens._next_item(m, "mapping", "other") == ("mapping", "z")
    state["item_list"] = [("mapping", "a")]
    assert screens._next_item(m, "mapping", "a") is None  # none left that fits: back to the list


def test_an_archived_goal_can_be_taken_back(store: Any) -> None:
    from gaia.domain.intent import Goal, GoalType
    from gaia.services.intent import goals

    if not goals.available(store):
        pytest.skip("this store has no goals")
    gid = goals.save(store, Goal(GoalType.QUALITY, text="Check it"), "ada@x")
    goals.archive(store, gid, "ada@x")
    assert not goals.list_goals(store)
    goals.restore(store, gid, "ada@x")
    assert [r["goal_id"] for r in goals.list_goals(store)] == [gid]
