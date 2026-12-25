"""Reference (code) tables and code_map (spec 10.8 #11, #12; acceptance 10.11 #5)."""

from __future__ import annotations

import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.mapping import refdata
from gaia.services.mapping.codegen import build_plan, validate
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.quality.run import run_quality
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
TARGET = """target: erp2_account
description: One row per ERP2 customer account.
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: customer_no, type: string, required: true, business_key: true}
  - {name: account_status, type: string, description: "active, inactive, frozen, pending"}
"""


@pytest.fixture(scope="module")
def rg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("ref_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    for m in ("core",):
        job_setup(g, m)
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    job_setup(g, "mapping")
    create_project(g, "erp2_account", TARGET, ["gaia_demo.erp2.cust_hdr"], "eng")
    stats = propose(g, ["erp2_account"])
    assert not stats.errors, stats.errors
    return g, ReviewService(g.store)


def _mapping(g, col: str) -> dict:
    return next(r for r in g.store.select("gaia_mappings", {"is_current": True}) if r["target_column"] == col)


def _plan(g):
    plan = build_plan(g, load_project(g, "erp2_account"))
    assert not isinstance(plan, list), plan
    return plan


def test_status_maps_through_a_reference_table(rg):
    g, _ = rg
    m = _mapping(g, "account_status")
    assert m["transform_type"] == "code_map"
    assert "CODE_MAP('account-status'" in m["transform_expr"]
    assert m["ref_table_id"] == "account-status"
    ref = refdata.version_at(g.store, "account-status", live=True)
    assert ref is not None and ref["status"] == "needs_owner" and ref["default_value"] == "unknown"
    vals = {v["source_code"]: v["target_value"] for v in refdata.values(g.store, "account-status", 1)}
    assert vals == {"A": "active", "I": "inactive", "F": "frozen", "P": "pending", "X": None}
    assert any("X" in e and "unknown" in e for e in refdata.items.loads(ref["evidence_json"]))


def test_codegen_waits_for_the_reference_table(rg):
    g, rs = rg
    for r in g.store.select("gaia_mappings", {"is_current": True}):
        if r["status"] in ("proposed", "needs_owner") and r["transform_type"] != "unmapped":
            rs.approve("mapping", r["mapping_id"], ADMIN)
    blocked = build_plan(g, load_project(g, "erp2_account"))
    assert isinstance(blocked, list)
    assert any("account-status" in p and "approved" in p for p in blocked), blocked


def test_approved_table_compiles_and_alerts_on_unknown_codes(rg):
    g, rs = rg
    rs.approve("ref_table", "account-status", ADMIN)
    plan = _plan(g)
    assert "CASE CAST(" in plan.code_sql and "ELSE 'unknown'" in plan.code_sql
    assert "CODE_MAP" not in plan.code_sql
    report = validate(g, plan)
    assert report["status"] == "passed", report["checks"]
    rows = g.engine.sql(
        f"SELECT account_status, COUNT(*) AS n FROM ({plan.select_sql}) x GROUP BY account_status"
    )
    got = {r["account_status"]: int(r["n"]) for r in rows}
    assert set(got) == {"active", "inactive", "frozen", "pending", "unknown"}
    rule = g.store.select("gaia_dq_rules", {"rule_id": "ref-account-status", "is_current": True})[0]
    assert rule["status"] == "approved" and rule["rule_type"] == "accepted_values"
    assert sorted(refdata.items.loads(rule["params_json"])["values"]) == ["A", "F", "I", "P"]
    run_quality(g, ["gaia_demo.erp2.cust_hdr"])
    res = [r for r in g.store.select("gaia_dq_results") if r["rule_id"] == "ref-account-status"]
    assert res and not res[-1]["passed"] and res[-1]["rows_failed"] == got["unknown"]


def test_editing_values_makes_a_new_version_for_review(rg):
    g, rs = rg
    cur = refdata.version_at(g.store, "account-status")
    rows = [
        {"source_code": v["source_code"], "target_value": v["target_value"] or "closed"}
        for v in refdata.values(g.store, "account-status", int(cur["version"]))
    ]
    new = refdata.save_values(g.store, "account-status", rows, None, "eng")
    assert new["status"] == "proposed" and new["version"] == cur["version"] + 1
    # the approved version stays in force until the edit is approved
    assert "'X' THEN" not in _plan(g).code_sql
    rs.approve("ref_table", "account-status", ADMIN)
    assert "WHEN 'X' THEN 'closed'" in _plan(g).code_sql
    rule = g.store.select("gaia_dq_rules", {"rule_id": "ref-account-status", "is_current": True})[0]
    assert "X" in refdata.items.loads(rule["params_json"])["values"]


def test_approving_a_code_list_approves_the_words_on_the_page(rg):
    """D-258: a word changed on the page and not saved yet used to be left out of what was approved."""
    from gaia.ui.model import AppModel

    g, _ = rg
    m, cur = AppModel(g, ADMIN), refdata.version_at(g.store, "account-status")
    now = refdata.values(g.store, "account-status", int(cur["version"]))
    rows = [{**v, "target_value": "trial" if v["source_code"] == "P" else v["target_value"]} for v in now]
    got = m.approve_ref_values("account-status", rows, None)
    assert got["status"] == "approved" and got["version"] == cur["version"] + 1
    assert "WHEN 'P' THEN 'trial'" in _plan(g).code_sql
    with pytest.raises(PermissionError):
        AppModel(g, Actor(name="visitor@x.example")).approve_ref_values("account-status", rows, None)
    assert refdata.items.get_current(g.store, "ref_table", "account-status")["version"] == got["version"]
