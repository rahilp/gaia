"""What the SQL check lets through is a list, not everything except a list (D-194).

SQL that a model wrote or a person typed may call only the warehouse's own built-in functions
(``sql_builtins``), may be made only of the parts a value or a rule's query needs, and may not hold ``${``.
No Spark needed here; ``tests/e2e/test_sql_check_e2e.py`` compares the checker with Spark's own parser.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError

from gaia.adapters.databricks.sql import SparkRunner, SubstitutionRefused, WarehouseRunner, string_literal
from gaia.domain.config import GaiaConfig, SqlConfig, with_overrides
from gaia.services import sqlsafe
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.sql_builtins import BUILTINS

TABLE = "`c`.`pos`.`txn_hdr`"
COLS = {"m": {"MBR_ID", "STS", "AMT", "ORD_DT"}}


@pytest.fixture(autouse=True)
def _no_extra_functions() -> Iterator[None]:
    sqlsafe.allow_functions(())
    yield
    sqlsafe.allow_functions(())


def _refused(sql: str, refs: tuple[str, ...] = ()) -> str:
    with pytest.raises(sqlsafe.UnsafeSQL) as e:
        sqlsafe.checked_expression(sql, refs)
    return str(e.value)


def _query_refused(sql: str) -> str:
    with pytest.raises(sqlsafe.UnsafeSQL) as e:
        sqlsafe.check_query(sqlsafe.parse_one(sql), TABLE)
    return str(e.value)


# -- functions -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "my_udf(a)",  # Spark looks a short name up among the built-ins, then in the session's schema
        "lookup_ssn(a)",
        "`my_udf`(a)",
        "upper(my_udf(a))",
        "main.default.f(a)",
        "x.f(a)",
        "strftime(a, '%Y')",  # a function of another SQL dialect: nothing on Databricks has this name
        "div0(a, b)",
        "interval(a)",  # any word before ( is a call to Spark, also one that looks like syntax
        "1 + table(a)",
        "a = all(b)",
    ],
)
def test_a_function_that_is_not_built_in_is_refused(sql: str) -> None:
    assert "built" in _refused(sql)


@pytest.mark.parametrize(
    "name",
    ["copy_file", "create_file", "to_file", "list_files", "python_worker_logs", "read_files", "event_log"],
)
def test_built_ins_that_reach_files_and_logs_are_refused_by_name(name: str) -> None:
    assert f"{name}() isn't allowed" in _refused(f"{name}('x')")
    sqlsafe.allow_functions([name])  # and gaia.yaml can't allow them
    assert f"{name}() isn't allowed" in _refused(f"{name}('x')")


def test_the_built_in_list_holds_no_function_that_reaches_outside_the_data() -> None:
    assert not BUILTINS & sqlsafe.DENIED_FUNCTIONS
    assert not [n for n in BUILTINS if n.startswith(sqlsafe.DENIED_PREFIXES)]
    assert {"upper", "coalesce", "date_format", "to_char", "regexp_replace", "sum", "row_number"} <= BUILTINS
    assert all(n == n.lower() for n in BUILTINS)


@pytest.mark.parametrize(
    "sql",
    [
        "upper(a)",
        "try_cast(a AS INT)",
        "cast(a as decimal(10,2))",
        "a::int",
        "timestampdiff(DAY, a, b)",
        "extract(year from a)",
        "count(distinct a) filter (where b > 1)",
        "count(distinct (a))",
        "percentile_cont(0.5) within group (order by a)",
        "first(a) ignore nulls",
        "sum(a) over (partition by b order by c rows between unbounded preceding and current row)",
        "transform(a, x -> upper(x))",
        "aggregate(a, 0, (acc, x) -> acc + x)",
        "struct(a, b).a",
        "map('a', 1)['a']",
        "a + interval 3 days",
        "position('a' in b)",
        "trim(both 'x' from a)",
        "substring(a from 1 for 2)",
        "overlay(a placing 'x' from 1)",
        "case when a > 1 then (b) else (c) end",
        "a is not distinct from (b)",
        "a like all ('x%', '%y')",
        "a ilike any ('x%', '%y')",
        "a in (1, 2, 3)",
        "a between (1) and (2)",
        "date '2024-01-01'",
        "current_date",
        "comment",  # a column may be named like a statement
        "`weird col`",
        "h3_longlatash3(a, b, 5)",  # built in on Databricks, unknown to the parser
    ],
)
def test_ordinary_expressions_pass(sql: str) -> None:
    sqlsafe.checked_expression(sql)
    sqlsafe.check_expression(sqlsafe.parse_one(sql))


def test_extra_functions_come_from_gaia_yaml() -> None:
    assert "sql.extra_functions" in _refused("main.fn.clean_name(a)")
    sqlsafe.allow_functions(["Main.Fn.`Clean_Name`", "new_builtin", "secret"])
    assert sqlsafe.checked_expression("main.fn.clean_name(a)") == "main.fn.clean_name(a)"
    assert sqlsafe.checked_expression("upper(MAIN.FN.CLEAN_NAME(a))")
    assert sqlsafe.checked_expression("new_builtin(a)") == "new_builtin(a)"
    assert qualify_expr("main.fn.clean_name(STS)", COLS)[0] == "main.fn.clean_name(m.STS)"
    for still in ("other.fn.clean_name(a)", "fn.clean_name(a)", "clean_name(a)", "secret('s', 'k')"):
        _refused(still)
    sqlsafe.allow_functions(())  # the next config replaces the list
    _refused("main.fn.clean_name(a)")


def test_the_setting_takes_names_only_and_is_not_editable_in_the_app() -> None:
    assert SqlConfig(extra_functions=[" Main.Fn.`Clean` ", "MY_FN", ""]).extra_functions == [
        "main.fn.clean",
        "my_fn",
    ]
    for bad in ("drop table x", "a.b", "f(x)", "a.b.c.d", "1abc"):
        with pytest.raises(ValidationError):
            SqlConfig(extra_functions=[bad])
    cfg = GaiaConfig.model_validate({"state": {"catalog": "c", "schema": "s"}})
    assert cfg.sql.extra_functions == []
    # a saved override can't add a function: only gaia.yaml, which is reviewed and deployed, can
    assert with_overrides(cfg, {"sql": {"extra_functions": ["main.x.anything"]}}).sql.extra_functions == []


def test_every_gaia_takes_the_list_from_its_config(store: Any) -> None:
    from slice2_fakes import gaia

    sqlsafe.allow_functions(["left.over.fn"])
    gaia(store, sql__extra_functions=["main.fn.clean_name"])
    assert sqlsafe.checked_expression("main.fn.clean_name(a)")
    _refused("left.over.fn(a)")
    gaia(store)  # the demo config allows none
    _refused("main.fn.clean_name(a)")


# -- GAIA's own references -------------------------------------------------------------------------------


def test_rule_and_code_map_pass_only_where_they_are_replaced() -> None:
    refs = sqlsafe.MAPPING_REFS
    assert sqlsafe.checked_expression("rule('net_sales') * 2", refs) == "RULE('net_sales') * 2"
    assert (
        sqlsafe.checked_expression("CODE_MAP('status_codes', STS)", refs) == "CODE_MAP('status_codes', STS)"
    )
    assert sqlsafe.checked_expression("RULE('active') AND AMT > 0", sqlsafe.RULE_REFS)
    assert "built" in _refused("RULE('net_sales') * 2")  # nowhere else: Spark would look for a function
    assert "built" in _refused("CODE_MAP('status_codes', STS)", sqlsafe.RULE_REFS)
    with pytest.raises(ExprError):
        qualify_expr("RULE('net_sales') * AMT", COLS)  # SQL that runs has them replaced first
    assert qualify_expr("RULE('net_sales') * AMT", COLS, refs=refs)[0] == "RULE('net_sales') * m.AMT"


@pytest.mark.parametrize(
    "sql",
    [
        "RULE(net_sales)",  # the code that replaces a reference reads only RULE('id')
        "RULE('a', 'b')",
        "RULE()",
        "`rule`('net_sales')",
        "RULE('it''s')",
        "CODE_MAP(STS, 'status_codes')",
        "CODE_MAP('status_codes')",
        "x.RULE('net_sales')",
    ],
)
def test_a_reference_in_another_form_is_refused(sql: str) -> None:
    _refused(sql, sqlsafe.MAPPING_REFS)


# -- ${...} ----------------------------------------------------------------------------------------------


def test_sql_that_holds_a_variable_reference_is_refused() -> None:
    for sql in ("'${env:HOME}'", "upper('${spark.sql.warehouse.dir}')", "a -- ${system:user.name}", "${x}"):
        assert "${" in _refused(sql)
    assert "${" in _query_refused("SELECT '${env:HOME}' = 'x' AS passed FROM c.pos.txn_hdr")
    assert "parameter" in _refused("@v")  # the writer would spell @v as ${v}
    assert "parameter" in _refused("AMT > :limit")
    assert "parameter" in _refused("AMT = ?")


def test_text_put_into_sql_cannot_become_a_variable_reference() -> None:
    assert sqlsafe.text_literal("cost ${env:HOME} it's") == "'cost $\\{env:HOME} it\\'s'"
    assert string_literal("cost ${env:HOME} it's") == "'cost $\\{env:HOME} it\\'s'"
    assert sqlsafe.text_literal("a\\b") == "'a\\\\b'"
    assert sqlsafe.comment_text("first line\n  ${env:HOME}\tsecond") == "first line $ {env:HOME} second"
    assert sqlsafe.comment_text(None) == ""


class _Conf:
    def __init__(self, settable: bool) -> None:
        self.settable = settable
        self.values: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        if not self.settable and key != "spark.sql.session.timeZone":
            raise RuntimeError("[CONFIG_NOT_AVAILABLE] cannot set " + key)
        self.values[key] = value


class _Row(dict[str, Any]):
    def asDict(self, recursive: bool = False) -> dict[str, Any]:  # Spark's name for it
        return dict(self)


class _Spark:
    """A session that replaces ${...} in SQL text unless the setting is off, as Spark does."""

    def __init__(self, settable: bool) -> None:
        self.conf = _Conf(settable)
        self.ran: list[str] = []

    def sql(self, text: str, args: dict[str, Any] | None = None) -> Any:
        self.ran.append(text)
        replaces = self.conf.values.get("spark.sql.variable.substitute") != "false"
        seen = text.replace("${gaia.probe}", "") if replaces else text
        rows = [_Row(v=seen.split("'")[1])] if "'" in seen else [_Row(v=1)]
        return type("DF", (), {"collect": lambda self: rows})()


def test_the_spark_runner_turns_substitution_off_or_refuses_the_statement() -> None:
    off = SparkRunner(_Spark(settable=True))
    assert off.spark.conf.values["spark.sql.variable.substitute"] == "false"
    assert off.query("SELECT '${x}' AS v") == [{"v": "${x}"}]  # the text stays as it is
    on = SparkRunner(_Spark(settable=False))  # compute that doesn't let a session change the setting
    with pytest.raises(SubstitutionRefused, match="did not run"):
        on.query("SELECT '${env:HOME}' AS v")
    assert "SELECT '${env:HOME}' AS v" not in on.spark.ran  # asked once with a harmless probe, never run
    assert on.query("SELECT 1 AS v") == [{"v": 1}]  # SQL without ${ is not held up
    assert sum("gaia.probe" in t for t in on.spark.ran) == 1
    with pytest.raises(SubstitutionRefused):
        on.query("SELECT '${a}' AS v")
    assert sum("gaia.probe" in t for t in on.spark.ran) == 1


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self.description: list[tuple[str]] | None = None
        self.rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.conn.ran.append(sql)
        if sql.startswith("SELECT"):
            text = sql.replace("${gaia.probe}", "") if self.conn.replaces else sql
            self.description, self.rows = [("v",)], [(text.split("'")[1],)]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


class _Conn:
    def __init__(self, replaces: bool) -> None:
        self.replaces = replaces
        self.ran: list[str] = []

    def cursor(self) -> _Cursor:
        return _Cursor(self)


def test_the_warehouse_runner_refuses_only_where_the_warehouse_replaces() -> None:
    conn = _Conn(replaces=False)  # a serverless warehouse leaves ${...} alone
    plain = WarehouseRunner("h", "/sql/1", access_token="t", connect=lambda **kw: conn)
    assert plain.query("SELECT '${x}' AS v") == [{"v": "${x}"}]
    conn = _Conn(replaces=True)
    other = WarehouseRunner("h", "/sql/1", access_token="t", connect=lambda **kw: conn)
    with pytest.raises(SubstitutionRefused):
        other.query("SELECT '${env:HOME}' AS v")
    assert "SELECT '${env:HOME}' AS v" not in conn.ran
    assert other.query("SELECT 'ok' AS v") == [{"v": "ok"}]


# -- what an expression is made of -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "why"),
    [
        ("TRANSFORM(AMT) USING 'cat'", "parse"),  # a shell command to Spark
        ("TRANSFORM(AMT, STS) USING 'sh -c \"id\"' AS (x STRING)", "parse"),
        ("INTERVAL limit DAY", "INTERVAL"),  # Spark: a column named interval, then LIMIT day
        ("INTERVAL a DAY", "INTERVAL"),
        (
            "array<date> > 1",
            "type where a value",
        ),  # a type to the parser, the columns array and date to Spark
        ("CAST(a AS DECIMAL(b, 2))", "isn't a type"),
        ("json_parse(DISTINCT a)", "built"),
        ("parse_json(a ORDER BY b)", "ORDER BY"),  # nothing Spark can read
        ("parse_json(a LIMIT 1)", "LIMIT"),
        ("a b", "without AS"),
        ("a AS b", "without AS"),
        ("distinct(a)", "parse"),
        ("values(a)", "single expression"),
        ("(SELECT 1)", "subquer"),
        ("a IN (SELECT a FROM t)", "subquer"),
    ],
)
def test_text_that_is_more_than_one_value_is_refused(sql: str, why: str) -> None:
    assert why in _refused(sql)
    with pytest.raises(ExprError):
        qualify_expr(sql.replace("a", "STS") if sql in ("a b", "a AS b") else sql, COLS)


# -- what a rule's query is made of ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr WHERE AMT < 0",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr VERSION AS OF 3",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr TIMESTAMP AS OF '2024-01-01'",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr LATERAL VIEW explode(split(TXN_ID, '-')) e AS part",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr a LEFT ANTI JOIN c.pos.txn_hdr b ON a.TXN_ID = b.TXN_ID",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr a JOIN c.pos.txn_hdr b USING (TXN_ID)",
        "SELECT COUNT(*) = 0 AS passed FROM (SELECT TXN_ID FROM c.pos.txn_hdr GROUP BY ROLLUP (TXN_ID)) q",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr QUALIFY row_number() OVER (ORDER BY TXN_ID) = 1",
        "SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr WHERE AMT > (SELECT avg(AMT) FROM c.pos.txn_hdr)",
        "SELECT COUNT(*) = 0 AS passed FROM (SELECT TXN_ID FROM c.pos.txn_hdr UNION ALL SELECT TXN_ID FROM c.pos.txn_hdr)",
        "WITH a AS (SELECT * FROM c.pos.txn_hdr), b AS (SELECT * FROM a) SELECT COUNT(*) > 0 AS passed FROM b",
        "SELECT MAX(n) <= 1 AS passed FROM (SELECT COUNT(*) OVER w AS n FROM c.pos.txn_hdr WINDOW w AS (PARTITION BY TXN_ID))",
    ],
)
def test_ordinary_rule_queries_pass(sql: str) -> None:
    sqlsafe.check_query(sqlsafe.parse_one(sql), TABLE)


@pytest.mark.parametrize(
    ("sql", "why"),
    [
        # the parser reads an empty time and a HAVING clause; Spark reads a call to having()
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr TIMESTAMP AS OF having(1)", "version or time"),
        (
            "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr TIMESTAMP AS OF current_timestamp()",
            "version or time",
        ),
        ("SELECT COUNT(*) > 0 AS passed FROM select", "own table"),  # Spark: a table named select
        ("SELECT COUNT(*) > 0 AS passed FROM lateral.txn_hdr", "own table"),
        ("SELECT TRANSFORM(AMT) USING 'cat' AS passed FROM c.pos.txn_hdr", "parse"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr WHERE AMT > :p", "parameter"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr TABLESAMPLE (10 PERCENT)", "TABLESAMPLE"),
        ("SELECT /*+ BROADCAST(t) */ COUNT(*) > 0 AS passed FROM c.pos.txn_hdr t", "hint"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr PIVOT (sum(AMT) FOR x IN ('a'))", "PIVOT"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr a, LATERAL (SELECT a.AMT) b", "own table"),
        ("SELECT COUNT(*) > 0 AS passed FROM (VALUES (1), (2)) AS t(a)", "can't be kept"),
        ("SELECT COUNT(*) > 0 AS passed FROM VALUES (1), (2) AS t(a)", "own table"),
        ("SELECT COUNT(*) > 0 AS passed FROM range(10)", "table function"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr DISTRIBUTE BY AMT", "DISTRIBUTE BY"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr FOR UPDATE", "FOR UPDATE"),
        ("SELECT my_udf(AMT) > 0 AS passed FROM c.pos.txn_hdr", "built"),
        ("SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr WHERE over(AMT) > 1", "parse"),
        # a name is only known where it is defined: b is another table when a is read
        (
            "WITH a AS (SELECT * FROM b), b AS (SELECT * FROM c.pos.txn_hdr) SELECT COUNT(*) > 0 AS passed FROM a",
            "not b",
        ),
        ("WITH a AS (SELECT * FROM a) SELECT COUNT(*) > 0 AS passed FROM a", "not a"),
        (
            "SELECT COUNT(*) > 0 AS passed FROM (WITH a AS (SELECT 1 AS x) SELECT x FROM a)",
            "WITH must be at the start",
        ),
        ("WITH RECURSIVE r AS (SELECT 1 AS n) SELECT COUNT(*) > 0 AS passed FROM r", "RECURSIVE"),
        (
            "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr UNION ALL SELECT true FROM c.pos.txn_hdr",
            "single SELECT",
        ),
    ],
)
def test_a_rule_query_made_of_anything_else_is_refused(sql: str, why: str) -> None:
    assert why in _query_refused(sql)
