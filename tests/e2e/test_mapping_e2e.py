"""Mapping module end to end on the demo data with the fake LLM (spec 10.7 acceptance criteria)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from evaluate import score_joins, score_mappings, score_ref_tables
from gaia.domain import Actor, AssetRef, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen, job_propose
from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.services.mapping.project import create_project
from gaia.services.mapping.writer import ArtifactNotWritable, publish_artifact
from gaia.services.publish import _copied, auto_publish_hook
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
CUSTOMER_SOURCES = ["gaia_demo.crm.mbr_mstr", "gaia_demo.crm.mbr_addr", "gaia_demo.erp.cust"]
ORDER_SOURCES = ["gaia_demo.pos.txn_hdr", "gaia_demo.erp.loc"]


@pytest.fixture(scope="module")
def mg(tmp_path_factory, demo_data):
    """Core + Quality + Mapping on a private copy of the demo data (targets get written into it)."""
    import conftest

    data = tmp_path_factory.mktemp("map_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    job_setup(g, "mapping")
    create_project(
        g, "crunchy_customer", (ROOT / "demo/targets/customer.yaml").read_text(), CUSTOMER_SOURCES, "eng"
    )
    create_project(g, "crunchy_order", (ROOT / "demo/targets/order.yaml").read_text(), ORDER_SOURCES, "eng")
    g.extras["propose_stats"] = job_propose(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


def review(g) -> ReviewService:
    return ReviewService(g.store, on_approved=auto_publish_hook(g))


def current(g, table: str) -> list[dict]:
    return g.store.select(table, {"is_current": True})


def approve_all(g, item_type: str, table: str, id_col: str) -> None:
    rv = review(g)
    for r in current(g, table):
        if r["status"] in ("proposed", "needs_owner"):
            rv.approve(item_type, r[id_col], ADMIN)


def test_mappings_match_golden_and_required_columns_are_handled(mg) -> None:
    stats = mg.extras["propose_stats"]
    assert (
        stats.mappings_proposed == 15 and not stats.invalid_expressions and stats.llm_calls == 5
    )  # mappings + grain per project, one crosswalk
    required = {"order": {"order_date", "gross_amount", "order_id"}, "customer": {"customer_id"}}
    score = score_mappings(current(mg, "gaia_mappings"), required)
    assert score.accuracy >= 0.6, score.as_dict()
    assert not score.required_unhandled
    for m in current(mg, "gaia_mappings"):
        assert len(json.loads(m["evidence_json"])) >= 2
        assert m["sample_type_ok"] is not None  # every expression ran on the sample


def test_member_status_uses_the_golden_reference_table(mg) -> None:
    assert not score_ref_tables(current(mg, "gaia_ref_tables"), mg.store.select("gaia_ref_values"))


def test_every_mapping_ai_call_names_what_it_sent(mg) -> None:
    """D-133: tables, columns and sample counts on each call row; never the values themselves."""
    chats = [c for c in mg.store.select("gaia_llm_calls") if c.get("call_kind") == "chat"]
    by = {c["purpose"]: c for c in chats}
    assert {"mappings", "crosswalks", "grain"} <= set(by)
    assert all(json.loads(c["tables_json"] or "[]") for c in chats), [
        c["purpose"] for c in chats if not json.loads(c["tables_json"] or "[]")
    ]
    cw = by["crosswalks"]
    assert cw["sample_values_sent"] > 0 and "gaia_demo.crm.mbr_mstr.MBR_STS_CD" in json.loads(
        cw["columns_json"]
    )
    for c in chats:
        if c["purpose"] == "mappings":  # source columns, qualified by their table
            tables = json.loads(c["tables_json"])
            assert any(col.startswith(f"{tables[0]}.") for col in json.loads(c["columns_json"]))


def test_join_plan_finds_golden_keys_with_match_rates(mg) -> None:
    score = score_joins(current(mg, "gaia_map_joins"))
    assert score.total == 2 and not score.missed, score.as_dict()


def test_nothing_is_created_before_approval(mg) -> None:
    approve_all(mg, "map_join", "gaia_map_joins", "join_id")
    approve_all(mg, "mapping", "gaia_mappings", "mapping_id")
    approve_all(mg, "ref_table", "gaia_ref_tables", "ref_table_id")
    stats = job_codegen(mg)
    assert sorted(stats.generated) == ["crunchy_customer", "crunchy_order"] and not stats.failed_validation
    arts = current(mg, "gaia_map_artifacts")
    assert len(arts) == 2
    for a in arts:
        assert a["status"] == "proposed" and a["validation_status"] == "passed"
        assert not mg.engine.table_exists(AssetRef.parse(a["target_object"]))
        with pytest.raises(ArtifactNotWritable):
            publish_artifact(mg, a)
        # the reviewed code names sources by their full three-part names and writes comments
        assert "`gaia_demo`.`" in a["code"] and "ALTER COLUMN" in a["code"]
    # generated code is never bulk-approved
    bulk = review(mg).bulk_approve("map_artifact", [a["artifact_id"] for a in arts], ADMIN)
    assert not bulk.approved and len(bulk.skipped) == 2
    # unchanged inputs: nothing regenerated
    assert sorted(job_codegen(mg).unchanged) == ["crunchy_customer", "crunchy_order"]


def test_validation_report_checks_rows_keys_and_types(mg) -> None:
    by_target = {a["target_entity"]: a for a in current(mg, "gaia_map_artifacts")}
    cust = items.loads(by_target["customer"]["validation_report_json"], {})
    checks = cust["checks"]
    assert all(c["ok"] for c in checks.values()), checks
    assert checks["row_count"]["target_rows"] == 1990  # 10 members with no ID are dropped
    assert checks["business_key_unique"]["distinct_keys"] == 1990
    order = items.loads(by_target["order"]["validation_report_json"], {})["checks"]
    assert order["row_count"]["target_rows"] == 8000  # the 40 duplicate transactions collapse


def test_the_order_kept_for_a_transaction_does_not_depend_on_the_order_rows_arrive_in(mg) -> None:
    """A transaction loaded twice at the same moment with two amounts: Spark kept whichever row it met first,
    so the target, and the check that compares it with the source, could differ from run to run (D-196)."""
    from pyspark.sql import functions as F

    from gaia.adapters.local.engine import get_spark
    from gaia.services.mapping.codegen import build_plan
    from gaia.services.mapping.project import load_project

    plan = build_plan(mg, load_project(mg, "crunchy_order"))
    assert not isinstance(plan, list), plan
    rank = next(ln for ln in plan.select_sql.splitlines() if "ROW_NUMBER()" in ln)
    order = rank.split("ORDER BY ", 1)[1].split(") AS _gaia_rn", 1)[0]
    # the newest load, then every other column of the target row in the model's order
    assert order == (
        "txn_hdr.LOAD_TS DESC, txn_hdr.MBR_ID, txn_hdr.C_O_D, txn_hdr.SHP_DT, txn_hdr.AMT, "
        "COALESCE(txn_hdr.RFND_AMT, 0), loc.LOC_NM, loc.REGION"
    )
    assert "the newest, then the first by every column" in rank
    assert order in plan.reconcile["source_sql"]  # the source side of the comparison keeps the same row

    spark = get_spark()
    hdr = mg.engine.table_name(AssetRef.parse("gaia_demo.pos.txn_hdr"))
    assert f"{hdr} AS " in plan.select_sql
    rows = spark.sql(f"SELECT * FROM {hdr}")
    twins = spark.sql(f"SELECT * FROM {hdr} ORDER BY TXN_ID LIMIT 25").withColumn("AMT", F.col("AMT") + 1)
    kept = {}
    try:
        for view, df in (("gaia_tie_a", rows.unionByName(twins)), ("gaia_tie_b", twins.unionByName(rows))):
            df.coalesce(1).createOrReplaceTempView(view)
            sql = plan.select_sql.replace(f"{hdr} AS ", f"{view} AS ")
            got = spark.sql(f"SELECT * FROM ({sql}) t ORDER BY order_id").collect()
            kept[view] = [tuple(r) for r in got]
    finally:
        for view in ("gaia_tie_a", "gaia_tie_b"):
            spark.catalog.dropTempView(view)
    assert len(kept["gaia_tie_a"]) == 8000 and kept["gaia_tie_a"] == kept["gaia_tie_b"]


def test_approval_writes_target_flows_meanings_and_target_rules_pass(mg) -> None:
    rv = review(mg)
    for a in current(mg, "gaia_map_artifacts"):
        rv.approve("map_artifact", a["artifact_id"], ADMIN)
    for a in current(mg, "gaia_map_artifacts"):
        assert a["status"] == "published", a.get("publish_error")
        ref = AssetRef.parse(a["target_object"])
        assert mg.engine.table_exists(ref)
    n = mg.engine.sql(
        f"SELECT COUNT(*) AS n FROM {mg.engine.table_name(AssetRef.parse('gaia_demo.curated.order'))}"
    )
    assert n[0]["n"] == 8000
    # each write is a platform write: attempt, then done with row counts, table version and batch (D-128, D-130)
    order = next(
        a for a in current(mg, "gaia_map_artifacts") if a["target_object"] == "gaia_demo.curated.order"
    )
    writes = mg.store.select(
        "gaia_audit_log", {"action": "platform:write_target", "entity_id": order["artifact_id"]}
    )
    (attempt,) = [w for w in writes if w["outcome"] == "attempt"]
    (done,) = [w for w in writes if w["outcome"] == "done"]
    a_after, d_after = json.loads(attempt["after_json"]), json.loads(done["after_json"])
    assert (
        d_after["attempt"] == attempt["event_id"] and a_after["target"]["object"] == "gaia_demo.curated.order"
    )
    assert d_after["batch_id"] == a_after["intended"]["batch_id"]
    assert d_after["rows_after"] == 8000 and d_after.get("rows_written", 8000) == 8000
    assert "table_version_after" in d_after
    # approved meanings flow to the target columns, with lineage evidence
    tm = [m for m in current(mg, "gaia_column_meanings") if m["asset_id"] == "gaia_demo.curated.customer"]
    assert len(tm) == 7 and all(m["status"] == "published" for m in tm)
    assert any("mbr_mstr" in e for m in tm for e in json.loads(m["evidence_json"]))
    # a built table starts with its source columns' comments: Gaia may replace those, not what a person wrote
    built = AssetRef.parse("gaia_demo.curated.customer")
    m = next(
        m
        for m in current(mg, "gaia_mappings")
        if m["target_entity"] == "customer" and json.loads(m["source_refs_json"])
    )
    asset, _, col = json.loads(m["source_refs_json"])[0].rpartition(".")
    mg.publisher.set_column_comment(AssetRef.parse(asset), col, "Said about the source")
    assert _copied(mg, built, m["target_column"], "Said about the source")
    assert not _copied(mg, built, m["target_column"], "Written by a person")
    # target-model rules are proposed for review, then pass on the written table
    rules = [r for r in current(mg, "gaia_dq_rules") if r["asset_id"].startswith("gaia_demo.curated.")]
    assert {r["rule_type"] for r in rules} >= {"not_null", "unique", "accepted_values"}
    for r in rules:
        rv.approve("dq_rule", r["rule_id"], ADMIN)
    run = job_run(mg, assets=["gaia_demo.curated.customer", "gaia_demo.curated.order"])
    assert run.assets == 2 and run.rules >= 3 and run.failed == 0 and not run.errors, run


def test_required_column_with_no_source_blocks_codegen(mg) -> None:
    target = (
        (ROOT / "demo/targets/order.yaml")
        .read_text()
        .replace(
            "columns:",
            "columns:\n  - { name: loyalty_tier, type: string, required: true, description: Loyalty programme tier }",
            1,
        )
    )
    create_project(
        mg, "crunchy_order_tier", target.replace("target: order", "target: order_tier"), ORDER_SOURCES, "eng"
    )
    job_propose(mg, projects=["crunchy_order_tier"])
    tier = [m for m in current(mg, "gaia_mappings") if m["target_column"] == "loyalty_tier"]
    assert len(tier) == 1 and tier[0]["status"] == "needs_owner" and tier[0]["question_for_owner"]
    stats = job_codegen(mg, projects=["crunchy_order_tier"])
    assert "crunchy_order_tier" in stats.waiting and not stats.generated
