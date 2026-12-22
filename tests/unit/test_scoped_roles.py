"""A role given for some tables stays on those tables: it opens no setting, role, masking switch or audit
tool, and no quality work on other tables."""

from __future__ import annotations

from typing import Any

import pytest
from slice2_fakes import gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.enums import Role
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items, roles
from gaia.services.review import PermissionDenied, ReviewService

LEAD = Actor(name="lead@x")  # admin of the POS tables only
POS_ENG = Actor(name="pos-eng@x")  # engineer of the POS tables only
MSTR = "gaia_demo.crm.mbr_mstr"
POS = "gaia_demo.pos.pos_txn"


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    for who, role in ((LEAD, "admin"), (POS_ENG, "engineer")):
        roles.grant(gg.store, who.name, role, "gaia_demo.pos.*", actor="installer@x", reason="POS team")
    return gg


def _denied(store: Any, action: str) -> list[dict[str, Any]]:
    return store.select("gaia_audit_log", {"action": f"denied:{action}"})


@pytest.mark.parametrize(
    ("scope", "whole"),
    [
        ("*", True),
        ("", True),
        (None, True),
        ("*.*", True),
        ("*.*.*", True),
        ("**", True),
        (" * ", True),
        ("gaia_demo.*", False),
        ("*.pos.*", False),
        ("*.*.*.*", False),
        ("*.", False),
        (".", False),
        ("?", False),
        ("[a-z]*", False),
    ],
)
def test_everywhere(scope: Any, whole: bool) -> None:
    assert roles.everywhere(scope) is whole


def test_global_roles_leave_out_scoped_grants_and_stewards(g) -> None:
    rv = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains)
    assert rv.roles_for(LEAD, None) == {Role.ADMIN} and rv.global_roles(LEAD) == set()
    assert rv.roles_for(LEAD, POS) == {Role.ADMIN} and rv.roles_for(LEAD, MSTR) == set()
    full = Actor(name=g.admin_principal())
    assert Role.ADMIN in rv.global_roles(full)
    steward = Actor(name="priya@x", groups=["crm-stewards@crunchyfit.example"])
    assert Role.OWNER in rv.roles_for(steward, None) and Role.OWNER not in rv.global_roles(steward)


def test_auditor_still_overrides(g) -> None:
    roles.grant(g.store, "aud@x", "auditor", "*", actor="installer@x", reason="yearly audit")
    assert ReviewService(g.store).global_roles(Actor(name="aud@x")) == {Role.AUDITOR}


def test_scoped_admin_is_not_an_admin_of_gaia(g) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(g, LEAD, session_id="s")
    assert not m.is_admin() and not m.can_audit()
    assert "Settings" not in m.screens() and "Audit" not in m.screens()
    with pytest.raises(PermissionError, match="only admins"):
        m.settings()
    with pytest.raises(PermissionError, match="only admins change roles"):
        m.add_role("friend@x", "admin", "*", "because")
    with pytest.raises(PermissionError, match="only admins"):
        m.approval_exceptions()
    assert not g.store.select("gaia_roles", {"principal": "friend@x"})
    assert _denied(g.store, "settings") and _denied(g.store, "grant_role")
    assert _denied(g.store, "approval_exceptions")

    full = AppModel(g, Actor(name=g.admin_principal()), session_id="s")
    assert full.is_admin() and full.can_audit() and "Settings" in full.screens()


def test_scoped_admin_cannot_accept_audit_findings(g) -> None:
    assert LEAD.name not in audit_chain.admin_principals(g.store)
    assert g.admin_principal().lower() in audit_chain.admin_principals(g.store)


def test_scoped_admin_cannot_use_the_audit_cli(g) -> None:
    from gaia import cli

    with pytest.raises(PermissionError):
        cli._require_auditor(g, LEAD, action="audit_verify", entity_id="verify")
    cli._require_auditor(g, Actor(name=g.admin_principal()), action="audit_verify", entity_id="verify")


def test_quality_work_needs_the_role_on_that_table(g) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(g, POS_ENG, session_id="s")
    rule = "asset: {a}\nrules:\n  - {{id: zip_filled, type: not_null, column: ZIP, severity: warn}}\n"
    with pytest.raises(PermissionError, match="doesn't cover gaia_demo"):
        m.import_rules(rule.format(a=MSTR))
    with pytest.raises(PermissionError, match="doesn't cover"):
        m.draft_rule(MSTR, "ZIP is never empty")
    (row, *_) = _denied(g.store, "import_rules")
    assert row["entity_type"] == "asset" and row["entity_id"] == MSTR
    assert _denied(g.store, "draft_rule")
    assert not g.store.select("gaia_dq_rules")

    g.store.insert(
        "gaia_dq_incidents",
        [
            items.existing(
                g.store, "gaia_dq_incidents", {"incident_id": "i1", "asset_id": MSTR, "status": "open"}
            )
        ],
    )
    with pytest.raises(PermissionError, match="doesn't cover"):
        m.assign_incident("i1", "someone@x")
    with pytest.raises(PermissionError, match="doesn't cover"):
        m.set_incident("i1", "resolved", "done")
    assert g.store.select("gaia_dq_incidents", {"incident_id": "i1"})[0]["status"] == "open"


def test_reassign_needs_the_role_on_the_items_table(g) -> None:
    rv = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains)
    crm = proposed_meaning(g.store, asset=MSTR, col="ZIP")
    pos = proposed_meaning(g.store, asset=POS, col="AMT")
    with pytest.raises(PermissionDenied):
        rv.reassign("column_meaning", crm["meaning_id"], POS_ENG, assigned_to="pal@x", role=Role.OWNER)
    assert rv.get("column_meaning", crm["meaning_id"])["assigned_to"] != "pal@x"
    out = rv.reassign("column_meaning", pos["meaning_id"], POS_ENG, assigned_to="pal@x", role=Role.OWNER)
    assert out["assigned_to"] == "pal@x"
