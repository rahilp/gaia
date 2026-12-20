"""The platform cross-check with system.access.audit and table history (D-117)."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import FakeDatabricksRuntime, gaia

from gaia.jobs.core import job_audit_verify, job_setup
from gaia.services import audit_chain, items, platform_audit

GAIA_SP = "4f1c2a3b-0000-1111-2222-333344445555"


class Runner:
    """Answers SQL by the first matching regex, like the contract tests' FakeRunner."""

    def __init__(self, answers: list[tuple[str, Any]] | None = None) -> None:
        self.answers = answers or []
        self.log: list[str] = []

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.log.append(sql)
        for pattern, answer in self.answers:
            if re.search(pattern, sql, re.S):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return []


class Runtime(FakeDatabricksRuntime):
    def __init__(self) -> None:
        super().__init__(me=GAIA_SP, kind="service_principal")

    def gaia_jobs(self) -> dict[str, str]:
        return {"101": "core_audit_verify", "102": "quality_scan"}

    def job_run_as(self, job: str) -> str:
        return GAIA_SP


@pytest.fixture(autouse=True)
def _as_job() -> Any:
    """The nightly check runs as a job: its own identity (the job principal) is GAIA's."""
    from gaia.domain import audit_context as ac

    with ac.bind(channel="job"):
        yield


@pytest.fixture
def g(store) -> Any:
    gg = gaia(store, runtime=Runtime())
    job_setup(gg, "core")
    gg.cfg.adapter = "databricks"  # type: ignore[assignment]
    return gg


def _run(g: Any, rid: str, platform_id: str, hours_ago: float = 5) -> None:
    at = items.now() - timedelta(hours=hours_ago)
    g.store.insert("gaia_runs", [{"run_id": rid, "module": "quality", "job": "quality_scan", "status": "succeeded",
                                  "started_at": at, "ended_at": at, "platform_run_id": platform_id}])  # fmt: skip


def _baseline(g: Any) -> None:
    items.audit(g.store, actor=audit_chain.AUDITOR, actor_type="service", entity_type="audit_chain",
                entity_id="verify", action="verify_passed", after={"checks": {"platform": "ok (baseline)"}})  # fmt: skip


def test_local_is_skipped(store) -> None:
    gg = gaia(store)
    job_setup(gg, "core")
    assert platform_audit.check(gg).status == "skipped: not Databricks"


def test_unreadable_system_table_is_skipped_and_the_job_passes(g) -> None:
    _run(g, "r1", "900")
    g.extras["runner"] = Runner([("system.access.audit", RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] nope"))])
    out = job_audit_verify(g, seal=False)
    assert "skipped: system.access.audit not readable (TABLE_OR_VIEW_NOT_FOUND)" in out["checks"]["platform"]
    (row,) = g.store.select("gaia_audit_log", {"entity_type": "audit_chain", "entity_id": "verify"})
    after = items.loads(row["after_json"], {})
    assert "skipped" in after["checks"]["platform"]


def test_first_run_is_a_baseline(g) -> None:
    g.store.table_history = lambda t: [{"version": 3, "userName": "stranger@x", "timestamp": items.now()}]
    g.extras["runner"] = Runner()
    res = platform_audit.check(g)
    assert res.status.startswith("ok (baseline)") and not res.findings


def test_unknown_writer_in_history_after_baseline(g) -> None:
    _baseline(g)
    later = items.now() + timedelta(minutes=1)
    g.store.table_history = lambda t: (
        [{"version": 3, "userName": "stranger@x", "timestamp": later, "operation": "DELETE"},
         {"version": 4, "userName": GAIA_SP, "timestamp": later, "operation": "WRITE"}]
        if t == "gaia_audit_log" else []
    )  # fmt: skip
    g.extras["runner"] = Runner()
    res = platform_audit.check(g)
    assert [(f.kind, f.subject) for f in res.findings] == [("unknown_writer", "gaia_audit_log@v3")]
    g.cfg.audit.known_principals = ["Stranger@x"]
    assert not platform_audit.check(g).findings


def test_platform_run_with_no_record(g) -> None:
    _run(g, "r1", "900")
    old = items.now() - timedelta(hours=4)
    g.extras["runner"] = Runner(
        [
            (
                "runSucceeded",
                [
                    {"run_id": "900", "job_id": "102", "at": old},
                    {"run_id": "901", "job_id": "102", "at": old},
                    {"run_id": "902", "job_id": "102", "at": items.now()},
                ],
            )
        ]
    )
    res = platform_audit.check(g)
    assert [(f.kind, f.subject) for f in res.findings] == [("platform_run_unrecorded", "quality_scan:901")]


def test_run_record_missing_on_platform(g) -> None:
    _run(g, "r1", "900")
    _run(g, "r2", "903", hours_ago=0.5)  # too young to be in the system tables
    g.extras["runner"] = Runner([("runSucceeded", [])])
    res = platform_audit.check(g)
    assert [(f.kind, f.subject) for f in res.findings] == [("run_not_on_platform", "r1")]


def test_no_runs_recorded_skips_the_run_part(g) -> None:
    g.extras["runner"] = Runner()
    assert "runs skipped: no recorded platform runs yet" in platform_audit.check(g).status


def test_uc_write_by_stranger(g) -> None:
    _baseline(g)
    later = items.now() + timedelta(minutes=1)
    target = g.store.qualified("gaia_audit_log").replace("`", "").lower()
    rows = [
        {"event_time": later, "action_name": "updateTables", "principal": "stranger@x", "target": target},
        {"event_time": later, "action_name": "updateTables", "principal": GAIA_SP, "target": target},
    ]
    g.extras["runner"] = Runner([("unityCatalog", rows)])
    res = platform_audit.check(g)
    assert [(f.kind, f.detail.split()[0]) for f in res.findings] == [
        ("platform_unknown_writer", "stranger@x")
    ]
    g.cfg.audit.known_principals = ["stranger@x"]
    assert not platform_audit.check(g).findings


def test_uc_writes_before_baseline_are_not_flagged(g) -> None:
    target = g.store.qualified("gaia_audit_log").replace("`", "").lower()
    row = {
        "event_time": items.now(),
        "action_name": "deleteTable",
        "principal": "stranger@x",
        "target": target,
    }
    runner = Runner([("unityCatalog", [row])])
    g.extras["runner"] = runner
    assert not platform_audit.check(g).findings
    assert not any("unityCatalog" in s for s in runner.log)  # not even queried on the baseline run
