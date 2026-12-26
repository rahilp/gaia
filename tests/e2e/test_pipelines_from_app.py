"""Pipelines slice 9: the Pipelines screen. Approvals are recorded in the app; gaia-pipe-act carries them out."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gaia.domain import Actor, load_config
from gaia.domain.assets import AssetRef
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.jobs.pipelines import job_act, job_deploy, job_validate
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import release, requests
from gaia.services.pipelines.draft import draft, load_spec, pipeline_id
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ENGINEER = Actor(name="eng@insightglobal.example", groups=[])
OWNER = Actor(name="owner@insightglobal.example", groups=[])
ACCOUNT = """target: erp2_account_app
write_mode: merge
load: {scd_type: 2}
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: cust_no, type: string, required: true, business_key: true}
  - {name: cust_name, type: string}
"""
# The fake model fills cust_no from LEGACY_CUST_NO, which 300 of the 800 customers have. The code's row count
# check then fails, and code whose checks failed can't be approved (D-194). A person corrects the mapping.
CUST_NO = {"transform_expr": "cust_hdr.CUST_NO", "source_refs_json": '["gaia_demo.erp2.cust_hdr.CUST_NO"]'}
PID = pipeline_id("General")
TABLE = "erp2_account_app"


@pytest.fixture(scope="module")
def app(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_app")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    cfg.pipelines.prod_schema = "gaia_demo.curated_prod_app"
    state = data / "state.db"
    g = build_local(cfg, data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    now = items.now()
    g.store.insert(
        "gaia_roles",
        [
            {
                "principal": a.name,
                "principal_type": "user",
                "role": r,
                "scope_pattern": "*",
                "created_by": "t",
                "created_at": now,
            }
            for a, r in ((ENGINEER, "engineer"), (OWNER, "owner"))
        ],
    )
    create_project(g, "app_account", ACCOUNT, ["gaia_demo.erp2.cust_hdr"], "eng")
    assert not propose(g, ["app_account"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                fix = CUST_NO if r.get("target_column") == "cust_no" else None
                rs.approve(k, r[i], ADMIN, edits=fix)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "app_account")), ADMIN)
    draft(g, ["app_account"])
    return g, state


def test_review_item_shows_the_pipeline_code(app, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    g, state = app
    d = AppModel(g, ENGINEER).item("pipeline_artifact", f"{PID}:code")
    assert d["code"]["files"] == AppModel(g, ENGINEER).pipeline_files(PID)
    assert any(f.endswith(".sql") for f in d["code"]["files"])
    assert "SQL files" not in " ".join(d["evidence"])

    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(g.engine.data_dir))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    try:
        at = AppTest.from_function(_review_screen, default_timeout=180)
        at.session_state["item"] = ("pipeline_artifact", f"{PID}:code")
        at.run()
        assert not at.exception, at.exception
        shown = [c.value for c in at.code]
        assert any("CREATE" in v.upper() for v in shown), "the pipeline SQL is shown"
    finally:
        screens._gaia.clear()


def _review_screen() -> None:
    from gaia.ui.screens import render

    render("Review item")


def test_review_test_deploy_and_promote_from_the_app(app) -> None:
    g, _ = app
    m = AppModel(g, ENGINEER)
    assert "Pipelines" in m.screens()
    assert PID in [p["pipeline_id"] for p in m.pipelines()]
    d = m.pipeline(PID)
    assert d["artifact"]["status"] == "proposed" and d["expectations"] and d["mode"] == "gaia"
    assert any(f.endswith(".sql") for f in m.pipeline_files(PID))
    assert m._pipeline_export(PID)[:2] == b"PK"
    # no tick while a source still waits, and the step's words count what the pipelines show
    build = m.steps("pipelines")[0]
    waits = [
        r
        for p in m.pipelines()
        for r in m.pipeline(p["pipeline_id"])["sources"]
        if r["status"] in items.WAITING
    ]
    assert waits and not build.done and build.status.startswith(f"{len(waits)} source")
    for r in waits:
        m.approve("pipeline_source", str(r["source_id"]))
    assert [s.done for s in m.steps("pipelines")][:2] == [True, False]

    assert m.start_pipeline_job("gaia-pipe-validate", PID)
    assert g.runtime.triggered[-1] == ("gaia-pipe-validate", {"pipeline": PID})
    job_validate(g, pipeline=PID)
    m.approve("pipeline_artifact", f"{PID}:code", note="reads well")
    job_deploy(g, pipeline=PID)
    assert "dev" in m.pipeline(PID)["deployed"]

    with pytest.raises(PermissionError):
        AppModel(g, OWNER).request_pipeline_action(PID, "promote")
    with pytest.raises(PermissionError):  # ENGINEER approved the code: a second person promotes (D-135)
        m.request_pipeline_action(PID, "promote")
    assert g.store.select("gaia_audit_log", {"action": "denied:promote_same_person"})
    admin = AppModel(g, ADMIN)
    with pytest.raises(
        release.ReleaseError, match=r"checks? and the schedule first"
    ):  # nothing open goes live
        admin.request_pipeline_action(PID, "promote")
    for x in g.store.select("gaia_pipeline_expectations", {"pipeline_id": PID, "is_current": True}):
        if x["status"] in items.WAITING:
            admin.approve("pipeline_expectation", str(x["expectation_id"]))
    admin.approve("pipeline", PID)
    assert admin.request_pipeline_action(PID, "promote", {"note": "go"})
    assert g.runtime.triggered[-1] == ("gaia-pipe-act", {"pipeline": PID})
    (req,) = requests.pending(g, PID)
    assert req["requested_by"] == ADMIN.name
    assert "prod" not in release.deployed(g, PID)  # the app itself deploys nothing
    job_act(g, pipeline=PID)
    d = m.pipeline(PID)
    assert "prod" in d["deployed"] and d["requests"][0]["status"] == "done"
    acts = {a["action"] for a in g.store.select("gaia_audit_log", {"actor": ADMIN.name})}
    assert {"request:promote", "approve:promotion:gaia"} <= acts


def test_full_refresh_from_the_app_needs_the_owner_for_history(app) -> None:
    g, _ = app
    eng, owner = AppModel(g, ENGINEER), AppModel(g, OWNER)
    assert not eng.can_approve_history_loss() and owner.can_approve_history_loss()
    with pytest.raises(ValueError):
        eng.request_pipeline_action(PID, "full_refresh", {"datasets": []})
    eng.request_pipeline_action(PID, "full_refresh", {"datasets": [TABLE], "note": "rebuild"})
    with pytest.raises(SystemExit, match="history"):
        job_act(g, pipeline=PID)
    assert requests.recent(g, PID)[0]["status"] == "failed"
    (lost,) = owner.rebuild_loses(PID, [TABLE], "dev")  # the rows themselves, before anyone accepts it
    spec = load_spec(g, PID)
    here = g.engine.table_name(AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=TABLE))
    ended = g.engine.sql(f"SELECT COUNT(*) AS n FROM {here} WHERE __END_AT IS NOT NULL")[0]["n"]
    assert not lost["unread"] and sum(p.total for p in lost["seen"]) == ended
    assert all(p.rows is not None and TABLE in p.why for p in lost["seen"])
    assert ended or "loses no rows" in lost["said"]
    owner.approve_refresh_history(PID, [TABLE], "snapshot restored")
    eng.request_pipeline_action(PID, "full_refresh", {"datasets": [TABLE], "note": "rebuild"})
    assert job_act(g, pipeline=PID).done


def test_a_changed_mapping_stops_the_release_until_the_new_code_is_there(app) -> None:
    """The checklist said "Code approved" and "Test in dev passed" for code from before the change (D-263)."""
    g, _ = app
    m = AppModel(g, ENGINEER)
    assert not m.pipeline(PID)["out_of_step"]
    row = next(
        r
        for r in g.store.select("gaia_mappings", {"is_current": True, "target_column": "cust_name"})
        if r["status"] in ("approved", "published")
    )
    where = {"mapping_id": row["mapping_id"], "version": row["version"]}
    g.store.update("gaia_mappings", {"version": int(row["version"]) + 1}, where)
    d = m.pipeline(PID)
    assert d["out_of_step"] and d["mapping_moved"]
    with pytest.raises(release.ReleaseError, match="A mapping, a check or a mask"):
        release.deploy_dev(g, PID)
    g.store.update(
        "gaia_mappings", {"version": row["version"]}, {**where, "version": int(row["version"]) + 1}
    )
    assert not m.pipeline(PID)["out_of_step"]


def test_what_people_decide_about_the_schedule_and_each_check_is_what_runs(app) -> None:
    """A person's schedule and the checks they turned down used to be lost with the next draft (D-222)."""
    g, _ = app
    m = AppModel(g, ENGINEER)
    assert not m.pipeline(PID)["schedule_waits"] and not m.pipeline(PID)["out_of_step"]
    sources = len(m.pipeline(PID)["datasets"])

    m.change_item("pipeline", PID, {"schedule": "0 0 5 ? * MON"})
    assert load_spec(g, PID).schedule == "0 0 5 ? * MON"
    assert m.pipeline(PID)["schedule_waits"]  # production still has the one it was released with
    assert len(m.pipeline(PID)["datasets"]) == sources

    row = m.pipeline(PID)["expectations"][0]
    kind, eid = "pipeline_expectation", str(row["expectation_id"])
    if row["status"] in ("approved", "published"):
        m.review.retire(kind, eid, ENGINEER, reason="not needed")
    if row["status"] != "proposed":
        m.reopen_item(kind, eid, "look again")
    m.reject(kind, eid, "blank keys are fine here")
    assert (
        g.runtime.triggered[-1][0] == "gaia-pipe-draft"
    )  # new code without it, without asking anyone to start it
    assert m.pipeline(PID)["out_of_step"]
    with pytest.raises(release.ReleaseError, match="changed after this code was written"):
        release.deploy_dev(g, PID)

    draft(g, ["app_account"])
    d = m.pipeline(PID)
    assert not d["out_of_step"] and load_spec(g, PID).schedule == "0 0 5 ? * MON"
    kept = {str(r["expectation_id"]): r["status"] for r in d["expectations"]}
    assert kept.get(eid) == "rejected"


def test_pipelines_screen_renders_every_step(app, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    g, state = app
    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(g.engine.data_dir))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    try:
        for step in range(5):
            at = AppTest.from_function(_screen, default_timeout=180)
            at.session_state["wizard_pipelines"] = step
            at.run()
            assert not at.exception, (step, at.exception)
            assert not at.error, (step, [e.value for e in at.error])
    finally:
        screens._gaia.clear()


def _screen() -> None:
    from gaia.ui.screens import render

    render("Pipelines")


def test_a_retired_pipeline_is_left_alone_until_it_is_reopened(app) -> None:
    g, _ = app
    m = AppModel(g, ADMIN)

    def status() -> str:
        return str(m.pipeline(PID)["row"]["status"])

    if status() == "proposed":
        m.approve("pipeline", PID)
    m.retire_item("pipeline", PID, "another team loads it")
    assert m.outside_pipelines()["retired"] == ["app_account"] and m.outside_pipelines()["new"] == []
    version = m.pipeline(PID)["row"]["version"]
    stats = draft(g, ["app_account"])
    assert "was retired" in str(stats.waiting) and m.pipeline(PID)["row"]["version"] == version
    with pytest.raises(release.ReleaseError, match="retired"):
        requests.request(g, PID, "promote", ADMIN)

    m.reopen_item("pipeline", PID)
    m.reject("pipeline", PID, "not at night")
    assert "the schedule" in requests.undecided(g, PID)  # a schedule nobody agreed to doesn't go live
    m.reopen_item("pipeline", PID)
    m.approve("pipeline", PID)
    assert status() == "approved" and "the schedule" not in requests.undecided(g, PID)


def test_a_check_someone_retires_leaves_the_code(app) -> None:
    """It was called retired, and the pipeline went on with it."""
    g, _ = app
    m = AppModel(g, ADMIN)
    row = next(
        r for r in m.pipeline(PID)["expectations"] if r["status"] in ("proposed", "approved", "published")
    )
    eid, name = str(row["expectation_id"]), str(row["expectation_name"])
    if row["status"] == "proposed":
        m.approve("pipeline_expectation", eid)
    draft(g, ["app_account"])
    assert any(e.name == name for d in load_spec(g, PID).datasets for e in d.expectations)
    m.retire_item("pipeline_expectation", eid, "not needed")
    assert g.runtime.triggered[-1][0] == "gaia-pipe-draft"
    draft(g, ["app_account"])
    here = [e.name for d in load_spec(g, PID).datasets if d.name == row["dataset"] for e in d.expectations]
    assert name not in here and not m.pipeline(PID)["out_of_step"]


def test_a_rebuild_with_code_nobody_approved_is_refused_at_once(app) -> None:
    """A newer version that waits doesn't stop a rebuild of the approved one that runs."""
    g, _ = app
    m = AppModel(g, ADMIN)
    assert m.pipeline(PID)["artifact"]["status"] == "proposed"
    assert release.running_code(g, PID, "dev")["status"] == "approved"
    refs = items.loads(m.pipeline(PID)["row"]["deployed_json"], {})
    refs["dev"]["code_hash"] = m.pipeline(PID)["artifact"]["code_hash"]  # what runs is what nobody approved
    g.store.update("gaia_pipelines", {"deployed_json": items.dumps(refs)}, {"pipeline_id": PID})
    with pytest.raises(release.ReleaseError, match="approves it before"):
        requests.request(g, PID, "full_refresh", ADMIN, {"datasets": ["*"], "env": "dev"})
