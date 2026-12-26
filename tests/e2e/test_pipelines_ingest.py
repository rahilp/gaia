"""Pipelines slice 5: the ingestion advisor and the Auto Loader landing pipeline (spec 12.5)."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.domain.config import ExternalSource
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import ingest
from gaia.services.pipelines.draft import LANDING, draft, load_spec, pipeline_id
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
LAND = pipeline_id(LANDING)


@pytest.fixture(scope="module")
def ig(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_ingest")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    g.extras["data"] = data
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    job_setup(g, "pipelines")
    create_project(g, "crunchy_order", (ROOT / "demo/targets/order.yaml").read_text(),
                   ["gaia_demo.pos.txn_hdr", "gaia_demo.erp.loc"], "eng")  # fmt: skip
    assert not propose(g, ["crunchy_order"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "crunchy_order")), ADMIN)
    stats = draft(g, ["crunchy_order"])
    return g, stats


def _sources(g, pid: str) -> dict[str, dict]:
    return {
        r["asset_id"]: r
        for r in g.store.select("gaia_pipeline_sources", {"pipeline_id": pid, "is_current": True})
    }


def test_each_source_gets_one_path_with_reasons(ig):
    g, stats = ig
    sales = _sources(g, pipeline_id("Sales & Finance"))
    assert {a: r["ingestion_path"] for a, r in sales.items()} == {
        "gaia_demo.pos.txn_hdr": "unity_catalog",
        "gaia_demo.erp.loc": "unity_catalog",
    }
    assert all(r["status"] == "proposed" and items.loads(r["reasons_json"], []) for r in sales.values())

    land = _sources(g, LAND)
    drop = land["gaia_demo.curated.partner_visits_bronze"]
    assert drop["ingestion_path"] == "auto_loader" and drop["connector_type"] == "files:csv"
    gold = yaml.safe_load((ROOT / "demo/golden/pipelines.yaml").read_text())["external_sources"][0]
    ext = land[gold["landing_table"]]
    assert ext["ingestion_path"] == "flag" and "Mindbody" in ext["connector_type"]
    assert "doesn't exist yet" in items.loads(ext["gaps_json"], [])[0]
    assert any(gold["landing_table"] in f for f in stats.flagged)


def test_managed_sources_are_flagged_for_lakeflow_connect(ig):
    g, _ = ig
    g.cfg.pipelines.external_sources.append(
        ExternalSource(name="pos_sqlserver", system="SQL Server", landing_table="gaia_demo.landing.pos_raw")
    )
    try:
        got = {a.asset_id: a for a in ingest.advise(g, "gaia_demo", "curated", [], set(), landing=True)}
    finally:
        g.cfg.pipelines.external_sources.pop()
    a = got["gaia_demo.landing.pos_raw"]
    assert a.path == "lakeflow_connect" and "Lakeflow Connect" in " ".join(a.reasons)


def test_landing_pipeline_loads_each_file_once(ig):
    g, _ = ig
    from gaia.demo.changes import write_partner_drop

    spec = load_spec(g, LAND)
    d = spec.dataset("partner_visits_bronze")
    assert d.kind == "files" and d.layer == "bronze"
    sql = items.loads(items.get_current(g.store, "pipeline_artifact", f"{LAND}:code")["files_json"], {})[
        "transformations/bronze/partner_visits_bronze.sql"
    ]
    assert "FROM STREAM read_files(\n  '/Volumes/gaia_demo/landing/partner_feed'" in sql
    assert "schemaEvolutionMode => 'rescue'" in sql and "rescuedDataColumn => '_rescued_data'" in sql

    ops = g.pipeline_ops
    ref = ops.deploy(spec, {}, "dev")
    assert ops.validate(ref).ok
    per_file = yaml.safe_load((ROOT / "demo/golden/pipelines.yaml").read_text())["partner_drop"][
        "rows_per_file"
    ]
    ops.start_update(ref)
    count = "SELECT COUNT(*) AS n FROM curated.partner_visits_bronze"
    assert g.engine.sql(count)[0]["n"] == per_file
    ops.start_update(ref)  # no new files: nothing reloaded
    assert g.engine.sql(count)[0]["n"] == per_file
    from gaia.demo.changes import partner_dir

    first = max(p.stem.rsplit("_", 1)[1] for p in partner_dir(g.extras["data"]).glob("partner_visits_*.csv"))
    write_partner_drop(
        g.extras["data"], date.fromisoformat(first), batch=1
    )  # the day after the existing drop
    ops.start_update(ref)
    rows = g.engine.sql("SELECT _source_file, _rescued_data FROM curated.partner_visits_bronze")
    assert len(rows) == 2 * per_file and len({r["_source_file"] for r in rows}) == 2

    # a rebuild reads the files that are still in the folder: the rows of the others are shown first
    from gaia.services.pipelines import rebuild

    (loss,) = rebuild.losses(g, spec, [d.name], "dev")
    assert loss.why_not == "" and g.engine.sql(loss.parts[0].sql) == []
    gone = min(partner_dir(g.extras["data"]).glob("partner_visits_*.csv"))
    kept = gone.read_text()
    gone.unlink()
    (loss,) = rebuild.losses(g, spec, [d.name], "dev")
    lost = g.engine.sql(loss.parts[0].sql)
    assert len(lost) == per_file and {r["_source_file"].rsplit("/", 1)[1] for r in lost} == {gone.name}
    gone.write_text(kept)


def test_redraft_keeps_unchanged_source_rows(ig):
    g, _ = ig
    before = {
        r["source_id"]: r["version"] for r in g.store.select("gaia_pipeline_sources", {"is_current": True})
    }
    stats = draft(g, ["crunchy_order"])
    assert "gaia_landing" in stats.unchanged
    after = {
        r["source_id"]: r["version"] for r in g.store.select("gaia_pipeline_sources", {"is_current": True})
    }
    assert after == before
