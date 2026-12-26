"""The auditor role (D-144): read-only, sees the audit log, never sees data values; admins see it too."""

from __future__ import annotations

import json
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.enums import Role
from gaia.jobs.core import job_setup
from gaia.services import access_log, items, roles

AUDITOR = Actor(name="aud@x")
ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])


@pytest.fixture()
def g(store) -> Any:
    access_log.DEDUPE.clear()
    gg = gaia(store)
    job_setup(gg, "core")
    roles.grant(gg.store, "aud@x", "auditor", "*", actor=ADMIN.name, reason="external audit 2026")
    yield gg
    access_log.DEDUPE.clear()


def _model(g: Any, actor: Actor, session: str = "s1") -> Any:
    from gaia.ui.model import AppModel

    return AppModel(g, actor, session_id=session)


def test_auditor_grant_rules(g) -> None:
    with pytest.raises(ValueError, match="scope"):
        roles.grant(g.store, "aud2@x", "auditor", "gaia_demo.*", actor=ADMIN.name, reason="r")
    with pytest.raises(ValueError, match="is an auditor"):
        roles.grant(g.store, "aud@x", "owner", "gaia_demo.*", actor=ADMIN.name, reason="r")
    roles.grant(g.store, "own@x", "owner", "gaia_demo.*", actor=ADMIN.name, reason="r")
    with pytest.raises(ValueError, match=r"holds other roles .*Remove them first"):
        roles.grant(g.store, "own@x", "auditor", "*", actor=ADMIN.name, reason="r")


def test_auditor_screens_and_read_only(g) -> None:
    m = _model(g, AUDITOR)
    assert m.roles() == {Role.AUDITOR}
    assert m.read_only() and m.can_audit()
    assert m.screens() == ["Audit", "Review item", "Help"]
    admin = _model(g, ADMIN)
    assert "Audit" in admin.screens() and admin.can_audit() and not admin.read_only()
    eng = _model(g, ENGINEER)
    assert "Audit" not in eng.screens() and not eng.can_audit()


def test_auditor_cannot_change_anything(g) -> None:
    from gaia.ui.model import READ_ACTIONS, WRITE_ACTIONS

    m = proposed_meaning(g.store, col="ZIP")
    model = _model(g, AUDITOR)
    assert not WRITE_ACTIONS & READ_ACTIONS
    with pytest.raises(PermissionError):
        model.approve("column_meaning", m["meaning_id"], m["version"])
    (row,) = g.store.select("gaia_audit_log", {"action": "denied:approve"})
    assert row["actor"] == "aud@x"
    assert items.get_current(g.store, "column_meaning", m["meaning_id"])["status"] == "proposed"


def test_every_public_model_method_is_classified() -> None:
    from gaia.ui.model import READ_ACTIONS, WRITE_ACTIONS, AppModel

    public = {n for n in dir(AppModel) if not n.startswith("_") and callable(getattr(AppModel, n))}
    assert public - WRITE_ACTIONS - READ_ACTIONS == set()


def test_auditor_sees_item_without_values(g) -> None:
    m = proposed_meaning(g.store, col="ZIP")
    d = _model(g, AUDITOR).item("column_meaning", m["meaning_id"])
    assert not d.get("samples")
    assert not g.store.select("gaia_access_log", {"purpose": "column_samples"})


def test_audit_view_logged_and_denied_for_others(g) -> None:
    items.audit(g.store, actor="x@x", actor_type="user", entity_type="t", entity_id="1", action="approve")
    page = _model(g, AUDITOR).audit_view("changes", {})
    assert page["total"] >= 1
    (row,) = g.store.select("gaia_access_log", {"purpose": "audit_view"})
    assert row["actor"] == "aud@x" and row["entity_type"] == "audit" and row["entity_id"] == "changes"
    assert json.loads(row["detail_json"])["source"] == "changes"
    _model(g, AUDITOR).audit_view("changes", {})  # same view, same session: one row
    assert len(g.store.select("gaia_access_log", {"purpose": "audit_view"})) == 1
    _model(g, AUDITOR).audit_view("changes", {"actor": "x@"})  # a different filter is a new view
    assert len(g.store.select("gaia_access_log", {"purpose": "audit_view"})) == 2

    with pytest.raises(PermissionError):
        _model(g, ENGINEER).audit_view("changes", {})
    assert g.store.select("gaia_audit_log", {"action": "denied:audit_view"})


def test_audit_download_logged_in_export_log(g) -> None:
    data = _model(g, ADMIN).audit_download("changes", {}, "csv")
    assert data.startswith(b"event_at") or data  # header row
    (row,) = g.store.select("gaia_export_log", {"what": "audit_changes"})
    assert row["actor"] == ADMIN.name and row["includes_values"] == 0


def test_auditor_item_has_no_code_literals(g) -> None:
    row = {
        "candidate_id": "gaia_demo.crm.mbr_mstr:active_members",
        "kpi_name": "active_members",
        "proposed_sql": "COUNT(DISTINCT MBR_ID) FILTER (WHERE MBR_STS_CD IN ('A', 'F'))",
        "variants_json": json.dumps(
            [{"sql": "SUM(CASE WHEN MBR_STS_CD = 'A' THEN 1 END)", "examples": ["x"]}]
        ),
        "status": "proposed",
    }
    items.add_version(
        g.store, "kpi_candidate", None, row, actor="gaia-job", actor_type="service", action="propose"
    )
    cid = row["candidate_id"]
    d = _model(g, AUDITOR).item("kpi_candidate", cid)
    text = json.dumps(d, default=str)
    assert "'A'" not in text and "'F'" not in text and "<value>" in text
    admin = json.dumps(_model(g, ADMIN, "s2").item("kpi_candidate", cid), default=str)
    assert "'A'" in admin  # value roles still see the code


def test_audit_json_download_logged_in_export_log(g) -> None:
    data = _model(g, AUDITOR).audit_download("changes", {}, "json")
    json.loads(data)
    (row,) = g.store.select("gaia_export_log", {"what": "audit_changes"})
    assert row["actor"] == AUDITOR.name and row["includes_values"] == 0
