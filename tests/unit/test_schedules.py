"""Job schedules saved in the app and applied by the job principal (D-155)."""

from __future__ import annotations

import pytest

from gaia.domain.config import JobSchedule
from gaia.jobs.core import job_schedules, job_setup, job_teardown, run_job
from gaia.services import items, schedules

DQ = {"job_id": 7, "cron": "0 0 6 * * ?", "timezone": "UTC", "every_minutes": None, "paused": False}
PUB = {"job_id": 8, "cron": None, "timezone": None, "every_minutes": 15, "paused": False}


@pytest.fixture()
def g(gaia_local):
    gaia_local.runtime.schedules = {"gaia-dq-run": dict(DQ), "gaia-core-publish": dict(PUB)}
    job_setup(gaia_local, "core")
    return gaia_local


def test_quartz_helpers() -> None:
    assert schedules.daily(5, 30) == "0 30 5 * * ?"
    assert schedules.weekly("monday", 6, 0) == "0 0 6 ? * MON"
    assert schedules.describe("0 30 5 * * ?") == {"kind": "daily", "hh": 5, "mm": 30, "day": "MON"}
    assert schedules.describe("0 0 6 ? * TUE")["kind"] == "weekly"
    assert schedules.describe("0 0/5 * * * ?")["kind"] == "custom"
    assert schedules.plain({"cron": "0 30 5 * * ?", "timezone": "UTC"}) == "daily at 05:30 UTC"
    assert schedules.plain({"every_minutes": 15, "paused": True}) == "every 15 minutes · paused"
    with pytest.raises(ValueError):
        JobSchedule(cron="every day")


def test_core_setup_pauses_jobs_of_modules_that_are_off(g) -> None:
    assert g.runtime.schedules["gaia-dq-run"]["paused"] is True  # quality isn't installed
    assert g.runtime.schedules["gaia-core-publish"]["paused"] is False
    rows = g.store.select("gaia_audit_log", {"action": "platform:job_schedule", "entity_id": "gaia-dq-run"})
    assert {r["outcome"] for r in rows} == {"attempt", "done"}


def test_module_setup_unpauses_and_saved_schedules_apply(g) -> None:
    job_setup(g, "quality")
    assert g.runtime.schedules["gaia-dq-run"]["paused"] is False
    g.cfg = g.cfg.model_copy(
        update={"schedules": {"gaia-dq-run": JobSchedule(cron="0 15 7 * * ?", timezone="Europe/London")}}
    )
    job_schedules(g)
    dq = g.runtime.schedules["gaia-dq-run"]
    assert (dq["cron"], dq["timezone"], dq["paused"]) == ("0 15 7 * * ?", "Europe/London", False)
    assert schedules.drift(g) == []


def test_a_refused_change_is_recorded_and_never_raises(g) -> None:
    g.runtime.schedules["gaia-dq-run"]["paused"] = False  # deployed again, unpaused
    g.runtime.schedule_error = PermissionError("no CAN_MANAGE on job 7")
    out = schedules.apply(g)
    assert out["gaia-dq-run"].startswith("failed")
    failed = g.store.select("gaia_audit_log", {"action": "platform:job_schedule", "outcome": "failed"})
    assert failed and failed[0]["entity_id"] == "gaia-dq-run"
    assert schedules.drift(g)[0]["job"] == "gaia-dq-run"
    assert out["gaia-core-discover"] == "not deployed"


def test_teardown_pauses_and_later_runs_are_recorded_skips(g) -> None:
    job_setup(g, "quality")
    assert g.runtime.schedules["gaia-dq-run"]["paused"] is False
    job_teardown(g, "quality")
    assert g.runtime.schedules["gaia-dq-run"]["paused"] is True
    assert "quality" not in items.installed_modules(g.store)
    called: list[str] = []
    run_job(g, "quality", "gaia-dq-run", lambda rid: called.append(rid))
    assert not called
    run = g.store.select("gaia_runs", {"job": "gaia-dq-run"}, order_by="started_at DESC", limit=1)[0]
    assert run["status"] == "succeeded" and "isn't installed" in str(run.get("stats_json"))


def test_failure_emails_go_on_every_job(g) -> None:
    from gaia.domain.config import NotificationsConfig

    g.cfg = g.cfg.model_copy(
        update={"notifications": NotificationsConfig(failure_emails=["ops@acme.example"])}
    )
    schedules.apply(g)
    assert g.runtime.schedules["gaia-core-publish"]["failure_emails"] == ["ops@acme.example"]


def test_setup_keeps_a_deployed_pause_without_a_saved_schedule(gaia_local) -> None:
    # dev-mode deploys come paused; an operator's pause stays too
    gaia_local.runtime.schedules = {"gaia-core-discover": {**DQ, "job_id": 9, "paused": True}}
    job_setup(gaia_local, "core")
    assert gaia_local.runtime.schedules["gaia-core-discover"]["paused"] is True
    assert not gaia_local.store.select(
        "gaia_audit_log", {"action": "platform:job_schedule", "entity_id": "gaia-core-discover"}
    )
    assert schedules.drift(gaia_local) == []


def test_a_deployed_pause_of_a_module_job_stays_when_the_module_turns_on(gaia_local) -> None:
    gaia_local.runtime.schedules = {"gaia-dq-run": {**DQ, "paused": True}}
    job_setup(gaia_local, "core")
    job_setup(gaia_local, "quality")
    assert gaia_local.runtime.schedules["gaia-dq-run"]["paused"] is True  # GAIA didn't pause it


def test_pipeline_jobs_with_pipelines_off(g) -> None:
    from gaia.jobs.pipelines import job_drift, job_harvest

    assert job_harvest(g) == {"skipped": "pipelines isn't installed"}
    assert job_drift(g) == {"skipped": "pipelines isn't installed"}
    runs = g.store.select("gaia_runs", {"module": "pipelines"})
    assert {r["status"] for r in runs} == {"succeeded"} and len(runs) == 2


def test_pipeline_guards_still_run_after_pipelines_is_turned_off(g, monkeypatch) -> None:
    from gaia.jobs import pipelines as jp
    from gaia.services.pipelines import precheck as pc

    job_setup(g, "mapping")
    job_setup(g, "pipelines")
    job_teardown(g, "pipelines")
    assert "pipelines" not in items.installed_modules(g.store)
    called: list[str] = []

    class Blocked:
        ok = False
        blocked = ("src.orders.amount",)

    def fake(_g, pipeline):
        called.append(pipeline)
        return Blocked()

    monkeypatch.setattr(pc, "precheck", fake)
    with pytest.raises(SystemExit):
        jp.job_precheck(g, pipeline="p1")
    assert called == ["p1"]
