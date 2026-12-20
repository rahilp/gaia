"""Run lineage (D-112): who started a run, with what, tied by correlation id to the click that started it."""

from __future__ import annotations

import argparse
import json
import re
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia

from gaia.domain import Actor
from gaia.jobs import core as jobs
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    job_setup(gg, "quality")
    return gg


def test_correlation_app_click_to_job_rows(g, monkeypatch) -> None:
    import conftest
    from gaia.ui.model import AppModel

    admin = AppModel(g, Actor(name=g.admin_principal()))
    admin.module_action("quality", "uninstall", confirm="quality")
    sent = g.runtime.lineage[-1]
    c, who = sent["correlation_id"], sent["requested_by"]
    assert who == admin.actor.name and g.runtime.triggered[-1] == (
        "gaia-quality-teardown",
        {"purge": "false"},
    )
    (click,) = g.store.select("gaia_audit_log", {"action": "uninstall", "entity_type": "module"})
    assert click["correlation_id"] == c and click["channel"] == "app"

    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: g)
    args = ["--config", str(conftest.DEMO_CONFIG), "--module", "quality", "--purge-flag", "false"]
    jobs.teardown_main([*args, "--correlation-id", c, "--requested-by", who, "--platform-run-id", "777"])
    (run,) = g.store.select("gaia_runs", {"job": "gaia-quality-teardown"})
    assert run["correlation_id"] == c and run["requested_by"] == who and run["platform_run_id"] == "777"
    assert run["channel"] == "job"
    params = json.loads(run["parameters_json"])
    assert params["module"] == "quality" and "config" not in params
    assert re.fullmatch(r"[0-9a-f]{64}", run["config_hash"])
    job_rows = g.store.select("gaia_audit_log", {"run_id": run["run_id"]})
    assert job_rows and {r["correlation_id"] for r in job_rows} == {c}
    assert {r["channel"] for r in job_rows} == {"job"}
    events = g.store.select("gaia_run_events", {"run_id": run["run_id"]})
    assert {e["correlation_id"] for e in events} == {c} and {e["platform_run_id"] for e in events} == {"777"}
    # every row the click caused, by one id
    assert len(g.store.select("gaia_audit_log", {"correlation_id": c})) == 1 + len(job_rows)


def _workspace(fail_first: str | None = None) -> Any:
    calls: list[dict[str, Any]] = []

    def run_now(job_id: int, job_parameters: dict[str, str] | None = None) -> Any:
        calls.append(dict(job_parameters or {}))
        if fail_first and len(calls) == 1:
            raise RuntimeError(fail_first)
        return SimpleNamespace(run_id=42)

    jobs_api = SimpleNamespace(list=lambda name=None: [SimpleNamespace(job_id=5)], run_now=run_now)
    return SimpleNamespace(jobs=jobs_api, calls=calls)


def test_databricks_trigger_passes_lineage_and_falls_back() -> None:
    from gaia.adapters.databricks.runtime import DatabricksRuntime
    from gaia.domain import audit_context as ac

    w = _workspace()
    with ac.bind(channel="app", principal="u@x", correlation_id="C1"):
        assert DatabricksRuntime(w).trigger_job("gaia-dq-draft", {"asset": "a.b.c"}) == "42"
    assert w.calls == [{"requested_by": "u@x", "correlation_id": "C1", "asset": "a.b.c"}]

    w = _workspace("Job parameter correlation_id is not defined")
    with ac.bind(channel="app", principal="u@x", correlation_id="C1"):
        assert DatabricksRuntime(w).trigger_job("gaia-dq-draft", {"asset": "a.b.c"}) == "42"
    assert w.calls[1] == {"asset": "a.b.c"}

    w = _workspace("some other failure")
    with pytest.raises(RuntimeError), ac.bind(channel="app", principal="u@x", correlation_id="C1"):
        DatabricksRuntime(w).trigger_job("gaia-dq-draft")


def test_config_fingerprint_changes_with_settings(g) -> None:
    from gaia.services import settings as settings_svc

    first = jobs.config_fingerprint(g)
    assert jobs.config_fingerprint(g) == first
    settings_svc.save(g.store, g.cfg, "review", {"bulk_approve_min_confidence": 0.95}, "a@x")
    assert jobs.config_fingerprint(g)[0] != first[0]
    assert json.loads(jobs.config_fingerprint(g)[1])["review"] == 1


def test_parameters_exclude_secrets_and_values() -> None:
    ns = argparse.Namespace(
        config="/secret/path.yaml",
        chat_endpoint="endpoint-a",
        embed_endpoint="endpoint-b",
        reason="client asked",
        requested_by="u@x",
        module="quality",
        asset="a.b.c",
        force=False,
        force_flag="false",
        purge_flag="true",
    )
    assert jobs.job_parameters(ns) == {"module": "quality", "asset": "a.b.c", "purge_flag": "true"}


def _running(store: Any, rid: str, job: str, platform: str | None = None, hours: float = 0) -> None:
    row = {
        "run_id": rid,
        "module": "core",
        "job": job,
        "status": "running",
        "started_at": items.now() - timedelta(hours=hours),
        "platform_run_id": platform,
    }
    store.insert("gaia_runs", [row])


def test_cancel_marks_one_run_only(g) -> None:
    from gaia.ui.model import AppModel

    eng = AppModel(g, Actor(name="eng@x", groups=[ENGINEER_GROUP]))
    _running(g.store, "p1", "gaia-core-profile", hours=2)
    _running(g.store, "p2", "gaia-core-profile", hours=1)
    eng.cancel_job("gaia-core-profile", run_id="p1")
    status = {r["run_id"]: r["status"] for r in g.store.select("gaia_runs")}
    assert status["p1"] == "cancelled" and status["p2"] == "running"
    assert [e["status"] for e in g.store.select("gaia_run_events", {"run_id": "p1"})] == ["cancelled"]
    assert not g.store.select("gaia_run_events", {"run_id": "p2"})

    _running(g.store, "a", "gaia-core-discover", platform="11")
    _running(g.store, "b", "gaia-core-profile", platform="11")
    _running(g.store, "c", "gaia-core-profile", platform="12")
    assert eng.cancel_job("gaia-core-profile", run_id="b") == 1
    assert g.runtime.cancelled_runs == ["11"]
    status = {r["run_id"]: r["status"] for r in g.store.select("gaia_runs")}
    assert status["a"] == status["b"] == "cancelled" and status["c"] == "running"
    (row,) = [r for r in g.store.select("gaia_audit_log", {"action": "cancel"}) if "11" in r["after_json"]]
    assert json.loads(row["after_json"])["platform_run_id"] == "11"


def test_stuck_run_is_a_notice(g) -> None:
    _running(g.store, "old", "gaia-core-profile", hours=30)
    res = audit_chain.verify(g.store, lag=timedelta(hours=6), run_timeout=timedelta(hours=24))
    assert res.ok and [n.kind for n in res.notices] == ["run_stuck"]
    out = jobs.job_audit_verify(g, seal=False)
    assert out["notices"][0]["kind"] == "run_stuck"
    (rec,) = g.store.select("gaia_audit_log", {"entity_id": "verify"})
    after = json.loads(rec["after_json"])
    assert (
        after["notices"][0]["kind"] == "run_stuck"
        and after["checks"]["platform"] == "skipped: not Databricks"
    )


def test_existing_trigger_assertions_unchanged(g) -> None:
    from gaia.ui.model import AppModel

    eng = AppModel(g, Actor(name="eng@x", groups=[ENGINEER_GROUP]))
    eng.start_job("gaia-core-discover")
    assert g.runtime.triggered[-1] == ("gaia-core-discover", None)
    assert set(g.runtime.lineage[-1]) == {"requested_by", "correlation_id"}
