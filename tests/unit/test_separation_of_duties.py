"""Separation of duties (D-134, D-135): structured on-behalf approvals, flagged overrides, blocked second halves."""

from __future__ import annotations

import json
from typing import Any

import pytest

from gaia.domain.enums import Role
from gaia.domain.review import Actor, Approval, OnBehalf
from gaia.services import separation
from gaia.services.access import PermissionDenied

MSTR = "gaia_demo.crm.mbr_mstr"


def _rule(store: Any) -> dict[str, Any]:
    from gaia.domain.business_rules import BusinessRule, RuleInput
    from gaia.services.business_rules import propose_rule

    rule = BusinessRule(
        name="Active member",
        statement="Members with status A count as active.",
        rule_type="classification",
        expression_sql="{status} IN ('A')",
        inputs=[RuleInput(name="status", term="Member status", column=f"{MSTR}.MBR_STS_CD")],
    )
    return propose_rule(store, rule, actor="ana@x", assigned_to="olive@x")


def _audit(store: Any, action: str) -> list[dict[str, Any]]:
    return store.select("gaia_audit_log", {"action": action})


def test_on_behalf_needs_who_how_and_evidence() -> None:
    with pytest.raises(ValueError):
        OnBehalf("", "email", "subject")
    with pytest.raises(ValueError):
        OnBehalf("olive@x", "carrier pigeon", "x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        OnBehalf("olive@x", "email", " ")
    ob = OnBehalf("olive@x", "meeting", "2026-12-01 steering", "owner on leave")
    a = Approval(kind="rule_statement", on_behalf=ob).audit_fields()
    assert a["acting_for"] == "olive@x" and a["on_behalf_method"] == "meeting"
    assert a["evidence_ref"] == "2026-12-01 steering" and "on_behalf" in str(a["sod_exception"])


def test_admin_override_of_owner_is_flagged() -> None:
    a = separation.override_for("rule_statement", {Role.ADMIN}, Role.OWNER, {"assigned_to": "olive@x"})
    assert a.override and a.override_of == "olive@x"
    f = a.audit_fields()
    assert f["is_override"] == "true" and "admin_override" in str(f["sod_exception"])
    assert not separation.override_for("rule_statement", {Role.OWNER}, Role.OWNER, None).override


def test_same_person_blocked_from_both_rule_halves(store: Any) -> None:
    from gaia.services.business_rules import approve_half

    row = _rule(store)
    admin = Actor(name="ada@x")
    row = approve_half(store, row, admin, {Role.ADMIN}, None)  # statement, as an override of the owner
    (st,) = [
        r
        for r in store.select("gaia_audit_log", {"entity_id": row["rule_id"]})
        if r.get("approval_kind") == "rule_statement"
    ]
    assert st["is_override"] == "true" and st["override_of"] == "olive@x"
    with pytest.raises(PermissionDenied):
        approve_half(store, row, admin, {Role.ADMIN}, None)  # the SQL half
    (d,) = _audit(store, "denied:approve_rule_sql_same_person")
    after = json.loads(d["after_json"])
    assert after["separation_of_duties"] is True and after["first_half_by"] == ["ada@x"]
    done = approve_half(store, row, Actor(name="eve@x"), {Role.ENGINEER}, None)
    assert done["status"] == "approved"


def test_person_named_as_agreeing_cannot_give_the_second_half(store: Any) -> None:
    from gaia.services.business_rules import approve_half

    row = _rule(store)
    ob = OnBehalf("olive@x", "email", "RE: active member rule")
    row = approve_half(store, row, Actor(name="ada@x"), {Role.ADMIN}, None, on_behalf=ob)
    with pytest.raises(PermissionDenied):
        approve_half(store, row, Actor(name="olive@x"), {Role.ENGINEER}, None)


def test_exceptions_list_has_flags_and_blocked_attempts(store: Any) -> None:
    from gaia.services.business_rules import approve_half

    separation.refresh_exceptions_view(store)
    row = _rule(store)
    row = approve_half(store, row, Actor(name="ada@x"), {Role.ADMIN}, None)
    with pytest.raises(PermissionDenied):
        approve_half(store, row, Actor(name="ada@x"), {Role.ADMIN}, None)
    kinds = [e["sod_exception"] for e in separation.exceptions(store)]
    assert any("admin_override" in str(k) for k in kinds)
    assert "blocked_same_person" in kinds
