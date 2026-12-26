"""D-202: every page says whether its job is queued or running, and can't start it twice."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.job_state import AlreadyGoing
from gaia.ui.model import AppModel

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
VIEWER = Actor(name="someone@crunchyfit.example")


def _run(job: str, state: str, run_id: str = "901", **params: str) -> dict[str, Any]:
    return {
        "job_id": None,
        "name": job,
        "run_id": run_id,
        "state": state,
        "params": params,
        "started_at": datetime.now(UTC),
        "scheduled": False,
    }


@pytest.fixture()
def g(cfg, demo_data, tmp_path, monkeypatch):
    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo_data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    yield g
    screens._gaia.clear()


def test_a_second_start_is_refused_and_a_decision_waits_its_turn(g) -> None:
    m = AppModel(g, ENGINEER)
    g.runtime.active = [_run("gaia-dq-draft", "queued")]
    before = len(g.runtime.triggered)
    with pytest.raises(AlreadyGoing, match="already queued"):
        m.start_job("gaia-dq-draft")
    g.runtime.active = [_run("gaia-dq-draft", "running")]
    with pytest.raises(AlreadyGoing, match="already running"):
        m.start_job("gaia-dq-draft")
    assert len(g.runtime.triggered) == before
    g.runtime.active = [_run("gaia-core-publish", "queued", "55")]
    assert m.start_job("gaia-core-publish", again=True) == "55"  # it hasn't started, so it will see it
    g.runtime.active = [_run("gaia-core-publish", "running", "55")]
    assert m.start_job("gaia-core-publish", again=True) != "55"  # it may have missed it
    assert len(g.runtime.triggered) == before + 1


def test_only_a_run_that_still_waits_leaves_the_queue(g) -> None:
    m = AppModel(g, ENGINEER)
    g.runtime.active = [_run("gaia-dq-draft", "running", "7")]
    assert not m.cancel_queued("gaia-dq-draft", "7")
    assert "7" not in g.runtime.cancelled_runs
    g.runtime.active = [_run("gaia-dq-draft", "queued", "7")]
    assert m.cancel_queued("gaia-dq-draft", "7")
    assert "7" in g.runtime.cancelled_runs
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).cancel_queued("gaia-dq-draft", "7")


def _screen(name: str) -> None:
    from gaia.ui import screens

    screens.SCREEN_FNS[name]()


def _page(name: str) -> Any:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=(name,), default_timeout=180)
    at.session_state["act_as"] = "gaia-admin@insightglobal.example"
    at.run()
    assert not at.exception, at.exception
    return at


def test_the_jobs_page_shows_each_job_and_turns_a_busy_one_off(g) -> None:
    from gaia.ui import screens

    app = screens._gaia()
    app.runtime.active = [_run("gaia-dq-draft", "queued", requested_by="ann@crunchyfit.example")]
    at = _page("Run")
    said = " ".join(x.value for x in at.markdown)
    assert "Queued and running now" in said and "started by ann@crunchyfit.example" in said
    assert "By itself" in said and "When a table is newly described" in said
    off = {b.key: b.disabled for b in at.button if str(b.key).startswith("run_")}
    assert off["run_gaia-dq-draft"] and not off["run_gaia-dq-run"]
    assert any(str(b.key) == "cancel_901" for b in at.button)


def test_the_quality_page_turns_its_own_button_off(g) -> None:
    from gaia.ui import screens

    app = screens._gaia()
    app.runtime.active = [_run("gaia-dq-draft", "running")]
    at = _page("Quality")
    said = " ".join(x.value for x in at.markdown)
    # the platform has the run, and Gaia's own work in it hasn't begun
    assert "waiting for a free place" in said and "You can leave this page" in said
    own = {"run_id": "r901", "job": "gaia-dq-draft", "status": "running", "started_at": datetime.now(UTC)}
    app.store.insert("gaia_runs", [own | {"platform_run_id": "901"}])
    at = _page("Quality")
    said = " ".join(x.value for x in at.markdown)
    assert "already running" in said and "You can leave this page" in said
