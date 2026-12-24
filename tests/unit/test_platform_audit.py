"""The platform cross-check with system.access.audit and table history (D-117)."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from slice2_fakes import FakeDatabricksRuntime, gaia

from gaia.demo import reset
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


# ---- where the comparison starts (D-223) ------------------------------------------------------------

DEV = ("DESCRIBE SCHEMA EXTENDED", [{"database_description_value": "((gaia.env,dev), (gaia.reset,done))"}])
RESET_JOB = "109"


def _a_reset(g: Any, monkeypatch: Any, *, run: str = "reset-1", job: str = reset.JOB, status: str = "succeeded",
             outcome: str = "done", names: str | None = None) -> Any:  # fmt: skip
    """A demo reset as it stands in GAIA's records ten minutes from now: its run record (Databricks run 700) and
    the row that closes it. Returns when it closed."""
    closed = items.now() + timedelta(minutes=10)
    g.runtime.gaia_jobs = lambda: {"102": "quality_scan", RESET_JOB: reset.JOB}
    g.store.insert("gaia_runs", [{"run_id": run, "module": "demo", "job": job, "status": status,
                                  "started_at": closed - timedelta(minutes=8), "ended_at": closed,
                                  "platform_run_id": "700"}])  # fmt: skip
    _closes(g, monkeypatch, closed, names or run, outcome)
    return closed


def _closes(g: Any, monkeypatch: Any, at: Any, run: str = "reset-1", outcome: str = "done") -> None:
    """The row a reset writes when it is done, dated ``at`` and naming that run."""
    from gaia.domain import audit_context as ac

    with monkeypatch.context() as m, ac.bind(run_id=run):
        m.setattr(items, "now", lambda: at)
        items.audit(g.store, actor=GAIA_SP, actor_type="service", entity_type=reset.ENTITY,
                    entity_id=reset.ENTITY_ID, action=reset.CLOSED, outcome=outcome,
                    after={"old_audit_rows": 12})  # fmt: skip


def _around(closed: Any, reset_run: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """What Databricks lists: a run from before GAIA's records, one the reset stopped, the reset's own run, and
    one that ran afterwards. Only the reset's has a run record."""
    return [
        {"run_id": "800", "job_id": "102", "action": "runSucceeded", "at": closed - timedelta(hours=3)},
        {"run_id": "801", "job_id": "102", "action": "runFailed", "at": closed - timedelta(minutes=2)},
        {"run_id": "700", "job_id": RESET_JOB, "action": "runSucceeded", "at": closed + timedelta(seconds=15),
         **(reset_run or {})},
        {"run_id": "802", "job_id": "102", "action": "runSucceeded", "at": closed + timedelta(minutes=30)},
    ]  # fmt: skip


def test_after_a_demo_reset_the_comparison_starts_where_the_reset_closed(g, monkeypatch) -> None:
    """Found on the live workspace: a setup run that failed while the demo was being reset stayed a problem
    someone had to accept, and so would every job a reset stops (Databricks logs runFailed for a cancel)."""
    closed = _a_reset(g, monkeypatch)
    g.extras["runner"] = Runner([("runSucceeded", _around(closed)), DEV])
    res = platform_audit.check(g, now=closed + timedelta(hours=12))
    assert [f.subject for f in res.findings] == [
        "quality_scan:802"
    ]  # a run after the reset is still reported
    (note,) = res.notices
    assert (note.kind, note.subject) == ("platform_runs_before_records", "gaia_runs")
    assert note.detail.startswith("Databricks ended 2 runs (quality_scan) between ")
    assert "The demo was started over then" in note.detail and "reset's run" in note.detail
    again = platform_audit.check(g, now=closed + timedelta(hours=36))
    assert [n.finding_id for n in again.notices] == [note.finding_id]  # the same notice the next night


FORGED: list[tuple[str, dict[str, Any], dict[str, Any] | None, Any]] = [
    ("the row names a run Gaia has no record of", {"names": "nobody"}, None, DEV),
    ("the run it names isn't the reset job's", {"job": "quality_scan"}, None, DEV),
    ("the reset's run record didn't succeed", {"status": "failed"}, None, DEV),
    ("the row doesn't say the reset was done", {"outcome": "attempt"}, None, DEV),
    ("Databricks doesn't list the reset's run", {}, {"run_id": "999"}, DEV),
    ("Databricks lists the reset's run as failed", {}, {"action": "runFailed"}, DEV),
    ("Databricks ran that run for another job", {}, {"job_id": "102"}, DEV),
    (
        "Gaia's schema isn't marked dev",
        {},
        None,
        ("DESCRIBE SCHEMA EXTENDED", [{"v": "((gaia.reset,done))"}]),
    ),
    ("the dev mark can't be read", {}, None, ("DESCRIBE SCHEMA EXTENDED", RuntimeError("PERMISSION_DENIED"))),
]


@pytest.mark.parametrize(("why", "records", "platform", "schema"), FORGED, ids=[f[0] for f in FORGED])
def test_a_reset_the_evidence_doesnt_bear_out_hides_nothing(
    g, monkeypatch, why: str, records: dict[str, Any], platform: dict[str, Any] | None, schema: Any
) -> None:
    """A closing row by itself would let a forged one hide every run before it. Without a succeeded run record
    of the reset job, Databricks' own record of that run and the dev mark, the comparison starts where it does
    without a reset: at the first row of Gaia's records."""
    closed = _a_reset(g, monkeypatch, **records)
    g.extras["runner"] = Runner([("runSucceeded", _around(closed, platform)), schema])
    res = platform_audit.check(g, now=closed + timedelta(hours=12))
    kinds = {f.subject: f.kind for f in res.findings}
    assert kinds.get("quality_scan:801") == "platform_run_unrecorded", why  # the run a real reset would cover
    assert kinds.get("quality_scan:802") == "platform_run_unrecorded"
    assert "quality_scan:800" not in kinds  # from before Gaia's first record: never compared
    (note,) = res.notices
    assert note.detail.startswith("Databricks ended 1 run (quality_scan) at ")
    assert "It isn't compared" in note.detail and "find out who replaced Gaia's own tables" in note.detail
    assert "started over" not in note.detail


def test_a_later_row_that_names_a_real_reset_moves_nothing(g, monkeypatch) -> None:
    """The start is also bound by Databricks' record of when the reset's run ended. A second closing row, written
    hours later and naming that same run, would otherwise hide whatever ran in between."""
    closed = _a_reset(g, monkeypatch)
    _closes(g, monkeypatch, closed + timedelta(hours=6))
    g.extras["runner"] = Runner([("runSucceeded", _around(closed)), DEV])
    res = platform_audit.check(g, now=closed + timedelta(hours=12))
    assert [f.subject for f in res.findings] == ["quality_scan:802"]  # ended half an hour after the reset
    (note,) = res.notices
    assert note.detail.startswith("Databricks ended 2 runs (quality_scan) between ")


def test_a_reset_that_cleared_nothing_doesnt_count(g, monkeypatch) -> None:
    """A reset leaves no record older than its own request. Where older ones stand, nothing was cleared: rows that
    say otherwise, a job of the right name that ran and the dev mark would hide every run before them at once."""
    _run(g, "old", "650", hours_ago=30)
    closed = _a_reset(g, monkeypatch)
    listed = [
        {"run_id": "650", "job_id": "102", "action": "runSucceeded", "at": closed - timedelta(hours=29)},
        *_around(closed),
    ]
    g.extras["runner"] = Runner([("runSucceeded", listed), DEV])
    res = platform_audit.check(g, now=closed + timedelta(hours=12))
    assert sorted(f.subject for f in res.findings) == [
        "quality_scan:800",
        "quality_scan:801",
        "quality_scan:802",
    ]
    assert res.notices == []  # nothing ran before these records


def test_nothing_before_the_records_means_no_notice(g) -> None:
    _run(g, "r1", "900")
    old = items.now() + timedelta(hours=1)
    g.extras["runner"] = Runner([("runSucceeded", [{"run_id": "900", "job_id": "102", "at": old}])])
    res = platform_audit.check(g, now=items.now() + timedelta(hours=12))
    assert not res.findings and not res.notices


def test_a_run_tried_again_counts_by_its_last_outcome(g) -> None:
    """Databricks lists a failed first try and the try that worked as two rows of one run. The run was over
    after Gaia's records began, so it is compared, not passed over with the runs from before."""
    _run(g, "r1", "900", hours_ago=-1)
    rows = [
        {"run_id": "900", "job_id": "102", "action": "runSucceeded", "at": items.now() + timedelta(hours=1)},
        {"run_id": "901", "job_id": "102", "action": "runFailed", "at": items.now() - timedelta(hours=2)},
        {"run_id": "901", "job_id": "102", "action": "runSucceeded", "at": items.now() + timedelta(hours=2)},
    ]
    g.extras["runner"] = Runner([("runSucceeded", rows)])
    res = platform_audit.check(g, now=items.now() + timedelta(hours=12))
    assert [f.subject for f in res.findings] == ["quality_scan:901"] and not res.notices


def test_the_notice_counts_every_day_the_check_covers(g) -> None:
    """Not only the first record's day: runs from days before it are part of what wasn't compared."""
    asked: list[dict[str, Any]] = []

    class Asked(Runner):
        def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            if "runSucceeded" in sql:
                asked.append(dict(params or {}))
            return super().query(sql, params)

    _run(g, "r1", "5000", hours_ago=-1)
    rows = [
        {"run_id": str(n), "job_id": "101" if n % 2 else "102", "at": items.now() - timedelta(hours=n)}
        for n in range(1, 1201)
    ]
    rows.append({"run_id": "5000", "job_id": "102", "at": items.now() + timedelta(hours=1)})
    g.extras["runner"] = Asked([("runSucceeded", rows)])
    now = items.now() + timedelta(hours=12)
    res = platform_audit.check(g, now=now)
    (note,) = res.notices
    assert note.detail.startswith("Databricks ended 1,200 runs (core_audit_verify, quality_scan) between ")
    assert not res.findings
    assert asked[0]["since"] == str((now - timedelta(days=g.cfg.audit.platform_lookback_days)).date())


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
                {k: o[k] for k in ("target", "operation_type", "start_time", "end_time")}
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


# -- what the same maintenance leaves in a table's own history (D-224) -----------------------------------------
def _vacuum(at: Any, version: int = 5, who: str = PO) -> list[dict[str, Any]]:
    """What one vacuum leaves in a table's own history: two commits about a second apart (as seen on a live
    workspace, where both fell among what the same pass left in system.access.audit for that table)."""
    return [
        {"version": version, "userName": who, "timestamp": at, "operation": "VACUUM START"},
        {"version": version + 1, "userName": who, "timestamp": at + timedelta(seconds=1), "operation": "VACUUM END"},
    ]  # fmt: skip


def _histories(g: Any, by_table: dict[str, list[dict[str, Any]]]) -> None:
    g.store.table_history = lambda t: by_table.get(t, [])


def _subjects(res: Any, kind: str = "unknown_writer") -> list[str]:
    return sorted(f.subject for f in res.findings if f.kind == kind)


def test_a_vacuum_databricks_lists_is_not_an_unknown_writer(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    runner = Tables([], [_ran(g, at, "VACUUM")])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=20))
    assert not res.findings and not res.notices
    assert "2 commits matched Databricks' own table maintenance" in res.status
    # the same pass also shows in system.access.audit: both are explained, and the record is read once
    runner.writes, runner.log = _pass(g, at), []
    res = platform_audit.check(g, now=at + timedelta(hours=20))
    assert not res.findings and not res.notices
    assert "3 writes and 2 commits matched Databricks' own table maintenance" in res.status
    assert sum(platform_audit.MAINTENANCE_LOG in sql for sql in runner.log) == 1
    # without the record each commit is what it was before: an unknown writer
    runner.ran = []
    res = platform_audit.check(g, now=at + timedelta(hours=40))
    assert _subjects(res) == ["gaia_audit_log@v5", "gaia_audit_log@v6"]
    commit = next(f for f in res.findings if f.subject == "gaia_audit_log@v5")
    assert "gaia_audit_log version 5 (VACUUM START) was written by " + PO in commit.detail
    assert (
        "isn't one of Gaia's principals, and Databricks' record of its own table maintenance lists none on "
        "that table then. If that's expected, add them to audit.known_principals." in commit.detail
    )


def test_a_commit_the_record_doesnt_list_yet_waits_in_the_same_notice(g) -> None:
    """One pass of maintenance leaves entries in system.access.audit and commits in the table's history. Until
    the record has had time to arrive, both wait in one notice for the principal; after that, what the record
    still doesn't list is a finding."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    _histories(g, {"gaia_audit_log": _vacuum(at), "gaia_roles": _vacuum(at)})
    runner = Tables([*_pass(g, at), *_pass(g, at, "gaia_roles")], [])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=6))
    assert not res.findings
    (notice,) = res.notices
    assert (notice.kind, notice.subject) == ("platform_writer_pending", PO)
    assert f"{PO} wrote to 2 of Gaia's tables 6 times between" in notice.detail
    assert "(gaia_audit_log, gaia_roles) and isn't one of Gaia's principals. " in notice.detail
    assert (
        "The tables' own histories show 4 commits by them over that time (VACUUM START, VACUUM END). "
        in notice.detail
    )
    assert "doesn't list them yet" in notice.detail and "36 hours" in notice.detail
    # the record came in for one table and never for the other
    runner.ran = [_ran(g, at, "VACUUM")]
    late = platform_audit.check(g, now=at + timedelta(hours=37))
    assert not late.notices
    assert _subjects(late) == ["gaia_roles@v5", "gaia_roles@v6"]
    assert {f.table for f in late.findings if f.kind == "platform_unknown_writer"} == {
        _target(g, "gaia_roles")
    }
    assert len(late.findings) == 5


def test_commits_wait_even_when_the_audit_log_shows_nothing(g) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    g.extras["runner"] = Tables([], [])
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert not res.findings
    (notice,) = res.notices
    assert (notice.kind, notice.subject) == ("platform_writer_pending", PO)
    assert (
        f"{PO} left 2 commits (VACUUM START, VACUUM END) in the history of {_target(g)} between "
        f"{at:%Y-%m-%d %H:%M:%S} UTC and" in notice.detail
    )
    assert "and isn't one of Gaia's principals. These are the kind of writes" in notice.detail
    # one commit reads as one, and several tables are counted and named
    _histories(
        g, {"gaia_audit_log": [{"version": 9, "userName": PO, "timestamp": at, "operation": "OPTIMIZE"}]}
    )
    (notice,) = platform_audit.check(g, now=at + timedelta(hours=1)).notices
    assert (
        f"{PO} left a commit (OPTIMIZE) in the history of {_target(g)} at {at:%Y-%m-%d %H:%M:%S} UTC and isn't"
        in notice.detail
    )
    assert "doesn't list it yet" in notice.detail
    _histories(g, {"gaia_audit_log": _vacuum(at), "gaia_roles": _vacuum(at)})
    (notice,) = platform_audit.check(g, now=at + timedelta(hours=1)).notices
    assert (
        "left 4 commits (VACUUM START, VACUUM END) in the histories of 2 of Gaia's tables between"
        in notice.detail
    )
    assert "(gaia_audit_log, gaia_roles) and isn't one of Gaia's principals" in notice.detail
    # and when system.access.audit can't be read at all, the commits are still judged with the record: losing
    # that access is the one finding (D-117), and the commits wait as they would have
    g.extras["runner"] = Runner([("system.access.audit", RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] nope"))])
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert _kinds(res) == ["platform_check_unavailable"] and "writes skipped" in res.status
    assert [n.kind for n in res.notices] == ["platform_writer_pending"]


def test_only_the_operation_that_writes_a_commit_explains_it(g) -> None:
    """An ANALYZE is what Databricks lists most often, and it writes no commit. It explains what a pass leaves
    in system.access.audit, but not a vacuum in the table's history: only a vacuum Databricks lists does."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    late = at + timedelta(hours=40)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    runner = Tables([], [])
    g.extras["runner"] = runner
    for ran in (
        [_ran(g, at, "ANALYZE")],  # writes no vacuum
        [_ran(g, at, "COMPACTION"), _ran(g, at, "CLUSTERING")],  # write an OPTIMIZE
        [_ran(g, at, "DELETE"), _ran(g, at, "PURGE")],  # these remove rows
        [_ran(g, at, "VACUUM", table="gaia_roles")],  # another table
        [_ran(g, at - timedelta(minutes=5), "VACUUM"), _ran(g, at + timedelta(minutes=5), "VACUUM")],  # another time
    ):  # fmt: skip
        runner.ran = ran
        assert _subjects(platform_audit.check(g, now=late)) == ["gaia_audit_log@v5", "gaia_audit_log@v6"], ran
    runner.ran = [_ran(g, at, "VACUUM")]
    assert not platform_audit.check(g, now=late).findings
    # half a minute either side still counts, as for system.access.audit; more doesn't
    runner.ran = [_ran(g, at - timedelta(seconds=25), "VACUUM")]
    assert not platform_audit.check(g, now=late).findings
    runner.ran = [_ran(g, at + timedelta(seconds=25), "VACUUM")]
    assert not platform_audit.check(g, now=late).findings
    runner.ran = [_ran(g, at - timedelta(seconds=90), "VACUUM")]
    assert len(platform_audit.check(g, now=late).findings) == 2
    # an OPTIMIZE is written by a compaction or a clustering, and by nothing else
    _histories(
        g, {"gaia_audit_log": [{"version": 9, "userName": PO, "timestamp": at, "operation": "OPTIMIZE"}]}
    )
    for kind in ("COMPACTION", "CLUSTERING"):
        runner.ran = [_ran(g, at, kind)]
        assert not platform_audit.check(g, now=late).findings, kind
    for kind in ("VACUUM", "ANALYZE", "AUTO_CLUSTERING_COLUMN_SELECTION", "DATA_SKIPPING_COLUMN_SELECTION"):
        runner.ran = [_ran(g, at, kind)]
        assert _subjects(platform_audit.check(g, now=late)) == ["gaia_audit_log@v9"], kind


def test_a_person_or_a_change_to_rows_is_never_maintenance_in_a_history(g) -> None:
    """Inside a vacuum Databricks lists: a person's vacuum, and a change to rows by anyone, are findings at
    once, as they were."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    rows = [
        {"version": 4, "userName": PO, "timestamp": at, "operation": "DELETE"},
        {"version": 5, "userName": "mallory@x", "timestamp": at, "operation": "VACUUM START"},
        {"version": 6, "userName": PO, "timestamp": at, "operation": "WRITE"},
        {"version": 7, "userName": PO, "timestamp": at, "operation": "RESTORE"},
        {"version": 8, "userName": PO, "timestamp": at, "operation": "VACUUM"},  # no such commit: not excused
    ]
    _histories(g, {"gaia_audit_log": rows})
    runner = Tables([], [_ran(g, at, "VACUUM")])
    g.extras["runner"] = runner
    res = platform_audit.check(g, now=at + timedelta(hours=1))  # young: nothing waits either
    assert _subjects(res) == [f"gaia_audit_log@v{v}" for v in (4, 5, 6, 7, 8)] and not res.notices
    assert not runner.asked_the_record  # nothing here is the kind of commit maintenance leaves
    assert all("If that's an admin who may write here" in f.detail for f in res.findings)
    # beside a vacuum that is Databricks' own, they are still reported
    _histories(g, {"gaia_audit_log": [*rows, *_vacuum(at, version=9)]})
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert _subjects(res) == [f"gaia_audit_log@v{v}" for v in (4, 5, 6, 7, 8)] and not res.notices
    assert "2 commits matched Databricks' own table maintenance" in res.status
    # and one of Gaia's own principals is never asked about
    g.cfg.audit.known_principals = [PO]
    runner.log = []
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert not res.findings and not res.notices and not runner.asked_the_record


def test_without_the_record_every_such_commit_stays_a_finding(g) -> None:
    """Gaia's job may not be allowed to read the record. Then nothing is explained and nothing waits."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    g.extras["runner"] = Tables(_pass(g, at), RuntimeError("[INSUFFICIENT_PERMISSIONS] no SELECT on it"))
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert _kinds(res) == ["platform_unknown_writer"] * 3 + ["unknown_writer"] * 2 and not res.notices
    assert res.status.count("maintenance record not readable (INSUFFICIENT_PERMISSIONS)") == 1
    for f in res.findings:
        assert platform_audit.MAINTENANCE_LOG in f.detail and "Let Gaia's job read that table" in f.detail
    # with no SQL runner at all there is no record to ask either
    del g.extras["runner"]
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert _subjects(res) == ["gaia_audit_log@v5", "gaia_audit_log@v6"] and not res.notices
    assert "Gaia couldn't tell" in res.findings[0].detail


def test_a_commit_no_later_check_would_read_is_judged_now(g) -> None:
    """As for a write: with a lookback of a day, a commit from the oldest day this check reads is gone
    tomorrow, so it doesn't wait."""
    _baseline(g)
    at = (items.now() + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    g.extras["runner"] = Tables([], [])
    last_look = at + timedelta(hours=30)  # 30 hours old: young enough to wait, if anyone looked again
    res = platform_audit.check(g, now=last_look)  # 90 days back: tomorrow reads it too
    assert not res.findings and len(res.notices) == 1
    g.cfg.audit.platform_lookback_days = 1
    res = platform_audit.check(g, now=last_look)
    assert _subjects(res) == ["gaia_audit_log@v5", "gaia_audit_log@v6"] and not res.notices
    # the evening of the commit, tomorrow's check still reads that day: it waits
    res = platform_audit.check(g, now=at + timedelta(hours=6))
    assert not res.findings and len(res.notices) == 1


def test_a_maintenance_commit_from_before_the_days_the_check_reads_is_left_alone(g) -> None:
    """The record is read as far back as the check looks. A vacuum it explained must not turn into a problem
    the night it leaves that span, so such a commit is judged on the days the check reads and not after. A
    change to rows by the same principal is reported for as long as the history keeps it."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    delete = {"version": 4, "userName": PO, "timestamp": at, "operation": "DELETE"}
    _histories(g, {"gaia_audit_log": [delete, *_vacuum(at)]})
    runner = Tables([], [_ran(g, at, "VACUUM")])
    g.extras["runner"] = runner
    days = g.cfg.audit.platform_lookback_days
    for age, unlisted in ((days - 1, 3), (days + 1, 1)):  # judged each night while the check reads that day
        runner.ran = [_ran(g, at, "VACUUM")]
        res = platform_audit.check(g, now=at + timedelta(days=age))
        assert _subjects(res) == ["gaia_audit_log@v4"] and not res.notices, age
        runner.ran = []  # one Databricks never listed is a finding until then, and not after
        assert len(platform_audit.check(g, now=at + timedelta(days=age)).findings) == unlisted, age
    assert "matched" not in platform_audit.check(g, now=at + timedelta(days=days + 1)).status


def test_a_commit_keeps_the_finding_id_it_had(g) -> None:
    """An admin may have accepted such a finding before this check learned to ask the record: it stays
    accepted, because the id is made of the same parts."""
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    g.extras["runner"] = Tables([], [])
    res = platform_audit.check(g, now=at + timedelta(hours=40))
    assert len(res.findings) == 2
    for f in res.findings:
        assert (f.kind, f.table) == ("unknown_writer", "gaia_audit_log")
        parts = "|".join(("unknown_writer", "gaia_audit_log", f.subject, PO))
        assert f.finding_id == hashlib.sha256(parts.encode()).hexdigest()[:16]


def test_a_fault_in_judging_commits_loses_none_of_them(g, monkeypatch) -> None:
    _baseline(g)
    at = items.now() + timedelta(hours=1)
    _histories(g, {"gaia_audit_log": _vacuum(at)})
    g.extras["runner"] = Tables(_pass(g, at), [_ran(g, at, "VACUUM")])

    def broken(commits: Any, record: Any, since: Any, now: Any, held: Any) -> Any:
        held.setdefault(PO, {}).setdefault(_target(g), []).append(("x", "VACUUM START"))
        raise KeyError("op")

    monkeypatch.setattr(platform_audit, "_commits", broken)
    res = platform_audit.check(g, now=at + timedelta(hours=1))
    assert _subjects(res) == ["gaia_audit_log@v5", "gaia_audit_log@v6"] and not res.notices
    assert "3 writes matched Databricks' own table maintenance" in res.status  # the other part still ran


def test_the_nightly_job_passes_after_databricks_vacuums_every_table(g) -> None:
    """What the live workspace showed the first night Databricks vacuumed Gaia's tables: on every table, the
    pass in system.access.audit and two commits in the table's history, and nothing in Databricks' record yet."""
    _baseline(g)
    at = items.now() + timedelta(minutes=1)
    tables = [t for t in platform_audit.WATCHED_TABLES if g.store.table_exists(t)]
    assert len(tables) > 5
    writes: list[dict[str, Any]] = []
    histories: dict[str, list[dict[str, Any]]] = {}
    for i, t in enumerate(tables):
        began = at + timedelta(seconds=8 * i)
        writes += _pass(g, began, t)
        histories[t] = _vacuum(began + timedelta(seconds=1), version=100 + i)
    _histories(g, histories)
    g.extras["runner"] = Tables(writes, [])
    out = job_audit_verify(g, seal=False)  # on main this raised AuditVerifyFailed, with two problems a table
    assert [n["kind"] for n in out["notices"]] == ["platform_writer_pending"]
    row = max(g.store.select("gaia_audit_log", {"entity_id": "verify"}), key=lambda r: r["event_at"])
    assert row["action"] == "verify_passed"
    after = items.loads(row["after_json"], {})
    assert not after["findings"]
    (notice,) = after["notices"]
    assert f"wrote to {len(tables)} of Gaia's tables {3 * len(tables)} times between" in notice["detail"]
    assert (
        f"show {2 * len(tables)} commits by them over that time (VACUUM START, VACUUM END)"
        in notice["detail"]
    )
