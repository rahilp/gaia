"""Rows without a business key in a pipeline (D-199).

A pipeline keeps such rows in so the key check can quarantine them (12.11). Before the check ran they were
ranked by key like every other row, so all of them but one were dropped unseen; in a target built from several
systems they were merged by key first and came out as one row with one customer's name and another's email.
And a key made of two source columns was never empty: without a customer number it was the company code,
which every such row shared, so they were loaded as one customer.
"""

from __future__ import annotations

import dataclasses
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id, build_plan
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines.draft import draft, load_spec
from gaia.services.publish import auto_publish_hook
from gaia.services.quality.drafting import import_yaml
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
BOTH = """target: customer_all
description: One row per customer across both ERPs.
key_collision: crosswalk
write_mode: table
columns:
  - {name: customer_key, type: string, required: true, business_key: true, description: "Customer number"}
  - {name: customer_name, type: string, description: "Customer name"}
  - {name: region, type: string, description: "Sales region"}
  - {name: email, type: string, description: "Customer email address"}
"""
ONE = """target: erp_customer_t
description: One row per ERP customer.
write_mode: table
columns:
  - {name: customer_no, type: string, required: true, business_key: true, description: "Customer number"}
  - {name: customer_name, type: string, description: "Customer name"}
  - {name: region, type: string, description: "Sales region"}
"""
PROJECTS = {
    "customer_all": (BOTH, ["gaia_demo.erp.cust", "gaia_demo.erp2.cust_hdr"]),
    "erp_customer_t": (ONE, ["gaia_demo.erp.cust"]),
}
TABLES = {
    "gaia_mappings": ("mapping", "mapping_id"),
    "gaia_map_joins": ("map_join", "join_id"),
    "gaia_map_filters": ("map_filter", "filter_id"),
    "gaia_map_branches": ("map_branch", "branch_id"),
    "gaia_map_precedence": ("map_precedence", "precedence_id"),
}
BLANK_RULE = """asset: gaia_demo.curated.erp_customer_t
rules:
  - {id: customer_no_filled, type: not_null, column: customer_no, params: {treat_blank_as_null: true}, severity: error}
"""
# Four customers nobody can tell apart by key: two in each ERP. No two of them share a value.
ERP = [
    {"CUST_NO": None, "CUST_NM": "No Key One", "REGION": "N1"},
    {"CUST_NO": None, "CUST_NM": "No Key Two", "REGION": None},
]
ERP2 = [
    {"CUST_NO": None, "LEGACY_CUST_NO": None, "CUST_NAME": "No Key Three", "EMAIL": "three@example.com", "REGION": None},
    {"CUST_NO": None, "LEGACY_CUST_NO": None, "CUST_NAME": None, "EMAIL": "four@example.com", "REGION": "N4"},
]  # fmt: skip
ARRIVED = {
    ("No Key One", "N1", None, "erp"),
    ("No Key Two", None, None, "erp"),
    ("No Key Three", None, "three@example.com", "erp2"),
    (None, "N4", "four@example.com", "erp2"),
}


def _approve_all(g, rs) -> None:
    for table, (kind, idc) in TABLES.items():
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(kind, r[idc], ADMIN)


def _add_rows(path: Path, new: list[dict[str, Any]], stamp: str) -> None:
    """Append rows shaped like the table's first row, loaded now."""
    t = pq.read_table(path)
    rows = t.to_pylist()
    now = datetime.now(UTC).replace(microsecond=0)
    pq.write_table(
        pa.Table.from_pylist(rows + [{**rows[0], stamp: now, **n} for n in new], schema=t.schema), path
    )


@pytest.fixture(scope="module")
def ug(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_unkeyed")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    g.extras["data"] = data
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    for name, (yml, sources) in PROJECTS.items():
        create_project(g, name, yml, sources, "eng")
    assert not propose(g, list(PROJECTS)).errors
    rs = ReviewService(g.store)
    _approve_all(g, rs)
    _approve_all(g, rs)  # precedence is proposed once the branches are approved
    job_codegen(g)
    for name in PROJECTS:
        art = items.get_current(g.store, "map_artifact", artifact_id(load_project(g, name)))
        assert art is not None, name
        ReviewService(g.store, on_approved=auto_publish_hook(g)).approve(  # Mapping builds the table
            "map_artifact", art["artifact_id"], ADMIN
        )
    stats = draft(g, list(PROJECTS))
    assert not stats.waiting, stats.waiting
    return g, rs


def _spec(g):
    for p in g.store.select("gaia_pipelines", {"is_current": True}):
        spec = load_spec(g, p["pipeline_id"])
        if any(d.name == "customer_all" for d in spec.datasets):
            assert any(d.name == "erp_customer_t" for d in spec.datasets)
            return spec
    raise AssertionError("no pipeline builds customer_all")


def _files(g) -> dict[str, str]:
    pid = _spec(g).pipeline_id
    return items.loads(items.get_current(g.store, "pipeline_artifact", f"{pid}:code")["files_json"], {})


def _run(g) -> None:
    ops = g.pipeline_ops
    ref = ops.deploy(_spec(g), _files(g), "dev")
    res = ops.validate(ref)
    assert res.ok, res.errors
    assert ops.update_status(ref, ops.start_update(ref)).state == "COMPLETED"
    g.engine.refresh()


def _count(g, table: str) -> int:
    return int(g.engine.sql(f"SELECT COUNT(*) AS n FROM curated_dev.{table}")[0]["n"])


def test_reviewed_mapping_code_is_word_for_word_what_it_was(ug):
    """Only pipelines keep rows without a key in. The reviewed code leaves them out in each source's SELECT,
    as before, so nothing a reviewer approved is written again."""
    g, _ = ug
    one = build_plan(g, load_project(g, "erp_customer_t"))
    both = build_plan(g, load_project(g, "customer_all"))
    assert not isinstance(one, list) and not isinstance(both, list)
    assert one.select_sql.endswith("FROM src WHERE _gaia_rn = 1")
    assert "WHERE cust.CUST_NO IS NOT NULL" in one.select_sql
    assert both.select_sql.endswith("FROM r WHERE _gaia_rn = 1")
    assert "  FROM u\n)" in both.select_sql and both.select_sql.count("UNION ALL") == 1  # the two systems
    assert both.select_sql.count(" IS NOT NULL") == 2  # each system's SELECT leaves its keyless rows out


def test_a_key_of_two_columns_is_empty_when_a_part_is(ug):
    g, _ = ug
    erp2 = next(
        str(m["transform_expr"])
        for m in g.store.select("gaia_mappings", {"is_current": True, "target_column": "customer_key"})
        if str(m["branch_id"]).endswith(":erp2")
    )
    assert "concat_ws" not in erp2.lower()
    rows = g.engine.sql(
        f"SELECT {erp2} AS k FROM VALUES ('US01', 'K1', NULL), ('US01', NULL, NULL), (NULL, NULL, NULL), "
        "('US01', NULL, 'C9') AS cust_hdr(COMPANY_CODE, CUST_NO, LEGACY_CUST_NO)"
    )
    assert [r["k"] for r in rows] == ["ERP2:US01-K1", None, None, "C9"]


def test_the_pipeline_passes_rows_without_a_key_one_by_one(ug):
    g, _ = ug
    files = _files(g)
    one = files["transformations/staging/stg_erp_customer_t.sql"]
    assert "FROM src WHERE _gaia_rn = 1\n   OR `customer_no` IS NULL;" in one
    both = files["transformations/staging/stg_customer_all.sql"]
    assert "  FROM u\n  WHERE NOT (`customer_key` IS NULL)\n)" in both
    assert both.rstrip().endswith(
        "FROM r WHERE _gaia_rn = 1\nUNION ALL\n"
        "SELECT `customer_key`, `customer_name`, `region`, `email`, _source_system FROM u\n"
        "WHERE `customer_key` IS NULL;"
    )


def test_every_row_without_a_key_reaches_quarantine_as_it_arrived(ug):
    g, _ = ug
    _run(g)
    before = {t: _count(g, t) for t in ("customer_all", "erp_customer_t")}
    data = g.extras["data"]
    _add_rows(data / "erp" / "cust.parquet", ERP, "LOAD_TS")
    _add_rows(data / "erp2" / "cust_hdr.parquet", ERP2, "UPDATED_TS")
    g.engine.refresh()
    _run(g)

    q = g.engine.sql(
        "SELECT customer_key, customer_name, region, email, _source_system, _gaia_failed_rules "
        "FROM curated_dev.customer_all_quarantine"
    )
    assert {r["_gaia_failed_rules"] for r in q} == {"customer_key_present"}
    assert all(r["customer_key"] is None for r in q)
    # four rows, each with its own values: none merged with another, none dropped for another
    assert len(q) == 4
    assert {(r["customer_name"], r["region"], r["email"], r["_source_system"]) for r in q} == ARRIVED
    one = g.engine.sql("SELECT customer_name, region FROM curated_dev.erp_customer_t_quarantine")
    assert sorted((r["customer_name"], r["region"]) for r in one) == [
        ("No Key One", "N1"),
        ("No Key Two", None),
    ]

    # and nothing of them is in the targets: not under an empty key, not under the company code
    assert {t: _count(g, t) for t in before} == before
    loaded = g.engine.sql(
        "SELECT customer_key FROM curated_dev.customer_all WHERE customer_key IS NULL "
        "OR customer_name LIKE 'No Key%' OR email IN ('three@example.com', 'four@example.com')"
    )
    assert loaded == []
    assert _count(g, "customer_all_key_check") == 0


def test_rows_a_check_lets_through_are_one_whole_row_not_a_mix(ug):
    """With the key check set to warn nothing takes these rows out. A target holds one row for a key, so one
    of them stays, as in a target with one source: a row that exists, not a name from one system with an
    email from the other."""
    g, _ = ug
    project = dataclasses.replace(load_project(g, "customer_all"), keep_null_keys=True)  # no_key: none
    plan = build_plan(g, project)
    assert not isinstance(plan, list)
    assert (
        "\nUNION ALL\nSELECT `customer_key`, `customer_name`, `region`, `email`, _source_system FROM (\n"
        in (plan.select_sql)
    )
    rows = g.engine.sql(f"SELECT * FROM ({plan.select_sql}) t WHERE customer_key IS NULL")
    assert [(r["customer_name"], r["region"], r["email"], r["_source_system"]) for r in rows] == [
        ("No Key One", "N1", None, "erp")  # the first system's newest row, then the first by its values
    ]
    keyed = g.engine.sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT customer_key) AS d FROM ({plan.select_sql}) t"
    )
    assert keyed[0]["n"] == keyed[0]["d"] + 1 == _count(g, "customer_all") + 1


def test_a_rule_that_counts_blank_as_empty_takes_blank_keys_out_one_by_one(ug):
    g, rs = ug
    stats = import_yaml(g, BLANK_RULE, "eng")
    assert stats.proposed == 1, stats.errors
    for r in g.store.select(
        "gaia_dq_rules", {"asset_id": "gaia_demo.curated.erp_customer_t", "is_current": True}
    ):
        if r["rule_id"].endswith("customer_no_filled"):  # not the ones Mapping proposed for its table
            rs.approve("dq_rule", r["rule_id"], ADMIN)
    assert not draft(g, list(PROJECTS)).waiting
    one = _files(g)["transformations/staging/stg_erp_customer_t.sql"]
    assert (
        "FROM src WHERE _gaia_rn = 1\n   OR COALESCE((`customer_no` IS NULL OR trim(CAST(`customer_no` AS "
        "STRING)) = ''), FALSE);" in one
    )
    before = _count(g, "erp_customer_t")
    _add_rows(
        g.extras["data"] / "erp" / "cust.parquet",
        [{"CUST_NO": "", "CUST_NM": "Blank One"}, {"CUST_NO": "", "CUST_NM": "Blank Two"}],
        "LOAD_TS",
    )
    g.engine.refresh()
    _run(g)
    q = g.engine.sql(  # the local runner adds each run's rows to the table: these are this run's
        "SELECT customer_name FROM curated_dev.erp_customer_t_quarantine "
        "WHERE _gaia_failed_rules = 'customer_no_filled'"
    )
    assert sorted(r["customer_name"] for r in q) == ["Blank One", "Blank Two", "No Key One", "No Key Two"]
    assert _count(g, "erp_customer_t") == before
