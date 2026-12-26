"""Legal hold (D-106) and archive before purge (D-107)."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any

import pytest

from gaia.domain import Actor, load_config
from gaia.domain.evidence import ARCHIVE_INFIX, content_fingerprint
from gaia.jobs.core import job_setup, job_teardown
from gaia.services import audit_chain, items, retention
from gaia.services import settings as settings_svc
from gaia.services.container import Gaia


def _tables(store: Any) -> list[str]:
    return [r["name"] for r in store.raw_query("SELECT name FROM sqlite_master WHERE type = 'table'")]


@pytest.fixture()
def g(store) -> Gaia:
    import conftest
    from gaia.adapters.local.context import LocalRuntime

    gaia = Gaia(
        cfg=load_config(conftest.DEMO_CONFIG),
        store=store,
        engine=None,  # type: ignore[arg-type]
        collector=None,  # type: ignore[arg-type]
        publisher=None,  # type: ignore[arg-type]
        runtime=LocalRuntime(),
        llm_backend=None,  # type: ignore[arg-type]
    )
    job_setup(gaia, "core")
    job_setup(gaia, "quality")
    return gaia


def _module_actions(store: Any, module: str) -> list[str]:
    rows = store.select("gaia_audit_log", {"entity_type": "module", "entity_id": module}, order_by="event_at")
    return [r["action"] for r in rows]


def _hold(g: Gaia, on: bool = True) -> None:
    settings_svc.save(g.store, g.cfg, "audit", {"legal_hold": on}, "admin@x", note="litigation 2026-17")


def test_legal_hold_blocks_purge(g) -> None:
    _hold(g)
    with pytest.raises(retention.LegalHoldError, match="legal hold is on"):
        job_teardown(g, "quality", purge=True, reason="r", requested_by="a@x")
    assert g.store.table_exists("gaia_dq_rules") and "quality" in items.installed_modules(g.store)
    assert _module_actions(g.store, "quality")[-2:] == ["purge_requested", "purge_refused"]
    assert job_teardown(g, "quality") == []  # removing it and keeping its tables is still allowed


def test_legal_hold_setting_needs_reason_and_admin(g) -> None:
    from gaia.ui.model import AppModel

    with pytest.raises(settings_svc.SettingsError, match="Enter why"):
        settings_svc.save(g.store, g.cfg, "audit", {"legal_hold": True}, "admin@x")
    with pytest.raises(PermissionError):
        AppModel(g, Actor(name="someone@x")).save_settings("audit", {"legal_hold": True}, note="n")
    admin = AppModel(g, Actor(name=g.admin_principal()))
    admin.save_settings("audit", {"legal_hold": True}, note="litigation")
    assert admin.legal_hold() and g.cfg.audit.legal_hold
    with pytest.raises(settings_svc.SettingsError):
        admin.reset_settings("audit", ["legal_hold"])  # lifting it needs a reason too
    (a,) = g.store.select("gaia_audit_log", {"entity_type": "settings", "entity_id": "audit"})
    assert json.loads(a["after_json"]) == {"legal_hold": True} and json.loads(a["before_json"]) == {}
    (h,) = settings_svc.history(g.store, "audit")
    assert h["version"] == 1 and h["note"] == "litigation"


def test_legal_hold_in_yaml_wins(g) -> None:
    g.extras["file_cfg"] = g.cfg.model_copy(
        update={"audit": g.cfg.audit.model_copy(update={"legal_hold": True})}
    )
    _hold(g, on=False)
    assert retention.legal_hold_on(g)


def test_purge_archives_then_drops(g) -> None:
    g.store.insert(
        "gaia_dq_rules", [{"rule_id": f"r{i}", "asset_id": "c.s.t", "version": 1} for i in range(3)]
    )
    before = {t: content_fingerprint(g.store.select(t)) for t in ("gaia_dq_rules",)}
    dropped = job_teardown(g, "quality", purge=True, reason="client exit", requested_by="admin@x")
    assert "gaia_dq_rules" in dropped and not g.store.table_exists("gaia_dq_rules")
    acts = [a for a in _module_actions(g.store, "quality") if a in ("purge_requested", "archive", "purge")]
    assert acts == ["purge_requested", "archive", "purge"]
    (arch,) = g.store.select("gaia_audit_log", {"entity_type": "module", "action": "archive"})
    after = json.loads(arch["after_json"])
    assert (
        arch["actor"] == "admin@x"
        and after["reason"] == "client exit"
        and after["principal"] == "gaia-local-sp"
    )
    listed = {a["table"]: a for a in after["tables"]}
    assert set(listed) == set(dropped)
    rules = listed["gaia_dq_rules"]
    assert rules["rows"] == 3 and (rules["rows"], rules["fingerprint"]) == before["gaia_dq_rules"]
    for t, a in listed.items():
        assert a["archived_as"].startswith(t + ARCHIVE_INFIX) and a["archived_as"] in _tables(g.store)
        assert content_fingerprint(g.store.select(a["archived_as"])) == (a["rows"], a["fingerprint"])
    with pytest.raises(sqlite3.DatabaseError, match="archive"):
        g.store.update(rules["archived_as"], {"asset_id": "x"}, {"rule_id": "r1"})
    with pytest.raises(sqlite3.DatabaseError, match="archive"):
        g.store.delete(rules["archived_as"], {"rule_id": "r1"})
    assert audit_chain.verify(g.store).ok  # archives intact
    job_setup(g, "quality")  # reinstall recreates the tables
    assert g.store.table_exists("gaia_dq_rules") and "quality" in items.installed_modules(g.store)


def test_purge_needs_reason(g) -> None:
    with pytest.raises(ValueError, match="needs a reason"):
        job_teardown(g, "quality", purge=True, reason=" ")
    assert g.store.table_exists("gaia_dq_rules") and "quality" in items.installed_modules(g.store)


def test_archive_mismatch_stops_purge(g, monkeypatch) -> None:
    real = retention.content_fingerprint
    calls = {"n": 0}

    def flaky(rows: Any) -> tuple[int, str]:
        calls["n"] += 1
        n, fp = real(rows)
        return (n, fp) if calls["n"] % 2 else (n + 1, "different")  # every copy looks wrong

    monkeypatch.setattr(retention, "content_fingerprint", flaky)
    with pytest.raises(retention.ArchiveError, match="Nothing was deleted"):
        job_teardown(g, "quality", purge=True, reason="r", requested_by="a@x")
    assert g.store.table_exists("gaia_dq_rules")
    assert _module_actions(g.store, "quality")[-1] == "purge_failed"


def test_verify_flags_missing_archive(g) -> None:
    job_teardown(g, "quality", purge=True, reason="r", requested_by="a@x")
    name = next(t for t in _tables(g.store) if t.startswith("gaia_dq_rules" + ARCHIVE_INFIX))
    g.store.raw_query(f"DROP TABLE {name}")
    res = audit_chain.verify(g.store)
    assert [(f.kind, f.subject) for f in res.failures] == [("archive_missing", name)]


def test_drop_archive_rules(g) -> None:
    job_teardown(g, "quality", purge=True, reason="r", requested_by="a@x")
    fresh = next(t for t in _tables(g.store) if ARCHIVE_INFIX in t)
    with pytest.raises(ValueError, match="kept until"):
        retention.drop_archive(g, fresh, actor="admin@x", reason="tidy")
    with pytest.raises(ValueError, match="isn't an archive"):
        retention.drop_archive(g, "gaia_dq_rules", actor="admin@x", reason="tidy")
    later = items.now() + timedelta(days=2191)
    _hold(g)
    with pytest.raises(retention.LegalHoldError):
        retention.drop_archive(g, fresh, actor="admin@x", reason="tidy", now=later)
    _hold(g, on=False)
    retention.drop_archive(g, fresh, actor="admin@x", reason="past retention", now=later)
    assert fresh not in _tables(g.store)
    acts = [
        r["action"] for r in g.store.select("gaia_audit_log", {"entity_type": "archive", "entity_id": fresh})
    ]
    assert sorted(acts) == ["drop", "drop_requested"]
    assert not [f for f in audit_chain.verify(g.store).failures if f.subject == fresh]  # recorded deletion


def test_cli_teardown_purge_needs_reason_confirm_actor(demo_data, tmp_path) -> None:
    import conftest
    from gaia import cli

    base = [
        "--config",
        str(conftest.DEMO_CONFIG),
        "--data-dir",
        str(demo_data),
        "--state",
        str(tmp_path / "s.db"),
    ]
    assert cli.main([*base, "setup"]) == 0
    assert cli.main([*base, "setup", "quality"]) == 0
    with pytest.raises(SystemExit, match="needs --reason"):
        cli.main([*base, "teardown", "quality", "--purge"])
    with pytest.raises(SystemExit, match='--confirm "purge quality"'):
        cli.main([*base, "teardown", "quality", "--purge", "--reason", "exit", "--confirm", "quality"])
    flags = ["--purge", "--reason", "client exit", "--confirm", "purge quality", "--as", "ops@x"]
    assert cli.main([*base, "teardown", "quality", *flags]) == 0
    from gaia.adapters.local.state import SQLiteStateStore

    s = SQLiteStateStore(tmp_path / "s.db")
    (arch,) = s.select("gaia_audit_log", {"entity_type": "module", "action": "archive"})
    assert arch["actor"] == "ops@x" and json.loads(arch["after_json"])["reason"] == "client exit"


def test_app_purge_needs_reason_and_respects_hold(g) -> None:
    from gaia.ui.model import AppModel

    admin = AppModel(g, Actor(name=g.admin_principal()))
    with pytest.raises(ValueError, match="Enter why"):
        admin.module_action("quality", "uninstall", purge=True, confirm="purge quality")
    admin.module_action("quality", "uninstall", purge=True, confirm="purge quality", reason="client exit")
    assert g.runtime.triggered[-1] == (
        "gaia-quality-teardown",
        {"purge": "true", "reason": "client exit", "requested_by": admin.actor.name},
    )
    admin.save_settings("audit", {"legal_hold": True}, note="litigation")
    with pytest.raises(retention.LegalHoldError):
        admin.module_action("quality", "uninstall", purge=True, confirm="purge quality", reason="x")
    admin.module_action("quality", "uninstall", confirm="quality")  # keeping the tables is fine
    assert g.runtime.triggered[-1] == ("gaia-quality-teardown", {"purge": "false"})
    assert admin.audit_status() == "Not checked yet."


def test_unreadable_settings_keep_the_hold_on(g, monkeypatch) -> None:
    def broken(_store: Any) -> Any:
        raise RuntimeError("warehouse unavailable")

    monkeypatch.setattr(settings_svc, "saved", broken)
    assert retention.legal_hold_on(g)
    with pytest.raises(retention.LegalHoldError, match="The legal hold couldn't be checked"):
        job_teardown(g, "quality", purge=True, reason="r", requested_by="a@x")
    assert g.store.table_exists("gaia_dq_rules")
    assert _module_actions(g.store, "quality")[-2:] == ["purge_requested", "purge_refused"]


def test_teardown_refusals_are_failed_runs_with_an_outcome(g) -> None:
    def last_run() -> dict[str, Any]:
        return g.store.select("gaia_runs", order_by="started_at DESC", limit=1)[0]

    _hold(g)
    with pytest.raises(retention.LegalHoldError):
        job_teardown(g, "quality", purge=True, reason="r", requested_by="a@x")
    run = last_run()
    assert (run["job"], run["status"]) == ("gaia-quality-teardown", "failed")
    events = g.store.select("gaia_run_events", {"run_id": run["run_id"]}, order_by="event_at")
    assert [e["status"] for e in events] == ["running", "failed"]
    _hold(g, on=False)
    with pytest.raises(ValueError, match="needs a reason"):
        job_teardown(g, "quality", purge=True, reason="")
    assert last_run()["status"] == "failed"
    # A module that can't be removed: refused before any purge row, so nothing claims its tables.
    before = len(_module_actions(g.store, "core"))
    with pytest.raises(ValueError, match="core can't be uninstalled"):
        job_teardown(g, "core", purge=True, reason="r", requested_by="a@x")
    assert len(_module_actions(g.store, "core")) == before and last_run()["job"] == "gaia-core-teardown"
    job_setup(g, "mapping")
    job_setup(g, "pipelines")
    with pytest.raises(ValueError, match="uninstall pipelines first"):
        job_teardown(g, "mapping", purge=True, reason="r", requested_by="a@x")
    assert "purge_requested" not in _module_actions(g.store, "mapping")
    assert last_run()["status"] == "failed"
