"""Mapping building blocks that need no Spark: target models, expressions, join paths, generated SQL."""

from __future__ import annotations

import pytest

from evaluate import _norm_expr
from gaia.domain.assets import ColumnSchema
from gaia.domain.mapping import load_target_model
from gaia.services.mapping.candidates import dice, tokens, type_fit
from gaia.services.mapping.codegen import Plan, notebook, write_statements
from gaia.services.mapping.project import Project
from gaia.services.mapping.sqlbuild import ExprError, join_path, one_row_per_key, qualify_expr, tie_break

MODEL = """
target: customer
description: "One row per member's account"
columns:
  - { name: customer_id, type: string, required: true, business_key: true, description: "Member ID" }
  - { name: member_status, type: string, description: "active, inactive, frozen" }
  - { name: balance, type: "decimal(12,2)" }
"""
COLS = {"m": {"MBR_ID", "STS"}, "a": {"MBR_ID", "ST_CD"}}


def test_target_model_parses_and_lists_values() -> None:
    m = load_target_model(MODEL)
    assert [c.name for c in m.business_keys] == ["customer_id"]
    assert m.column("member_status").listed_values() == ["active", "inactive", "frozen"]
    assert m.column("customer_id").listed_values() == []


@pytest.mark.parametrize(
    "bad",
    [
        MODEL.replace("name: balance", "name: customer_id"),
        MODEL.replace('"decimal(12,2)"', "blob"),
        MODEL.replace("name: balance", 'name: "bad name"'),
    ],
)
def test_target_model_rejects_bad_columns(bad: str) -> None:
    with pytest.raises(ValueError):
        load_target_model(bad)


def test_qualify_expr_qualifies_and_reports_aliases() -> None:
    sql, used = qualify_expr("CASE STS WHEN 'A' THEN 'active' END", COLS)
    assert "m.STS" in sql and used == {"m"}
    sql, used = qualify_expr("COALESCE(a.ST_CD, 'XX')", COLS)
    assert used == {"a"}


@pytest.mark.parametrize(
    "expr",
    [
        "MBR_ID",  # ambiguous between two sources
        "NOPE",  # unknown column
        "x.STS",  # unknown alias
        "(SELECT 1)",  # subquery
        "STS; DROP TABLE t",  # statement
        "",
    ],
)
def test_qualify_expr_refuses(expr: str) -> None:
    with pytest.raises(ExprError):
        qualify_expr(expr, COLS)


def test_join_path_orders_and_refuses_unreachable() -> None:
    joins = [
        {"left_asset": "c.s.b", "right_asset": "c.s.c", "join_type": "left", "condition_sql": "b.k = c.k"},
        {"left_asset": "c.s.a", "right_asset": "c.s.b", "join_type": "left", "condition_sql": "a.k = b.k"},
    ]
    path = join_path(joins, "c.s.a", {"c.s.c"})
    assert [j["right_asset"] for j in path] == ["c.s.b", "c.s.c"]
    assert join_path(joins, "c.s.a", {"c.s.a"}) == []
    with pytest.raises(ExprError):
        join_path(joins, "c.s.a", {"c.s.z"})


def test_name_scoring_helpers() -> None:
    assert tokens("Member_Status") == tokens("member status") and "member" in tokens("Member_Status")
    assert dice({"a", "b"}, {"a", "b"}) == 1.0 and dice(set(), {"a"}) == 0.0
    assert type_fit("date", "timestamp") > type_fit("date", "boolean")


def _plan() -> Plan:
    model = load_target_model(MODEL)
    project = Project("p1", "proj", model, ["c.s.m"], "eng")
    return Plan(
        project,
        "c.s.m",
        "SELECT 1 AS customer_id",
        "c.curated.customer",
        [(c.name, c.type, c.description) for c in model.columns],
        ["customer_id"],
        [],
        "SELECT 1 AS customer_id FROM `c`.`s`.`m` AS m",
    )


def test_write_statements_per_mode() -> None:
    plan = _plan()
    table = write_statements(plan, "table")
    assert table[0].startswith("CREATE OR REPLACE TABLE c.curated.customer AS")
    assert "`c`.`s`.`m`" in table[0]  # the portable SQL, not the engine-local name
    assert any(s.startswith("COMMENT ON TABLE") and "member\\'s" in s for s in table)
    assert sum("ALTER COLUMN" in s for s in table) == 2  # balance has no description
    view = write_statements(plan, "view")
    assert len(view) == 1 and "CREATE OR REPLACE VIEW" in view[0] and "COMMENT 'Member ID'" in view[0]
    merge = write_statements(plan, "merge")
    assert "WHERE 1 = 0" in merge[0] and "ON t.`customer_id` <=> s.`customer_id`" in merge[1]
    assert "UPDATE SET t.`member_status` = s.`member_status`" in merge[1]
    assert "WHEN NOT MATCHED THEN INSERT (`customer_id`, `member_status`, `balance`)" in merge[1]
    append = write_statements(plan, "append")
    assert "WHERE 1 = 0" in append[0] and append[1].startswith("INSERT INTO c.curated.customer (")


def test_notebook_keeps_sql_escapes() -> None:
    nb = notebook(_plan(), "table")
    assert nb.startswith("# Databricks notebook source") and 'spark.sql(r"""' in nb


def test_expression_compare_ignores_aliases_and_spacing() -> None:
    assert _norm_expr("COALESCE(txn_hdr.RFND_AMT, 0)") == _norm_expr("coalesce(RFND_AMT,0)")
    assert _norm_expr("COALESCE(RFND_AMT, 1)") != _norm_expr("COALESCE(RFND_AMT, 0)")


def test_direct_mapping_without_expression_gets_alias_column() -> None:
    from gaia.domain.contracts import MappingDecisionV2
    from gaia.services.mapping.candidates import SourceColumn
    from gaia.services.mapping.propose import fill_direct_expr

    src = SourceColumn("gaia_demo.pos.txn_hdr", "txn_hdr", "AMT", "double", None, None)

    def d(**kw):
        base = {
            "target_column": "gross_amount",
            "transform_type": "direct",
            "confidence": 0.9,
            "rationale": "",
        }
        return MappingDecisionV2(**{**base, **kw})

    assert (
        fill_direct_expr(d(source_refs=["gaia_demo.pos.txn_hdr.amt"]), [src], "double").transform_expr
        == "txn_hdr.AMT"
    )
    assert (
        fill_direct_expr(
            d(source_refs=["gaia_demo.pos.txn_hdr.AMT"], transform_expr="x"), [src], "double"
        ).transform_expr
        == "x"
    )
    assert (
        fill_direct_expr(d(source_refs=["gaia_demo.pos.txn_hdr.OTHER"]), [src], "double").transform_expr
        is None
    )
    assert fill_direct_expr(d(source_refs=["a.b.c.D", "a.b.c.E"]), [src], "double").transform_expr is None


ADDRESS = [
    ColumnSchema(name="CUST_NO", data_type="STRING"),
    ColumnSchema(name="CHG_TS", data_type="timestamp"),
    ColumnSchema(name="CITY", data_type="varchar(40)"),
    ColumnSchema(name="AMT", data_type="DECIMAL(12,2)"),
    ColumnSchema(name="TAGS", data_type="array<string>"),
    ColumnSchema(name="ATTRS", data_type="MAP<STRING,INT>"),
    ColumnSchema(name="GAP", data_type="interval day to second"),
    ColumnSchema(name="odd`name", data_type="int"),
]


def test_one_row_per_key_ends_its_order_with_every_other_column() -> None:
    """Two rows for a key with the same change time: without the rest of the columns in the ORDER BY, Spark
    keeps whichever it meets first, and that can be another row on the next run (D-196)."""
    assert one_row_per_key("t", ["CUST_NO"], "CHG_TS", ADDRESS) == (
        "(SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY `CUST_NO` "
        "ORDER BY `CHG_TS` DESC NULLS LAST, `CUST_NO`, `CITY`, `AMT`, CAST(`TAGS` AS STRING), "
        "CAST(`ATTRS` AS STRING), `odd``name`) AS _gaia_rn FROM t) WHERE _gaia_rn = 1)"
    )
    # no column to tell the newest by: the first by every column, the time among them
    assert "ORDER BY `CUST_NO`, `CHG_TS`, `CITY`, `AMT`," in one_row_per_key("t", ["CUST_NO"], None, ADDRESS)
    # a key or a newest column in another case is still not named twice
    assert one_row_per_key("t", ["cust_no"], "chg_ts", ADDRESS[:3]).count("`CITY`") == 1
    assert "`CUST_NO`" not in one_row_per_key("t", ["cust_no"], "chg_ts", ADDRESS[:3])


def test_a_tie_break_names_what_spark_can_sort_and_casts_what_it_can_only_sort_as_text() -> None:
    # a map can't be sorted, nor an array or a struct that may hold one; an interval is left out
    assert tie_break(ADDRESS[4:7]) == ", CAST(`TAGS` AS STRING), CAST(`ATTRS` AS STRING)"
    assert tie_break([ColumnSchema(name="S", data_type="struct<a:int,m:map<string,int>>")]) == (
        ", CAST(`S` AS STRING)"
    )
    assert tie_break(
        [ColumnSchema(name="T", data_type="TIMESTAMP_NTZ"), ColumnSchema(name="B", data_type="binary")]
    ) == (", `T`, `B`")
    assert tie_break([]) == ""
