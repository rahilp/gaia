"""Pipelines slice 8: an existing target table loads through a SQL job (a blocking check, then a MERGE)."""

from __future__ import annotations

import json
import shutil

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.domain.assets import AssetRef
from gaia.domain.pipelines import FullRefreshRefused
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.mapping.target import import_target
from gaia.services.pipelines import bundle, release
from gaia.services.pipelines.draft import draft, load_spec
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
EXISTING = "gaia_demo.curated.dim_account_sj"
SRC = "gaia_demo.erp2.cust_hdr"


@pytest.fixture(scope="module")
def sj(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_sqljob")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("mapping", "pipelines"):
        job_setup(g, m)
    g.engine.write_target(
        AssetRef.parse(EXISTING),
        "SELECT * FROM VALUES ('US01', 'K00001', 'Old Name', 'keep-me'), ('ZZ99', 'Z00001', 'Gone Co', 'x') "
        "AS t(company_code, customer_no, customer_name, legacy_flag)",
        "table",
        [],
    )
    g.collector.platform.primary_keys[EXISTING] = ["company_code", "customer_no"]
    model = yaml.safe_load(import_target(g, EXISTING))
    model["columns"] = [c for c in model["columns"] if c["name"] != "legacy_flag"]
    create_project(g, "sj_account", yaml.safe_dump(model), [SRC], "eng")
    assert not propose(g, ["sj_account"]).errors
    rs = ReviewService(g.store)  # no publish hook: only the pipeline writes the table
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN)
    job_codegen(g, projects=["sj_account"])
    rs.approve("map_artifact", artifact_id(load_project(g, "sj_account")), ADMIN)
    stats = draft(g, ["sj_account"])
    pid = next(
        r["pipeline_id"]
        for r in g.store.select("gaia_pipelines", {"is_current": True})
        if "jobs" in r["pipeline_id"]
    )
    return g, rs, pid, stats


def _rows(g):
    return {
        (r["company_code"], r["customer_no"]): r
        for r in g.engine.sql(f"SELECT * FROM {g.engine.table_name(AssetRef.parse(EXISTING))}")
    }


def test_existing_table_gets_a_sql_job(sj) -> None:
    g, _, pid, stats = sj
    spec = load_spec(g, pid)
    assert spec.style == "sql_job" and spec.name in stats.pipelines
    (d,) = spec.datasets
    assert d.kind == "merge_task" and d.target == EXISTING and d.keys == ["company_code", "customer_no"]
    files = items.loads(items.get_current(g.store, "pipeline_artifact", f"{pid}:code")["files_json"], {})
    assert set(files) == {f"tasks/{d.name}_check.sql", f"tasks/{d.name}_write.sql"}
    assert f"MERGE INTO {EXISTING} AS t" in files[f"tasks/{d.name}_write.sql"]
    assert "legacy_flag" not in files[f"tasks/{d.name}_write.sql"]
    yml = yaml.safe_load(bundle.databricks_yml(g, spec, version=1).split("\n", 2)[2])
    assert "pipelines" not in yml["resources"]
    keys = [t["task_key"] for t in next(iter(yml["resources"]["jobs"].values()))["tasks"]]
    assert keys == ["precheck", f"{d.name}_check", f"{d.name}_write", "checks", "harvest"]
    assert len(_rows(g)) == 2  # nothing written yet


def test_sql_job_merges_after_approval_and_leaves_other_columns(sj) -> None:
    g, rs, pid, _ = sj
    with pytest.raises(release.ReleaseError):
        release.deploy_dev(g, pid)
    rs.approve("pipeline_artifact", f"{pid}:code", ADMIN)
    out = release.deploy_dev(g, pid, timeout_s=60)
    assert out.ok, out.messages
    rows = _rows(g)
    assert len(rows) > 2 and rows[("ZZ99", "Z00001")]["customer_name"] == "Gone Co"
    assert rows[("US01", "K00001")]["customer_name"] != "Old Name"
    assert rows[("US01", "K00001")]["legacy_flag"] == "keep-me"


def test_an_append_adds_a_row_once_however_often_it_runs(sj) -> None:
    """D-279: every run read the sources whole and inserted all of it again."""
    g, _, pid, _ = sj
    ref = release.deployed(g, pid)["dev"]
    path = g.pipeline_ops._dir(ref.platform_id) / "spec.json"
    was = path.read_text()
    spec = json.loads(was)
    spec["datasets"][0]["properties"]["gaia.write_mode"] = "append"
    path.write_text(json.dumps(spec))
    table = g.engine.table_name(AssetRef.parse(EXISTING))

    def count() -> int:
        return int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])

    before = count()
    for _ in range(2):
        assert g.pipeline_ops.update_status(ref, g.pipeline_ops.start_update(ref)).state == "COMPLETED"
    assert count() == before and _rows(g)[("US01", "K00001")]["legacy_flag"] == "keep-me"
    path.write_text(was)


def test_blocking_check_stops_the_write(sj) -> None:
    g, _, pid, _ = sj
    ref = release.deployed(g, pid)["dev"]
    before = _rows(g)
    path = g.pipeline_ops._dir(ref.platform_id) / "spec.json"
    spec = json.loads(path.read_text())
    spec["datasets"][0]["expectations"].append({"name": "no_rows", "expr": "1 = 0", "action": "fail"})
    path.write_text(json.dumps(spec))
    uid = g.pipeline_ops.start_update(ref)
    st = g.pipeline_ops.update_status(ref, uid)
    assert st.state == "FAILED" and "no_rows" in (st.error or "")
    assert _rows(g) == before
    with pytest.raises(FullRefreshRefused, match="existing tables"):
        release.full_refresh(g, pid, ["*"], ADMIN)
    assert _rows(g) == before
