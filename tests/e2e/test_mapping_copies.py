"""Exact copies of rows in a source, and a mapping that no longer fits the grouping. The demo's transactions hold 40
rows twice, and a monthly summary added both up without a word."""

from __future__ import annotations

import json
import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items, leftout
from gaia.services.mapping import copies, regroup
from gaia.services.mapping.codegen import CodegenStats, build_plan, generate_project
from gaia.services.mapping.filters import current
from gaia.services.mapping.grain import aggregation_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.ui.build import _compared
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
TXN = "gaia_demo.pos.txn_hdr"
TARGET = """target: store_month
description: Sales of each store in each month.
grain: one row per store and month
columns:
  - {name: store_no, type: string, required: true, business_key: true}
  - {name: month_date, type: date, required: true, business_key: true}
  - {name: total_amount, type: "decimal(14,2)"}
"""
SQL = {
    "store_no": "txn_hdr.LOC_NO",
    "month_date": "DATE_TRUNC('month', txn_hdr.C_O_D)",
    "total_amount": "txn_hdr.AMT",
}


@pytest.fixture(scope="module")
def made(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("copies_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    p = create_project(g, "store_month", TARGET, [TXN], "eng")
    assert not propose(g, ["store_month"]).errors
    m = AppModel(g, ADMIN)
    for r in g.store.select("gaia_mappings", {"project_id": p.project_id, "is_current": True}):
        m.review.approve("mapping", r["mapping_id"], ADMIN, edits={"transform_expr": SQL[r["target_column"]]})
    for r in g.store.select("gaia_map_branches", {"project_id": p.project_id, "is_current": True}):
        m.review.approve("map_branch", r["branch_id"], ADMIN)
    project = load_project(g, "store_month")
    grouping = {
        "group_by_json": json.dumps([SQL["store_no"], SQL["month_date"]]),
        "aggregates_json": json.dumps(
            [{"target_column": "total_amount", "expr": "SUM(txn_hdr.AMT)", "note": "summed"}]
        ),
    }
    m.review.approve("map_aggregation", aggregation_id(project), ADMIN, edits=grouping)
    return g, m, project


def _generate(g, project) -> tuple[CodegenStats, dict | None]:
    stats = CodegenStats()
    row = generate_project(g, project, stats)
    return stats, json.loads(row["validation_report_json"]) if row else None


def _mapping(g, project, column: str) -> dict:
    rows = g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True})
    return next(r for r in rows if r["target_column"] == column)


def test_copies_are_found_when_the_mapping_is_drafted_and_wait_for_a_person(made):
    g, m, project = made
    row = copies.answer(g, project, TXN)
    assert row is not None and row["status"] == "proposed"
    assert (row["rows_total"], row["rows_removed"]) == (8040, 40)
    assert "recommends leaving the extra copies out" in row["rationale"]
    assert row not in current(g, project)  # it has no condition, so nothing reads it as one

    stats, report = _generate(g, project)
    assert report is None and "40 exact copies" in stats.waiting["store_month"][0]

    with pytest.raises(leftout.LookFirst) as seen:  # the rows are shown before anything is decided
        m.approve("map_filter", row["filter_id"])
    assert seen.value.parts[0].total == 40 and len(seen.value.parts[0].rows) == 40
    assert m.item("map_filter", row["filter_id"])["editable"] == []
    with pytest.raises(ValueError, match="no condition to change"):
        m.review.approve("map_filter", row["filter_id"], ADMIN, edits={"filter_sql": "1 = 1"})


def test_counting_the_copies_is_said_beside_the_totals(made):
    g, m, project = made
    fid = copies.copies_id(project, TXN)
    m.reject("map_filter", fid, "Every row counts, the copies too.")
    _, report = _generate(g, project)
    assert report is not None and report["status"] == "passed"
    (found,) = report["checks"]["copies"]["tables"]
    assert (found["rows"], found["copies"], found["left_out"]) == (8040, 40, False)
    whole, once = (
        float(g.engine.sql(f"SELECT SUM(AMT) AS a FROM ({q}) t")[0]["a"])
        for q in ("SELECT * FROM `pos`.`txn_hdr`", "SELECT DISTINCT * FROM `pos`.`txn_hdr`")
    )
    (amount,) = found["amounts"]
    assert amount["with_copies"] == pytest.approx(whole, abs=0.01)
    assert amount["without_copies"] == pytest.approx(once, abs=0.01)
    said = {r[0]: r for r in _compared(report["checks"], True)}
    assert said["Exact copies of rows in txn_hdr"][1] == "40 of 8,040"
    assert "Counted, as decided" in said["Exact copies of rows in txn_hdr"][3]
    assert "The copies add" in said["Total amount without the copies"][3]
    m.reopen_item("map_filter", fid)
    assert _generate(g, project)[1] is None  # asked again, so the code waits again


def test_left_out_copies_are_not_in_the_table_and_the_source_side_agrees(made):
    g, m, project = made
    leftout.agreeing(m.approve, "map_filter", copies.copies_id(project, TXN))
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    assert "SELECT DISTINCT *" in plan.select_sql
    _, report = _generate(g, project)
    assert report is not None and report["status"] == "passed"
    got = float(g.engine.sql(f"SELECT SUM(total_amount) AS a FROM ({plan.select_sql}) t")[0]["a"])
    once = float(g.engine.sql("SELECT SUM(AMT) AS a FROM (SELECT DISTINCT * FROM `pos`.`txn_hdr`) t")[0]["a"])
    assert got == pytest.approx(once, abs=0.01)
    assert report["checks"]["row_count"]["source_rows"] == 8000
    assert report["left_out"][0]["rows"] == 40 and "One of each stays" in report["left_out"][0]["why"]
    said = {r[0]: r for r in _compared(report["checks"], True)}
    assert "Left out, as decided" in said["Exact copies of rows in txn_hdr"][3]


def test_a_mapping_that_leaves_the_grouping_is_stopped_with_the_grouping_that_fits(made):
    g, m, project = made
    month = _mapping(g, project, "month_date")["mapping_id"]
    edit = {"transform_expr": "CAST(DATE_TRUNC('month', txn_hdr.C_O_D) AS DATE)"}
    with pytest.raises(regroup.NotGrouped) as x:
        m.change_item("mapping", month, edit)
    (change,) = x.value.fix.changes
    assert change.column == "month_date" and change.group and change.was
    assert _mapping(g, project, "month_date")["transform_expr"] == SQL["month_date"]  # nothing was saved
    with x.value.agreed():
        m.change_item("mapping", month, edit)
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    agg = items.get_current(g.store, "map_aggregation", aggregation_id(project))
    assert agg["status"] == "approved" and len(json.loads(agg["group_by_json"])) == 2
    assert m.grouping_fix(project.project_id) is None


def test_code_that_waits_for_the_grouping_has_a_way_on(made):
    """What was saved before Gaia looked at the grouping: the step that writes the code offers the same."""
    g, m, project = made
    store = _mapping(g, project, "store_no")["mapping_id"]
    m.review.change(
        "mapping", store, ADMIN, edits={"transform_expr": "TRIM(txn_hdr.LOC_NO) || txn_hdr.PMT_TYP"}
    )
    assert "add them to the group-by" in build_plan(g, project)[0]
    fix = m.grouping_fix(project.project_id)
    assert fix is not None and fix.changes[0].column == "store_no"
    m.fix_grouping(project.project_id)
    assert not isinstance(build_plan(g, project), list)


def test_sql_that_does_not_run_on_the_data_is_said_when_it_is_saved(made):
    g, m, project = made
    amount = _mapping(g, project, "total_amount")["mapping_id"]
    with pytest.raises(ValueError, match="doesn't run"):
        m.change_item("mapping", amount, {"transform_expr": "MAP(txn_hdr.AMT, 1) + 1"})
    m.change_item("mapping", amount, {"transform_expr": "txn_hdr.AMT * 1"})
    now = _mapping(g, project, "total_amount")
    assert now["sample_type_ok"] and json.loads(now["validation_json"])["compiled"]
