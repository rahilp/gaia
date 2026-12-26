"""D-202: where a job stands, and that nobody starts one twice."""

from __future__ import annotations

import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from gaia.services import items, job_state, schedules
from gaia.services.job_state import DONE, FAILED, NEVER, QUEUED, RUNNING

NOW = datetime(2026, 12, 23, 11, 0, tzinfo=UTC)


class Runtime:
    def __init__(self) -> None:
        self.active: list[dict[str, Any]] | None = []
        self.status: dict[str, dict[str, Any]] = {}

    def active_runs(self) -> list[dict[str, Any]] | None:
        return self.active

    def run_status(self, run_id: str) -> dict[str, Any]:
        return self.status.get(run_id, {})


@pytest.fixture()
def g(store):
    cfg = SimpleNamespace(audit=SimpleNamespace(run_timeout_hours=24))
    return SimpleNamespace(runtime=Runtime(), store=store, extras={}, cfg=cfg)


def run(job: str, state: str = "running", run_id: str = "1", **params: str) -> dict[str, Any]:
    return {
        "job_id": None,
        "name": job,
        "run_id": run_id,
        "state": state,
        "params": params,
        "started_at": NOW,
        "scheduled": False,
    }


def record(g: Any, job: str, status: str, at: datetime, rid: str = "r1", pid: str = "") -> None:
    g.store.insert(
        "gaia_runs",
        [
            {
                "run_id": rid,
                "job": job,
                "module": "core",
                "status": status,
                "started_at": at,
                "ended_at": None if status == "running" else at,
                "platform_run_id": pid,
            }
        ],
    )


def test_never_queued_running_then_how_it_ended(g) -> None:
    job = "gaia-dq-run"
    assert job_state.state(g, job, fresh=True).state == NEVER
    record(g, job, "succeeded", items.now() - timedelta(hours=1))
    assert job_state.state(g, job, fresh=True).state == DONE
    g.runtime.active = [run(job, "queued", requested_by="a@x.example")]
    s = job_state.state(g, job, fresh=True)
    assert (s.state, s.busy, s.by) == (QUEUED, True, "a@x.example")
    g.runtime.active = [run(job, "queued", "2"), run(job, "running", "1")]
    assert job_state.state(g, job, fresh=True).run_id == "1"  # the one that runs, not the one behind it


def test_a_start_shows_at_once_and_until_gaia_has_its_own_record(g) -> None:
    job = "gaia-dq-run"
    record(g, job, "succeeded", items.now() - timedelta(hours=1))
    job_state.note_start(g, job, "77", None, "a@x.example")
    assert job_state.state(g, job).state == QUEUED  # not the old run
    g.runtime.status["77"] = {"state": "failed", "detail": "no cluster"}
    s = job_state.state(g, job, fresh=True)
    assert (s.state, s.detail) == (FAILED, "no cluster")
    record(g, job, "running", items.now(), rid="r2")
    assert job_state.state(g, job, fresh=True).state == RUNNING


def test_a_start_nobody_ever_saw_is_a_failed_one(g) -> None:
    job = "gaia-dq-run"
    job_state.note_start(g, job, "78", None, "a@x.example")
    assert job_state.state(g, job).state == QUEUED
    job_state.board(g).asked[-1].at -= job_state.ASKED_FOR + timedelta(minutes=1)
    s = job_state.state(g, job, fresh=True)
    assert s.state == FAILED and "never started" in s.detail


def test_one_project_doesnt_get_in_the_way_of_another(g) -> None:
    job = "gaia-map-propose"
    g.runtime.active = [run(job, project="a")]
    assert job_state.state(g, job, {"project": "a"}, fresh=True).busy
    assert not job_state.state(g, job, {"project": "b"}).busy
    assert job_state.state(g, job).busy  # asked for all of them


def test_a_job_that_runs_as_part_of_another(g) -> None:
    g.runtime.active = [run("gaia-core-discover")]
    assert job_state.state(g, "gaia-core-infer-meanings", fresh=True).through == "gaia-core-discover"


def test_other_peoples_jobs_dont_count(g) -> None:
    g.runtime.active = [run("nightly-load")]
    assert job_state.active(g, fresh=True) == []


def test_waiting_pages_dont_read_the_warehouse(g, monkeypatch) -> None:
    g.runtime.active = [run("gaia-dq-run")]
    monkeypatch.setattr(g.store, "select", lambda *a, **k: pytest.fail("read the warehouse"))
    before = job_state.signature(g, {"gaia-dq-run": None})
    g.runtime.active = []
    job_state.forget(g)
    assert job_state.signature(g, {"gaia-dq-run": None}) != before


def test_a_page_that_waits_hears_of_the_end_from_gaias_own_record(g, monkeypatch) -> None:
    """Seen live: Databricks listed a finished run for 64 seconds more, and the page said "Being applied" so long."""
    job = "gaia-gov-apply"
    reads: list[int] = []
    select = g.store.select
    monkeypatch.setattr(g.store, "select", lambda *a, **k: (reads.append(1), select(*a, **k))[1])
    going = {**run(job, run_id="90"), "started_at": items.now()}
    g.runtime.active = [going]
    before = job_state.signature(g, {job: None})
    assert before == job_state.signature(g, {job: None}) == ((job, RUNNING, "90"),)
    assert len(reads) == 1  # not at every look
    record(g, job, "succeeded", items.now(), pid="90")
    job_state.board(g).looked.clear()  # ten seconds later
    assert job_state.signature(g, {job: None}) == ((job, "", ""),)
    assert job_state.signature(g, {job: None}) == ((job, "", ""),) and len(reads) == 2
    # one that waits behind it still counts, and a long run lets the warehouse sleep
    g.runtime.active = [going, run(job, "queued", "91")]
    job_state.forget(g)
    assert job_state.signature(g, {job: None}) == ((job, QUEUED, "91"),)
    g.runtime.active = [run(job, run_id="92")]
    job_state.forget(g)
    assert job_state.signature(g, {job: None}) == ((job, RUNNING, "92"),) and len(reads) == 2


def test_a_module_is_on_once_its_setup_has_ended(g) -> None:
    """Seen live: "Being turned on now" for minutes after KPIs was on again."""
    from gaia.domain.enums import ActorType
    from gaia.services import module_setup

    items.audit(
        g.store,
        actor="ann@x.example",
        actor_type=ActorType.USER,
        entity_type="module",
        entity_id="semantics",
        action="install",
        after={"job": "gaia-semantics-setup", "run_id": "93"},
    )
    g.runtime.status["93"] = {"state": "running"}
    assert (module_setup.last_action(g, "semantics") or {})["state"] == "running"
    record(g, "gaia-semantics-setup", "succeeded", items.now(), pid="93")
    job_state.board(g).looked.clear()
    assert (module_setup.last_action(g, "semantics") or {})["state"] == "done"


def test_many_at_once_match_one_by_one(g) -> None:
    record(g, "gaia-dq-run", "succeeded", items.now() - timedelta(hours=2), "r1")
    record(g, "gaia-core-publish", "failed", items.now() - timedelta(hours=1), "r2")
    jobs = ["gaia-dq-run", "gaia-core-publish", "gaia-dq-draft"]
    assert job_state.states(g, jobs) == {j: job_state.state(g, j) for j in jobs}


def test_a_run_covers_what_it_was_asked_for() -> None:
    assert job_state.covers({}, {"asset": "a"})
    assert job_state.covers({"asset": "a"}, {"asset": "a"})
    assert not job_state.covers({"asset": "a"}, {})
    assert not job_state.covers({"asset": "a"}, {"asset": "b"})


@pytest.mark.parametrize(
    ("cron", "zone", "due"),
    [
        ("0 30 2 * * ?", "UTC", datetime(2026, 12, 24, 2, 30, tzinfo=UTC)),
        ("0 0 12 * * ?", "UTC", datetime(2026, 12, 23, 12, 0, tzinfo=UTC)),
        ("0 0 5 ? * MON", "UTC", datetime(2026, 12, 28, 5, 0, tzinfo=UTC)),
        ("0 0 7 * * ?", "America/New_York", datetime(2026, 12, 23, 12, 0, tzinfo=UTC)),
    ],
)
def test_next_run(cron: str, zone: str, due: datetime) -> None:
    s = {"cron": cron, "timezone": zone, "paused": False}
    at = schedules.next_run(s, NOW)
    assert at is not None and at.astimezone(UTC) == due
    assert schedules.next_run({**s, "paused": True}, NOW) is None


def test_next_run_of_a_custom_expression_isnt_guessed() -> None:
    assert schedules.next_run({"cron": "0 0 5 1 * ?", "timezone": "UTC"}, NOW) is None


# Work in the app itself -------------------------------------------------------------------------------------
def test_work_outlives_its_page(monkeypatch) -> None:
    from gaia.ui import desk

    monkeypatch.setattr(desk, "QUICK", 0.01)
    monkeypatch.setattr(
        desk, "st", SimpleNamespace(session_state={"_at": "Business rules"}, rerun=lambda: None)
    )
    m = SimpleNamespace(g=SimpleNamespace(extras={}), actor=SimpleNamespace(name="a@x.example"))
    other = SimpleNamespace(g=m.g, actor=SimpleNamespace(name="b@x.example"))
    go, ran = threading.Event(), []

    def work(report: Any) -> str:
        ran.append(1)
        go.wait(5)
        return "three rules"

    desk.start(m, "rules", "Drafting", work)
    desk.start(m, "rules", "Drafting", work)  # pressed again
    assert desk.going(m, "rules") and not desk.mine(other)
    go.set()
    for _ in range(200):
        if not desk.going(m, "rules"):
            break
        time.sleep(0.01)
    assert ran == [1]
    got: list[Any] = []
    desk.show(m, "rules", got.append)
    desk.show(m, "rules", got.append)
    assert got == ["three rules"]  # given to the page once
    assert desk.result(m, "rules") == "three rules"


def test_a_result_that_comes_while_the_page_is_drawn_isnt_lost(monkeypatch) -> None:
    """D-239: the top of the page takes the result, and the place under the button only speaks about it."""
    from gaia.ui import desk

    drawn: list[str] = []
    monkeypatch.setattr(desk, "st", SimpleNamespace(rerun=lambda: drawn.append("again"), error=drawn.append))
    m = SimpleNamespace(g=SimpleNamespace(extras={}), actor=SimpleNamespace(name="a@x.example"))
    work = desk._desk(m).work[(m.actor.name, "draft")] = desk.Work("draft", "Drafting", "Mapping")
    got: list[Any] = []
    desk.take(m, "draft", got.append)  # still going when the top was drawn
    work.result, work.ended = "13 columns", time.time()
    desk.show(m, "draft", taken=True)
    assert drawn[0] == "again"
    work.seen = False
    desk.take(m, "draft", got.append)
    desk.take(m, "draft", got.append)
    assert got == ["13 columns"]


def test_rows_of_their_own_table_are_shown_as_they_are(monkeypatch) -> None:
    from gaia.ui import screens

    shown: list[Any] = []
    monkeypatch.setattr(
        screens.st, "dataframe", lambda df, column_config, **_: shown.append((df, column_config))
    )
    screens._own_rows([{"MBR_ID": "A9", "status": "in_transit", "item_id": None}])
    df, heads = shown[0]
    assert heads == {"MBR_ID": "MBR_ID", "status": "status", "item_id": "item_id"}
    assert df.to_dict("records") == [{"MBR_ID": "A9", "status": "in_transit", "item_id": ""}]


def test_background_work_reads_past_the_page_that_asked(store, monkeypatch) -> None:
    """The page answers its own reads from memory (D-204); work that outlives it must not."""
    from gaia.services import snapshot
    from gaia.ui import desk

    monkeypatch.setattr(desk, "st", SimpleNamespace(session_state={}, rerun=lambda: None))
    front = snapshot.SnapshotStore(store)
    g = SimpleNamespace(extras={}, store=front)
    m = SimpleNamespace(g=g, actor=SimpleNamespace(name="a@x.example"))
    with front.page("Jobs"):
        assert front.select("gaia_runs") == []
        record(SimpleNamespace(store=store), "gaia-dq-run", "succeeded", items.now())
        assert front.select("gaia_runs") == []
        desk.start(m, "k", "Working", lambda _: len(front.select("gaia_runs")))
    for _ in range(200):
        if not desk.going(m, "k"):
            break
        time.sleep(0.01)
    assert desk.result(m, "k") == 1


def test_a_run_that_waits_for_a_place_isnt_called_running(g, monkeypatch) -> None:
    pytest.importorskip("streamlit")
    from gaia.ui import job_status

    job = "gaia-dq-run"
    record(g, job, "succeeded", NOW - timedelta(days=1), pid="7")
    g.runtime.active = [run(job, "running", "8")]  # the platform has it, and Gaia's own work hasn't begun
    s = job_state.state(g, job, fresh=True)
    assert s.state == RUNNING and s.waits and s.busy
    m: Any = SimpleNamespace(
        actor=SimpleNamespace(name="a"), usual_run=lambda *a: 60.0, active_jobs=lambda: []
    )
    assert "Waiting" in job_status.chip(s) and "waits for a free place" in job_status.sentence(m, s)
    assert job_status.how_long(m, s) == "Once it starts, it usually takes about 1 minute."
    assert "waiting for a free place" in job_status.why_off(s)
    record(g, job, "running", NOW + timedelta(minutes=7), rid="r2", pid="8")
    s = job_state.state(g, job, fresh=True)
    assert not s.waits and s.began == NOW + timedelta(minutes=7) and "Running" in job_status.chip(s)
    # when it should be done counts from when it began
    assert "11:08" in job_status.how_long(m, s, now=NOW + timedelta(minutes=7, seconds=5))


def test_a_setting_saved_by_someone_else_does_not_lose_what_a_person_waits_for(monkeypatch) -> None:
    """Seen live: an admin saved a setting while Gaia wrote somebody's KPI. Gaia was built again, the draft went with
    the old one, and the page showed neither a result nor an error."""
    from gaia.ui import desk, screens

    monkeypatch.setattr(desk, "QUICK", 0.01)
    monkeypatch.setattr(screens, "config_from_env", lambda: None)
    monkeypatch.setattr(screens, "build_app_gaia", lambda _: SimpleNamespace(extras={}))
    screens._gaia.clear()
    screens._desk.clear()
    try:

        def person() -> Any:
            return SimpleNamespace(g=screens._gaia(), actor=SimpleNamespace(name="ann@x.example"))

        hold = threading.Event()
        before = person()
        desk.start(before, "draft_kpi", "Writing", lambda _: hold.wait(5) and "SUM(a)", quiet=True)
        screens._gaia.clear()  # what saving a setting does
        after = person()
        assert after.g is not before.g and desk.going(after, "draft_kpi")
        hold.set()
        for _ in range(100):
            if not desk.going(after, "draft_kpi"):
                break
            time.sleep(0.02)
        got: list[str] = []
        desk.take(after, "draft_kpi", got.append)
        assert got == ["SUM(a)"]
    finally:
        screens._gaia.clear()
        screens._desk.clear()


def _watch_page() -> None:
    import sys

    import streamlit as st

    from gaia.ui import desk, job_status

    f = sys.modules["fake_watch"]
    f.draws.append(1)
    if st.button("Retire it"):
        f.pressed.append(1)
    if f.work.going or not f.shown:
        desk._watch(f.work)
    else:
        job_status.watch(f.m, {"gaia-core-publish": None})


def test_news_never_draws_the_page_again_by_itself(monkeypatch) -> None:
    """Seen live: numbers that arrived, or a publish run that began, closed the open Retire box and lost the click."""
    from gaia.ui import desk, redraw

    mod: Any = ModuleType("fake_watch")
    signature = iter(range(1000))  # another state each time somebody looks
    mod.m = SimpleNamespace(
        g=SimpleNamespace(extras={}),
        actor=SimpleNamespace(name="ann@x.example"),
        job_signature=lambda jobs: next(signature),
    )
    mod.work, mod.shown, mod.draws, mod.pressed = desk.Work("n", "Working", "KPIs"), False, [], []
    mod.work.ended = time.time()
    monkeypatch.setitem(sys.modules, "fake_watch", mod)
    at = AppTest.from_function(_watch_page).run()
    assert not at.exception and mod.draws == [1]  # it says that there is news, and waits
    assert [b.label for b in at.button] == ["Retire it", "Show it"]
    at.button[0].click().run()
    assert mod.pressed == [1] and len(mod.draws) == 2
    mod.shown = True
    at.run()
    assert "There is news on this page." in [x.value for x in at.markdown] and len(mod.draws) == 3
    at.button(key=next(b.key for b in at.button if b.label == "Show it")).click().run()
    assert len(mod.draws) == 4  # drawn again, once somebody (or the browser, when nobody is busy) asks for it
    # while a draft this person asked for is being written, nothing offers to draw the page
    mine = desk.Work("draft_kpi", "Writing", "KPIs")
    mod.m.g.extras["desk"].work[("ann@x.example", "draft_kpi")] = mine
    assert "Show it" not in [b.label for b in at.run().button]
    mine.quiet = True
    assert "Show it" in [b.label for b in at.run().button]
    for busy in ("stPopoverBody", "stDialog", "data-typed", "textarea"):  # what the browser waits for
        assert busy in redraw._PRESS


def test_work_gaia_starts_itself_does_not_draw_the_page_again(monkeypatch) -> None:
    from gaia.ui import desk

    drawn: list[str] = []
    monkeypatch.setattr(desk, "QUICK", 0.01)
    monkeypatch.setattr(desk, "st", SimpleNamespace(session_state={}, rerun=lambda: drawn.append("again")))
    m = SimpleNamespace(g=SimpleNamespace(extras={}), actor=SimpleNamespace(name="ann@x.example"))
    desk.start(m, "numbers", "Working out", lambda _: 1, quiet=True)
    assert not drawn
    desk.start(m, "asked", "Working", lambda _: 1)
    assert drawn == ["again"]
