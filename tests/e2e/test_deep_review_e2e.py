"""Fixes from the deep review (D-194), end to end on the demo data with local Spark and the fake LLM.

SQL that people or a model wrote never reads outside its table, one rule that can't run doesn't hide the
others, generated code can't be pointed at another table, and one unsafe formula stops the whole metric view.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from gaia.domain import Actor, AssetRef, load_config
from gaia.domain.contracts import RuleSpec
from gaia.factory import build_local
from gaia.jobs.core import job_discover as core_discover
from gaia.jobs.core import job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen, job_propose
from gaia.jobs.semantics import job_discover as kpi_discover
from gaia.services import items
from gaia.services.mapping.project import create_project
from gaia.services.publish import auto_publish_hook, publish_pending
from gaia.services.quality.drafting import import_yaml
from gaia.services.quality.executor import RuleToRun, evaluate_asset
from gaia.services.review import ReviewService
from gaia.services.semantics.decide import KPIChoice, certify, clean_dimensions

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="gaia-admin@insightglobal.example")
FINANCE = Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"])
TXN = "gaia_demo.pos.txn_hdr"
LOC = "gaia_demo.erp.loc"
OTHER = "gaia_demo.crm.mbr_mstr"  # a table none of the SQL below has any business reading
REVENUE = f"{TXN}:revenue"
VIEW = AssetRef.parse("gaia_demo.metrics.txn_hdr_metrics")


@pytest.fixture(scope="module")
def dg(tmp_path_factory, demo_data):
    """Core, Quality, Mapping (the order project) and Semantics on a private copy of the demo data."""
    import conftest

    data = tmp_path_factory.mktemp("deep_review_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    core_discover(g)
    job_profile(g)
    job_infer(g)
    for module in ("quality", "mapping", "semantics"):
        job_setup(g, module)
    kpi_discover(g)
    create_project(g, "crunchy_order", (ROOT / "demo/targets/order.yaml").read_text(), [TXN, LOC], "eng")
    job_propose(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)  # point the shared Spark catalog back at the session's demo data


@pytest.fixture()
def ran(dg, monkeypatch) -> list[str]:
    """Every statement the engine is given during the test."""
    seen: list[str] = []
    real = dg.engine.sql

    def spy(query: str, *a: Any, **k: Any) -> Any:
        seen.append(query)
        return real(query, *a, **k)

    monkeypatch.setattr(dg.engine, "sql", spy)
    return seen


def review(g) -> ReviewService:
    return ReviewService(g.store, on_approved=auto_publish_hook(g))


def current(g, table: str) -> list[dict]:
    return g.store.select(table, {"is_current": True})


def approve_all(g, item_type: str, table: str, id_col: str) -> None:
    rv = review(g)
    for r in current(g, table):
        if r["status"] in ("proposed", "needs_owner"):
            rv.approve(item_type, r[id_col], ADMIN)


def _table(g, asset: str) -> str:
    return str(g.engine.table_name(AssetRef.parse(asset)))


def _shape(g, asset: str) -> tuple[int, list[str]]:
    n = int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {_table(g, asset)}")[0]["n"])
    return n, [c.name for c in g.collector.describe(AssetRef.parse(asset)).columns]


# --- KPI "split by" text ------------------------------------------------------------------------------
def test_dimension_text_is_never_run_as_sql(dg, ran) -> None:
    other = _table(dg, OTHER)
    dims = [
        f"(SELECT MAX(MBR_ID) FROM {other})",  # a subquery on another table
        f"1 AS d FROM {other} WHERE (SELECT COUNT(*) FROM {other}) > 0 --",  # ends the statement its own way
        "secret('scope', 'key')",
        "C_O_D",
        "date_trunc('MONTH', C_O_D)",
    ]
    kept = clean_dimensions(dg, TXN, dims)
    assert [d["expr"] for d in kept] == ["C_O_D", "DATE_TRUNC('MONTH', C_O_D)"]  # written again as checked
    assert ran and not [q for q in ran if "mbr_mstr" in q.lower() or "secret" in q.lower()]


# --- quality rules ------------------------------------------------------------------------------------
def test_rule_sql_cannot_read_another_table(dg, ran) -> None:
    probe = {
        "id": "review_probe",
        "type": "custom_sql",
        "severity": "warn",
        "description": "reads members through a location rule",
        "params": {
            "dataset_sql": f"SELECT (SELECT COUNT(*) FROM {_table(dg, OTHER)} WHERE MBR_ID IS NOT NULL) > 5"
            " AS passed"
        },
    }
    stats = import_yaml(dg, yaml.safe_dump({"asset": LOC, "rules": [probe]}), "someone")
    assert stats.invalid == 1 and "own table" in stats.errors[0]
    assert not [r for r in current(dg, "gaia_dq_rules") if str(r["rule_id"]).endswith("review_probe")]
    assert not [q for q in ran if "mbr_mstr" in q.lower()]  # it was refused before any dry run


def test_one_rule_that_cannot_run_does_not_hide_the_others(dg) -> None:
    key = dg.collector.describe(AssetRef.parse(LOC)).columns[0].name
    rules = [
        {"id": "review_good", "type": "not_null", "column": key, "severity": "warn"},
        {  # Python's named group, which the engine spells another way: runs since it is translated
            "id": "review_named_group",
            "type": "pattern",
            "column": key,
            "severity": "warn",
            "params": {"regex": "(?P<n>.+)"},
        },
        {  # fine for Python, refused by the engine when the query runs: only this rule is at fault
            "id": "review_engine_refuses",
            "type": "pattern",
            "column": key,
            "severity": "warn",
            "params": {"regex": "^(a)?(?(1)b|c)$"},
        },
    ]
    stats = import_yaml(dg, yaml.safe_dump({"asset": LOC, "rules": rules}), "someone")
    assert not stats.invalid, stats.errors
    got = {str(r["rule_id"]).split(":")[-1]: r for r in current(dg, "gaia_dq_rules")}
    rows = _shape(dg, LOC)[0]
    for ok in ("review_good", "review_named_group"):
        assert got[ok]["dryrun_rows_checked"] == rows and got[ok]["dryrun_rows_failed"] == 0, got[ok]
        assert "could not run" not in got[ok]["evidence_json"]
    bad = got["review_engine_refuses"]
    assert bad["dryrun_rows_checked"] == 0 and "dry run: could not run" in bad["evidence_json"]


def test_date_rules_on_text_run_when_the_engine_is_strict(dg) -> None:
    """Databricks SQL warehouses raise on a bad cast (ANSI mode); local Spark does not unless told to."""
    asset = AssetRef.parse(LOC)
    schema = dg.collector.describe(asset)
    text = next(c.name for c in schema.columns if c.data_type.lower() == "string")
    rules = [
        RuleToRun("nf", 1, RuleSpec(id="nf", type="not_future", column=text)),
        RuleToRun("fr", 1, RuleSpec(id="fr", type="freshness", column=text, params={"max_age_hours": 24})),
        RuleToRun("nn", 1, RuleSpec(id="nn", type="not_null", column=text)),
    ]
    dg.engine.spark.conf.set("spark.sql.ansi.enabled", "true")
    try:
        ev = evaluate_asset(dg, asset, rules, schema=schema, with_samples=False)
    finally:
        dg.engine.spark.conf.set("spark.sql.ansi.enabled", "false")
    assert ev.row_pass_queries == 1 and not [r.error for r in ev.results if r.error]
    by_id = {r.rule_id: r for r in ev.results}
    assert by_id["nf"].rows_failed == 0 and by_id["nn"].rows_checked == ev.row_count > 0


# --- generated code -----------------------------------------------------------------------------------
def test_a_join_changed_after_approval_stops_the_code_instead_of_running(dg, ran) -> None:
    for item_type, table, id_col in (
        ("map_join", "gaia_map_joins", "join_id"),
        ("mapping", "gaia_mappings", "mapping_id"),
        ("ref_table", "gaia_ref_tables", "ref_table_id"),
    ):
        approve_all(dg, item_type, table, id_col)
    (join,) = current(dg, "gaia_map_joins")
    key = {"join_id": join["join_id"], "version": join["version"]}
    tampered = f"{join['condition_sql']}) CROSS JOIN {_table(dg, OTHER)} x ON (1 = 1"
    dg.store.update("gaia_map_joins", {"condition_sql": tampered}, key)  # not through the app
    try:
        stats = job_codegen(dg, projects=["crunchy_order"])
    finally:
        dg.store.update("gaia_map_joins", {"condition_sql": join["condition_sql"]}, key)
    assert not stats.generated and "join condition" in " ".join(stats.waiting["crunchy_order"])
    assert not current(dg, "gaia_map_artifacts")
    assert not [q for q in ran if "CROSS JOIN" in q]


def test_generated_code_cannot_be_pointed_at_another_table(dg) -> None:
    stats = job_codegen(dg, projects=["crunchy_order"])
    assert stats.generated == ["crunchy_order"] and not stats.failed_validation
    (art,) = current(dg, "gaia_map_artifacts")
    aid, target = art["artifact_id"], AssetRef.parse(art["target_object"])
    before = _shape(dg, OTHER)
    # 1. not while approving: the checks ran on this SQL, this target and this write mode
    with pytest.raises(ValueError, match="not editable"):
        review(dg).approve("map_artifact", aid, ADMIN, edits={"target_object": OTHER, "write_mode": "table"})
    assert items.get_current(dg.store, "map_artifact", aid)["status"] == "proposed"
    # 2. not by changing the stored row: what is written must be what was checked
    key = {"artifact_id": aid, "version": art["version"]}
    dg.store.update("gaia_map_artifacts", {"target_object": OTHER}, key)
    out = review(dg).approve("map_artifact", aid, ADMIN)  # publishes on approval
    row = items.get_current(dg.store, "map_artifact", aid)
    assert out["status"] == "approved" and row["status"] == "approved"
    assert "no longer matches the code that was checked" in row["publish_error"]
    assert _shape(dg, OTHER) == before and not dg.engine.table_exists(target)
    # 3. the untouched artifact still builds
    dg.store.update("gaia_map_artifacts", {"target_object": art["target_object"]}, key)
    sweep = publish_pending(dg, ["map_artifact"])
    assert sweep.published == 1 and not sweep.errors
    assert items.get_current(dg.store, "map_artifact", aid)["status"] == "published"
    assert dg.engine.table_exists(target) and _shape(dg, OTHER) == before


# --- the metric view ----------------------------------------------------------------------------------
def test_one_unsafe_formula_stops_the_whole_metric_view(dg, ran, monkeypatch) -> None:
    rows = certify(
        dg,
        review(dg),
        REVENUE,
        FINANCE,
        [
            KPIChoice("Gross revenue", "v1"),
            KPIChoice("Net revenue", "v2", definition="Transaction amount minus refunds, by order date."),
        ],
    )
    assert [r["status"] for r in rows] == ["published", "published"], [r.get("publish_error") for r in rows]
    live = dg.publisher.get_metric_view(VIEW)
    gross, net = (next(r for r in rows if r["name"] == n) for n in ("Gross revenue", "Net revenue"))
    # A formula that got into the store without the checks (an older version, or a change made outside the app)
    unsafe = f"{net['expression_sql']} + (SELECT COUNT(*) FROM {_table(dg, OTHER)})"
    dg.store.update(
        "gaia_kpis", {"expression_sql": unsafe}, {"kpi_id": net["kpi_id"], "version": net["version"]}
    )
    written: list[Any] = []
    real = dg.publisher.create_metric_view
    monkeypatch.setattr(
        dg.publisher, "create_metric_view", lambda *a, **k: (written.append(a), real(*a, **k))[1]
    )
    ran.clear()
    # Publishing another KPI writes every measure of the view in one statement, the unsafe one included
    changed = review(dg).change(
        "kpi", gross["kpi_id"], FINANCE, edits={"business_definition": "All sales, before refunds."}
    )
    row = items.get_current(dg.store, "kpi", gross["kpi_id"])
    assert changed["version"] == gross["version"] + 1 and row["status"] == "approved"
    assert "the formula of Net revenue can't be used" in row["publish_error"]
    assert not written and dg.publisher.get_metric_view(VIEW) == live
    assert not [q for q in ran if "mbr_mstr" in q.lower()]
