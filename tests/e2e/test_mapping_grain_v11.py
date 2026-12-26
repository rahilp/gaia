"""Grain, row filters and aggregation (spec 10.8 #2, #4, #7; acceptance 10.11 #3)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.mapping.codegen import _added_up_twice, build_plan, validate
from gaia.services.mapping.filters import _only_test_rows, add_filter, measure, observations
from gaia.services.mapping.grain import (
    Term,
    aggregation_id,
    branch_id,
    build_aggregation,
    key_terms,
    rolled_up,
    rolled_up_refs,
)
from gaia.services.mapping.project import Project, create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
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
CUSTOMER = """target: erp2_customer
description: One row per ERP2 customer.
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: customer_no, type: string, required: true, business_key: true}
  - {name: customer_name, type: string}
"""


@pytest.fixture(scope="module")
def gg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("grain_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    create_project(g, "erp2_order", ORDER, ["gaia_demo.erp2.ord_line"], "eng")
    create_project(g, "erp2_customer", CUSTOMER, ["gaia_demo.erp2.cust_hdr"], "eng")
    stats = propose(g, ["erp2_order", "erp2_customer"])
    assert not stats.errors
    rs = ReviewService(g.store)
    for r in g.store.select("gaia_mappings", {"is_current": True}):
        if r["status"] in ("proposed", "needs_owner") and r["transform_type"] != "unmapped":
            rs.approve("mapping", r["mapping_id"], ADMIN)
    return g, rs


def _golden() -> dict:
    return yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"]


def _one(g, table: str, id_col: str, value: str) -> dict:
    return g.store.select(table, {id_col: value, "is_current": True})[0]


def test_grain_is_measured_and_described(gg):
    g, _ = gg
    gold = _golden()["erp2_order"]
    br = _one(g, "gaia_map_branches", "branch_id", branch_id(load_project(g, "erp2_order")))
    assert json.loads(br["grain_keys_json"]) == gold["source_grain_keys"]
    assert br["grain"].startswith("one row per")
    assert "aggregated" in br["rationale"]


def test_order_lines_into_order_header_is_blocked_then_aggregated(gg):
    g, rs = gg
    gold = _golden()["erp2_order"]
    project = load_project(g, "erp2_order")
    blocked = build_plan(g, project)
    assert isinstance(blocked, list) and blocked[0].startswith("grain:")

    agg = _one(g, "gaia_map_aggregations", "aggregation_id", aggregation_id(project))
    exprs = {a["target_column"]: a["expr"] for a in json.loads(agg["aggregates_json"])}
    assert exprs == gold["aggregates"]
    rs.approve("map_aggregation", agg["aggregation_id"], ADMIN)

    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    assert "GROUP BY" in plan.select_sql and "ROW_NUMBER" not in plan.select_sql
    report = validate(g, plan)
    assert report["checks"]["business_key_unique"]["ok"]
    assert report["checks"]["row_count"]["target_rows"] == gold["target_rows"]
    assert report["checks"]["row_count"]["ok"]
    total = g.engine.sql(f"SELECT SUM(order_amount) AS a, SUM(total_qty) AS q FROM ({plan.select_sql}) t")[0]
    src = g.engine.sql("SELECT SUM(LINE_AMT) AS a, SUM(QTY) AS q FROM `erp2`.`ord_line`")[0]
    assert float(total["a"]) == pytest.approx(float(src["a"]))
    assert int(total["q"]) == int(src["q"])


def test_test_records_are_filtered(gg):
    g, rs = gg
    gold = _golden()["erp2_customer"]["filter"]
    project = load_project(g, "erp2_customer")
    f = g.store.select("gaia_map_filters", {"project_id": project.project_id, "is_current": True})
    assert len(f) == 1 and f[0]["filter_sql"] == gold["sql"]
    assert f[0]["rows_removed"] == gold["rows_removed"]
    before = build_plan(g, project)
    assert not isinstance(before, list)
    rs.approve("map_filter", f[0]["filter_id"], ADMIN)
    plan = build_plan(g, project)
    assert not isinstance(plan, list)
    assert gold["sql"] in plan.select_sql
    report = validate(g, plan)
    assert report["checks"]["row_count"]["ok"]
    assert report["checks"]["row_count"]["driving_rows"] == 800 - gold["rows_removed"]


def test_a_pattern_made_from_a_hidden_name_doesnt_take_real_customers(gg):
    """The model sees "TEST CUSTOMER" as "[4 capitals] [8 capitals]", and ELLA ANDERSON looks the same (D-244)."""
    g, _ = gg
    project, src = load_project(g, "erp2_customer"), "gaia_demo.erp2.cust_hdr"
    obs = observations(g, project)
    seen = next(o for o in obs if o["kind"] == "test_values")
    assert seen["column"] == "CUST_NAME"

    def left_out(sql: str) -> int:
        return measure(g, project, src, _only_test_rows(g, project, obs, src, sql))[2]

    shape = "CUST_NAME IS NULL OR CUST_NAME NOT RLIKE '^[A-Z]{4} [A-Z]{8}$'"
    assert measure(g, project, src, shape)[2] > seen["rows_matching"]
    assert left_out(shape) == seen["rows_matching"]
    exact = "COALESCE(CUST_NAME, '') <> 'TEST CUSTOMER'"  # nothing real is lost, so it stays as it is
    assert _only_test_rows(g, project, obs, src, exact) == exact
    assert _only_test_rows(g, project, obs, src, "COALESCE(IS_TEST, 'N') <> 'Y'").startswith(
        "COALESCE(IS_TEST"
    )


def test_person_typed_filter_is_measured(gg):
    g, _ = gg
    project = load_project(g, "erp2_customer")
    row = add_filter(g, project, "gaia_demo.erp2.cust_hdr", "STATUS_CD <> 'X'", "Leave out purged", "eng")
    assert row["status"] == "proposed" and row["rows_removed"] > 0
    assert row["filter_sql"] == "cust_hdr.STATUS_CD <> 'X'"
    with pytest.raises(ValueError, match="doesn't work"):
        add_filter(g, project, "gaia_demo.erp2.cust_hdr", "NOPE = 1", "", "eng")


def _mapping(g, column: str) -> dict:
    rows = g.store.select(
        "gaia_mappings", {"project_id": load_project(g, "erp2_order").project_id, "is_current": True}
    )
    return next(r for r in rows if r["target_column"] == column)


def test_what_a_person_decides_after_the_roll_up_is_what_runs(gg):
    g, rs = gg
    project = load_project(g, "erp2_order")
    rs.change(
        "mapping",
        _mapping(g, "order_amount")["mapping_id"],
        ADMIN,
        edits={"transform_expr": "ord_line.LINE_AMT * 2"},
    )
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    assert rolled_up(g, project)["order_amount"] == "SUM(ord_line.LINE_AMT * 2)"
    total = g.engine.sql(f"SELECT SUM(order_amount) AS q FROM ({plan.select_sql}) t")[0]["q"]
    source = g.engine.sql("SELECT SUM(LINE_AMT) AS q FROM `erp2`.`ord_line`")[0]["q"]
    assert float(total) == pytest.approx(2 * float(source))
    # hidden values stay hidden when only the roll-up shows them
    assert rolled_up_refs(g, project, "order_amount") == ["gaia_demo.erp2.ord_line.LINE_AMT"]


def test_a_join_that_repeats_rows_later_is_not_added_up_twice(gg):
    g, _ = gg
    project = load_project(g, "erp2_order")
    line, head = "gaia_demo.erp2.ord_line", "gaia_demo.erp2.cust_hdr"
    both = Project(project.project_id, project.name, project.model, [line, head], "eng")
    join = {
        "left_asset": line,
        "right_asset": head,
        "join_type": "left",
        "keys_json": json.dumps([["COMPANY_CODE", "COMPANY_CODE"]]),
        "condition_sql": "ord_line.COMPANY_CODE = cust_hdr.COMPANY_CODE",
    }
    cols = {"ord_line": {"LINE_AMT"}, "cust_hdr": set()}

    def said(exprs: dict[str, str]) -> str | None:
        return _added_up_twice(g, both, line, [join], {}, [], exprs, cols)

    assert "more than once" in str(said({"order_amount": "SUM(ord_line.LINE_AMT)"}))
    assert said({"order_amount": "MAX(ord_line.LINE_AMT)", "n": "COUNT(DISTINCT ord_line.LINE_AMT)"}) is None


def test_a_key_worked_out_from_a_column_is_what_the_rows_are_grouped_by(gg):
    """Sales per day from the time of each sale: grouped by the time, there would be a row for every sale."""
    g, rs = gg
    project = load_project(g, "erp2_order")
    m = _mapping(g, "order_no")
    rs.change("mapping", m["mapping_id"], ADMIN, edits={"transform_expr": "SUBSTR(ord_line.ORDER_NO, 1, 4)"})
    line = "gaia_demo.erp2.ord_line"
    terms = key_terms(g, project, line)
    assert [t.sql if isinstance(t, Term) else t for t in terms][1] == "SUBSTR(ord_line.ORDER_NO, 1, 4)"
    made = build_aggregation(g, project, line, terms)
    assert "SUBSTR(ord_line.ORDER_NO, 1, 4)" in made["group_by"]
    assert "ord_line.ORDER_NO" not in made["group_by"]
    rs.change(
        "map_aggregation",
        aggregation_id(project),
        ADMIN,
        edits={
            "group_by_json": json.dumps(made["group_by"]),
            "aggregates_json": json.dumps(made["aggregates"]),
        },
    )
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    report = validate(g, plan)
    assert report["checks"]["business_key_unique"]["ok"], report["checks"]["business_key_unique"]


def test_a_count_nothing_fills_is_drafted_from_the_main_table(gg) -> None:
    """D-269: a model that finds no source for a count used to leave a person with an empty form."""
    from gaia.domain.contracts import MappingDecisionV2
    from gaia.services.mapping.propose import counted

    g, _ = gg
    p = load_project(g, "erp2_order")
    line = "gaia_demo.erp2.ord_line"
    t = next(c for c in p.model.columns if c.name == "line_count")
    none = MappingDecisionV2(
        target_column="line_count", transform_type="unmapped", confidence=0.1, rationale="-"
    )
    keys = {r for c in p.model.business_keys for r in _refs_of(g, p, c.name)}
    got = counted(g, p, line, t, none, keys)
    assert got.transform_type == "derive" and str(got.transform_expr).startswith("COUNT(")
    assert got.source_refs and not got.question_for_owner and got.confidence > 0.8
    other = t.model_copy(update={"name": "visit_count"})
    assert "Is that what it counts?" in str(counted(g, p, line, other, none, keys).question_for_owner)
    assert counted(g, p, line, t.model_copy(update={"name": "memo"}), none, keys) is none
    assert counted(g, p, line, t, none, set()) is none  # no known key: nothing says what to count per


def _refs_of(g, p, column: str) -> list[str]:
    rows = g.store.select("gaia_mappings", {"project_id": p.project_id, "is_current": True})
    return [
        r for x in rows if x["target_column"] == column for r in json.loads(x["source_refs_json"] or "[]")
    ]


def _found_nothing(g, project, column: str) -> dict:
    """A waiting draft that says nothing fills the column, as Gaia left them before it drafted the count itself."""
    from gaia.domain.enums import ActorType
    from gaia.services import items

    cur = next(
        r
        for r in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True})
        if r["target_column"] == column
    )
    items.add_version(
        g.store,
        "mapping",
        cur,
        {
            **{k: v for k, v in cur.items() if k not in ("version", "is_current")},
            "transform_type": "unmapped",
            "transform_expr": None,
            "source_refs_json": "[]",
            "status": "needs_owner",
            "reviewer": None,
            "reviewed_at": None,
        },
        actor="ai:test",
        actor_type=ActorType.AI,
        action="propose:ai",
    )
    return items.get_current(g.store, "mapping", cur["mapping_id"])


@pytest.mark.parametrize("required", [False, True])
def test_approving_or_rejecting_a_column_the_grouping_counts_keeps_the_count(gg, required) -> None:
    from gaia.services import items
    from gaia.services.mapping.grain import grouping_sql
    from gaia.ui.model import AppModel

    g, _ = gg
    m = AppModel(g, ADMIN)
    project = load_project(g, "erp2_order")
    next(c for c in project.model.columns if c.name == "line_count").required = required
    agg = items.get_current(g.store, "map_aggregation", aggregation_id(project))
    if agg["status"] not in ("approved", "published"):
        m.approve("map_aggregation", agg["aggregation_id"])

    draft = _found_nothing(g, project, "line_count")
    sql = grouping_sql(g.store, draft)
    assert sql.startswith("COUNT(")
    m.reject("mapping", draft["mapping_id"], "Not that")
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    assert rolled_up(g, project)["line_count"] == sql

    draft = _found_nothing(g, project, "line_count")
    m.approve("mapping", draft["mapping_id"])
    now = items.get_current(g.store, "mapping", draft["mapping_id"])
    assert (now["status"], now["transform_type"], now["transform_expr"]) == ("approved", "derive", sql)
    assert grouping_sql(g.store, now) == ""
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    assert (
        rolled_up(g, project)["line_count"] == sql
        and "NULL AS BIGINT) AS `line_count`" not in plan.select_sql
    )
    assert validate(g, plan)["checks"]["row_count"]["source_rows"] > 0
