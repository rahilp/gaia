"""Quality module units that need no Spark: compiler, baseline helpers, scores, z-scores, YAML, fake model."""

from __future__ import annotations

import pytest

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.llm.backends.fake_quality import dq_incident_explain, dq_rules
from gaia.services.quality.baseline import shape_to_regex
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.quality.executor import AssetEvaluation, RuleResult
from gaia.services.quality.monitor import robust_z
from gaia.services.quality.rules import from_yaml, signature, to_yaml
from gaia.services.quality.scoring import score

SCHEMA = TableSchema(
    asset=AssetRef.parse("c.pos.txn_hdr"),
    columns=[
        ColumnSchema(name="TXN_ID", data_type="string"),
        ColumnSchema(name="C_O_D", data_type="date"),
        ColumnSchema(name="SHP_DT", data_type="date"),
        ColumnSchema(name="AMT", data_type="double"),
        ColumnSchema(name="RFND_AMT", data_type="double"),
        ColumnSchema(name="LOAD_TS", data_type="timestamp"),
    ],
)


def rule(**kw) -> RuleSpec:
    return RuleSpec(id="r", **kw)


def test_row_rules_compile_to_fail_expressions() -> None:
    c = compile_rule(rule(type="not_null", column="txn_id"), SCHEMA, "t")
    assert c.kind == "row" and c.fail_expr == "(`TXN_ID` IS NULL)"
    c = compile_rule(rule(type="range", column="AMT", params={"min": 0, "max": 5000}), SCHEMA, "t")
    assert c.fail_expr == "(`AMT` IS NOT NULL AND (NOT (`AMT` >= 0) OR NOT (`AMT` <= 5000)))"
    c = compile_rule(rule(type="not_future", column="C_O_D"), SCHEMA, "t")
    assert "current_date()" in (c.fail_expr or "")
    c = compile_rule(rule(type="not_future", column="LOAD_TS"), SCHEMA, "t")
    assert "current_timestamp()" in (c.fail_expr or "")
    c = compile_rule(
        rule(type="column_comparison", params={"left": "SHP_DT", "op": ">=", "right": "C_O_D"}), SCHEMA, "t"
    )
    assert c.fail_expr == "(`SHP_DT` IS NOT NULL AND `C_O_D` IS NOT NULL AND NOT (`SHP_DT` >= `C_O_D`))"
    assert c.columns == ["SHP_DT", "C_O_D"]
    c = compile_rule(
        rule(type="accepted_values", column="TXN_ID", params={"values": ["a'b", "c"]}), SCHEMA, "t"
    )
    assert "IN ('a\\'b', 'c')" in (c.fail_expr or "")  # literals escaped
    c = compile_rule(rule(type="pattern", column="TXN_ID", params={"regex": r"^\d{5}$"}), SCHEMA, "t")
    assert "RLIKE '^\\\\d{5}$'" in (c.fail_expr or "")
    c = compile_rule(
        rule(type="custom_sql", params={"row_condition": "RFND_AMT IS NULL OR RFND_AMT <= AMT"}), SCHEMA, "t"
    )
    assert c.kind == "row" and c.columns == ["AMT", "RFND_AMT"]
    assert c.dimension == "validity"


def test_dataset_rules_compile() -> None:
    c = compile_rule(rule(type="unique", column="TXN_ID"), SCHEMA, "t")
    assert c.kind == "dataset" and "COUNT(DISTINCT `TXN_ID`)" in (c.count_sql or "")
    c = compile_rule(
        rule(type="referential", column="TXN_ID", params={"ref_asset": "c.erp.loc", "ref_column": "LOC_NO"}),
        SCHEMA,
        "t",
        ref_table="ref",
    )
    assert "LEFT ANTI JOIN" in (c.count_sql or "") and c.dimension == "consistency"
    c = compile_rule(
        rule(type="freshness", params={"timestamp_column": "LOAD_TS", "max_age_hours": 30}), SCHEMA, "t"
    )
    assert c.kind == "freshness" and "MAX(`LOAD_TS`)" in (c.age_expr or "")


@pytest.mark.parametrize(
    "bad",
    [
        rule(type="not_null", column="NOPE"),
        rule(type="accepted_values", column="TXN_ID", params={"values": []}),
        rule(type="column_comparison", params={"left": "SHP_DT", "op": "LIKE", "right": "C_O_D"}),
        rule(type="pattern", column="TXN_ID", params={"regex": "("}),
        rule(type="custom_sql", params={"row_condition": "AMT > (SELECT max(x) FROM other)"}),
        rule(type="custom_sql", params={"row_condition": "SECRET_COL = 1"}),
        rule(type="custom_sql", params={"dataset_sql": "DROP TABLE t"}),
        rule(type="referential", column="TXN_ID", params={"ref_asset": "a.b.c", "ref_column": "x; drop"}),
        rule(type="freshness", params={"timestamp_column": "LOAD_TS"}),
    ],
)
def test_unsafe_or_invalid_rules_are_refused(bad: RuleSpec) -> None:
    with pytest.raises(RuleCompileError):
        compile_rule(bad, SCHEMA, "t", ref_table="ref")


def test_shape_to_regex() -> None:
    assert shape_to_regex("99999") == "^[0-9]{5}$"
    assert shape_to_regex("AAA-9999") == "^[A-Z]{3}-[0-9]{4}$"
    assert shape_to_regex("A9.a") == "^[A-Z][0-9]\\.[a-z]$"


def _res(dim: str, checked: int, failed: int, error: str | None = None) -> RuleResult:
    r = RuleResult("x", 1, rule(type="not_null", column="TXN_ID"), checked, failed, dimension=dim)
    r.error = error
    return r


def test_scores_are_row_weighted_and_renormalized() -> None:
    ev = AssetEvaluation(
        "a.b.c",
        100,
        [
            _res("completeness", 100, 10),
            _res("completeness", 100, 0),
            _res("validity", 100, 50),
            _res("timeliness", 1, 1),
            _res("uniqueness", 100, 100, error="broken"),  # errors don't count
        ],
        {},
        {},
    )
    s = score(ev, {"completeness": 0.5, "validity": 0.25, "timeliness": 0.25, "uniqueness": 1.0})
    assert s["completeness"] == 0.95 and s["validity"] == 0.5 and s["timeliness"] == 0.0
    assert s["uniqueness"] is None and s["consistency"] is None
    assert s["overall"] == pytest.approx((0.5 * 0.95 + 0.25 * 0.5) / 1.0)


def test_robust_z_floors() -> None:
    z, med = robust_z(0.20, [0.01, 0.01, 0.01], "null_pct")
    assert med == 0.01 and z == pytest.approx(38.0)
    z, _ = robust_z(0.012, [0.01, 0.01, 0.01], "null_pct")
    assert z < 1  # tiny moves on a flat history stay quiet
    z, _ = robust_z(1050, [1000, 1000, 1000], "row_count")
    assert abs(z) == pytest.approx(1.0)


def test_yaml_round_trip_appendix_c() -> None:
    text = """
asset: sales_prod.pos.txn_hdr
rules:
  - id: txn_id_unique
    type: unique
    column: TXN_ID
    severity: error
    description: "Each transaction ID appears once."
  - id: refund_not_more_than_amount
    type: custom_sql
    params: { row_condition: "RFND_AMT IS NULL OR RFND_AMT <= AMT" }
    severity: error
"""
    asset, specs = from_yaml(text)
    assert asset == "sales_prod.pos.txn_hdr" and [s.id for s in specs] == [
        "txn_id_unique",
        "refund_not_more_than_amount",
    ]
    rows = [
        {
            "rule_id": f"{asset}:{s.id}",
            "rule_type": s.type,
            "column_name": s.column,
            "params_json": __import__("json").dumps(s.params),
            "severity": s.severity,
            "description": s.description,
        }
        for s in specs
    ]
    asset2, specs2 = from_yaml(to_yaml(asset, rows))
    assert asset2 == asset and [signature(s) for s in specs2] == [signature(s) for s in specs]
    with pytest.raises(ValueError):
        from_yaml("rules: []")


def test_fake_model_reads_only_context() -> None:
    ctx = {
        "table": "c.pos.txn_hdr",
        "joins_seen": [
            {"column": "LOC_NO", "other_asset": "c.erp.loc", "other_column": "LOC_NO", "count": 3}
        ],
        "columns": [
            {"name": "LOC_NO", "meaning": {"business_name": "Location ID", "semantic_type": "foreign_key"}},
            {"name": "AMT", "meaning": {"business_name": "Amount", "semantic_type": "amount"}},
            {"name": "RFND_AMT", "meaning": {"business_name": "Refund Amount", "semantic_type": "amount"}},
        ],
    }
    types = {(r["type"], r["column"] or r["params"].get("left")) for r in dq_rules(ctx)["rules"]}
    assert ("referential", "LOC_NO") in types and ("column_comparison", "RFND_AMT") in types
    out = dq_incident_explain(
        {
            "incident": {
                "asset": "c.crm.addr",
                "column": "ZIP5",
                "metric": "null_pct",
                "kind": "anomaly",
                "latest": 0.2,
                "baseline_median": 0.01,
            },
            "column_meaning": {"business_name": "ZIP Code"},
        }
    )
    assert out["summary"] == "Blanks in ZIP Code jumped from 1% to 20% in the latest load."
    assert out["proposed_rule"]["type"] == "not_null"
