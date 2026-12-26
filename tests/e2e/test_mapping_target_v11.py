"""Existing targets, surrogate keys, audit columns, null policy and value checks
(spec 10.8 #1, #8, #9, #13, #14; acceptance 10.11 #4)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from gaia.domain import Actor, load_config
from gaia.domain.assets import AssetRef
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services.mapping.codegen import build_plan, validate
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.mapping.target import BATCH, import_target
from gaia.services.publish import auto_publish_hook
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
EXISTING = "gaia_demo.curated.dim_account"
SRC = "gaia_demo.erp2.cust_hdr"


@pytest.fixture(scope="module")
def tg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("target_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    # the customer's existing table: two rows, one of them a key the source also has, and a column Gaia
    # doesn't map
    g.engine.write_target(
        AssetRef.parse(EXISTING),
        "SELECT * FROM VALUES ('US01', 'K00001', 'Old Name', 'keep-me'), ('ZZ99', 'Z00001', 'Gone Co', 'x') "
        "AS t(company_code, customer_no, customer_name, legacy_flag)",
        "table",
        [],
    )
    g.collector.platform.primary_keys[EXISTING] = ["company_code", "customer_no"]
    g.collector.platform.set_comment(f"{EXISTING}.customer_name", "Customer legal name", actor="dba")
    return g, ReviewService(g.store, on_approved=auto_publish_hook(g))


def _approve_all(g, rs, project: str) -> None:
    pid = load_project(g, project).project_id
    for table, kind, key in (
        ("gaia_map_joins", "map_join", "join_id"),
        ("gaia_mappings", "mapping", "mapping_id"),
        ("gaia_map_filters", "map_filter", "filter_id"),
    ):
        for r in g.store.select(table, {"project_id": pid, "is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(kind, r[key], ADMIN)


def _plan(g, project: str):
    plan = build_plan(g, load_project(g, project))
    assert not isinstance(plan, list), plan
    return plan


def test_import_reads_columns_comments_and_primary_key(tg):
    g, _ = tg
    model = yaml.safe_load(import_target(g, EXISTING))
    assert model["existing_table"] == EXISTING and model["target"] == "dim_account"
    cols = {c["name"]: c for c in model["columns"]}
    assert set(cols) == {"company_code", "customer_no", "customer_name", "legacy_flag"}
    assert cols["company_code"]["business_key"] and cols["customer_no"]["business_key"]
    assert cols["customer_name"]["description"] == "Customer legal name"
    with pytest.raises(ValueError, match="no table"):
        import_target(g, "gaia_demo.curated.nope")


def test_existing_target_merges_only_after_approval(tg):
    g, rs = tg
    model = yaml.safe_load(import_target(g, EXISTING))
    model["columns"] = [c for c in model["columns"] if c["name"] != "legacy_flag"]  # Gaia leaves it alone
    create_project(g, "dim_account", yaml.safe_dump(model), [SRC], "eng")
    assert not propose(g, ["dim_account"]).errors
    _approve_all(g, rs, "dim_account")
    stats = job_codegen(g, projects=["dim_account"])
    assert stats.generated == ["dim_account"], stats
    art = g.store.select("gaia_map_artifacts", {"is_current": True, "target_entity": "dim_account"})[0]
    report = json.loads(art["validation_report_json"])
    gold = yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"]["dim_account"]
    assert art["write_mode"] == gold["write_mode"] and art["target_object"] == gold["existing_table"]
    assert report["business_keys"] == gold["business_keys"]
    assert report["checks"]["existing_table"]["ok"]
    assert report["checks"]["existing_table"]["left_alone"] == gold["left_alone"]
    assert "MERGE INTO" in art["code"] and "CREATE OR REPLACE TABLE" not in art["code"]
    before = g.engine.sql(f"SELECT COUNT(*) AS n FROM {g.engine.table_name(AssetRef.parse(EXISTING))}")
    assert before[0]["n"] == 2  # nothing changes before the artifact is approved
    rs.approve("map_artifact", art["artifact_id"], ADMIN)
    rows = {
        (r["company_code"], r["customer_no"]): r
        for r in g.engine.sql(f"SELECT * FROM {g.engine.table_name(AssetRef.parse(EXISTING))}")
    }
    gold = yaml.safe_load((ROOT / "demo/golden/mapping.yaml").read_text())["v11"]["dim_account"]
    assert len(rows) == gold["rows_after_merge"]  # every source key, plus the row the source doesn't have
    assert rows[("ZZ99", "Z00001")]["customer_name"] == "Gone Co"
    updated = rows[("US01", "K00001")]
    assert updated["customer_name"] != "Old Name" and updated["legacy_flag"] == "keep-me"


TARGET = """target: {name}
description: One row per ERP2 customer.
surrogate_key: {{name: account_sk, method: {method}}}
audit_columns: [_source_system, _source_tables, _loaded_at, _batch_id, _record_hash]
columns:
  - {{name: company_code, type: string, required: true, business_key: true}}
  - {{name: customer_no, type: string, required: true, business_key: true}}
  - {{name: customer_name, type: "string({width})"}}
  - {{name: email, type: string, null_policy: default, default: "'unknown'"}}
"""


def test_keys_audit_columns_and_null_policy(tg):
    g, rs = tg
    create_project(g, "acct_hash", TARGET.format(name="acct_hash", method="hash", width=60), [SRC], "eng")
    assert not propose(g, ["acct_hash"]).errors
    _approve_all(g, rs, "acct_hash")
    plan = _plan(g, "acct_hash")
    names = [n for n, _, _ in plan.columns]
    assert names[0] == "account_sk" and names[-5:] == [
        "_source_system",
        "_source_tables",
        "_loaded_at",
        "_batch_id",
        "_record_hash",
    ]
    assert "xxhash64('ERP2'" in plan.code_sql and BATCH in plan.code_sql
    report = validate(g, plan)
    assert report["status"] == "passed", report["checks"]
    assert report["checks"]["values_fit"]["ok"]
    rows = g.engine.sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT account_sk) AS sk, SUM(CASE WHEN email IS NULL THEN 1 ELSE 0 END) "
        f"AS nulls, SUM(CASE WHEN email = 'unknown' THEN 1 ELSE 0 END) AS dflt, MAX(_source_system) AS sys "
        f"FROM ({plan.select_sql}) x"
    )[0]
    assert rows["sk"] == rows["n"] and rows["nulls"] == 0 and rows["dflt"] > 0 and rows["sys"] == "ERP2"


def test_values_that_dont_fit_block_approval(tg):
    g, rs = tg
    create_project(g, "acct_narrow", TARGET.format(name="acct_narrow", method="hash", width=8), [SRC], "eng")
    assert not propose(g, ["acct_narrow"]).errors
    _approve_all(g, rs, "acct_narrow")
    report = validate(g, _plan(g, "acct_narrow"))
    assert report["status"] == "failed"
    assert report["checks"]["values_fit"]["truncated"]["customer_name"] > 0


def test_identity_key_is_created_then_loaded(tg):
    g, rs = tg
    create_project(g, "acct_id", TARGET.format(name="acct_id", method="identity", width=60), [SRC], "eng")
    assert not propose(g, ["acct_id"]).errors
    _approve_all(g, rs, "acct_id")
    stats = job_codegen(g, projects=["acct_id"])
    assert stats.generated == ["acct_id"], stats
    art = g.store.select("gaia_map_artifacts", {"is_current": True, "target_entity": "acct_id"})[0]
    assert "GENERATED ALWAYS AS IDENTITY" in art["code"] and "INSERT INTO" in art["code"]
    assert "batch_id = str(uuid.uuid4())" in art["code"]
    rs.approve("map_artifact", art["artifact_id"], ADMIN)
    out = g.engine.sql(
        f"SELECT MIN(account_sk) AS lo, MAX(account_sk) AS hi, COUNT(*) AS n, MAX(_batch_id) AS b "
        f"FROM {g.engine.table_name(AssetRef.parse(art['target_object']))}"
    )[0]
    assert out["lo"] == 1 and out["hi"] == out["n"] and out["b"] != BATCH


def test_the_rows_an_approval_leaves_out_are_shown_first(tg):
    """D-254: a filter and the code each show the exact rows once, and never take part in approving many."""
    from gaia.services import items
    from gaia.services.leftout import LookFirst
    from gaia.ui.model import AppModel

    g, _ = tg
    create_project(g, "acct_seen", TARGET.format(name="acct_seen", method="hash", width=60), [SRC], "eng")
    pid = load_project(g, "acct_seen").project_id
    assert not propose(g, ["acct_seen"]).errors
    m = AppModel(g, ADMIN)
    (f,) = [
        r
        for r in g.store.select("gaia_map_filters", {"is_current": True})
        if r["project_id"] == pid and r["status"] == "proposed"
    ]
    fid = f["filter_id"]
    assert m.bulk_approve("map_filter", [fid]).approved == []
    with pytest.raises(LookFirst) as look:
        m.approve("map_filter", fid)
    (part,) = look.value.parts
    assert part.total == f["rows_removed"] and part.rows and len(part.rows) == part.total
    assert {str(r["IS_TEST"]).upper() for r in part.rows} == {"Y"}
    assert items.get_current(g.store, "map_filter", fid)["status"] == "proposed"
    # having seen the window isn't a yes: closed and approved from another page, it comes back
    with pytest.raises(LookFirst):
        m.approve("map_filter", fid)
    with look.value.agreed():
        with pytest.raises(LookFirst):  # another condition leaves out other rows
            m.approve("map_filter", fid, edits={"filter_sql": "cust_hdr.IS_TEST = 'Y'"})
        m.approve("map_filter", fid)
    assert items.get_current(g.store, "map_filter", fid)["status"] == "approved"
    # and they can be looked at again afterwards
    assert [p.total for p in m.rows_left_out("map_filter", fid)] == [f["rows_removed"]]
    # a code list of this project's own table counts on its review step, and another table's doesn't
    before = m.code_lists_waiting(pid)
    base = {"status": "proposed", "is_current": True, "version": 1}
    for name, source in (("acct_codes", SRC), ("other_codes", "gaia_demo.crm.elsewhere")):
        g.store.insert(
            "gaia_ref_tables", [{**base, "ref_table_id": name, "name": name, "source_asset": source}]
        )
    assert m.code_lists_waiting(pid) == before + 1


def test_a_table_gaia_didnt_build_is_never_replaced(tg):
    from gaia.services.mapping.target import not_ours

    g, _ = tg
    assert "was not built by Gaia" in str(not_ours(g, SRC))
    assert not_ours(g, "gaia_demo.curated.nothing_here") is None
