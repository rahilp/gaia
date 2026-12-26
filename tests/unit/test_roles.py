"""Role changes (D-115): reasons, full rows, revoke no-ops, config diffs and the role history."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain import evidence
from gaia.domain.config import RoleGrant
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items, roles


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _audit(store: Any, action: str) -> list[dict[str, Any]]:
    return store.select("gaia_audit_log", {"action": action})


def test_grant_needs_reason(g) -> None:
    with pytest.raises(ValueError, match="Enter why"):
        roles.grant(g.store, "x@x", "owner", "a.b.*", actor="admin@x", reason=" ")
    assert not _audit(g.store, "grant")


def test_grant_logs_full_row_and_history(g) -> None:
    row = roles.grant(g.store, "x@x", "owner", "a.b.*", actor="admin@x", reason="new steward")
    (a,) = _audit(g.store, "grant")
    after = json.loads(a["after_json"])
    stored = g.store.select("gaia_roles", {"principal": "x@x"})[0]
    assert after["principal"] == stored["principal"] and after["scope_pattern"] == "a.b.*"
    assert after["created_by"] == "admin@x" and evidence.canonical_time(after["created_at"]) == (
        evidence.canonical_time(stored["created_at"])
    )
    assert a["reason"] == "new steward" and a["before_json"] is None
    (h,) = [r for r in roles.history(g.store, "x@x")]
    assert h["change_kind"] == "grant" and h["valid_from"] and h["reason"] == "new steward"
    assert evidence.canonical_time(h["valid_from"]) == evidence.canonical_time(row["created_at"])
    with pytest.raises(ValueError, match="already has"):
        roles.grant(g.store, "X@x", "owner", "a.b.*", actor="admin@x", reason="again")
    assert len(_audit(g.store, "grant")) == 1


def test_revoke_nothing_is_noop(g) -> None:
    assert roles.revoke(g.store, "ghost@x", "owner", actor="admin@x", reason="cleanup") == 0
    (a,) = _audit(g.store, "revoke_noop")
    assert a["reason"] == "cleanup" and not _audit(g.store, "revoke")
    assert not roles.history(g.store, "ghost@x")


def test_revoke_closes_period_and_held_at(g) -> None:
    roles.grant(g.store, "x@x", "owner", "a.b.*", actor="admin@x", reason="steward")
    during = items.now()
    assert roles.revoke(g.store, "x@x", "owner", "a.b.*", actor="admin@x", reason="left") == 1
    (a,) = _audit(g.store, "revoke")
    assert json.loads(a["before_json"])[0]["principal"] == "x@x" and a["reason"] == "left"
    hist = roles.history(g.store, "x@x")
    assert [h["change_kind"] for h in hist] == ["grant", "revoke"]
    rv = hist[1]
    assert evidence.canonical_time(rv["valid_from"]) == evidence.canonical_time(hist[0]["valid_from"])
    assert rv["valid_to"] and rv["granted_by"] == "admin@x" and rv["changed_by"] == "admin@x"
    assert roles.held_at(g.store, "x@x", during) == {("owner", "a.b.*")}
    assert roles.held_at(g.store, "x@x", items.now() + timedelta(seconds=1)) == set()
    assert roles.held_at(g.store, "x@x", during - timedelta(hours=1)) == set()


def test_config_reload_logs_diff(g) -> None:
    before = {r["principal"]: r["created_at"] for r in g.store.select("gaia_roles")}
    (first,) = _audit(g.store, "roles_config_reload")  # the first setup added them all
    assert len(json.loads(first["after_json"])["added"]) == len(g.cfg.roles)
    job_setup(g, "core")  # unchanged config: nothing logged, created_at kept
    assert _audit(g.store, "roles_config_reload") == [first]
    assert {r["principal"]: r["created_at"] for r in g.store.select("gaia_roles")} == before
    g.cfg.roles = [
        *[r for r in g.cfg.roles if r.principal != "ops-stewards@crunchyfit.example"],
        RoleGrant(principal="new@x", role="viewer"),
    ]
    job_setup(g, "core")
    a = next(r for r in _audit(g.store, "roles_config_reload") if r["event_id"] != first["event_id"])
    diff = json.loads(a["after_json"])
    assert diff["added"] == [{"principal": "new@x", "role": "viewer", "scope": "*"}]
    assert [r["principal"] for r in diff["removed"]] == ["ops-stewards@crunchyfit.example"]
    kinds = {(h["principal"], h["change_kind"]) for h in roles.history(g.store)}
    assert ("new@x", "config_add") in kinds and ("ops-stewards@crunchyfit.example", "config_remove") in kinds


def test_baseline_written_once(store) -> None:
    store.insert(
        "gaia_roles",
        [{"principal": "old@x", "role": "admin", "scope_pattern": "*", "created_by": "config",
          "created_at": items.now() - timedelta(days=30)}],
    )  # fmt: skip
    assert roles.ensure_baseline(store) == 1
    assert roles.ensure_baseline(store) == 0
    (h,) = roles.history(store, "old@x")
    assert h["change_kind"] == "baseline" and h["source"] == "config"
    assert roles.held_at(store, "old@x", items.now() - timedelta(days=1)) == {("admin", "*")}


def test_role_history_append_only(g) -> None:
    roles.grant(g.store, "x@x", "viewer", actor="admin@x", reason="r")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        g.store.update("gaia_role_history", {"reason": "other"}, {"principal": "x@x"})


def test_role_history_hash_and_seal_verify(g, monkeypatch) -> None:
    past = items.now() - timedelta(hours=3)
    monkeypatch.setattr(items, "now", lambda: past)
    roles.grant(g.store, "x@x", "viewer", actor="admin@x", reason="r")
    monkeypatch.undo()
    lag = timedelta(hours=1)
    now = items.now()
    assert audit_chain.seal(g.store, actor="t", lag=lag, now=now) is not None
    res = audit_chain.verify(g.store, lag=lag, now=now)
    assert res.ok, res.findings
    seal = g.store.select("gaia_audit_seals")[0]
    assert json.loads(seal["counts_json"])["gaia_role_history"] >= 1
    g.store.raw_query("DROP TRIGGER gaia_role_history_no_update")
    g.store.raw_query("UPDATE gaia_role_history SET reason = 'forged'")
    kinds = {f.kind for f in audit_chain.verify(g.store, lag=lag, now=now).failures}
    assert "row_changed" in kinds


def test_app_role_form_needs_reason(g) -> None:
    from gaia.domain import Actor
    from gaia.ui.model import AppModel

    admin = AppModel(g, Actor(name=g.admin_principal()))
    with pytest.raises(ValueError, match="Enter why"):
        admin.add_role("x@x", "owner", "*")
    admin.add_role("x@x", "owner", "*", "covering")
    assert admin.remove_role("x@x", "owner", "*", "back") == 1
