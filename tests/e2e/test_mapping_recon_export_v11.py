"""Reconciliation, the mapping document and change impact (spec 10.8 #15-#17; acceptance 10.11 #7, #8)."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items
from gaia.services.mapping.codegen import build_plan, validate
from gaia.services.mapping.export import document, to_markdown, to_xlsx
from gaia.services.mapping.impact import latest
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ORDER_SOURCES = ["gaia_demo.pos.txn_hdr", "gaia_demo.erp.loc"]


@pytest.fixture(scope="module")
def rg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("recon_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    create_project(g, "crunchy_order", (ROOT / "demo/targets/order.yaml").read_text(), ORDER_SOURCES, "eng")
    assert not propose(g, ["crunchy_order"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN)
    return g, rs


def _report(g) -> dict:
    plan = build_plan(g, load_project(g, "crunchy_order"))
    assert not isinstance(plan, list), plan
    return validate(g, plan)


def test_report_has_counts_monthly_sums_and_a_sample(rg):
    g, _ = rg
    report = _report(g)
    assert report["status"] == "passed", report["checks"]
    rec = report["checks"]["reconciliation"]
    assert rec["ok"] and report["checks"]["row_count"]["ok"]
    import yaml

    gold = yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"][
        "crunchy_order_reconciliation"
    ]
    months = {r["period"] for r in rec["amounts"]}
    assert len(months) >= 6 and {r["column"] for r in rec["amounts"]} == set(gold["amount_columns"])
    assert rec["distinct_keys"]["target"] == gold["distinct_keys"]
    assert all(r["ok"] and r["diff_pct"] == 0 for r in rec["amounts"])
    # 40 duplicate transaction ids are collapsed; the report says how much that removed
    assert sum(1 for r in rec["amounts"] if r.get("collapsed_duplicates")) > 0
    assert rec["distinct_keys"]["source"] == rec["distinct_keys"]["target"]
    assert rec["sample"]["rows"] == gold["sample_rows"] and not rec["sample"]["mismatches"]
    assert "gross_amount" in rec["sample"]["columns"]


def test_export_has_one_row_per_column_and_every_sheet(rg):
    g, _ = rg
    doc = document(g, "crunchy_order")
    model = load_project(g, "crunchy_order").model
    assert [r["Target column"] for r in doc["Columns"]] == [c.name for c in model.columns]
    assert doc["Joins"] and doc["Joins"][0]["Match rate"].endswith("%")
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(to_xlsx(doc)))
    assert {"Columns", "Joins", "Filters", "Precedence", "Business rules", "Reference tables"} <= set(
        wb.sheetnames
    )
    ws = wb["Columns"]
    assert ws.max_row == len(model.columns) + 1
    assert [c.value for c in ws[1]][:3] == ["Target column", "Type", "Required"]
    md = to_markdown(doc)
    assert (
        md.startswith("# Mapping document: crunchy_order")
        and "## Columns" in md
        and "## Business rules" in md
    )


def test_out_of_tolerance_fails_validation(rg):
    g, rs = rg
    m = next(
        r
        for r in g.store.select("gaia_mappings", {"is_current": True})
        if r["target_column"] == "gross_amount"
    )
    rs.change("mapping", m["mapping_id"], ADMIN, edits={"transform_expr": "AMT * 1.1"}, note="test")
    report = _report(g)
    rec = report["checks"]["reconciliation"]
    assert report["status"] == "failed" and not rec["ok"]
    bad = [r for r in rec["amounts"] if not r["ok"]]
    assert bad and all(
        r["column"] == "gross_amount" and r["diff_pct"] == pytest.approx(10, abs=0.01) for r in bad
    )
    assert rec["sample"]["mismatches"].get("gross_amount")
    rs.change("mapping", m["mapping_id"], ADMIN, edits={"transform_expr": m["transform_expr"]}, note="undo")
    assert _report(g)["status"] == "passed"


def test_schema_change_reopens_affected_mappings(rg):
    g, _ = rg
    p = load_project(g, "crunchy_order")
    row = g.store.select("gaia_map_projects", {"project_id": p.project_id})[0]
    snap = items.loads(row["source_snapshot_json"])
    txn = snap["gaia_demo.pos.txn_hdr"]
    # pretend the table looked different last time: AMT was a string and OLD_FLAG existed
    txn["hash"] = "before"
    txn["columns"] = {**txn["columns"], "AMT": "string", "OLD_FLAG": "string"}
    g.store.update(
        "gaia_map_projects", {"source_snapshot_json": json.dumps(snap)}, {"project_id": p.project_id}
    )
    stats = propose(g, ["crunchy_order"])
    assert stats.schema_changed == ["crunchy_order"] and stats.reopened >= 1
    imp = latest(g, p.project_id)
    assert imp["assets"]["gaia_demo.pos.txn_hdr"]["removed"] == ["OLD_FLAG"]
    assert "AMT" in imp["assets"]["gaia_demo.pos.txn_hdr"]["type_changed"]
    gross = next(
        r
        for r in g.store.select("gaia_mappings", {"is_current": True})
        if r["target_column"] == "gross_amount"
    )
    assert gross["mapping_id"] in imp["mappings"] and gross["status"] in ("proposed", "needs_owner")
    blocked = build_plan(g, p)
    assert isinstance(blocked, list) and any("gross_amount" in b for b in blocked)
    assert propose(g, ["crunchy_order"]).schema_changed == []  # recorded: not found twice
