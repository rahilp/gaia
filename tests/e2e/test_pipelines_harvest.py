"""Pipelines slice 7: the event log becomes runs, Quality results and incidents; the cost cap only alerts."""

from __future__ import annotations

import json
import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.jobs.pipelines import job_harvest
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import release
from gaia.services.pipelines.draft import draft, load_spec, pipeline_id
from gaia.services.pipelines.harvest import harvest
from gaia.services.publish import auto_publish_hook
from gaia.services.quality.drafting import import_yaml
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ASSET = "gaia_demo.curated.order_line_hv"
LINES = """target: order_line_hv
write_mode: append
load: {mode: incremental, watermark: loaded_at}
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: order_no, type: string, required: true, business_key: true}
  - {name: line_no, type: int, required: true, business_key: true}
  - {name: order_date, type: date}
  - {name: qty, type: int}
"""
RULES = f"""asset: {ASSET}
rules:
  - {{id: order_date_not_future, type: not_future, column: order_date, severity: error}}
  - {{id: qty_positive, type: range, column: qty, params: {{min: 1}}, severity: warn}}
"""
PID = pipeline_id("General")


@pytest.fixture(scope="module")
def hv(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_harvest")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    create_project(g, "hv_lines", LINES, ["gaia_demo.erp2.ord_line"], "eng")
    assert not propose(g, ["hv_lines"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN)
    job_codegen(g)
    built = ReviewService(g.store, on_approved=auto_publish_hook(g))  # Mapping builds the table rules are for
    built.approve("map_artifact", artifact_id(load_project(g, "hv_lines")), ADMIN)
    draft(g, ["hv_lines"])
    rs.approve("pipeline_artifact", f"{PID}:code", ADMIN)
    assert release.deploy_dev(g, PID, timeout_s=60).ok
    g.engine.refresh()
    assert import_yaml(g, RULES, "eng").proposed == 2
    for r in g.store.select("gaia_dq_rules", {"asset_id": ASSET, "is_current": True}):
        rs.approve("dq_rule", r["rule_id"], ADMIN)
    draft(g, ["hv_lines"])
    rs.approve("pipeline_artifact", f"{PID}:code", ADMIN)
    assert release.deploy_dev(g, PID, timeout_s=60).ok
    return g


def test_runs_are_harvested_once(hv) -> None:
    g = hv
    runs = g.store.select("gaia_pipeline_runs", {"pipeline_id": PID})
    assert len(runs) == 2  # each deploy to dev recorded its own run, before any harvest
    assert {r["state"] for r in runs} == {"COMPLETED"}
    first_run = min(runs, key=lambda r: str(r["started_at"]))
    assert first_run["rows_upserted"] > 0 and first_run["duration_s"] is not None
    assert first_run["cost_estimate"] > 0 and first_run["cost_measured"] == 0
    again = harvest(g, PID)
    assert (
        again.runs == 0
        and not again.errors
        and len(g.store.select("gaia_pipeline_runs", {"pipeline_id": PID})) == 2
    )


def test_expectations_become_quality_results(hv) -> None:
    g = hv
    ref = release.deployed(g, PID)["dev"]
    g.pipeline_ops.start_update(ref, full_refresh=["order_line_hv"])  # reread every line, with rules
    assert harvest(g, PID).runs == 1
    res = [
        r
        for r in g.store.select("gaia_dq_results", {"asset_id": ASSET})
        if str(r["run_id"]).startswith("pipe:")
    ]
    assert any("order_date_not_future" in str(r["rule_id"]) for r in res), res
    assert all(r["rows_checked"] > 0 for r in res)
    scores = [
        s
        for s in g.store.select("gaia_dq_scores", {"asset_id": ASSET})
        if str(s["run_id"]).startswith("pipe:")
    ]
    assert scores and scores[0]["overall"] is not None


def test_failed_update_raises_an_incident(hv) -> None:
    g = hv
    ref = release.deployed(g, PID)["dev"]
    path = g.pipeline_ops._dir(ref.platform_id) / "spec.json"
    spec = json.loads(path.read_text())
    ds = next(d for d in spec["datasets"] if d["name"] == "order_line_hv")
    ds["expectations"].append({"name": "never_true", "expr": "qty < -1000000", "action": "fail"})
    path.write_text(json.dumps(spec))
    uid = g.pipeline_ops.start_update(ref, full_refresh=["order_line_hv"])
    assert g.pipeline_ops.update_status(ref, uid).state == "FAILED"
    out = harvest(g, PID)
    assert out.runs == 1 and "pipeline_failed" in out.incidents
    (run,) = g.store.select("gaia_pipeline_runs", {"update_id": uid})
    assert run["state"] == "FAILED" and "never_true" in run["error"]
    inc = [i for i in g.store.select("gaia_dq_incidents") if i["kind"] == "pipeline_failed"]
    assert len(inc) == 1 and "failed" in inc[0]["summary"]


def test_a_failure_that_a_later_run_got_over_asks_nobody(hv) -> None:
    g = hv
    ref = release.deployed(g, PID)["dev"]
    path = g.pipeline_ops._dir(ref.platform_id) / "spec.json"
    spec = json.loads(path.read_text())
    failed = g.pipeline_ops.start_update(ref, full_refresh=["order_line_hv"])
    ds = next(d for d in spec["datasets"] if d["name"] == "order_line_hv")
    ds["expectations"] = [e for e in ds["expectations"] if e["name"] != "never_true"]
    path.write_text(json.dumps(spec))
    fine = g.pipeline_ops.start_update(ref, full_refresh=["order_line_hv"])
    assert [g.pipeline_ops.update_status(ref, u).state for u in (failed, fine)] == ["FAILED", "COMPLETED"]
    out = harvest(g, PID)
    assert out.runs == 2 and "pipeline_failed" not in out.incidents


def test_cost_cap_alerts_at_80_and_100_percent_once(hv) -> None:
    g = hv
    spent = sum(float(r["cost_estimate"]) for r in g.store.select("gaia_pipeline_runs", {"pipeline_id": PID}))
    g.store.update(
        "gaia_pipelines", {"monthly_cost_alert": spent / 0.9}, {"pipeline_id": PID, "is_current": True}
    )
    out = harvest(g, PID)
    assert out.incidents == ["cost_cap"]  # 90% of the cap: the 80% alert only
    g.store.update(
        "gaia_pipelines", {"monthly_cost_alert": spent * 0.5}, {"pipeline_id": PID, "is_current": True}
    )
    out = harvest(g, PID)
    assert out.incidents == ["cost_cap"]  # now 100% too; 80% was already raised this month
    assert harvest(g, PID).incidents == []
    caps = [i for i in g.store.select("gaia_dq_incidents") if i["kind"] == "cost_cap"]
    assert len(caps) == 2 and all("keeps running" in i["summary"] for i in caps)
    assert items.get_current(g.store, "pipeline", PID)["status"] != "retired"  # nothing was stopped


def test_harvest_job_runs_every_pipeline(hv) -> None:
    g = hv
    out = job_harvest(g)
    assert PID in out and out[PID].runs == 0
    assert load_spec(g, PID).pipeline_id == PID
