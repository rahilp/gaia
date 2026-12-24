"""SQL that GAIA did not write itself (model drafts, typed expressions, rule files) is checked before it runs.

No Spark needed: these cover the checker (``sqlsafe``) and the three places that call it: mapping expressions,
quality rule SQL and KPI formulas.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services import sqlsafe
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.semantics.sql import SQLCheckError, embeddable, measure_value

COLS = {"m": {"MBR_ID", "STS", "SSN"}}
TABLE = "`pos`.`txn_hdr`"
SCHEMA = TableSchema(
    asset=AssetRef.parse("c.pos.txn_hdr"),
    columns=[ColumnSchema(name="TXN_ID", data_type="string"), ColumnSchema(name="AMT", data_type="double")],
)


@pytest.mark.parametrize(
    "expr",
    [
        "secret('scope', 'key')",
        "concat(STS, SECRET('scope', 'key'))",
        "try_secret('scope', 'key')",
        "ai_query('endpoint', SSN)",  # would also spend the Databricks model budget
        "AI_GEN(STS)",
        "ai_classify(STS, array('a', 'b'))",
        "http_request(conn => 'c', method => 'POST', path => '/x', json => to_json(named_struct('s', SSN)))",
        "reflect('java.lang.System', 'getenv', 'DATABRICKS_TOKEN')",
        "java_method('java.lang.System', 'getProperty', 'user.home')",
        "`secret`('scope', 'key')",
        "main.default.my_udf(SSN)",  # a user-defined function can run anything
        "IDENTIFIER('other_column')",
        "raise_error(SSN)",
        "*",  # the column check never sees what * reads
        "m.*",
        "to_json(struct(*))",
        "STS; MBR_ID",  # two statements: only the first was checked before
        "STS AS x",
        "SET x = 1",
        "MBR_ID IN (SELECT MBR_ID FROM other)",
        "EXISTS (SELECT 1 FROM other)",
    ],
)
def test_expressions_that_reach_outside_the_data_are_refused(expr: str) -> None:
    with pytest.raises(ExprError):
        qualify_expr(expr, COLS)


@pytest.mark.parametrize(
    ("expr", "want"),
    [
        ("COUNT(*)", "COUNT(*)"),
        ("CASE STS WHEN 'A' THEN 'active' END", "CASE m.STS WHEN 'A' THEN 'active' END"),
        ("upper(STS) -- the status code", "UPPER(m.STS)"),  # comments never reach the statement that runs
        ("STS /* note */ || '-' || MBR_ID", "m.STS || '-' || m.MBR_ID"),
        (
            "coalesce(STS, 'secret(')",
            "COALESCE(m.STS, 'secret(')",
        ),  # a function's name inside a string is fine
        ("current_user()", "CURRENT_USER()"),
        ("STS;", "m.STS"),
    ],
)
def test_ordinary_expressions_still_pass(expr: str, want: str) -> None:
    assert qualify_expr(expr, COLS)[0] == want


def test_a_comment_cannot_close_itself_and_add_sql() -> None:
    sql, _ = qualify_expr("STS -- */ , secret('a', 'b') /*", COLS)
    assert sql == "m.STS"


def test_row_condition_of_a_quality_rule_is_checked_the_same_way() -> None:
    ok = RuleSpec(id="r", type="custom_sql", params={"row_condition": "AMT >= 0 -- never negative"})
    assert compile_rule(ok, SCHEMA, TABLE).fail_expr == "(NOT coalesce((AMT >= 0), false))"
    for bad in ("AMT > secret('s', 'k')", "ai_query('e', TXN_ID) = 'ok'", "AMT > 0; DROP TABLE t", "*"):
        with pytest.raises(RuleCompileError):
            compile_rule(RuleSpec(id="r", type="custom_sql", params={"row_condition": bad}), SCHEMA, TABLE)


def _dataset(sql: str) -> str:
    c = compile_rule(RuleSpec(id="r", type="custom_sql", params={"dataset_sql": sql}), SCHEMA, TABLE)
    return str(c.count_sql)


def test_dataset_sql_reads_its_own_table() -> None:
    sql = _dataset("SELECT COUNT(*) = 0 AS passed FROM {table} WHERE AMT < 0 -- no negative amounts")
    assert f"FROM (SELECT COUNT(*) = 0 AS passed FROM {TABLE} WHERE AMT < 0) q" in sql  # no comment left
    assert "passed" in _dataset(
        "WITH neg AS (SELECT AMT FROM {table} WHERE AMT < 0) SELECT COUNT(*) = 0 AS passed FROM neg"
    )
    assert "passed" in _dataset("SELECT COUNT(*) = 0 AS passed FROM pos.txn_hdr t WHERE t.AMT < 0")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) > 0 AS passed FROM crm.mbr_mstr",  # another table
        "SELECT (SELECT COUNT(*) FROM crm.mbr_mstr) > 5 AS passed",
        "SELECT COUNT(*) > 0 AS passed FROM {table} t JOIN crm.mbr_mstr m ON t.TXN_ID = m.MBR_ID",
        "SELECT COUNT(*) > 0 AS passed FROM txn_hdr",  # not the full name: it could be another catalog's table
        "SELECT COUNT(*) > 0 AS passed FROM read_files('/Volumes/x')",
        "SELECT COUNT(*) > 0 AS passed FROM delta.`/mnt/other`",
        "SELECT secret('s', 'k') = 'x' AS passed FROM {table}",
        "SELECT ai_query('e', 'hello') = 'x' AS passed FROM {table}",
        "SELECT true AS passed FROM {table}; DROP TABLE t",
        "SELECT true AS passed INTO other FROM {table}",
        "(SELECT true AS passed FROM {table}) UNION ALL (SELECT true FROM crm.mbr_mstr)",
        "DROP TABLE t",
    ],
)
def test_dataset_sql_that_reads_elsewhere_is_refused(sql: str) -> None:
    with pytest.raises(RuleCompileError):
        _dataset(sql)


def test_a_stored_formula_is_made_safe_to_put_inside_a_statement() -> None:
    assert embeddable("SUM(AMT)") == "SUM(AMT)"  # unchanged when there is nothing to remove
    assert embeddable("sum(AMT) -- net of refunds") == "SUM(AMT)"  # a line comment would cut off what follows
    assert embeddable("SUM(AMT);") == "SUM(AMT)"
    assert embeddable("not sql (") == "not sql ("  # left for the check that follows


class _Engine:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def table_name(self, ref: AssetRef) -> str:
        return f"`{ref.schema_}`.`{ref.table}`"

    def sql(self, query: str) -> list[dict[str, int]]:
        self.seen.append(query)
        return [{"v": 7}]


class _G:
    def __init__(self) -> None:
        self.engine = _Engine()
        self.store = SimpleNamespace(table_exists=lambda _t: False)  # no KPI reads a corrected copy


def test_measure_value_checks_the_stored_formula_before_running_it() -> None:
    g = _G()
    assert measure_value(g, "c.pos.txn_hdr", "SUM(AMT) -- note") == 7  # type: ignore[arg-type]
    assert g.engine.seen == ["SELECT SUM(AMT) AS v FROM `pos`.`txn_hdr` AS source"]
    for bad in (
        "(SELECT MAX(SSN) FROM crm.mbr_mstr)",
        "SUM(AMT) + secret('s', 'k')",
        "1 AS v FROM crm.mbr_mstr --",
    ):
        with pytest.raises(SQLCheckError):
            measure_value(g, "c.pos.txn_hdr", bad)  # type: ignore[arg-type]
    assert len(g.engine.seen) == 1  # nothing unsafe reached the engine


def test_checker_reports_what_it_refused() -> None:
    with pytest.raises(sqlsafe.UnsafeSQL, match="secret"):
        sqlsafe.check_expression(sqlsafe.parse_one("secret('a', 'b')"))
    with pytest.raises(sqlsafe.UnsafeSQL, match="own table"):
        sqlsafe.check_query(sqlsafe.parse_one("SELECT 1 FROM other"), TABLE)
    with pytest.raises(sqlsafe.UnsafeSQL, match="one statement"):
        sqlsafe.parse_one("SELECT 1; SELECT 2")
