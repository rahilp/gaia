"""Combining systems and precedence (spec 10.8 #5, #6; acceptance 10.11 #1)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.mapping.codegen import build_plan, validate
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.mapping.union import union_branches
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
TARGET = """target: customer_master
description: One row per customer across both ERPs.
key_collision: crosswalk
columns:
  - {name: customer_key, type: string, required: true, business_key: true, description: "Customer number"}
  - {name: customer_name, type: string, description: "Customer name"}
  - {name: region, type: string, description: "Sales region"}
  - {name: email, type: string, description: "Customer email address"}
"""
TABLES = {
    "gaia_mappings": ("mapping", "mapping_id"),
    "gaia_map_filters": ("map_filter", "filter_id"),
    "gaia_map_branches": ("map_branch", "branch_id"),
}


@pytest.fixture(scope="module")
def ug(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("union_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    create_project(g, "customer_master", TARGET, ["gaia_demo.erp.cust", "gaia_demo.erp2.cust_hdr"], "eng")
    stats = propose(g, ["customer_master"])
    assert not stats.errors
    rs = ReviewService(g.store)
    for table, (kind, idc) in TABLES.items():
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(kind, r[idc], ADMIN)
    return g, rs, load_project(g, "customer_master")


def _gold() -> dict:
    return yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"]["customer_master"]


def test_one_branch_per_system_with_collision_free_keys(ug):
    g, _, project = ug
    gold = _gold()
    assert [b.branch for b in union_branches(g, project)] == gold["systems"]
    key = g.store.select(
        "gaia_mappings", {"mapping_id": f"{project.project_id}:erp2:customer_key", "is_current": True}
    )[0]
    assert key["transform_expr"].startswith(f"COALESCE(cust_hdr.{gold['crosswalk']['column']}")
    assert f"{gold['crosswalk']['matched']} of {gold['crosswalk']['matched']}" in key["evidence_json"]


def test_precedence_per_conflicting_column_blocks_until_the_owner_decides(ug):
    g, rs, project = ug
    gold = _gold()["precedence"]
    rows = {r["target_column"]: r for r in g.store.select("gaia_map_precedence", {"is_current": True})}
    assert {c: (r["strategy"], json.loads(r["system_order_json"])) for c, r in rows.items()} == {
        c: (v["strategy"], v["order"]) for c, v in gold.items()
    }
    assert rows["customer_name"]["conflicts"] > 0 and rows["customer_name"]["status"] == "needs_owner"
    blocked = build_plan(g, project)
    assert isinstance(blocked, list) and all(p.startswith("precedence:") for p in blocked)
    for r in rows.values():
        rs.approve("map_precedence", r["precedence_id"], ADMIN)


def test_precedence_examples_are_masked(ug):
    """The "for example" lines are stored and shown: no raw customer keys or names (D-119)."""
    from gaia.domain.assets import AssetRef

    g, _, _ = ug
    ex = [
        e
        for r in g.store.select("gaia_map_precedence", {"is_current": True})
        for e in json.loads(r["evidence_json"] or "[]")
        if str(e).startswith("for example ")
    ]
    assert ex, "conflicts are illustrated"
    t = g.engine.table_name(AssetRef.parse("gaia_demo.erp.cust"))
    raw = {str(v) for r in g.engine.sql(f"SELECT CUST_NO, CUST_NM FROM {t}") for v in r.values() if v}
    assert not [e for e in ex for v in raw if len(v) > 3 and v in e]
    # nor a hidden name as "Aaaa Aaaaa": a person is told how many of them only look different (D-245)
    name = next(
        json.loads(r["evidence_json"])
        for r in g.store.select("gaia_map_precedence", {"is_current": True})
        if r["target_column"] == "customer_name"
    )
    assert "of them differ only in capitals or spaces" in name[1] and "Aaa" not in " ".join(name)


def test_union_has_no_duplicate_keys_and_reconciles(ug):
    g, _, project = ug
    gold = _gold()
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    assert ("_source_system", "string", "Source systems this row was built from") in plan.columns
    report = validate(g, plan)
    assert report["status"] == "passed", report["checks"]
    assert report["checks"]["business_key_unique"]["rows"] == gold["target_rows"]
    per = g.engine.sql(
        f"SELECT SUM(CASE WHEN _source_system LIKE '%erp2%' THEN 1 ELSE 0 END) AS erp2, "
        f"SUM(CASE WHEN concat(',', _source_system, ',') LIKE '%,erp,%' THEN 1 ELSE 0 END) AS erp "
        f"FROM ({plan.select_sql}) t"
    )[0]
    assert {k: int(v) for k, v in per.items()} == gold["rows_from"]
    # system of record: a conflicting name keeps the erp spelling
    clash = g.engine.sql(
        "SELECT c.CUST_NO, c.CUST_NM FROM `erp`.`cust` c JOIN `erp2`.`cust_hdr` h ON h.LEGACY_CUST_NO = c.CUST_NO "
        "WHERE h.CUST_NAME <> c.CUST_NM AND h.IS_TEST = 'N' LIMIT 1"
    )[0]
    got = g.engine.sql(
        f"SELECT customer_name FROM ({plan.select_sql}) t WHERE customer_key = '{clash['CUST_NO']}'"
    )
    assert got[0]["customer_name"] == clash["CUST_NM"]


def test_a_customer_one_system_holds_twice_gets_the_same_values_on_every_run(ug):
    """Two erp rows for one customer number, changed at the same moment, with two names: the system order
    alone left Spark to take whichever it met first (D-196)."""
    from pyspark.sql import functions as F

    from gaia.adapters.local.engine import get_spark

    g, _, project = ug
    plan = build_plan(g, project)
    assert not isinstance(plan, list)
    picks = [ln for ln in plan.select_sql.splitlines() if "first_value(" in ln]
    # within a system the newer row, then the first by every column of the target
    assert len(picks) == 3 and all(
        "_gaia_ts DESC NULLS LAST, `customer_name`, `region`, `email` ROWS" in ln for ln in picks
    )
    spark = get_spark()
    cust = "`erp`.`cust`"
    assert f"{cust} AS " in plan.select_sql
    rows = spark.sql(f"SELECT * FROM {cust}")
    twins = spark.sql(f"SELECT * FROM {cust} ORDER BY CUST_NO LIMIT 20").withColumn(
        "CUST_NM", F.concat(F.lit("!"), F.col("CUST_NM"))
    )
    got = {}
    try:
        for view, df in (("gaia_tie_a", rows.unionByName(twins)), ("gaia_tie_b", twins.unionByName(rows))):
            df.coalesce(1).createOrReplaceTempView(view)
            sql = plan.select_sql.replace(f"{cust} AS ", f"{view} AS ")
            got[view] = [
                tuple(r) for r in spark.sql(f"SELECT * FROM ({sql}) t ORDER BY customer_key").collect()
            ]
    finally:
        for view in ("gaia_tie_a", "gaia_tie_b"):
            spark.catalog.dropTempView(view)
    assert got["gaia_tie_a"] == got["gaia_tie_b"]
    assert sum(str(r[1]).startswith("!") for r in got["gaia_tie_a"]) == 20  # "!" sorts before any letter


def test_most_recent_strategy_orders_by_change_time(ug):
    g, rs, project = ug
    pid = f"{project.project_id}:region"
    rs.change("map_precedence", pid, ADMIN, edits={"strategy": "most_recent"})
    plan = build_plan(g, project)
    assert not isinstance(plan, list)
    assert "ORDER BY _gaia_ts DESC NULLS LAST" in plan.select_sql


def test_the_built_table_takes_only_what_both_systems_call_a_column(ug):
    """Live, load_timestamp was called "Updated Timestamp", the name of the last system's column. What one system
    marks as personal stays personal, whichever system is read last (D-241)."""
    from gaia.domain.assets import AssetRef
    from gaia.services.mapping.writer import flow_back_meanings

    g, _, project = ug
    refs: dict[tuple[str, str], tuple[str, str]] = {}
    for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True}):
        for ref in json.loads(m["source_refs_json"] or "[]")[:1]:
            asset, _, col = ref.rpartition(".")
            refs[(m["target_column"], asset.split(".")[1])] = (asset, col)

    def call(target: str, system: str, **values: str) -> None:
        asset, col = refs[(target, system)]
        where = {"asset_id": asset, "column_name": col, "is_current": True}
        assert g.store.select("gaia_column_meanings", where)
        g.store.update("gaia_column_meanings", values, where)

    said = next(c.description for c in project.model.columns if c.name == "customer_name") or ""
    call("region", "erp", business_name="Sales Territory")
    call("region", "erp2", business_name="Ship Region")
    for system in ("erp", "erp2"):
        # the name goes with the text it was written for, so the table's own column has to say the same
        call("customer_name", system, business_name="Account Name", description=said)
    call("region", "erp", pii="likely")
    call("region", "erp2", pii="none")
    target = AssetRef.parse("gaia_demo.curated.named")
    flow_back_meanings(g, project.project_id, target, "a@x")
    rows = g.store.select("gaia_column_meanings", {"asset_id": target.asset_id, "is_current": True})
    got = {r["column_name"]: r for r in rows}
    assert got["region"]["business_name"] == "Region"
    assert got["customer_name"]["business_name"] == "Account Name"
    assert got["region"]["pii"] == "likely"
    said = got["region"]["evidence_json"]
    assert "erp.cust." in said and "erp2.cust_hdr." in said
