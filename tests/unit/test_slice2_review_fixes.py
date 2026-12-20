"""Fixes from the slice 2 review: single-run cancel, trusted principals, role and requester checks, sign-in."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, FakeDatabricksRuntime, gaia

from gaia.domain import Actor
from gaia.domain import audit_context as ac
from gaia.jobs import core as jobs
from gaia.jobs.core import job_setup
from gaia.services import access, audit_chain, items, platform_audit

ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _running(store: Any, rid: str, job: str, platform: str | None = None, channel: str | None = None) -> None:
    row = {"run_id": rid, "module": "core", "job": job, "status": "running", "started_at": items.now(),
           "platform_run_id": platform, "channel": channel}  # fmt: skip
    store.insert("gaia_runs", [row])


class DbxRuntime(FakeDatabricksRuntime):
    """Databricks as cancel sees it: cancel_job would stop every active run of the job."""

    def __init__(self) -> None:
        super().__init__()
        self.whole_job: list[str] = []

    def cancel_job(self, job_name: str) -> int:
        self.whole_job.append(job_name)
        return 3


@pytest.fixture()
def dbx(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    gg.cfg.adapter = "databricks"  # type: ignore[assignment]
    gg.runtime = DbxRuntime()  # type: ignore[assignment]
    return gg


def test_cancel_of_a_finished_run_cancels_nothing(dbx) -> None:
    from gaia.ui.model import AppModel

    _running(dbx.store, "other", "gaia-core-profile", platform="55")
    eng = AppModel(dbx, ENGINEER)
    assert eng.cancel_job("gaia-core-profile", run_id="already-finished") == 0
    assert dbx.runtime.whole_job == [] and dbx.runtime.cancelled_runs == []
    assert dbx.store.select("gaia_runs", {"run_id": "other"})[0]["status"] == "running"
    (row,) = dbx.store.select("gaia_audit_log", {"action": "cancel_noop"})
    assert json.loads(row["after_json"])["run_id"] == "already-finished"


def test_cancel_of_a_record_without_platform_id_only_marks_it(dbx) -> None:
    from gaia.ui.model import AppModel

    _running(dbx.store, "cli-run", "gaia-core-profile", channel="cli")
    _running(dbx.store, "legacy", "gaia-core-drift")
    eng = AppModel(dbx, ENGINEER)
    assert eng.cancel_job("gaia-core-profile", run_id="cli-run") == 0
    assert eng.cancel_job("gaia-core-drift", run_id="legacy") == 0
    _running(dbx.store, "cli-2", "gaia-core-profile", channel="cli")
    assert eng.cancel_job("gaia-core-profile") == 0  # no run id: still never for a CLI record
    assert eng.cancel_job("gaia-core-discover") == 0  # nothing recorded as running: nothing stopped
    assert dbx.runtime.whole_job == []
    status = {r["run_id"]: r["status"] for r in dbx.store.select("gaia_runs")}
    assert status["cli-run"] == status["legacy"] == status["cli-2"] == "cancelled"


def test_cancel_without_run_id_keeps_the_legacy_fallback(dbx) -> None:
    from gaia.ui.model import AppModel

    _running(dbx.store, "old", "gaia-core-drift")
    assert AppModel(dbx, ENGINEER).cancel_job("gaia-core-drift") == 3
    assert dbx.runtime.whole_job == ["gaia-core-drift"]


# -- the platform cross-check trusts only configured principals -------------------------------------------
GAIA_SP = "4f1c2a3b-0000-1111-2222-333344445555"


class PlatformRuntime(FakeDatabricksRuntime):
    def __init__(self, me: str = GAIA_SP) -> None:
        super().__init__(me=me, kind="service_principal")

    def gaia_jobs(self) -> dict[str, str]:
        return {"666": "gaia-mallory-helper"}

    def job_run_as(self, job: str) -> str:
        return "mallory@x"


@pytest.fixture()
def pg(store) -> Any:
    gg = gaia(store, runtime=PlatformRuntime())
    job_setup(gg, "core")
    gg.cfg.adapter = "databricks"  # type: ignore[assignment]
    items.audit(gg.store, actor=audit_chain.AUDITOR, actor_type="service", entity_type="audit_chain",
                entity_id="verify", action="verify_passed", after={"checks": {"platform": "ok (baseline)"}})  # fmt: skip
    later = items.now() + timedelta(minutes=1)
    gg.store.table_history = lambda t: (  # type: ignore[attr-defined]
        [{"version": 7, "userName": "mallory@x", "timestamp": later, "operation": "WRITE"},
         {"version": 8, "userName": GAIA_SP, "timestamp": later, "operation": "WRITE"}]
        if t == "gaia_audit_log" else []
    )  # fmt: skip
    gg.extras["runner"] = Runner({})
    return gg


def _writers(res: Any) -> list[str]:
    return [
        f.detail.split(" was written by ")[1].split(" at ")[0]
        for f in res.findings
        if f.kind == "unknown_writer"
    ]


def test_a_job_named_gaia_doesnt_whitelist_its_owner(pg) -> None:
    with ac.bind(channel="job"):
        res = platform_audit.check(pg)
    assert _writers(res) == ["mallory@x"]


def test_verify_from_the_cli_doesnt_whitelist_the_person_running_it(store) -> None:
    gg = gaia(store, runtime=PlatformRuntime(me="mallory@x"))
    job_setup(gg, "core")
    gg.cfg.adapter = "databricks"  # type: ignore[assignment]
    items.audit(gg.store, actor=audit_chain.AUDITOR, actor_type="service", entity_type="audit_chain",
                entity_id="verify", action="verify_passed", after={"checks": {"platform": "ok (baseline)"}})  # fmt: skip
    later = items.now() + timedelta(minutes=1)
    gg.store.table_history = lambda t: (  # type: ignore[attr-defined]
        [{"version": 7, "userName": "mallory@x", "timestamp": later, "operation": "WRITE"}]
        if t == "gaia_audit_log" else []
    )  # fmt: skip
    with ac.bind(channel="cli"):
        assert _writers(platform_audit.check(gg)) == ["mallory@x"]


def test_app_principal_from_the_bundle_is_known(pg) -> None:
    pg.extras["app_principal"] = "Mallory@x"
    with ac.bind(channel="job"):
        assert _writers(platform_audit.check(pg)) == []


def test_direct_write_to_gaia_roles_is_watched(pg) -> None:
    later = items.now() + timedelta(minutes=1)
    pg.store.table_history = lambda t: (  # type: ignore[attr-defined]
        [{"version": 2, "userName": "mallory@x", "timestamp": later, "operation": "WRITE"}]
        if t == "gaia_roles" else []
    )  # fmt: skip
    with ac.bind(channel="job"):
        res = platform_audit.check(pg)
    assert [(f.kind, f.table) for f in res.findings] == [("unknown_writer", "gaia_roles")]


def test_demo_jobs_arent_compared() -> None:
    from gaia.adapters.databricks.runtime import DatabricksRuntime

    def job(i: int, name: str) -> Any:
        return SimpleNamespace(job_id=i, settings=SimpleNamespace(name=name))

    listed = [job(1, "gaia-core-discover"), job(2, "gaia-demo-load"), job(3, "[dev a] gaia-demo-drop"),
              job(4, "[dev a] gaia-core-drift"), job(5, "other")]  # fmt: skip
    w = SimpleNamespace(jobs=SimpleNamespace(list=lambda: listed))
    assert DatabricksRuntime(w).gaia_jobs() == {"1": "gaia-core-discover", "4": "gaia-core-drift"}


class Runner:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        for key, a in self.answers.items():
            if key in sql:
                if isinstance(a, Exception):
                    raise a
                return list(a)
        return []


def test_losing_system_table_access_is_a_finding(pg) -> None:
    pg.store.table_history = lambda t: []  # type: ignore[attr-defined]
    pg.extras["runner"] = Runner({"system.access.audit": RuntimeError("[PERMISSION_DENIED] no")})
    with ac.bind(channel="job"):
        res = platform_audit.check(pg)
    assert "not readable (PERMISSION_DENIED)" in res.status
    assert [f.kind for f in res.findings] == ["platform_check_unavailable"]


def test_never_readable_is_only_skipped(store) -> None:
    gg = gaia(store, runtime=PlatformRuntime())
    job_setup(gg, "core")
    gg.cfg.adapter = "databricks"  # type: ignore[assignment]
    items.audit(gg.store, actor=audit_chain.AUDITOR, actor_type="service", entity_type="audit_chain",
                entity_id="verify", action="verify_passed",
                after={"checks": {"platform": "ok (baseline); runs skipped: system.access.audit not readable (X)"}})  # fmt: skip
    gg.extras["runner"] = Runner({"system.access.audit": RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] no")})
    with ac.bind(channel="job"):
        assert not platform_audit.check(gg).findings


def test_writes_are_checked_when_runs_fail(pg) -> None:
    pg.store.table_history = lambda t: []  # type: ignore[attr-defined]
    at = items.now() - timedelta(hours=5)
    pg.store.insert("gaia_runs", [{"run_id": "r1", "module": "core", "job": "gaia-core-drift", "status": "succeeded",
                                   "started_at": at, "platform_run_id": "900"}])  # fmt: skip
    target = pg.store.qualified("gaia_audit_log").replace("`", "").lower()
    write = {"event_time": items.now() + timedelta(minutes=1), "action_name": "updateTables",
             "principal": "mallory@x", "target": target}  # fmt: skip
    pg.extras["runner"] = Runner({"'jobs'": ValueError("a bug"), "unityCatalog": [write]})
    with ac.bind(channel="job"):
        res = platform_audit.check(pg)
    assert "runs skipped" in res.status and "platform_unknown_writer" in {f.kind for f in res.findings}


def test_failed_platform_run_without_record(pg) -> None:
    pg.store.table_history = lambda t: []  # type: ignore[attr-defined]
    at = items.now() - timedelta(hours=5)
    pg.store.insert("gaia_runs", [{"run_id": "r1", "module": "core", "job": "gaia-core-drift", "status": "failed",
                                   "started_at": at, "platform_run_id": "900"}])  # fmt: skip
    rows = [{"run_id": "901", "job_id": "666", "action": "runFailed", "at": at}]
    pg.extras["runner"] = Runner({"'jobs'": rows})
    with ac.bind(channel="job"):
        res = platform_audit.check(pg)
    kinds = sorted((f.kind, f.subject) for f in res.findings)
    assert kinds == [("platform_run_unrecorded", "gaia-mallory-helper:901"), ("run_not_on_platform", "r1")]


# -- roles written outside Gaia -----------------------------------------------------------------------------
def test_role_written_straight_to_gaia_roles_is_a_finding(g) -> None:
    from gaia.services import roles

    assert not audit_chain.reconcile_roles(g.store)
    roles.grant(g.store, "ok@x", "viewer", actor="admin@x", reason="joined")
    roles.revoke(g.store, "ok@x", "viewer", actor="admin@x", reason="left")
    assert not audit_chain.reconcile_roles(g.store)
    g.store.insert("gaia_roles", [{"principal": "mallory@x", "role": "admin", "scope_pattern": "*",
                                   "created_by": "mallory@x"}])  # fmt: skip
    (f,) = audit_chain.reconcile_roles(g.store)
    assert f.kind == "role_unaudited" and f.subject == "mallory@x:admin:*"
    g.store.delete("gaia_roles", {"principal": "mallory@x"})
    some = next(r for r in g.store.select("gaia_roles") if r.get("created_by") == "config")
    g.store.delete("gaia_roles", {"principal": some["principal"], "role": some["role"]})
    assert [f.kind for f in audit_chain.reconcile_roles(g.store)] == ["history_without_role"]
    assert "history_without_role" in {f.kind for f in audit_chain.verify(g.store).findings}


# -- job requested_by is a claim, confirmed against the app's own row ------------------------------------
def test_forged_requester_is_a_finding(g, monkeypatch) -> None:
    import conftest
    from gaia.ui.model import AppModel

    eng = AppModel(g, ENGINEER)
    run_id = eng.start_job("gaia-core-discover")
    sent = g.runtime.lineage[-1]
    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: g)
    monkeypatch.setattr(jobs, "detect_drift", lambda _g: {"ok": True})
    base = ["--config", str(conftest.DEMO_CONFIG)]
    genuine = ["--correlation-id", sent["correlation_id"], "--requested-by", sent["requested_by"]]
    jobs.drift_main([*base, *genuine, "--platform-run-id", str(run_id)])
    # someone reruns the job with copied parameters
    jobs.drift_main([*base, *genuine, "--platform-run-id", "999"])
    jobs.drift_main(
        [*base, "--correlation-id", "made-up", "--requested-by", "ceo@x", "--platform-run-id", "998"]
    )
    later = items.now() + timedelta(hours=2)
    found = audit_chain.confirm_run_requesters(g.store, now=later)
    pid = {r["run_id"]: r["platform_run_id"] for r in g.store.select("gaia_runs")}
    assert sorted(pid[f.subject] for f in found) == ["998", "999"]
    assert {f.kind for f in found} == {"run_requester_unconfirmed"}


# -- sign-in and safety nets ------------------------------------------------------------------------------
def test_app_trusts_headers_only_inside_databricks_apps(g, monkeypatch) -> None:
    from gaia.ui import screens

    g.cfg.adapter = "databricks"
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    monkeypatch.delenv("DATABRICKS_APP_PORT", raising=False)
    with pytest.raises(PermissionError, match="Databricks App"):
        screens._actor(g)


def test_signin_refusal_is_stamped_missing_headers(g) -> None:
    from gaia.ui import screens

    screens._signin_denied(g, "sid-9", "no signed-in user", {})
    (row,) = g.store.select("gaia_audit_log", {"action": "denied:sign_in"})
    assert row["auth_method"] == ac.AUTH_NONE


def test_gaia_app_refuses_a_databricks_config(tmp_path, capsys) -> None:
    import argparse

    import conftest
    from gaia import cli

    cfg = tmp_path / "gaia.yaml"
    cfg.write_text(conftest.DEMO_CONFIG.read_text().replace("adapter: local", "adapter: databricks"))
    args = argparse.Namespace(config=str(cfg), data_dir=None, state=None, port="8501")
    assert cli._run_app(args) == 2
    assert "local demo only" in capsys.readouterr().err


def test_os_permission_error_is_not_a_refusal(g) -> None:
    def fail(_rid: str) -> None:
        raise PermissionError(13, "Permission denied", "/mnt/anchor/seal.txt")

    with pytest.raises(PermissionError):
        jobs.run_job(g, "core", "gaia-core-audit-verify", fail)
    assert not [r for r in g.store.select("gaia_audit_log") if str(r["action"]).startswith("denied:")]
    assert access.is_refusal(PermissionError("needs admin"))


def test_setup_rows_carry_the_run(g) -> None:
    jobs.job_setup(g, "core")
    (run,) = [r for r in g.store.select("gaia_runs", {"job": "gaia-core-setup"}, order_by="started_at")][-1:]
    (setup,) = [
        r for r in g.store.select("gaia_audit_log", {"action": "setup"}) if r.get("run_id") == run["run_id"]
    ]
    assert setup["correlation_id"] == run["correlation_id"] == run["run_id"]
    assert setup["actor"] == g.runtime.current_principal()
