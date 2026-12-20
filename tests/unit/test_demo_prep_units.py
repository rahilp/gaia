"""Scripted demo prep (D-153): the parts that need no Spark."""

from __future__ import annotations

import contextlib
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
import yaml
from slice2_fakes import gaia

from gaia.demo import prep
from gaia.domain import audit_context as ac
from gaia.domain.review import Actor

ROOT = Path(__file__).resolve().parents[2]
ADMIN = "gaia-admin@insightglobal.example"


# ---- step selection ----------------------------------------------------------------------------------


def names(steps: list[prep.Step]) -> list[str]:
    return [s.name for s in steps]


def test_select_steps_only_skip_from() -> None:
    assert names(prep.select_steps([], [], "")) == prep.NAMES
    assert names(prep.select_steps(["zip_anomaly", "dq_after"], [], "")) == [
        "zip_anomaly",
        "dq_after",
        "check",
    ]
    assert "kpi_find" not in names(prep.select_steps([], ["kpi_find"], ""))
    got = names(prep.select_steps([], [], "pipe_draft"))
    assert got == ["pipe_draft", "pipe_dev", "audit", "release", "check"]
    assert names(prep.select_steps([], ["check"], ""))[-1] == "check"  # always runs


def test_split_list_takes_plus_and_commas() -> None:
    assert prep.split_list("a+b, c") == ["a", "b", "c"]
    assert prep.split_list(["a", "b+c"]) == ["a", "b", "c"]
    assert prep.split_list("") == [] and prep.split_list(None) == []


def test_unknown_step_names_list_the_valid_ones() -> None:
    with pytest.raises(ValueError, match=r"unknown step nope.*steps are: roles, scope"):
        prep.select_steps(["nope"], [], "")
    with pytest.raises(ValueError, match="unknown step later"):
        prep.select_steps([], [], "later")


# ---- waiting for Databricks runs ---------------------------------------------------------------------


class FakeRuns:
    def __init__(self, states: list[dict[str, Any] | None]) -> None:
        self.states, self.cancelled = list(states), []

    def run_status(self, run_id: str) -> dict[str, Any] | None:
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def cancel_run(self, run_id: str) -> None:  # must never be called
        self.cancelled.append(run_id)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def waiter(store: Any, rt: FakeRuns, timeout_s: int = 600) -> tuple[prep.DatabricksJobs, Clock]:
    clock = Clock()
    return prep.DatabricksJobs(
        gaia(store), rt, timeout_s=timeout_s, poll_s=20, sleep=clock.sleep, clock=clock
    ), clock


def record_run(store: Any, run_id: str, status: str) -> None:
    store.insert(
        "gaia_runs",
        [{"run_id": f"r-{run_id}", "module": "quality", "job": "gaia-dq-run", "status": status,
          "platform_run_id": run_id, "started_at": "2026-12-20T00:00:00+00:00"}],
    )  # fmt: skip


def test_wait_polls_until_done_and_needs_a_recorded_run(store: Any) -> None:
    rt = FakeRuns([{"state": "queued"}, {"state": "running"}, {"state": "done"}])
    w, clock = waiter(store, rt)
    record_run(store, "77", "succeeded")
    w.wait("gaia-dq-run", "77", "dq_baseline")
    assert clock.t == 40 and rt.cancelled == []


def test_wait_says_when_gaia_recorded_no_success(store: Any) -> None:
    w, _ = waiter(store, FakeRuns([{"state": "done"}]))
    with pytest.raises(prep.StepFailed, match="recorded no successful run"):
        w.wait("gaia-dq-run", "78", "dq_baseline")
    record_run(store, "79", "failed")
    with pytest.raises(prep.StepFailed, match="recorded no successful run"):
        w.wait("gaia-dq-run", "79", "dq_baseline")


def test_failed_run_names_the_run_and_where_to_resume(store: Any) -> None:
    w, _ = waiter(store, FakeRuns([{"state": "running"}, {"state": "failed", "detail": "boom"}]))
    with pytest.raises(prep.StepFailed) as e:
        w.wait("gaia-dq-draft", "81", "dq_draft")
    assert "81" in str(e.value) and "boom" in str(e.value) and "FROM=dq_draft" in str(e.value)


def test_timeout_never_cancels(store: Any) -> None:
    rt = FakeRuns([{"state": "running"}])
    w, _ = waiter(store, rt, timeout_s=120)
    with pytest.raises(prep.StepFailed, match=r"still running after 2 min; it keeps running.*FROM=describe"):
        w.wait("gaia-core-discover", "82", "describe")
    assert rt.cancelled == []


def test_unreadable_or_missing_run_fails(store: Any) -> None:
    w, _ = waiter(store, FakeRuns([None]))
    with pytest.raises(prep.StepFailed, match="Couldn't read"):
        w.wait("gaia-dq-run", "83", "dq_after")
    with pytest.raises(prep.StepFailed, match="isn't deployed"):
        w.wait("gaia-dq-run", None, "dq_after")


def test_skipped_run_is_its_own_error_after_a_pause(store: Any) -> None:
    w, clock = waiter(store, FakeRuns([{"state": "failed", "detail": "SKIPPED", "skipped": True}]))
    with pytest.raises(prep.RunSkipped, match="skipped gaia-core-publish run 90"):
        w.wait("gaia-core-publish", "90", "kpi_certify")
    assert clock.t == w.skip_wait_s


class _SkipThenRun:
    """A runner whose first wait finds the run skipped."""

    def __init__(self, skips: int) -> None:
        self.skips, self.waited = skips, []

    def wait(self, job: str, run_id: str | None, step: str, params: dict[str, str] | None = None) -> None:
        self.waited.append(run_id)
        if len(self.waited) <= self.skips:
            raise prep.RunSkipped("skipped")


def _job_prep(store: Any, runner: Any) -> Any:
    p = prep._Prep(
        gaia(store),
        prep.PrepOptions(confirm=prep.CONFIRM, bootstrap=Actor(name=ADMIN)),
        FakeMarkers(),
        runner,
    )
    starts = iter(range(100, 200))

    @contextlib.contextmanager
    def acting(who: str, ref: str) -> Any:
        yield SimpleNamespace(start_job=lambda job, params=None: str(next(starts)))

    p.acting = acting
    return p


def test_a_skipped_plain_start_is_started_again(store: Any) -> None:
    runner = _SkipThenRun(skips=2)
    p = _job_prep(store, runner)
    step = next(s for s in prep.STEPS if s.name == "kpi_certify")
    assert p.job(step, "gaia-core-publish") == "102"
    assert runner.waited == ["100", "101", "102"]


def test_a_skipped_custom_start_stops_the_step(store: Any) -> None:
    runner = _SkipThenRun(skips=1)
    p = _job_prep(store, runner)
    step = next(s for s in prep.STEPS if s.name == "order_build")
    with pytest.raises(prep.RunSkipped):
        p.job(step, "gaia-map-codegen", {"project": "p"}, start=lambda m: "7")
    assert runner.waited == ["7"]


# ---- child runs carry no lineage claim (C1) ----------------------------------------------------------


def test_prep_runtime_strips_lineage_and_resolves_strictly() -> None:
    from gaia.adapters.local.context import LocalRuntime

    class Inner(LocalRuntime):
        strict: ClassVar[list[bool]] = []

        def trigger_job(
            self, job_name: str, params: dict[str, str] | None = None, *, strict: bool = False
        ) -> str:
            self.strict.append(strict)
            return super().trigger_job(job_name, params, strict=strict)

    inner = Inner()
    rt = prep.PrepRuntime(inner)
    with ac.bind(channel="job", principal="x", requested_by="someone", correlation_id="c"):
        rt.trigger_job("gaia-dq-run", {"requested_by": "y", "correlation_id": "z"})
    assert inner.lineage[-1] == {} and inner.strict == [True]
    with ac.bind(principal="x", correlation_id="c"):
        rt.trigger_job("gaia-map-propose", {"project": "p1"})
    assert inner.lineage[-1] == {"project": "p1"}
    assert rt.triggered is inner.triggered  # everything else is the inner runtime's


# ---- the ZIP anomaly ---------------------------------------------------------------------------------


class FakeMarkers:
    where = "Databricks"

    def __init__(self, *, demo: bool = True, share: float = 0.01) -> None:
        self.demo, self.share, self.planted = demo, share, 0

    def dev_marked(self) -> bool:
        return True

    def demo_marked(self, catalog: str) -> bool:
        return self.demo

    def zip_blank_share(self, catalog: str) -> float:
        return self.share

    def plant_zip(self, catalog: str) -> None:
        self.planted += 1
        self.share = 0.2


def zip_prep(store: Any, markers: FakeMarkers, runs: int = 3, retry: list[str] | None = None) -> Any:
    p = prep._Prep(
        gaia(store),
        prep.PrepOptions(confirm=prep.CONFIRM, bootstrap=Actor(name=ADMIN), retry=retry or []),
        markers,
        runner=None,  # type: ignore[arg-type]
    )
    p.dq_runs = lambda asset: runs
    return p


ZIP = next(s for s in prep.STEPS if s.name == "zip_anomaly")


def test_zip_update_is_only_ever_the_one_table() -> None:
    sql = prep.zip_update_sql("gaia_demo")
    assert sql == (
        "UPDATE `gaia_demo`.`crm`.`mbr_addr` SET ZIP5 = NULL WHERE ZIP5 IS NOT NULL AND pmod(hash(MBR_ID), 100) < 19"
    )
    assert re.findall(r"`[^`]+`\.`[^`]+`\.`[^`]+`", sql) == ["`gaia_demo`.`crm`.`mbr_addr`"]


def test_databricks_markers_run_the_exact_update() -> None:
    ran: list[str] = []
    g = SimpleNamespace(extras={"runner": SimpleNamespace(execute=ran.append, query=lambda s: [])})
    prep.DatabricksMarkers(g).plant_zip("gaia_demo")  # type: ignore[arg-type]
    assert ran == [prep.zip_update_sql("gaia_demo")]


def test_zip_refuses_without_the_demo_marker(store: Any) -> None:
    m = FakeMarkers(demo=False)
    with (
        ac.bind(channel="cli", principal=ADMIN),
        pytest.raises(prep.StepFailed, match="lost the GAIA demo marker"),
    ):
        zip_prep(store, m).run_zip(ZIP)
    assert m.planted == 0


def test_zip_refuses_before_three_baseline_runs(store: Any) -> None:
    m = FakeMarkers()
    with pytest.raises(prep.StepFailed, match="three runs before"):
        zip_prep(store, m, runs=2).run_zip(ZIP)
    assert m.planted == 0


def test_zip_plants_once_then_is_done(store: Any) -> None:
    m = FakeMarkers()
    p = zip_prep(store, m)
    assert p.done_zip() is None
    with ac.bind(channel="cli", principal=ADMIN):
        assert p.run_zip(ZIP) == "20% of ZIP5 blank"
    assert m.planted == 1 and p.done_zip() == "20% of ZIP5 blank"
    rows = store.select("gaia_audit_log", {"action": "platform:demo_plant_anomaly"})
    assert {r["outcome"] for r in rows} == {"attempt", "done"}
    assert all(r["entity_id"] == "gaia_demo.crm.mbr_addr" for r in rows)


def test_zip_never_retries_a_failed_attempt_blindly(store: Any) -> None:
    class Boom(FakeMarkers):
        def plant_zip(self, catalog: str) -> None:
            raise RuntimeError("warehouse went away")

    with ac.bind(channel="cli", principal=ADMIN), pytest.raises(RuntimeError, match="went away"):
        zip_prep(store, Boom()).run_zip(ZIP)
    m = FakeMarkers()
    with ac.bind(channel="cli", principal=ADMIN), pytest.raises(prep.StepFailed, match="RETRY=zip_anomaly"):
        zip_prep(store, m).run_zip(ZIP)
    assert m.planted == 0
    with ac.bind(channel="cli", principal=ADMIN):
        zip_prep(store, m, retry=["zip_anomaly"]).run_zip(ZIP)
    assert m.planted == 1


# ---- never a grant to the presenter (D-135) ----------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "who", "groups"),
    [("engineer", ADMIN, ()), ("auditor", ADMIN.upper(), ()), ("engineer", "demo-team", ("demo-team",))],
)
def test_no_grant_to_the_bootstrap_identity_or_its_groups(
    store: Any, flag: str, who: str, groups: tuple
) -> None:
    from gaia.services import roles

    g = gaia(store)
    with ac.bind(channel="cli", principal="installer"):
        roles.grant(g.store, ADMIN, "admin", "*", actor="installer", reason="t")
    opts = prep.PrepOptions(
        confirm=prep.CONFIRM, bootstrap=Actor(name=ADMIN, groups=list(groups)), **{flag: who}
    )
    with pytest.raises(prep.PrepRefused, match="never grants you a role"):
        prep.preflight(g, opts, FakeMarkers())


# ---- the platform cross-check sees the prep's own runs, refusals included (C2) -------------------------


def test_only_load_and_drop_are_left_out_of_the_platform_check() -> None:
    from gaia.adapters.databricks.runtime import DatabricksRuntime

    def job(i: int, name: str) -> Any:
        return SimpleNamespace(job_id=i, settings=SimpleNamespace(name=name))

    listed = [job(1, "gaia-demo-load"), job(2, "[dev a] gaia-demo-drop"), job(3, "[dev a] gaia-demo-prep")]
    w = SimpleNamespace(jobs=SimpleNamespace(list=lambda: listed))
    assert DatabricksRuntime(w).gaia_jobs() == {"3": "gaia-demo-prep"}


# ---- packaging ---------------------------------------------------------------------------------------


def test_demo_bundle_has_the_prep_job_dev_only() -> None:
    doc = yaml.safe_load((ROOT / "platforms" / "databricks" / "demo" / "databricks.yml").read_text())
    assert set(doc["targets"]) == {"dev"}
    job = doc["resources"]["jobs"]["gaia_demo_prep"]
    assert job["name"] == "gaia-demo-prep" and job["max_concurrent_runs"] == 1
    assert {"name": "confirm", "default": ""} in job["parameters"]
    task = job["tasks"][0]["python_wheel_task"]
    assert task["entry_point"] == "demo_prep"
    params = task["parameters"]
    assert params[params.index("--confirm") + 1] == "{{job.parameters.confirm}}"
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["demo_prep"] == "gaia.demo.prep:prep_main"


def test_install_bundles_never_reference_the_prep() -> None:
    dbx = ROOT / "platforms" / "databricks"
    for bundle in ("core", "quality", "mapping", "semantics", "pipelines"):
        path = dbx / bundle / "databricks.yml"
        if path.exists():
            assert "demo_prep" not in path.read_text(), bundle


def test_appendix_c_matches_the_target_files() -> None:
    doc = (ROOT / "docs" / "DEMO_SCRIPT.md").read_text()
    appendix = doc[doc.index("## Appendix C") : doc.index("## Appendix D")]
    blocks = re.findall(r"```yaml\n(.*?)```", appendix, flags=re.S)
    files = [
        (ROOT / "demo" / "targets" / f).read_text() for f in ("customer_account.yaml", "customer_master.yaml")
    ]
    assert blocks == files
    assert prep.target_yaml("customer_account.yaml") == files[0]


def _fake_build(store: Any, adapter: str) -> Any:
    def build(argv: list[str]) -> Any:
        ac.update(channel="job", principal="sp-runner", platform_run_id="555")
        return gaia(store, adapter=adapter), None

    return build


@pytest.mark.parametrize("confirm", ["", "yes"])
def test_wrong_confirm_on_databricks_is_a_failed_run_record(
    store: Any, monkeypatch: pytest.MonkeyPatch, confirm: str
) -> None:
    """Otherwise audit verify finds a platform run Gaia never recorded (platform_run_unrecorded)."""
    from gaia.jobs import core

    monkeypatch.setattr(core, "_build", _fake_build(store, "databricks"))
    with pytest.raises(SystemExit) as e:
        prep.prep_main(["--config", "x.yaml", "--gaia-state", "a.b", "--confirm", confirm])
    assert e.value.code == 2
    rows = store.select("gaia_runs", {"job": prep.JOB})
    assert [(r["status"], r["platform_run_id"]) for r in rows] == [("failed", "555")]
    assert "confirm=prep-demo" in rows[0]["error"]


def test_wrong_confirm_locally_writes_nothing(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.jobs import core

    monkeypatch.setattr(core, "_build", _fake_build(store, "local"))
    with pytest.raises(SystemExit):
        prep.prep_main(["--config", "x.yaml", "--gaia-state", "a.b", "--confirm", "yes"])
    assert store.select("gaia_runs", {"job": prep.JOB}) == []


def test_preflight_refusal_is_recorded_only_when_asked(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    g = gaia(store, adapter="databricks")

    def refuse(*a: Any, **k: Any) -> None:
        raise prep.PrepRefused("The demo prep won't run:\n- no marker")

    monkeypatch.setattr(prep, "preflight", refuse)
    opts = prep.PrepOptions(confirm=prep.CONFIRM, bootstrap=Actor(name=ADMIN))
    with ac.bind(channel="job", principal="sp-runner", platform_run_id="556"):
        assert prep.execute(g, opts, FakeMarkers(), None) == 2  # type: ignore[arg-type]
        assert store.select("gaia_runs", {"job": prep.JOB}) == []
        assert prep.execute(g, opts, FakeMarkers(), None, record_refusals=True) == 2  # type: ignore[arg-type]
    rows = store.select("gaia_runs", {"job": prep.JOB})
    assert [(r["status"], r["platform_run_id"]) for r in rows] == [("failed", "556")]


# ---- review fixes ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule_id", "summary", "found"),
    [
        ("stat:null_rate:ZIP5", "blank zip codes rose sharply", True),  # wording doesn't matter
        ("stat:null_rate:CITY", "Blanks in ZIP Code jumped", False),  # another column doesn't count
        ("rule-zip", "anything", True),  # a rule on ZIP5
    ],
)
def test_zip_incident_is_found_by_its_column_not_its_wording(
    store: Any, rule_id: str, summary: str, found: bool
) -> None:
    store.insert(
        "gaia_dq_rules",
        [{"rule_id": "rule-zip", "version": 1, "asset_id": "gaia_demo.crm.mbr_addr", "column_name": "ZIP5",
          "is_current": True, "status": "approved"}],
    )  # fmt: skip
    store.insert(
        "gaia_dq_incidents",
        [{"incident_id": "i1", "run_id": "r", "asset_id": "gaia_demo.crm.mbr_addr", "rule_id": rule_id,
          "kind": "anomaly:null_rate", "summary": summary, "status": "open"}],
    )  # fmt: skip
    p = zip_prep(store, FakeMarkers())
    assert (p.zip_incident() is not None) is found


def test_empty_dev_schema_means_the_target_schema(store: Any) -> None:
    g = gaia(
        store, pipelines__dev_schema="", pipelines__prod_schema="", mapping__target_schema="gaia_demo.curated"
    )
    opts = prep.PrepOptions(confirm=prep.CONFIRM, bootstrap=Actor(name=ADMIN))
    with pytest.raises(prep.PrepRefused) as e:  # refused for other reasons in this bare store
        prep.preflight(g, opts, FakeMarkers())
    assert "dev_schema" not in str(e.value) and "prod_schema" not in str(e.value)
    g.cfg.pipelines.dev_schema = "main.dev"
    with pytest.raises(prep.PrepRefused, match=re.escape("pipelines.dev_schema is main.dev")):
        prep.preflight(g, opts, FakeMarkers())


def test_check_state_resolves_who_runs_it_like_the_prep(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """On the job path no bootstrap is passed in: the runtime identity is used, not an empty name."""
    seen: list[Any] = []

    def boot(g: Any, opts: Any) -> Any:
        seen.append(opts.bootstrap)
        raise RuntimeError("resolved")

    monkeypatch.setattr(prep, "_bootstrap", boot)
    with pytest.raises(RuntimeError, match="resolved"):
        prep.check_state(gaia(store), prep.PrepOptions(confirm=prep.CONFIRM))
    assert seen == [None]
