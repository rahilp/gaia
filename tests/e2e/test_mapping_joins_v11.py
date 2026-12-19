"""Joins v1.1 (spec 10.8 #3; acceptance 10.11 #2): composite keys, row impact, fan-out guard and fixes."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items
from gaia.services.mapping.joins import plan, revise_join, write_joins
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.sqlbuild import from_clause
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
    assert json.loads(row["keys_json"]) == gold["keys"]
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
    hist = items.history(g.store, "map_join", jid)
    assert len(hist) >= 3


def test_bad_filter_is_explained(jg):
    g, project, _ = jg
    with pytest.raises(ValueError, match="doesn't run"):
        revise_join(g, project, _join(g)["join_id"], ENGINEER.name, join_filter_sql="cust_addr.NOPE = 1")
