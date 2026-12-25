"""Pipelines slice 3: AUTO CDC (SCD 1/2, snapshots, deletes, sequencing), unions and gold aggregations."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.domain.pipelines import FullRefreshRefused, PipelineSpec
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.filters import add_filter
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines.draft import draft, load_spec
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
MASTER = """target: customer_master
description: One row per customer across both ERPs.
key_collision: crosswalk
write_mode: merge
load: {scd_type: 2, deletes: hard}
columns:
  - {name: customer_key, type: string, required: true, business_key: true, description: "Customer number"}
  - {name: customer_name, type: string, description: "Customer name"}
  - {name: region, type: string, description: "Sales region"}
  - {name: email, type: string, description: "Customer email address"}
"""
ACCOUNT = """target: {name}
write_mode: merge
load: {{scd_type: 2, deletes: soft}}
columns:
  - {{name: company_code, type: string, required: true, business_key: true}}
  - {{name: customer_no, type: string, required: true, business_key: true}}
  - {{name: cust_name, type: string}}
  - {{name: email, type: string}}
"""
LINES = """target: order_line_latest
description: One row per ERP2 order line, latest load wins.
write_mode: append
load: {mode: incremental, watermark: loaded_ts}
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: order_no, type: string, required: true, business_key: true}
  - {name: line_no, type: int, required: true, business_key: true}
  - {name: qty, type: int}
  - {name: loaded_ts, type: timestamp}
"""
ORDER = """target: erp2_order
description: One row per ERP2 sales order.
grain: one row per order
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: order_no, type: string, required: true, business_key: true}
  - {name: customer_no, type: string}
  - {name: order_date, type: date}
  - {name: line_count, type: bigint}
  - {name: total_qty, type: bigint}
  - {name: order_amount, type: "decimal(12,2)"}
"""
TABLES = {
    "gaia_mappings": ("mapping", "mapping_id"),
    "gaia_map_joins": ("map_join", "join_id"),
    "gaia_map_filters": ("map_filter", "filter_id"),
    "gaia_map_branches": ("map_branch", "branch_id"),
    "gaia_map_precedence": ("map_precedence", "precedence_id"),
    "gaia_map_aggregations": ("map_aggregation", "aggregation_id"),
}
PROJECTS = {
    "customer_master": (MASTER, ["gaia_demo.erp.cust", "gaia_demo.erp2.cust_hdr"]),
    "erp2_account_h": (ACCOUNT.format(name="erp2_account_h"), ["gaia_demo.erp2.cust_hdr"]),
    "erp2_account_nf": (ACCOUNT.format(name="erp2_account_nf"), ["gaia_demo.erp2.cust_hdr"]),
    "order_line_latest": (LINES, ["gaia_demo.erp2.ord_line"]),
    "erp2_order": (ORDER, ["gaia_demo.erp2.ord_line"]),
}


def approve_all(g, rs) -> None:
    for table, (kind, idc) in TABLES.items():
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                if kind == "map_aggregation" and r["target_entity"] != "erp2_order":
                    continue  # only the order target is coarser than its source
                rs.approve(kind, r[idc], ADMIN)


@pytest.fixture(scope="module")
def cg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_cdc")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    g.extras["data"] = data
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    job_setup(g, "pipelines")
    for name, (yml, sources) in PROJECTS.items():
        create_project(g, name, yml, sources, "eng")
    assert not propose(g, list(PROJECTS)).errors
    add_filter(g, load_project(g, "erp2_account_h"), "gaia_demo.erp2.cust_hdr", "IS_DELETED <> 'Y'",
               "Soft-deleted customers leave the snapshot", "eng")  # fmt: skip
    rs = ReviewService(g.store)
    approve_all(g, rs)
    approve_all(g, rs)  # precedence is proposed once the branches are approved
    job_codegen(g)
    for name in PROJECTS:
        art = items.get_current(g.store, "map_artifact", artifact_id(load_project(g, name)))
        assert art is not None, name
        rs.approve("map_artifact", art["artifact_id"], ADMIN)
    stats = draft(g, list(PROJECTS))
    return g, stats


def _spec_with(g, dataset: str) -> PipelineSpec:
    for p in g.store.select("gaia_pipelines", {"is_current": True}):
        spec = load_spec(g, p["pipeline_id"])
        if any(d.name == dataset for d in spec.datasets):
            return spec
    raise AssertionError(f"no pipeline builds {dataset}")


def _files(g, pid: str) -> dict[str, str]:
    return items.loads(items.get_current(g.store, "pipeline_artifact", f"{pid}:code")["files_json"], {})


def _run(g, spec: PipelineSpec):
    ops = g.pipeline_ops
    ref = ops.deploy(spec, _files(g, spec.pipeline_id), "dev")
    res = ops.validate(ref)
    assert res.ok, res.errors
    return ref


def _rows(g, sql: str) -> list[dict]:
    g.engine.refresh()
    return g.engine.sql(sql)


def test_shapes_follow_the_load_pattern(cg):
    g, stats = cg
    kept = g.store.select("gaia_map_filters", {"project_id": load_project(g, "erp2_account_h").project_id})
    assert any("IS_DELETED" in r["filter_sql"] and r["status"] == "approved" for r in kept), [
        (r["filter_sql"], r["status"]) for r in kept
    ]
    waits = " ".join(r for rs in stats.waiting.values() for r in rs)
    assert "erp2_account_nf: soft deletes need an approved row filter" in waits

    master = _spec_with(g, "customer_master")
    d = master.dataset("customer_master")
    assert d.kind == "auto_cdc_snapshot" and d.scd_type == 2 and d.keys == ["customer_key"]
    names = {x.name for x in master.datasets}
    assert {"stg_customer_master_erp", "stg_customer_master_erp2", "stg_customer_master"} <= names
    sql = _files(g, master.pipeline_id)["transformations/silver/customer_master.sql"]
    assert "FROM SNAPSHOT" not in sql  # SQL reads a snapshot without a version once, then fails (D-231)
    flow = _files(g, master.pipeline_id)["transformations/silver/customer_master_flow.py"]
    compile(flow, "customer_master_flow.py", "exec")
    assert "dp.create_auto_cdc_from_snapshot_flow(" in flow
    assert "target='customer_master'," in flow and "source='stg_customer_master'," in flow
    assert "keys=['customer_key']," in flow and "stored_as_scd_type=2," in flow
    assert "'pipelines.reset.allowed' = 'false'" in sql
    stg = _files(g, master.pipeline_id)["transformations/staging/stg_customer_master.sql"]
    assert "FROM stg_customer_master_erp" in stg and "FROM stg_customer_master_erp2" in stg
    assert "CONSTRAINT `customer_key_present`" in stg  # checked on the source view
    assert "CONSTRAINT" not in sql

    latest = _spec_with(g, "order_line_latest").dataset("order_line_latest")
    assert latest.kind == "auto_cdc" and latest.sequence_by == "loaded_ts" and latest.scd_type == 1
    lsql = _files(g, _spec_with(g, "order_line_latest").pipeline_id)[
        "transformations/silver/order_line_latest.sql"
    ]
    assert "AS AUTO CDC INTO order_line_latest\nFROM STREAM(stg_order_line_latest)" in lsql
    assert "SEQUENCE BY `loaded_ts`\nSTORED AS SCD TYPE 1" in lsql

    gold = _spec_with(g, "erp2_order").dataset("erp2_order")
    assert gold.kind == "materialized_view" and gold.layer == "gold"


def test_two_erps_one_history_table(cg):
    g, _ = cg
    gold = yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"]["customer_master"]
    ops = g.pipeline_ops
    master = _spec_with(g, "customer_master")
    ref = _run(g, master)
    assert ops.update_status(ref, ops.start_update(ref)).state == "COMPLETED"
    first = _rows(g, "SELECT customer_key, __END_AT FROM curated_dev.customer_master")
    assert len(first) == gold["target_rows"] and all(r["__END_AT"] is None for r in first)
    assert len({r["customer_key"] for r in first}) == len(first)  # no duplicate business keys

    ops.start_update(ref)  # nothing changed: no new versions
    assert len(_rows(g, "SELECT 1 FROM curated_dev.customer_master")) == len(first)
    with pytest.raises(FullRefreshRefused):
        ops.start_update(ref, full_refresh=["*"])


def test_gold_aggregation_matches_the_mapping(cg):
    g, _ = cg
    ops = g.pipeline_ops
    spec = _spec_with(g, "erp2_order")
    ref = _run(g, spec)
    ops.start_update(ref)
    n = _rows(g, "SELECT COUNT(*) AS n FROM curated_dev.erp2_order")[0]["n"]
    art = items.get_current(g.store, "map_artifact", artifact_id(load_project(g, "erp2_order")))
    assert n == items.loads(art["validation_report_json"], {})["checks"]["row_count"]["target_rows"]


def test_soft_delete_and_address_change_version_the_account(cg):
    g, _ = cg
    from gaia.demo.changes import apply_change_batch

    ops = g.pipeline_ops
    spec = _spec_with(g, "erp2_account_h")
    ref = _run(g, spec)
    ops.start_update(ref)
    before = _rows(g, "SELECT * FROM curated_dev.erp2_account_h")
    changed = apply_change_batch(g.extras["data"])
    g.engine.refresh()
    ops.start_update(ref)
    rows = _rows(g, "SELECT company_code, customer_no, email, __END_AT FROM curated_dev.erp2_account_h")
    closed = [r for r in rows if r["__END_AT"] is not None]
    moved, deleted = set(changed["moved"]), set(changed["deleted"])
    assert len(closed) == len(moved) + len(deleted)  # a new email or a soft delete closes the version
    assert len(rows) == len(before) + len(moved)
    current = {(r["company_code"], r["customer_no"]) for r in rows if r["__END_AT"] is None}
    assert not current & deleted


def test_latest_row_per_key_from_a_stream(cg):
    g, _ = cg
    ops = g.pipeline_ops
    spec = _spec_with(g, "order_line_latest")
    ref = _run(g, spec)
    ops.start_update(ref)
    rows = _rows(g, "SELECT company_code, order_no, line_no FROM curated_dev.order_line_latest")
    keys = {(r["company_code"], r["order_no"], r["line_no"]) for r in rows}
    assert len(keys) == len(rows)
    src = _rows(
        g,
        "SELECT COUNT(DISTINCT COMPANY_CODE, ORDER_NO, LINE_NO) AS n FROM erp2.ord_line "
        "WHERE COMPANY_CODE IS NOT NULL AND ORDER_NO IS NOT NULL AND LINE_NO IS NOT NULL",
    )[0]["n"]
    assert len(rows) == src
