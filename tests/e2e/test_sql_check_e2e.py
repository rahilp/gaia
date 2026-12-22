"""The SQL check agrees with Spark's own parser (D-188).

The check reads SQL with sqlglot; what runs is what Spark reads. Wherever the two read a text differently the
check has to refuse it, or a model's draft could call a function or read a table the check never saw. These
tests put everything that passes in front of Spark's parser, inside the statements GAIA builds, and look at
what Spark sees there: which functions, which tables and which steps.
"""

from __future__ import annotations

import itertools
import json
import os
import re
from typing import Any

import pytest
from sqlglot.dialects.spark import Spark

from gaia.adapters.databricks.sql import SparkRunner, SubstitutionRefused, string_literal
from gaia.adapters.local.engine import get_spark
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services import sqlsafe
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.quality.compiler import RuleCompileError, compile_rule
from gaia.services.sql_builtins import BUILTINS

pytestmark = pytest.mark.spark

OWN = "c.pos.txn_hdr"
TABLE = "`c`.`pos`.`txn_hdr`"
# Every word Spark's grammar knows, and a few names: a function nobody defined, one of another SQL dialect,
# built-ins with a syntax of their own and ones that reach outside the data.
WORDS = sorted(
    {k.lower() for k in Spark.Tokenizer.KEYWORDS if re.fullmatch(r"[A-Za-z_]+", k)}
    | set("my_udf strftime transform reduce any some all first position trim count upper".split())  # noqa: SIM905
    | set("secret read_files range explode identifier ai_query version timestamp cat".split())  # noqa: SIM905
)
CALLS = ("UnresolvedFunction", "UnresolvedGenerator", "UnresolvedTableValuedFunction", "UnresolvedTVFAliases")
EXPRESSIONS = [
    "{w}(a)",
    "{w} (a)",
    "{w}()",
    "{w}(a, b)",
    "{w}(DISTINCT a)",
    "{w}(a) OVER (ORDER BY b)",
    "{w}(a ORDER BY b)",
    "{w}(a) USING 'cat'",
    "{w}(a AS INT)",
    "{w}(a FROM b)",
    "{w}(*)",
    "x.{w}(a)",
    "`{w}`(a)",
    "1 + {w}(a)",
    "a {w} (b)",
    "a {w} b",
    "a {w}",
    "{w} a",
    "{w}",
    "{w} 'x'",
    "a IS {w}",
    "a = {w}",
    "a LIKE {w} (b)",
    "a, {w}(b)",
    "a AS {w}",
    "CASE {w} WHEN a THEN b END",
    "INTERVAL {w} DAY",
    "CAST(a AS {w})",
    "a {w} BY b",
    "a {w} 1",
    "a {w} SELECT 1",
    "a {w} VIEW explode(b) t AS c",
    "sum(a) OVER ({w} BY b)",
    "first(a) {w} NULLS",
    "transform(a, x -> {w}(x))",
]
QUERIES = [
    "SELECT {w}(AMT) > 0 AS passed FROM c.pos.txn_hdr",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr WHERE {w}(AMT) > 1",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr GROUP BY TXN_ID HAVING {w}(AMT) > 0",
    "SELECT COUNT(*) > 0 AS passed FROM {w}(1)",
    "SELECT COUNT(*) > 0 AS passed FROM {w}",
    "SELECT COUNT(*) > 0 AS passed FROM {w}.txn_hdr",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr {w}",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr, {w}(AMT)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr, LATERAL {w}(AMT)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr {w} JOIN c.pos.txn_hdr u ON (true)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr {w} (SELECT 1 AS a FROM c.pos.txn_hdr)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr LATERAL VIEW {w}(split(TXN_ID, '-')) e AS part",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr TIMESTAMP AS OF {w}(1)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr VERSION AS OF 3 {w}(1)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr {w} AS OF 3",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr LIMIT 1 {w} (1)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr {w} SELECT 1 FROM other.tbl",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr WHERE TXN_ID IN (SELECT TXN_ID FROM {w})",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr WHERE EXISTS ({w} other.tbl)",
    "SELECT COUNT(*) > 0 AS passed FROM c.pos.txn_hdr AS {w} JOIN {w} ON true",
    "SELECT {w} (AMT) USING 'cat' AS passed FROM c.pos.txn_hdr",
    "SELECT COUNT(*) > 0 AS passed, {w}(AMT) USING 'cat' FROM c.pos.txn_hdr",
    "SELECT /*+ {w}(t) */ COUNT(*) > 0 AS passed FROM c.pos.txn_hdr t",
    "WITH {w} AS (SELECT AMT AS a FROM c.pos.txn_hdr) SELECT COUNT(*) = 0 AS passed FROM {w}",
    "WITH x AS (SELECT 1 AS a FROM {w}) SELECT COUNT(*) = 0 AS passed FROM x",
    "WITH x AS (SELECT 1 AS a FROM c.pos.txn_hdr) SELECT COUNT(*) = 0 AS passed FROM x, {w}",
    "{w} (SELECT COUNT(*) = 0 AS passed FROM c.pos.txn_hdr)",
]
# The steps a rule's query may turn into. A script, a table function or an inline table is not among them.
STEPS = set(
    "Project Filter SubqueryAlias Aggregate Sort GlobalLimit LocalLimit Offset Join Union Distinct Except "  # noqa: SIM905
    "Intersect UnresolvedWith CTERelationDef Generate WithWindowDefinition Window OneRowRelation".split()
)


@pytest.fixture(scope="module")
def parser() -> Any:
    return get_spark()._jsparkSession.sessionState().sqlParser()


def _nodes(o: Any) -> Any:
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _nodes(v)
    elif isinstance(o, list):
        for v in o:
            yield from _nodes(v)


def _name(v: Any) -> str:
    if isinstance(v, dict):  # a function's identifier
        v = [v.get("catalog"), v.get("database"), v.get("funcName") or v.get("name")]
    if isinstance(v, list):
        return ".".join(str(x) for x in v if x).lower()
    return str(v or "").strip("[]").replace(", ", ".").replace("`", "").lower()


def _spark_sees(
    parser: Any, statement: str
) -> tuple[list[dict[str, Any]], set[str], set[str], set[str]] | None:
    """How Spark's parser reads ``statement``: its steps, and the functions, tables and step kinds in it.
    None when Spark does not parse it, which is an error at run time and nothing worse."""
    try:
        plan = json.loads(parser.parsePlan(statement).toJSON())
    except Exception:
        return None
    functions, tables, steps = set(), set(), set()
    for n in _nodes(plan):
        cls = str(n.get("class", ""))
        kind = cls.rsplit(".", 1)[-1]
        if ".plans.logical." in cls:
            steps.add(kind)
        if kind in CALLS:
            functions.add(_name(n.get("nameParts") or n.get("name") or n.get("multipartIdentifier")))
        if kind in ("UnresolvedRelation", "UnresolvedInlineTable"):
            tables.add(_name(n.get("multipartIdentifier")) or kind)
    return plan, functions, tables, steps


def test_what_passes_as_an_expression_is_one_value_to_spark(parser: Any) -> None:
    passed, wrong = 0, []
    for word, shape in itertools.product(WORDS, EXPRESSIONS):
        text = shape.format(w=word)
        try:
            written = sqlsafe.checked_expression(text)  # as it is stored
            run = qualify_expr(text.replace("x.", "m."), {"m": {"a", "b", "x"}})[0] if "x." in text else None
        except (sqlsafe.UnsafeSQL, ExprError):
            continue
        passed += 1
        for sql in {written, run} - {None}:
            for where, shape_of in (
                (f"SELECT {sql} AS v FROM {OWN} AS m", ["Project", "SubqueryAlias", "UnresolvedRelation"]),
                (
                    f"SELECT 1 AS v FROM {OWN} AS m WHERE {sql}",
                    ["Project", "Filter", "SubqueryAlias", "UnresolvedRelation"],
                ),
            ):
                seen = _spark_sees(parser, where)
                if seen is None:
                    continue
                plan, functions, tables, steps = seen
                items = [i[0].get("name") for i in plan[0].get("projectList") or []]
                if (
                    functions - BUILTINS
                    or tables != {OWN}
                    or [str(n["class"]).rsplit(".", 1)[-1] for n in plan] != shape_of
                    or steps - set(shape_of)
                    or items != ["v"]
                ):
                    wrong.append((text, where, sorted(functions - BUILTINS), sorted(tables), sorted(steps)))
    assert passed > 500  # the comparison is not empty
    assert not wrong, wrong[:5]


def test_what_passes_as_a_rule_query_reads_only_its_table_to_spark(parser: Any) -> None:
    passed, wrong = 0, []
    for word, shape in itertools.product(WORDS, QUERIES):
        text = shape.format(w=word)
        try:
            tree = sqlsafe.parse_one(text)
            sqlsafe.check_query(tree, TABLE)
            run = sqlsafe.render(tree)
        except sqlsafe.UnsafeSQL:
            continue
        passed += 1
        seen = _spark_sees(parser, run)
        if seen is None:
            continue
        _, functions, tables, steps = seen
        top = tree.args.get("with_")
        named = {str(c.alias).lower() for c in top.expressions} if top is not None else set()
        if functions - BUILTINS or tables - {OWN} - named or steps - STEPS:
            wrong.append((text, run, sorted(functions - BUILTINS), sorted(tables), sorted(steps - STEPS)))
    assert passed > 100
    assert not wrong, wrong[:5]


def test_a_script_transform_runs_a_command_on_spark_and_is_refused_everywhere() -> None:
    spark = get_spark()
    # What the check is for: to Spark this "expression" is a script to pipe the rows through.
    ran = spark.sql(
        "SELECT TRANSFORM(a) USING 'cat' AS v FROM VALUES ('through-a-process') AS t(a)"
    ).collect()
    assert [r.v for r in ran] == ["through-a-process"]
    schema = TableSchema(
        asset=AssetRef.parse(OWN),
        columns=[
            ColumnSchema(name="TXN_ID", data_type="string"),
            ColumnSchema(name="AMT", data_type="double"),
        ],
    )
    with pytest.raises(ExprError, match="script"):
        qualify_expr("TRANSFORM(AMT) USING 'cat'", {"m": {"AMT"}})
    for params in (
        {"row_condition": "TRANSFORM(AMT) USING 'cat'"},
        {"dataset_sql": "SELECT TRANSFORM(AMT) USING 'cat' AS passed FROM {table}"},
        {
            "dataset_sql": "SELECT COUNT(*) = 0 AS passed FROM (SELECT TRANSFORM(AMT) USING 'cat' FROM {table}) q"
        },
    ):
        with pytest.raises(RuleCompileError):
            compile_rule(RuleSpec(id="r", type="custom_sql", params=params), schema, TABLE)


class _Fixed:
    """A session whose settings can't be changed, like serverless compute for most of them."""

    def __init__(self, spark: Any) -> None:
        self._spark = spark
        self.conf = self

    def set(self, key: str, value: str) -> None:
        raise RuntimeError(f"[CONFIG_NOT_AVAILABLE] {key}")

    def sql(self, text: str, **kw: Any) -> Any:
        return self._spark.sql(text, **kw)


def test_a_variable_reference_in_sql_text_is_never_filled_in() -> None:
    home = os.environ.get("HOME", "")
    spark = get_spark()
    assert spark.sql("SELECT '${env:HOME}' AS v").collect()[0].v == "${env:HOME}"  # GAIA's own session: off
    plain = spark.newSession()  # a session as Spark starts it
    plain.conf.set("spark.sql.variable.substitute", "true")
    if home:  # what the fix is for: the compute's environment in the text of a statement
        assert plain.sql("SELECT '${env:HOME}' AS v").collect()[0].v == home
    for text in ("cost ${env:HOME} it's", "${spark.sql.warehouse.dir}", "a\\b ${x", "$\\{literal"):
        assert plain.sql(f"SELECT {string_literal(text)} AS v").collect()[0].v == text
        assert plain.sql(f"SELECT {sqlsafe.text_literal(text)} AS v").collect()[0].v == text
    runner = SparkRunner(plain.newSession())  # the runner turns it off for its session
    assert runner.query("SELECT '${env:HOME}' AS v") == [{"v": "${env:HOME}"}]
    stuck = SparkRunner(_Fixed(plain))  # and where it can't, the statement is not run
    with pytest.raises(SubstitutionRefused):
        stuck.query("SELECT '${env:HOME}' AS v")
    assert stuck.query(f"SELECT {string_literal('${env:HOME}')} AS v") == [{"v": "${env:HOME}"}]
