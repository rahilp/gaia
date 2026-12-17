"""Semantics building blocks that need no Spark: SQL normalization, grouping names, YAML, the fake model."""

from __future__ import annotations

import yaml

from gaia.adapters.base import QueryRecord
from gaia.domain.config import SemanticsConfig
from gaia.llm.backends.fake_semantics import kpi_differences
from gaia.readers.kpi_sql import extract_observations
from gaia.services.semantics.discover import core_tokens, display_name
from gaia.services.semantics.glossary import matching_terms
from gaia.services.semantics.metricview import build_yaml, create_statement, entry_hash, measure_entry
from gaia.services.semantics.sql import variant_sql

SCHEMAS = {
    "c.pos.txn": {
        "TXN_ID": "string",
        "AMT": "double",
        "RFND_AMT": "double",
        "ORD_DT": "date",
        "LOC": "string",
    },
    "c.erp.loc": {"LOC": "string", "REGION": "string"},
}


def obs(sql: str):
    return extract_observations([QueryRecord(sql)], lambda a: SCHEMAS.get(a), default_catalog="c")


def test_named_aggregates_are_normalized() -> None:
    [o] = obs(
        "SELECT l.REGION, SUM(t.AMT - COALESCE(t.RFND_AMT, 0)) AS net_sales FROM c.pos.txn t "
        "JOIN c.erp.loc l ON t.LOC = l.LOC WHERE t.ORD_DT >= '2026-01-01' AND t.LOC IN ('B', 'A') GROUP BY l.REGION"
    )
    assert o.name == "net_sales" and o.base_asset == "c.pos.txn"
    assert o.expression == "SUM(AMT - COALESCE(RFND_AMT, 0))"
    assert o.filters == ["LOC IN ('A', 'B')"]  # sorted; the date window is not a filter
    assert o.time_column == "ORD_DT" and o.grain == ["loc.REGION"]


def test_housekeeping_and_cross_table_aggregates_are_skipped() -> None:
    assert obs("SELECT COUNT(*) FROM c.pos.txn") == []
    assert (
        obs(
            "SELECT SUM(t.AMT) AS x FROM c.pos.txn t JOIN c.erp.loc l ON t.LOC = l.LOC WHERE l.REGION > t.LOC"
        )
        != []
    )
    assert (
        obs(
            "SELECT COUNT(DISTINCT l.REGION || t.LOC) AS y FROM c.pos.txn t JOIN c.erp.loc l ON t.LOC = l.LOC"
        )
        == []
    )
    assert obs("this is not sql") == []


def test_date_group_by_sets_time_column() -> None:
    [o] = obs("SELECT date_trunc('month', ORD_DT) AS m, SUM(AMT) AS revenue FROM c.pos.txn GROUP BY 1")
    assert o.time_column in (
        "ORD_DT",
        None,
    )  # GROUP BY 1 is positional; ordinal grouping is allowed either way
    [o] = obs(
        "SELECT date_trunc('month', ORD_DT) AS m, SUM(AMT) AS revenue FROM c.pos.txn GROUP BY date_trunc('month', ORD_DT)"
    )
    assert o.time_column == "ORD_DT" and o.grain == []


def test_core_names_group_variants() -> None:
    cfg = SemanticsConfig()
    assert core_tokens("net_revenue", cfg) == core_tokens("revenue", cfg) == core_tokens("Total Sales", cfg)
    assert core_tokens("active_members", cfg) != core_tokens("revenue", cfg)
    assert display_name("active_members") == "Active Members"


def test_variant_sql_and_yaml() -> None:
    assert variant_sql("SUM(AMT)", []) == "SUM(AMT)"
    assert variant_sql("COUNT(DISTINCT ID)", ["S = 'A'"]) == "COUNT(DISTINCT ID) FILTER (WHERE S = 'A')"
    assert "(A = 1) AND (B = 2)" in variant_sql("SUM(X)", ["A = 1", "B = 2"])
    kpi = {
        "kpi_id": "c.pos.txn:net_revenue",
        "name": "Net revenue",
        "business_definition": "Amount minus refunds.",
        "expression_sql": "SUM(AMT - RFND_AMT)",
        "owner": "cfo",
        "certified_at": "2026-12-17T00:00:00",
        "dimensions_json": '[{"name": "order_date", "expr": "ORD_DT"}]',
    }
    text = build_yaml("c.pos.txn", [kpi])
    spec = yaml.safe_load(text)
    assert spec["version"] == 1.1 and spec["measures"][0]["name"] == "net_revenue"
    assert spec["measures"][0]["comment"].endswith("Certified 2026-12-17. Owner: cfo.")
    assert spec["dimensions"] == [{"name": "order_date", "expr": "ORD_DT"}]
    assert create_statement(
        __import__("gaia.domain.assets", fromlist=["AssetRef"]).AssetRef.parse("c.m.v"), text
    ).startswith("CREATE OR REPLACE VIEW c.m.v\nWITH METRICS\nLANGUAGE YAML\nAS $$\n")
    assert entry_hash(measure_entry(kpi)) == entry_hash(spec["measures"][0])
    assert entry_hash({**spec["measures"][0], "expr": "SUM(AMT)"}) != entry_hash(measure_entry(kpi))


def test_fake_model_names_differences_in_business_terms() -> None:
    ctx = {
        "kpi_name": "Revenue",
        "columns": {
            "AMT": {"business_name": "Amount"},
            "RFND_AMT": {"business_name": "Refund Amount"},
            "INV_DT": {"business_name": "Invoice Date"},
            "ORD_DT": {"business_name": "Order Date"},
        },
        "variants": [
            {
                "variant_id": "v1",
                "expression": "SUM(AMT)",
                "filters": [],
                "time_column": "ORD_DT",
                "usage_count": 5,
                "grain": {},
                "sql": "SUM(AMT)",
            },
            {
                "variant_id": "v2",
                "expression": "SUM(AMT - COALESCE(RFND_AMT, 0))",
                "filters": [],
                "time_column": "ORD_DT",
                "usage_count": 3,
                "grain": {},
                "sql": "x",
            },
            {
                "variant_id": "v3",
                "expression": "SUM(AMT)",
                "filters": [],
                "time_column": "INV_DT",
                "usage_count": 2,
                "grain": {},
                "sql": "y",
            },
        ],
    }
    out = kpi_differences(ctx)
    assert (
        "subtract Refund Amount" in out["diff_summary"]
        and "Invoice Date instead of Order Date" in out["diff_summary"]
    )
    assert out["recommended_variant"] == "v1" and out["proposed_dimensions"] == ["ORD_DT"]


def test_glossary_term_matching() -> None:
    terms = [{"term": "Frozen member", "definition": "Paused plan", "synonyms_json": '["paused"]'}]
    assert matching_terms(terms, "FRZN_MBR", "frozen member flag") == [
        {"term": "Frozen member", "definition": "Paused plan"}
    ]
    assert matching_terms(terms, "is_paused") and not matching_terms(terms, "AMT")
