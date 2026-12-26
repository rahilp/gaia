"""Pipelines slice 4: quarantine tables, validation datasets and post-update dataset rules (spec 12.7)."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.jobs.pipelines import job_checks
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines.draft import draft, load_spec, pipeline_id
from gaia.services.publish import auto_publish_hook
from gaia.services.quality.drafting import import_yaml
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
LINES = """target: order_line_dq
description: One row per ERP2 order line, as it arrives.
write_mode: append
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: order_no, type: string, required: true, business_key: true}
  - {name: line_no, type: int, required: true, business_key: true}
  - {name: order_date, type: date}
  - {name: qty, type: int}
"""
RULES = """asset: gaia_demo.curated.order_line_dq
rules:
  - {id: order_number_present, type: not_null, column: order_no, severity: error}
  - {id: order_date_not_future, type: not_future, column: order_date, severity: error}
  - {id: one_row_per_line, type: unique_combination, params: {columns: [company_code, order_no, line_no]}, severity: warn}
"""
PID = pipeline_id("General")


@pytest.fixture(scope="module")
def qg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_quality")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    g.extras["data"] = data
    for m in ("core",):
        job_setup(g, m)
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    create_project(g, "erp2_lines", LINES, ["gaia_demo.erp2.ord_line"], "eng")
    assert not propose(g, ["erp2_lines"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN)
    job_codegen(g)
    built = ReviewService(g.store, on_approved=auto_publish_hook(g))  # Mapping builds the table rules are for
    built.approve("map_artifact", artifact_id(load_project(g, "erp2_lines")), ADMIN)
    draft(g, ["erp2_lines"])
    ops = g.pipeline_ops
    ref = ops.deploy(load_spec(g, PID), _files(g), "dev")
    ops.start_update(ref)
    g.engine.refresh()
    stats = import_yaml(g, RULES, "eng")
    assert stats.proposed == 3, stats.errors
    for r in g.store.select(
        "gaia_dq_rules", {"asset_id": "gaia_demo.curated.order_line_dq", "is_current": True}
    ):
        if r["rule_id"].rsplit(":", 1)[-1] in RULES:  # not the ones Mapping proposed for its table
            rs.approve("dq_rule", r["rule_id"], ADMIN)
    assert draft(g, ["erp2_lines"]).pipelines == ["gaia_general"]
    return g, rs


def _files(g) -> dict[str, str]:
    return items.loads(items.get_current(g.store, "pipeline_artifact", f"{PID}:code")["files_json"], {})


def test_rules_become_expectations_quarantine_and_checks(qg):
    g, _ = qg
    spec = load_spec(g, PID)
    exps = {e.name: e for e in spec.dataset("order_line_dq").expectations}
    assert exps["order_number_present"].action == "quarantine"
    assert exps["order_date_not_future"].action == "quarantine"
    assert "order_no_present" not in exps  # the approved not_null rule covers the key
    assert len(spec.post_update_rules) == 1 and spec.post_update_rules[0].endswith("one_row_per_line")

    files = _files(g)
    q = files["transformations/silver/order_line_dq_quarantine.sql"]
    assert "CREATE OR REFRESH STREAMING TABLE order_line_dq_quarantine" in q
    assert "FROM (SELECT * FROM STREAM(stg_order_line_dq)) q" in q
    assert "IF(NOT (NOT COALESCE(" in q and "'order_date_not_future'" in q
    check = files["transformations/validation/order_line_dq_key_check.sql"]
    assert "CREATE OR REFRESH MATERIALIZED VIEW order_line_dq_key_check" in check
    assert "HAVING COUNT(*) > 1" in check and "EXPECT (rows_per_key = 1)" in check


def test_bad_rows_are_quarantined_with_reasons_and_good_rows_load(qg):
    g, _ = qg
    from gaia.demo.changes import inject_bad_rows

    ops = g.pipeline_ops
    spec = load_spec(g, PID)
    ref = ops.deploy(spec, _files(g), "dev")
    assert ops.validate(ref).ok, ops.validate(ref).errors
    before = g.engine.sql("SELECT COUNT(*) AS n FROM curated_dev.order_line_dq")[0]["n"]
    inject_bad_rows(g.extras["data"], now=datetime.now(UTC) + timedelta(days=1))
    g.engine.refresh()
    uid = ops.start_update(ref)
    assert ops.update_status(ref, uid).state == "COMPLETED"
    g.engine.refresh()
    q = g.engine.sql("SELECT ORDER_NO, _gaia_failed_rules FROM curated_dev.order_line_dq_quarantine")
    reasons = (
        {r["ORDER_NO"]: r["_gaia_failed_rules"] for r in q}
        if q and "ORDER_NO" in q[0]
        else {r.get("order_no"): r["_gaia_failed_rules"] for r in q}
    )
    assert reasons == {None: "order_number_present", "SO999999": "order_date_not_future"}
    assert (
        g.engine.sql("SELECT COUNT(*) AS n FROM curated_dev.order_line_dq")[0]["n"] == before
    )  # nothing bad loaded
    assert g.engine.sql("SELECT COUNT(*) AS n FROM curated_dev.order_line_dq_key_check")[0]["n"] == 0


def test_a_person_can_look_at_the_rows_that_were_set_aside(qg):
    from gaia.ui.model import AppModel

    g, _ = qg
    (got,) = AppModel(g, ADMIN).rows_aside(PID, "dev")
    assert got["seen"].rows, got["seen"].why
    assert got["table"].endswith("curated_dev.order_line_dq_quarantine") and got["of"]
    assert sorted(got["checks"].values()) == [1, 1] and got["seen"].total == 2 and len(got["seen"].rows) == 2
    assert got["seen"].masked and got["table"].split(".")[-1] in got["seen"].query
    assert AppModel(g, ADMIN).rows_aside(PID, "prod") == []


def test_dataset_rules_run_after_the_update_with_a_pipe_run_id(qg):
    g, _ = qg
    ops = g.pipeline_ops
    ref = ops.deploy(load_spec(g, PID), _files(g), "dev")
    uid = ops.start_update(ref)
    stats = job_checks(g, pipeline=PID, update_id=uid)
    assert stats.run_id == f"pipe:{uid}" and stats.rules == 1 and not stats.errors, stats
    rows = g.store.select("gaia_dq_results", {"run_id": f"pipe:{uid}"})
    assert any(str(r["rule_id"]).endswith("one_row_per_line") and r["passed"] for r in rows)
