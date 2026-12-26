"""Joins v1.1 (spec 10.8 #3; acceptance 10.11 #2): composite keys, row impact, fan-out guard and fixes."""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path

import pytest

from gaia.adapters.local.engine import get_spark
from gaia.domain import Actor, AssetRef, load_config
from gaia.domain.assets import ColumnSchema
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items
from gaia.services.mapping.joins import plan, revise_join, write_joins
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.sqlbuild import from_clause, one_row_per_key
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
HDR, ADDR = "gaia_demo.erp2.cust_hdr", "gaia_demo.erp2.cust_addr"
TARGET = """target: customer_account
description: One row per ERP2 customer account.
grain: one row per company and customer number
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: customer_no, type: string, required: true, business_key: true}
  - {name: customer_name, type: string}
  - {name: city, type: string}
"""


class _Stats:
    joins_kept = 0
    joins_proposed = 0


@pytest.fixture(scope="module")
def jg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("joins_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    create_project(g, "erp2_customer", TARGET, [HDR, ADDR], "eng")
    project = load_project(g, "erp2_customer")
    edges, unjoined = plan(g, project, HDR)
    assert not unjoined
    write_joins(g, project, edges, "owner@crunchyfit.example", _Stats())
    return g, project, edges[0]


def _join(g) -> dict:
    pid = load_project(g, "erp2_customer").project_id
    return g.store.select("gaia_map_joins", {"project_id": pid, "is_current": True})[0]


def _golden() -> dict:
    import yaml

    return yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"]["customer_account"][
        "joins"
    ][0]


def test_composite_key_and_row_impact(jg):
    g, _, _ = jg
    gold = _golden()
    row = _join(g)
    assert sorted(json.loads(row["keys_json"])) == sorted(gold["keys"])  # the order says nothing
    assert bool(row["fan_out"]) is gold["fan_out"]
    assert "COMPANY_CODE" in row["condition_sql"]
    imp = json.loads(row["row_impact_json"])
    assert imp["left_rows"] == gold["left_rows"] and imp["left_join_rows"] > gold["left_rows"]
    assert imp["dropped_by_inner"] == 0


def test_fan_out_is_blocked_with_a_fix(jg):
    g, project, _ = jg
    row = _join(g)
    assert row["fan_out"]
    fixes = json.loads(row["fix_json"])["options"]
    gold = _golden()["fix"]
    assert fixes[0]["kind"] == gold["kind"] and fixes[0]["sql"] == gold["sql"]
    rs = ReviewService(g.store)
    with pytest.raises(ValueError, match="multiplies rows"):
        rs.approve("map_join", row["join_id"], ENGINEER)

    fixed = revise_join(g, project, row["join_id"], ENGINEER.name, fix="filter")
    assert not fixed["fan_out"]
    assert json.loads(fixed["row_impact_json"])["left_join_rows"] == 800
    approved = rs.approve("map_join", row["join_id"], ENGINEER)
    sql = from_clause(g, project, HDR, [approved])
    assert "AND (cust_addr.ADDR_TYPE = 'PRI')" in sql
    n = g.engine.sql(f"SELECT COUNT(*) AS n {sql}")[0]["n"]
    assert n == 800


def test_dedupe_fix_and_inner_join(jg):
    g, project, _ = jg
    jid = _join(g)["join_id"]
    revise_join(g, project, jid, ENGINEER.name, join_filter_sql="")  # back to the fan-out
    assert _join(g)["fan_out"]
    deduped = revise_join(g, project, jid, ENGINEER.name, fix="dedupe", join_type="inner")
    assert not deduped["fan_out"] and deduped["join_type"] == "inner"
    sql = from_clause(g, project, HDR, [deduped])
    assert "INNER JOIN" in sql and "_gaia_rn = 1" in sql
    assert g.engine.sql(f"SELECT COUNT(*) AS n {sql}")[0]["n"] == 800
    # the address kept for a customer is the first by every column, so it is the same on every run (D-196)
    order = sql.split("ORDER BY ", 1)[1].split(") AS _gaia_rn", 1)[0]
    names = [c.name for c in g.collector.describe(AssetRef.parse(ADDR)).columns]
    assert len(names) > 3 and all(f"`{n}`" in order for n in names), order
    hist = items.history(g.store, "map_join", jid)
    assert len(hist) >= 3


def test_a_row_filter_is_applied_before_one_row_is_kept_for_each_key(jg):
    """Every customer has a primary address and some a billing one, which sorts first and so is the row kept.
    Filtering after that pick would leave those customers without an address, though they have a primary
    one (D-198)."""
    g, project, _ = jg
    deduped = {**_join(g), "join_type": "left"}  # one address row per customer, from the test before
    assert json.loads(deduped["fix_json"])["applied"] == "dedupe"
    alias = project.aliases()[ADDR]
    count = f"SELECT COUNT(*) AS n, COUNT({alias}.ADDR_TYPE) AS m, MAX({alias}.ADDR_TYPE) AS t"
    primary = f"({alias}.ADDR_TYPE = 'PRI')"
    both = {**deduped, "join_filter_sql": primary[1:-1]}
    first = g.engine.sql(f"{count} {from_clause(g, project, HDR, [both])}")[0]
    assert (first["n"], first["m"], first["t"]) == (800, 800, "PRI")  # the join's own filter goes first too
    before = {k: v for k, v in json.loads(deduped["fix_json"]).items() if k != "own_filter"}
    old = {**both, "fix_json": json.dumps(before)}  # as approved before: it doesn't change by itself
    picked_first = g.engine.sql(f"{count} {from_clause(g, project, HDR, [old])}")[0]
    assert picked_first["n"] == 800 and 0 < picked_first["m"] < 800  # what filtering after the pick loses
    got = g.engine.sql(
        f"{count} {from_clause(g, project, HDR, [deduped], narrowed={ADDR.lower(): [primary]})}"
    )[0]
    assert (got["n"], got["m"], got["t"]) == (800, 800, "PRI")


def test_the_row_kept_for_a_key_does_not_depend_on_the_order_rows_arrive_in():
    """Two address rows for one customer that changed at the same moment: Spark kept whichever it met first,
    so the city a customer was joined to could be another one on the next run (D-196)."""
    spark = get_spark()
    t = dt.datetime(2026, 1, 5, 9, 30)
    rows = [
        ("C1", t, "Boston", 2, ["b"], {"k": 1}),
        ("C1", t, "Austin", 9, ["a"], {"k": 2}),  # same customer and time: the first by CITY is kept
        ("C1", t - dt.timedelta(days=1), "Aaa", 0, [], {}),  # older, so never kept
        ("C2", t, "Denver", 1, ["x"], {"k": 1}),
        ("C2", t, "Denver", 1, ["x"], {"k": 0}),  # only the map differs, which Spark sorts as text
        ("C3", None, "Erie", 5, None, None),
        ("C3", None, None, 7, None, None),  # no time on either: a missing city comes first
    ]
    ddl = "CUST_NO STRING, CHG_TS TIMESTAMP, CITY STRING, N INT, TAGS ARRAY<STRING>, ATTRS MAP<STRING,INT>"
    kept = {}
    try:
        for view, ordered in (("gaia_tie_a", rows), ("gaia_tie_b", rows[::-1])):
            df = spark.createDataFrame(ordered, ddl).coalesce(1)
            df.createOrReplaceTempView(view)
            cols = [ColumnSchema(name=f.name, data_type=f.dataType.simpleString()) for f in df.schema]
            one = one_row_per_key(view, ["CUST_NO"], "CHG_TS", cols)
            got = spark.sql(f"SELECT * FROM {one} AS a ORDER BY CUST_NO").collect()
            kept[view] = [(r.CUST_NO, r.CITY, r.N, r.ATTRS) for r in got]
    finally:
        for view in ("gaia_tie_a", "gaia_tie_b"):
            spark.catalog.dropTempView(view)
    assert kept["gaia_tie_a"] == kept["gaia_tie_b"]
    assert kept["gaia_tie_a"] == [
        ("C1", "Austin", 9, {"k": 2}),
        ("C2", "Denver", 1, {"k": 0}),
        ("C3", None, 7, None),
    ]


def test_bad_filter_is_explained(jg):
    g, project, _ = jg
    with pytest.raises(ValueError, match="doesn't run"):
        revise_join(g, project, _join(g)["join_id"], ENGINEER.name, join_filter_sql="cust_addr.NOPE = 1")
