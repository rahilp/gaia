"""D-200: a run that one of Gaia's own jobs started is confirmed by that job's record of starting it."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia

from gaia.domain import Actor
from gaia.domain import audit_context as ac
from gaia.jobs import core as jobs
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items
from gaia.services.platform_writes import platform_write

SP = "gaia-local-sp"  # the job principal: what LocalRuntime says it runs as
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _run(g: Any, job: str, *, platform: str, sent: dict[str, str] | None = None, fn: Any = None) -> str:
    """One job run as Databricks starts it: the lineage parameters and {{job.run_id}} arrive as arguments
    (``jobs._build``), then ``run_job`` records the run."""
    sent = sent or {}
    rid = items.new_id()
    with ac.bind(
        channel="job",
        principal=SP,
        requested_by=sent.get("requested_by"),
        correlation_id=sent.get("correlation_id"),
        platform_run_id=platform,
        run_id=None,
    ):
        jobs.run_job(g, "core", job, fn or (lambda _rid: {"ok": True}), run_id=rid)
    return rid


def _starts(g: Any, job: str, *, actor: str = SP, record: bool = True) -> Any:
    """What a job does when it starts another: trigger it, and write its own audit row naming the run."""

    def fn(_rid: str) -> dict[str, Any]:
        run = g.runtime.trigger_job(job)
        if record:
            items.audit(g.store, actor=actor, actor_type="service", entity_type="job", entity_id=job,
                        action="auto_start", after={"job": job, "run_id": run})  # fmt: skip
        return {"started": run}

    return fn


def _started(g: Any) -> tuple[str, dict[str, str]]:
    """The platform run the last trigger returned, and the lineage parameters it passed."""
    return f"local-{len(g.runtime.triggered)}", dict(g.runtime.lineage[-1])


def _unconfirmed(g: Any) -> dict[str, str]:
    later = items.now() + timedelta(hours=2)
    found = audit_chain.confirm_run_requesters(g.store, now=later)
    assert {f.kind for f in found} <= {"run_requester_unconfirmed"}
    return {f.subject: f.detail for f in found}


# -- what a job passes on when it starts a job ----------------------------------------------------------------
def test_a_job_that_starts_a_job_names_nobody_unless_someone_asked() -> None:
    with ac.bind(channel="job", principal=SP, correlation_id="C1"):
        assert ac.job_parameters() == {"correlation_id": "C1"}  # the job principal never asked for anything
    with ac.bind(channel="job", principal=SP, requested_by="ann@x", correlation_id="C1"):
        assert ac.job_parameters() == {"requested_by": "ann@x", "correlation_id": "C1"}
    for channel in ("app", "cli"):
        with ac.bind(channel=channel, principal="ann@x", correlation_id="C1"):
            assert ac.job_parameters() == {"requested_by": "ann@x", "correlation_id": "C1"}
    with ac.bind(principal=SP):  # no channel at all: nobody is known to have asked
        assert ac.job_parameters() == {}


# -- the nightly check ----------------------------------------------------------------------------------------
def test_a_run_gaia_started_is_confirmed_by_the_starting_jobs_record(g) -> None:
    sweep = _run(g, "gaia-core-autopilot", platform="500", fn=_starts(g, "gaia-dq-draft"))
    pid, sent = _started(g)
    assert sent == {"correlation_id": sweep}  # the sweep's own run id ties the two; nobody is named
    child = _run(g, "gaia-dq-draft", platform=pid, sent=sent)
    (row,) = g.store.select("gaia_runs", {"run_id": child})
    assert row["requested_by"] is None and row["correlation_id"] == sweep
    assert _unconfirmed(g) == {}

    # someone runs the job again with the same parameters: Gaia never started that platform run
    copy = _run(g, "gaia-dq-draft", platform="999", sent=sent)
    found = _unconfirmed(g)
    assert list(found) == [copy]
    assert "asked for by nobody named" in found[copy] and "no Gaia job recorded starting it" in found[copy]
    assert "copied parameters" in found[copy]


def test_without_the_starting_jobs_record_the_run_is_reported(g) -> None:
    _run(g, "gaia-core-autopilot", platform="500", fn=_starts(g, "gaia-dq-draft", record=False))
    pid, sent = _started(g)
    child = _run(g, "gaia-dq-draft", platform=pid, sent=sent)
    assert list(_unconfirmed(g)) == [child]


def test_runs_recorded_before_the_fix_named_the_job_principal(g) -> None:
    """Until D-200 a job that started a job named its own principal as the requester. Those run records stay
    as they are, and the starting job's record confirms them too."""
    sweep = _run(g, "gaia-core-autopilot", platform="500", fn=_starts(g, "gaia-dq-draft"))
    pid, _ = _started(g)
    _run(g, "gaia-dq-draft", platform=pid, sent={"requested_by": SP, "correlation_id": sweep})
    # the pipeline precheck writes its record under a label, not the principal that ran it
    check = _run(g, "gaia-pipe-precheck", platform="600", fn=_starts(g, "gaia-map-propose", actor="gaia:x"))
    pid, _ = _started(g)
    _run(g, "gaia-map-propose", platform=pid, sent={"requested_by": SP, "correlation_id": check})
    assert _unconfirmed(g) == {}


def test_the_same_platform_run_under_another_name_is_reported(g) -> None:
    """A repair of the run Gaia started, with the requester changed: the platform run is the one on record,
    the person isn't."""
    sweep = _run(g, "gaia-core-autopilot", platform="500", fn=_starts(g, "gaia-dq-draft"))
    pid, sent = _started(g)
    _run(g, "gaia-dq-draft", platform=pid, sent=sent)
    forged = _run(g, "gaia-dq-draft", platform=pid, sent={"requested_by": "ceo@x", "correlation_id": sweep})
    found = _unconfirmed(g)
    assert list(found) == [forged]
    assert f"Gaia's gaia-core-autopilot run {sweep} started it, but for someone else." in found[forged]


def test_a_run_started_by_an_unconfirmed_run_is_reported_with_it(g) -> None:
    claim = {"requested_by": "ceo@x", "correlation_id": "made-up"}
    first = _run(g, "gaia-pipe-precheck", platform="900", sent=claim, fn=_starts(g, "gaia-map-propose"))
    pid, sent = _started(g)
    assert sent == claim  # the forged claim travels on
    second = _run(g, "gaia-map-propose", platform=pid, sent=sent)
    found = _unconfirmed(g)
    assert set(found) == {first, second}
    assert "no Gaia job recorded starting it" in found[first]
    assert (
        f"Gaia's gaia-pipe-precheck run {first} started it, and that run's own request isn't" in found[second]
    )


def test_a_chain_that_begins_in_the_app_is_confirmed_all_the_way(g) -> None:
    from gaia.ui.model import AppModel

    pid = AppModel(g, ENGINEER).start_job("gaia-core-discover")
    sent = dict(g.runtime.lineage[-1])
    assert sent["requested_by"] == "eng@x"

    def precheck(_rid: str) -> dict[str, Any]:  # services/pipelines/precheck.py, in short
        with platform_write(g.store, actor="gaia:pipe-precheck", entity_type="pipeline", entity_id="pl:x",
                            op="trigger_job", target={"object": "job gaia-map-propose", "kind": "job"}) as w:  # fmt: skip
            w.note(run_id=g.runtime.trigger_job("gaia-map-propose", {"project": "p1"}))
        return {}

    _run(g, "gaia-core-discover", platform=str(pid), sent=sent, fn=precheck)
    pid2, sent2 = _started(g)
    assert (sent2["requested_by"], sent2["correlation_id"]) == ("eng@x", sent["correlation_id"])
    _run(g, "gaia-map-propose", platform=pid2, sent={k: sent2[k] for k in ("requested_by", "correlation_id")})
    assert _unconfirmed(g) == {}

    # the same parameters on a run nobody at Gaia started
    copy = _run(g, "gaia-map-propose", platform="998", sent=sent)
    found = _unconfirmed(g)
    assert list(found) == [copy] and "no app or CLI action by them started that platform run" in found[copy]


def test_a_run_cant_vouch_for_itself(g) -> None:
    def names_itself(_rid: str) -> dict[str, Any]:
        items.audit(g.store, actor=SP, actor_type="service", entity_type="job", entity_id="gaia-dq-draft",
                    action="auto_start", after={"job": "gaia-dq-draft", "run_id": "901"})  # fmt: skip
        return {}

    forged = _run(g, "gaia-dq-draft", platform="901", sent={"correlation_id": "made-up"}, fn=names_itself)
    assert list(_unconfirmed(g)) == [forged]


def test_two_runs_that_name_each_other_confirm_nothing(g) -> None:
    def names(pid: str) -> Any:
        def fn(_rid: str) -> dict[str, Any]:
            items.audit(g.store, actor=SP, actor_type="service", entity_type="job", entity_id="j",
                        action="auto_start", after={"run_id": pid})  # fmt: skip
            return {}

        return fn

    a = _run(g, "gaia-dq-draft", platform="901", sent={"correlation_id": "made-up"}, fn=names("902"))
    b = _run(g, "gaia-dq-draft", platform="902", sent={"correlation_id": "made-up"}, fn=names("901"))
    assert set(_unconfirmed(g)) == {a, b}
