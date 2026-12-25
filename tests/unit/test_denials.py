"""Refusals are logged (D-114): one ``denied:<action>`` row per refusal, none for probes."""

from __future__ import annotations

import json
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.enums import Role
from gaia.jobs.core import job_setup
from gaia.services import access
from gaia.services.review import PermissionDenied, ReviewService

ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])
OWNER = Actor(name="priya@x", groups=["crm-stewards@crunchyfit.example"])
VIEWER = Actor(name="nobody@x")
MSTR = "gaia_demo.crm.mbr_mstr"


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _denied(store: Any, action: str | None = None) -> list[dict[str, Any]]:
    rows = [r for r in store.select("gaia_audit_log") if str(r["action"]).startswith("denied:")]
    return [r for r in rows if action is None or r["action"] == f"denied:{action}"]


def test_viewer_start_job(g) -> None:
    from gaia.ui.model import AppModel

    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).start_job("gaia-core-discover")
    (row,) = _denied(g.store)
    assert row["action"] == "denied:start_job" and row["actor"] == "nobody@x"
    assert row["entity_type"] == "job" and json.loads(row["after_json"])["required"] == "engineer or admin"
    assert row["channel"] == "app"


def test_non_admin_settings(g) -> None:
    from gaia.ui.model import AppModel

    with pytest.raises(PermissionError, match="only admins"):
        AppModel(g, ENGINEER).settings()
    (row,) = _denied(g.store)
    assert row["action"] == "denied:settings" and json.loads(row["after_json"])["required"] == "admin"


def test_bulk_approve_role_skip(g) -> None:
    a = proposed_meaning(g.store, col="ZIP")
    b = proposed_meaning(g.store, col="CITY")
    res = ReviewService(g.store).bulk_approve("column_meaning", [a["meaning_id"], b["meaning_id"]], OWNER)
    assert not res.approved and len(res.skipped) == 2
    rows = _denied(g.store, "bulk_approve")
    assert sorted(r["entity_id"] for r in rows) == sorted([a["meaning_id"], b["meaning_id"]])


def test_review_approve_without_role(g) -> None:
    item = proposed_meaning(g.store)
    with pytest.raises(PermissionDenied, match="It takes an engineer"):
        ReviewService(g.store).approve("column_meaning", item["meaning_id"], OWNER)
    (row,) = _denied(g.store)
    assert row["action"] == "denied:approve" and row["entity_id"] == item["meaning_id"]
    assert json.loads(row["after_json"])["groups"] == OWNER.groups


def test_business_rule_statement_half_by_engineer(g) -> None:
    from gaia.domain.business_rules import BusinessRule, RuleInput
    from gaia.services.business_rules import propose_rule

    rule = BusinessRule(
        name="Active member",
        statement="Members with status A count as active.",
        rule_type="classification",
        expression_sql="{status} IN ('A')",
        inputs=[RuleInput(name="status", term="Member status", column=f"{MSTR}.MBR_STS_CD")],
    )
    row = propose_rule(g.store, rule, actor="ana@x")
    with pytest.raises(PermissionDenied):
        ReviewService(g.store).approve("business_rule", row["rule_id"], ENGINEER)
    (d,) = _denied(g.store)
    assert d["action"] == "denied:approve_rule_statement" and d["entity_id"] == row["rule_id"]


def test_reassign(g) -> None:
    item = proposed_meaning(g.store)
    with pytest.raises(PermissionDenied):
        ReviewService(g.store).reassign(
            "column_meaning", item["meaning_id"], OWNER, assigned_to="x", role=Role.OWNER
        )
    assert [r["action"] for r in _denied(g.store)] == ["denied:reassign"]


def test_release_promote_by_owner(g, monkeypatch) -> None:
    from gaia.services.pipelines import release

    monkeypatch.setattr(release, "_approved", lambda _g, _pid: {"code_hash": "h"})
    monkeypatch.setattr(release, "load_spec", lambda _g, _pid: None)
    with pytest.raises(PermissionError):
        release.promote(g, "pl:members", OWNER)
    (row,) = _denied(g.store)
    assert row["action"] == "denied:promote_pipeline" and row["entity_id"] == "pl:members"


def test_goal_change_by_someone_else(g) -> None:
    from gaia.domain.intent import Goal, GoalType
    from gaia.services.intent import goals

    gid = goals.save(g.store, Goal(GoalType.KPI, text="net revenue"), "ana@x.com")
    with pytest.raises(PermissionError):
        goals.archive(g.store, gid, "bob@x.com")
    (row,) = _denied(g.store)
    assert row["action"] == "denied:change_goal" and row["actor"] == "bob@x.com" and row["entity_id"] == gid


def test_audit_ack_by_non_admin(g) -> None:
    from gaia.services import audit_chain

    with pytest.raises(audit_chain.NotAdmin, match="Only a Gaia admin"):
        audit_chain.acknowledge(g.store, "abc", actor=ENGINEER, reason="x")
    (row,) = _denied(g.store)
    assert row["action"] == "denied:audit_ack" and row["entity_id"] == "abc"


def test_signin_denied_once_per_session(g) -> None:
    from gaia.ui import screens

    state: dict[str, Any] = {}
    assert screens._signin_denied(g, "sid-1", "no signed-in user", state)
    assert not screens._signin_denied(g, "sid-1", "no signed-in user", state)
    (row,) = _denied(g.store)
    assert row["action"] == "denied:sign_in" and row["session_id"] == "sid-1" and row["actor"] == "(none)"


def test_kpi_probe_writes_no_denial(g, monkeypatch) -> None:
    from gaia.services.semantics import decide

    monkeypatch.setattr(decide, "check_measure", lambda _g, _a, sql: sql)
    monkeypatch.setattr(decide, "not_a_number", lambda _g, _a, _sql: "")
    monkeypatch.setattr(decide, "clean_dimensions", lambda _g, _a, _d: [])
    g.store.insert("gaia_assets", [{"asset_id": MSTR, "in_scope": True}])
    rv = ReviewService(g.store)
    new = decide.define_kpi(
        g,
        rv,
        Actor(name="ana@x"),
        name="Members",
        source_asset=MSTR,
        expression_sql="COUNT(1)",
        definition="d",
    )
    assert new["status"] == "proposed" and not _denied(g.store)


def test_safety_net_logs_bare_permission_error_once(g, monkeypatch) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(g, ENGINEER)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise PermissionError("the platform said no")

    monkeypatch.setattr("gaia.services.quality.monitor.set_incident_status", boom)
    with pytest.raises(PermissionError):
        m.set_incident("inc-1", "acknowledged")
    (row,) = _denied(g.store)
    assert row["action"] == "denied:set_incident" and "platform said no" in row["after_json"]
    # a refusal raised by a raise site inside a nested public call is logged once
    viewer = AppModel(g, VIEWER)
    with pytest.raises(PermissionError):
        viewer.rerun_inference()  # public -> public start_job
    assert len(_denied(g.store, "start_job")) == 1


def test_note_unaudited_ignores_audited() -> None:
    e = access.PermissionDenied("x", audited=True)
    access.note_unaudited(None, "a", e, action="y")  # type: ignore[arg-type]  # no store needed: nothing logged
