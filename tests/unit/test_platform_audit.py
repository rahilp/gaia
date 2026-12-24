"""The platform cross-check with system.access.audit and table history (D-117)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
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


def test_a_run_from_before_the_first_record_is_not_missing(g) -> None:
    """The demo reset clears the records. The runs earlier that day failed the check every night after it."""
    now = datetime(2026, 12, 24, 5, 30, tzinfo=UTC)
    first = datetime(2026, 12, 23, 10, 52, tzinfo=UTC)
    g.store.insert("gaia_runs", [{"run_id": "r1", "module": "quality", "job": "quality_scan", "status": "succeeded",
                                  "started_at": first, "ended_at": first, "platform_run_id": "900"}])  # fmt: skip
    runs = [("900", first), ("901", first - timedelta(minutes=34)), ("902", first + timedelta(minutes=5))]
    g.extras["runner"] = Runner(
        [("runSucceeded", [{"run_id": r, "job_id": "102", "at": t} for r, t in runs])]
    )
    res = platform_audit.check(g, now=now)
    assert [f.subject for f in res.findings] == ["quality_scan:902"]


def test_deleting_the_oldest_run_record_doesnt_hide_the_run(g) -> None:
    """The audit log opened before both runs, so the one whose record is gone is still reported."""
    now = items.now() + timedelta(hours=12)
    _run(g, "r2", "901", hours_ago=-3)
    runs = [("900", items.now() + timedelta(hours=1)), ("901", items.now() + timedelta(hours=3))]
    g.extras["runner"] = Runner(
        [("runSucceeded", [{"run_id": r, "job_id": "102", "at": t} for r, t in runs])]
    )
    res = platform_audit.check(g, now=now)
    assert [f.subject for f in res.findings] == ["quality_scan:900"]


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


# -- Databricks' own table maintenance (D-200) ----------------------------------------------------------------
PO = "f33cfed3-0000-4000-8000-00000000cafe"  # the service principal Databricks made in this account for it


class Tables(Runner):
    """Databricks' two system tables: what was done to Gaia's tables, and the maintenance Databricks says it
    ran. The maintenance query is answered the way the SQL asks: by table and by kind of operation."""

    def __init__(self, writes: list[dict[str, Any]], ran: list[dict[str, Any]] | Exception) -> None:
        super().__init__()
        self.writes, self.ran = writes, ran

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.log.append(sql)
        if platform_audit.MAINTENANCE_LOG in sql:
            if isinstance(self.ran, Exception):
                raise self.ran
            kinds = set(re.findall(r"'(\w+)'", sql.split("operation_type IN (")[1].split(")")[0]))
            asked = {v for k, v in (params or {}).items() if k.startswith("t")}
            return [
                {k: o[k] for k in ("target", "start_time", "end_time")}
                for o in self.ran
                if o["operation_type"] in kinds and o["target"] in asked
            ]
        return self.writes if "unityCatalog" in sql else []

    @property
    def asked_the_record(self) -> bool:
        return any(platform_audit.MAINTENANCE_LOG in s for s in self.log)


def _target(g: Any, table: str = "gaia_audit_log") -> str:
    return g.store.qualified(table).replace("`", "").lower()


def _pass(g: Any, at: Any, table: str = "gaia_audit_log", who: str = PO) -> list[dict[str, Any]]:
    """What one maintenance operation leaves in system.access.audit: two credential requests and an update of
    the table's entry, within seconds (as seen on a live workspace)."""
    kinds = ("generateTemporaryTableCredential", "generateTemporaryTableCredential", "updateTables")
    return [
        {
            "event_time": at + timedelta(seconds=i),
            "action_name": k,
            "principal": who,
            "target": _target(g, table),
        }
        for i, k in enumerate(kinds)
    ]


def _ran(g: Any, start: Any, kind: str = "ANALYZE", table: str = "gaia_audit_log", seconds: int = 3) -> dict:
    return {"target": _target(g, table), "operation_type": kind, "start_time": start,
            "end_time": start + timedelta(seconds=seconds)}  # fmt: skip


def _kinds(res: Any) -> list[str]:
    return sorted(f.kind for f in res.findings)


def test_databricks_own_maintenance_is_not_an_unknown_writer(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    runner = Tables(_pass(g, at), [_ran(g, at)])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=20))
    assert not res.findings and not res.notices
    assert "3 writes matched Databricks' own table maintenance" in res.status
    # without the record every one of them is what it was before: an unknown writer
    runner.ran = []
    res = platform_audit.check(g, now=at + timedelta(hours=40))
    assert _kinds(res) == ["platform_unknown_writer"] * 3
    assert (
        "Databricks' record of its own table maintenance lists none on that table then"
        in res.findings[0].detail
    )


def test_a_write_the_record_doesnt_cover_yet_waits_as_a_notice(g) -> None:
    """The record arrives hours after the audit log. Until it has had time to, a write it doesn't cover is
    reported as a notice, which never fails the check; after that it is a finding."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    runner = Tables([*_pass(g, at), *_pass(g, at, "gaia_roles")], [])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=6))
    assert not res.findings
    # one notice for the principal, not one a table: maintenance visits every table every few hours
    (notice,) = res.notices
    assert (notice.kind, notice.subject) == ("platform_writer_pending", PO)
    assert f"{PO} wrote to 2 of Gaia's tables 6 times between" in notice.detail
    assert "(gaia_audit_log, gaia_roles) and isn't one of Gaia's principals" in notice.detail
    assert "36 hours" in notice.detail
    # the record came in for one table and never for the other
    runner.ran = [_ran(g, at)]
    late = platform_audit.check(g, now=at + timedelta(hours=37))
    assert not late.notices and {f.table for f in late.findings} == {_target(g, "gaia_roles")}
    assert len(late.findings) == 3


def test_a_write_no_later_check_would_read_is_judged_now(g) -> None:
    """A write waits for the record only while a later check will read it again. With a lookback of a day, a
    write from the oldest day this check reads is gone tomorrow: left to wait, it would never be reported."""
    _baseline(g)
    at = (items.now() + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    g.extras["runner"] = Tables(_pass(g, at), [])
    last_look = at + timedelta(hours=30)  # 30 hours old: young enough to wait, if anyone looked again
    assert len(platform_audit.check(g, now=last_look).notices) == 1  # 90 days back: tomorrow reads it too
    g.cfg.audit.platform_lookback_days = 1
    res = platform_audit.check(g, now=last_look)
    assert _kinds(res) == ["platform_unknown_writer"] * 3 and not res.notices
    # the evening of the write, tomorrow's check still reads that day: it waits
    res = platform_audit.check(g, now=at + timedelta(hours=6))
    assert not res.findings and len(res.notices) == 1


def test_one_write_reads_as_one(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    g.extras["runner"] = Tables(_pass(g, at)[:1], [])
    (notice,) = platform_audit.check(g, now=at + timedelta(hours=1)).notices
    assert f"wrote to {_target(g)} at {at:%Y-%m-%d %H:%M:%S} UTC and isn't" in notice.detail
    assert "doesn't list it yet" in notice.detail
    # several writes to one table name the table, not a count of tables
    g.extras["runner"] = Tables(_pass(g, at), [])
    (notice,) = platform_audit.check(g, now=at + timedelta(hours=1)).notices
    assert (
        f"wrote to {_target(g)} 3 times between" in notice.detail and "doesn't list them yet" in notice.detail
    )


def test_only_maintenance_on_that_table_at_that_time_explains_a_write(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    late = at + timedelta(hours=40)
    runner = Tables(_pass(g, at), [])
    g.extras["runner"] = runner
    for ran in (
        [_ran(g, at, "DELETE"), _ran(g, at, "PURGE")],  # these remove rows
        [_ran(g, at, "REFRESH_INDEX"), _ran(g, at, "COMPATIBILITY_MODE_REFRESH")],  # not table maintenance
        [_ran(g, at, table="gaia_roles")],  # another table
        [_ran(g, at - timedelta(minutes=5)), _ran(g, at + timedelta(minutes=5))],  # another time
    ):
        runner.ran = ran
        assert _kinds(platform_audit.check(g, now=late)) == ["platform_unknown_writer"] * 3, ran
    sql = next(s for s in runner.log if platform_audit.MAINTENANCE_LOG in s)
    assert "'DELETE'" not in sql and "'PURGE'" not in sql
    for kind in ("ANALYZE", "COMPACTION", "VACUUM", "CLUSTERING"):
        runner.ran = [_ran(g, at, kind)]
        assert not platform_audit.check(g, now=late).findings, kind
    # the two logs keep time a little apart: half a minute either side still counts, more doesn't
    runner.ran = [_ran(g, at - timedelta(seconds=25), seconds=3)]
    assert not platform_audit.check(g, now=late).findings
    runner.ran = [_ran(g, at + timedelta(seconds=25), seconds=3)]
    assert not platform_audit.check(g, now=late).findings
    runner.ran = [_ran(g, at - timedelta(seconds=90), seconds=3)]
    assert len(platform_audit.check(g, now=late).findings) == 3


def test_a_person_or_a_change_to_the_table_itself_is_never_maintenance(g) -> None:
    """Inside an operation Databricks lists: a person's write, and a drop, a permission change or a schema
    change by anyone, are findings at once."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    target = _target(g)
    rows = [
        *_pass(g, at, who="mallory@x"),
        {"event_time": at, "action_name": "deleteTable", "principal": PO, "target": target},
        {"event_time": at, "action_name": "updatePermissions", "principal": PO, "target": target},
        {"event_time": at, "action_name": "updateTable", "principal": PO, "target": target},
        {"event_time": at, "action_name": "createTable", "principal": PO, "target": target},
    ]
    runner = Tables(rows, [_ran(g, at)])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=1))  # young: nothing waits either
    assert len(res.findings) == 7 and not res.notices
    assert not runner.asked_the_record  # nothing here is the kind of write maintenance makes
    assert all("If that's expected, add them to audit.known_principals." in f.detail for f in res.findings)


def test_the_record_is_asked_only_about_writers_gaia_doesnt_know(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    runner = Tables(_pass(g, at, who=GAIA_SP), [])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert not res.findings and not res.notices and not runner.asked_the_record
    g.cfg.audit.known_principals = [PO]  # an admin named the maintenance principal: nothing to ask either
    runner.writes = _pass(g, at)
    assert not platform_audit.check(g, now=at + timedelta(hours=1)).findings and not runner.asked_the_record


def test_without_the_record_every_such_write_stays_a_finding(g) -> None:
    """Gaia's job may not be allowed to read the record. Then nothing is explained and nothing waits."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    g.extras["runner"] = Tables(_pass(g, at), RuntimeError("[INSUFFICIENT_PERMISSIONS] no SELECT on it"))
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert _kinds(res) == ["platform_unknown_writer"] * 3 and not res.notices
    assert "maintenance record not readable (INSUFFICIENT_PERMISSIONS)" in res.status
    detail = res.findings[0].detail
    assert platform_audit.MAINTENANCE_LOG in detail and "Let Gaia's job read that table" in detail
    # the audit log itself was read, so a later loss of access to it is still noticed (D-117)
    assert platform_audit._queried(res.status.replace("runs skipped: no recorded platform runs yet; ", ""))


def test_the_nightly_job_passes_over_maintenance_and_says_what_waits(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(minutes=1)
    writes = [*_pass(g, at), *_pass(g, at + timedelta(minutes=2), "gaia_roles")]
    g.extras["runner"] = Tables(writes, [_ran(g, at)])
    out = job_audit_verify(g, seal=False)  # on main this raised AuditVerifyFailed with 6 problems
    assert [n["kind"] for n in out["notices"]] == ["platform_writer_pending"]
    assert "3 writes matched Databricks' own table maintenance" in out["checks"]["platform"]
    row = max(g.store.select("gaia_audit_log", {"entity_id": "verify"}), key=lambda r: r["event_at"])
    assert row["action"] == "verify_passed"
    after = items.loads(row["after_json"], {})
    assert [n["kind"] for n in after["notices"]] == ["platform_writer_pending"] and not after["findings"]


def test_a_maintenance_commit_by_an_unknown_service_principal_says_what_to_do(g) -> None:
    _baseline(g)
    later = items.now() + timedelta(minutes=1)
    g.store.table_history = lambda t: (
        [{"version": 3, "userName": PO, "timestamp": later, "operation": "OPTIMIZE"},
         {"version": 4, "userName": PO, "timestamp": later, "operation": "DELETE"},
         {"version": 5, "userName": "mallory@x", "timestamp": later, "operation": "VACUUM START"}]
        if t == "gaia_audit_log" else []
    )  # fmt: skip
    g.extras["runner"] = Runner()
    found = {f.subject: f.detail for f in platform_audit.check(g).findings}
    assert set(found) == {"gaia_audit_log@v3", "gaia_audit_log@v4", "gaia_audit_log@v5"}  # all three stay
    assert "Databricks' own table maintenance (predictive optimization)" in found["gaia_audit_log@v3"]
    for v in ("v4", "v5"):
        assert "If that's an admin who may write here" in found[f"gaia_audit_log@{v}"]
