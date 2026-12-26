"""Pipelines slice 6: validate-only runs, dev deploy after approval, promotion in each mode, export."""

from __future__ import annotations

import io
import shutil
import zipfile

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import bundle, release
from gaia.services.pipelines.draft import draft, load_spec
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ANALYST = Actor(name="analyst@insightglobal.example", groups=[])
PROMOTER = Actor(name="admin2@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
LINES = """target: order_line_rel
description: One row per ERP2 order line, as it arrives.
write_mode: append
load: {mode: incremental, watermark: loaded_at}
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: order_no, type: string, required: true, business_key: true}
  - {name: line_no, type: int, required: true, business_key: true}
  - {name: qty, type: int}
  - {name: line_amt, type: double}
"""


@pytest.fixture(scope="module")
def rel(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_release")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    for step in (
        lambda: job_setup(g, "core"),
        lambda: job_discover(g),
        lambda: job_profile(g),
        lambda: job_infer(g),
    ):
        step()
    job_setup(g, "mapping")
    job_setup(g, "pipelines")
    create_project(g, "rel_lines", LINES, ["gaia_demo.erp2.ord_line"], "eng")
    assert not propose(g, ["rel_lines"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "rel_lines")), ADMIN)
    draft(g, ["rel_lines"])
    pid = next(
        r["pipeline_id"]
        for r in g.store.select("gaia_pipeline_datasets")
        if r["dataset"] == "order_line_rel" and r["pipeline_id"] != "pl:landing"
    )
    spec = load_spec(g, pid)
    g.cfg.pipelines.prod_schema = f"{spec.catalog}.curated_prod"
    return g, rs, pid


def _deployments(g, pid, env):
    return g.store.select("gaia_pipeline_deployments", {"pipeline_id": pid, "env": env})


def test_validate_before_approval_stores_report_and_cost(rel) -> None:
    g, _, pid = rel
    out = release.validate(g, pid)
    assert out.ok, out.messages
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    report = items.loads(art["validation_report_json"], {})
    est = items.loads(art["cost_estimate_json"], {})
    assert report["ok"] and "order_line_rel" in report["datasets"]
    assert (
        est["runs_per_month"] == 30
        and est["monthly_estimate"] > 0
        and est["monthly_cap"] == g.cfg.pipelines.monthly_cost_alert
    )
    assert art["status"] == "proposed"  # validating approves nothing
    assert not _deployments(g, pid, "dev")  # and isn't a deployment


def test_nothing_deploys_without_approval(rel) -> None:
    g, rs, pid = rel
    with pytest.raises(release.ReleaseError, match="approves it"):
        release.deploy_dev(g, pid)
    with pytest.raises(release.ReleaseError):
        release.promote(g, pid, ADMIN)
    rs.approve("pipeline_artifact", f"{pid}:code", ADMIN)
    out = release.deploy_dev(g, pid, timeout_s=60)
    assert out.ok and out.update_id
    assert any("same as the approved mapping" in m for m in out.messages), out.messages
    spec = release.for_env(g, load_spec(g, pid), "dev")
    g.store.update("gaia_map_artifacts", {"status": "published"}, {"is_current": True, "status": "approved"})
    said = release.reconcile(g, spec)  # its table is built by now, and the numbers are still compared
    g.store.update("gaia_map_artifacts", {"status": "approved"}, {"is_current": True, "status": "published"})
    assert any("same as the approved mapping" in m for m in said), said
    (dep,) = _deployments(g, pid, "dev")
    assert dep["result"] == "deployed" and dep["approved_by"] == ADMIN.name
    assert release.deployed(g, pid)["dev"].code_hash == dep["code_hash"]
    runs = g.store.select("gaia_pipeline_runs", {"pipeline_id": pid})
    assert [(r["env"], r["state"]) for r in runs] == [
        ("dev", "COMPLETED")
    ]  # it shows without a scheduled job


def test_only_an_engineer_promotes(rel) -> None:
    g, _, pid = rel
    with pytest.raises(PermissionError):
        release.promote(g, pid, ANALYST)


def test_the_code_reviewer_cannot_promote_it(rel, monkeypatch) -> None:
    g, _, pid = rel
    monkeypatch.setattr(g.cfg.review, "two_people", True)  # off, an admin may give both (D-255)
    g.cfg.pipelines.prod_deploy = "gaia"
    with pytest.raises(PermissionError):
        release.promote(g, pid, ADMIN)  # ADMIN approved the code (D-135)
    (d,) = g.store.select("gaia_audit_log", {"action": "denied:promote_same_person"})
    assert items.loads(d["after_json"], {})["separation_of_duties"] is True
    assert not [
        r for r in g.store.select("gaia_audit_log") if str(r["action"]).startswith("approve:promotion")
    ]


def test_the_reviewer_asks_another_engineer_and_nothing_deploys(rel, monkeypatch) -> None:
    """D-179: an ask shows and notifies. Only the second engineer's own approval deploys."""
    from gaia.services.pipelines import requests

    g, _, pid = rel
    monkeypatch.setattr(g.cfg.review, "two_people", True)
    sent: list[str] = []
    with pytest.raises(PermissionError):
        requests.ask_release(g, pid, ANALYST)
    assert requests.ask_release(g, pid, ADMIN, " sprint 12 ") is False  # no webhook: it only shows in Gaia
    ask = requests.open_ask(g, pid)
    assert ask and ask["note"] == "sprint 12" and ask["requested_by"] == ADMIN.name and not sent
    assert not requests.pending(g, pid)  # the job that carries out requests never sees it
    with pytest.raises(ValueError, match="Already requested"):
        requests.ask_release(g, pid, ADMIN)
    assert "prod" not in release.deployed(g, pid)
    with pytest.raises(release.ReleaseError, match="isn't deployed"):
        release.run_now(g, pid, ADMIN)


def test_git_mode_opens_a_pr_and_never_deploys_prod(rel) -> None:
    g, _, pid = rel
    g.cfg.pipelines.prod_deploy = "git"
    out = release.promote(g, pid, PROMOTER, note="sprint 12")
    assert out.action == "pr_opened" and out.pr_url
    git = g.extras["git_ops"]
    pr = git._pr(out.pr_url)[1]
    assert pr["base"] == "main" and pr["branch"].startswith("gaia/") and pr["branch"] != "main"
    assert "Promotion approved by admin2@insightglobal.example: sprint 12" in pr["body"]
    pr_rows = g.store.select("gaia_audit_log", {"action": "platform:open_pull_request"})
    assert sorted(r["outcome"] for r in pr_rows) == ["attempt", "done"]
    assert "Dev validation: passed" in pr["body"]
    assert release.sync_release(g, pid).action == "waiting_for_merge"
    git.merge(out.pr_url)
    assert release.sync_release(g, pid).action == "merged"
    assert "prod" not in release.deployed(g, pid)
    assert not [d for d in _deployments(g, pid, "prod") if d["result"] == "deployed"]


def test_git_then_gaia_deploys_only_the_approved_merge(rel) -> None:
    g, rs, pid = rel
    g.cfg.pipelines.prod_deploy = "git_then_gaia"
    git = g.extras["git_ops"]
    out = release.promote(g, pid, PROMOTER)
    path = next(p for p in git_files(git, out.pr_url) if p.endswith(".sql"))
    git.merge(out.pr_url, edit={path: "-- hand edit\nSELECT 1"})
    refused = release.sync_release(g, pid)
    assert refused.action == "refused" and "isn't the approved code" in refused.messages[0]
    assert "prod" not in release.deployed(g, pid)

    # someone says no while the pull request is open
    out = release.promote(g, pid, PROMOTER)
    cur = items.get_current(g.store, "pipeline", pid)
    was = cur["status"]
    g.store.update("gaia_pipelines", {"status": "rejected"}, {"pipeline_id": pid, "is_current": True})
    git.merge(out.pr_url)
    refused = release.sync_release(g, pid)
    assert refused.action == "refused" and "rejected the schedule" in refused.messages[0]
    assert "prod" not in release.deployed(g, pid)
    g.store.update("gaia_pipelines", {"status": was}, {"pipeline_id": pid, "is_current": True})

    out = release.promote(g, pid, PROMOTER)
    git.merge(out.pr_url)
    refused = release.sync_release(g, pid)  # the checks and the schedule still wait for an answer
    assert refused.action == "refused" and "and the schedule first" in refused.messages[0]
    for x in g.store.select("gaia_pipeline_expectations", {"pipeline_id": pid, "is_current": True}):
        if x["status"] in items.WAITING:
            rs.approve("pipeline_expectation", str(x["expectation_id"]), ADMIN)
    rs.approve("pipeline", pid, ADMIN)

    out = release.promote(g, pid, PROMOTER)
    git.merge(out.pr_url)
    done = release.sync_release(g, pid)
    assert done.action == "released", done.messages
    prod = release.deployed(g, pid)["prod"]
    spec, files = g.pipeline_ops.current_spec(prod)
    assert spec.schema_ == "curated_prod"
    assert "databricks.yml" in files


def git_files(git, url):
    pr = git._pr(url)[1]
    d = git.root / "branches" / pr["branch"].replace("/", "__")
    return [str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()]


def test_gaia_mode_deploys_prod_after_promotion(rel) -> None:
    g, _, pid = rel
    g.cfg.pipelines.prod_deploy = "gaia"
    before = len(_deployments(g, pid, "prod"))
    out = release.promote(g, pid, PROMOTER)
    assert out.action == "released"
    writes = [
        r
        for r in g.store.select("gaia_audit_log", {"action": "platform:deploy_pipeline", "entity_id": pid})
        if (items.loads(r["after_json"], {}).get("target") or {}).get("env") == "prod"
    ]
    attempt = max((r for r in writes if r["outcome"] == "attempt"), key=lambda r: str(r["event_at"]))
    (done,) = [r for r in writes if items.loads(r["after_json"], {}).get("attempt") == attempt["event_id"]]
    assert done["outcome"] == "done" and done["actor"] == PROMOTER.name
    assert items.loads(attempt["after_json"], {})["approval"]  # names the promotion approval row
    rows = _deployments(g, pid, "prod")
    assert len(rows) == before + 1
    assert sum(r["result"] == "deployed" for r in rows) == 2  # git_then_gaia's release, then this one
    audit = [a["action"] for a in g.store.select("gaia_audit_log") if a["entity_id"] == f"{pid}:code"]
    assert "approve:promotion:gaia" in audit


def test_export_bundle_has_two_targets_with_different_catalogs(rel) -> None:
    g, _, pid = rel
    g.cfg.pipelines.prod_schema = "prod_cat.sales"
    z = zipfile.ZipFile(io.BytesIO(release.export(g, pid)))
    names = z.namelist()
    root = bundle.folder(load_spec(g, pid))
    assert f"{root}/databricks.yml" in names and any(n.endswith(".sql") for n in names)
    doc = yaml.safe_load(z.read(f"{root}/databricks.yml").decode().split("\n", 2)[2])
    t = doc["targets"]
    assert t["dev"]["variables"]["catalog"] != t["prod"]["variables"]["catalog"] == "prod_cat"
    job = next(iter(doc["resources"]["jobs"].values()))
    assert [x["task_key"] for x in job["tasks"]] == ["precheck", "refresh", "checks", "harvest"]
    assert doc["variables"]["gaia_checks_job"]["lookup"] == {"job": "gaia-pipe-checks"}


def test_run_now_runs_the_code_already_in_production(rel) -> None:
    """D-180: one load now, by an engineer, with no new deployment."""
    g, _, pid = rel
    before = len(_deployments(g, pid, "prod"))
    with pytest.raises(PermissionError):
        release.run_now(g, pid, ANALYST)
    out = release.run_now(g, pid, ADMIN, timeout_s=60)
    assert out.ok and out.action == "ran", out.messages
    assert len(_deployments(g, pid, "prod")) == before
