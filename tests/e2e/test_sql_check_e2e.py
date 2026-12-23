"""The SQL check agrees with Spark's own parser (D-194, D-196).

The check reads SQL with sqlglot; what runs is what Spark reads. Wherever the two read a text differently the
check has to refuse it, or a model's draft could call a function or read a table the check never saw. These
tests put everything that passes in front of Spark's parser, inside the statements GAIA builds, and look at
what Spark sees there: which functions, which tables, which steps and which columns. They also run what GAIA
would run next to what was typed, and compare the values.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import os
import re
from typing import Any

import pytest
from sqlglot import exp
from sqlglot.dialects.spark import Spark

from gaia.adapters.databricks.sql import SparkRunner, SubstitutionRefused, string_literal
from gaia.adapters.local.engine import get_spark
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services import sqlread, sqlsafe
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
# The forms the reader has rules of its own for, with a word in every place, and the words that matter there.
TYPED_WORDS = (  # noqa: SIM905
    "a b x day days year month hour minute second week quarter dayofyear millisecond microsecond int string "
    "text date timestamp timestamp_ntz interval array map struct void variant decimal numeric double varchar "
    "char binary boolean unknown null true false first last nulls rows range unbounded preceding following "
    "current row from for in is not and or like rlike between distinct both leading trailing placing to as "
    "all any some user current_date current_timestamp current_user session_user over within filter ignore "
    "respect lateral table select case when then else end cast try_cast extract position trim substring "
    "overlay"
).split()
TYPED_EXPRESSIONS = [
    "INTERVAL 1 {w}",
    "INTERVAL '1' {w}",
    "INTERVAL 1 DAY {w}",
    "INTERVAL 1 {w} TO DAY",
    "INTERVAL - 1 {w}",
    "c + INTERVAL 1 DAY - 2 {w}",
    "INTERVAL {w} 1 DAY",
    "INTERVAL '1-2' YEAR TO {w}",
    "c - INTERVAL 1 DAY {w} 2",
    "{w} '2024-01-05'",
    "{w} 'x' 'y'",
    "DATE {w}",
    "DATE '2024-01-05' {w}",
    "extract({w} FROM a)",
    "extract(YEAR {w} a)",
    "extract(YEAR FROM {w})",
    "substring(a {w} 2)",
    "substring(a FROM 2 {w} 3)",
    "substring({w} FROM 2)",
    "trim({w} 'x' FROM a)",
    "trim({w} FROM a)",
    "trim(a {w} b)",
    "trim({w})",
    "overlay(a {w} b FROM 1)",
    "overlay(a PLACING {w} FROM 1)",
    "position(a {w} b)",
    "position({w} IN b)",
    "position({w}, b)",
    "timestampadd({w}, 1, a)",
    "dateadd({w}, 1, a)",
    "date_add({w}, 1, a)",
    "datediff({w}, a, b)",
    "dateadd(`{w}`, 1, a)",
    "dateadd(t.{w}, 1, a)",
    "date_add(a, {w})",
    "dateadd(day, 1, {w})",
    "x.dateadd({w}, 1, a)",
    "transform(a, {w} -> {w} + 1)",
    "transform(a, x -> {w})",
    "transform(a, X -> x + {w})",
    "transform(a, {w} -> upper({w}))",
    "transform(a, (x, {w}) -> x + {w})",
    "transform(a, x -> transform(b, {w} -> x + {w}))",
    "filter(a, x -> x.{w} > 1)",
    "transform(a, x -> {w}.x)",
    "transform(a, `{w}` -> {w})",
    "transform(a, x -> x {w} 1)",
    "aggregate(a, 0, (acc, x) -> acc + x, acc -> acc * {w})",
    "CAST(a AS {w})",
    "CAST(a AS {w}(10))",
    "CAST(a AS {w}(10, 2))",
    "CAST(a AS ARRAY<{w}>)",
    "CAST(a AS MAP<STRING, {w}>)",
    "CAST(a AS STRUCT<{w}: INT>)",
    "CAST(a AS STRUCT<f {w}>)",
    "CAST(a AS INTERVAL {w})",
    "CAST(a AS INT {w})",
    "TRY_CAST(a AS {w})",
    "{w}<a> - 1",
    "CAST({w} AS INT)",
    "CAST(a AS DECIMAL({w}, 2))",
    "1{w}",
    "1.5{w}",
    "1e{w}",
    "1 {w}",
    "a IS {w}",
    "a IS NOT {w}",
    "a IS {w} FROM b",
    "a {w} IN (1)",
    "a NOT {w} (1, 2)",
    "a NOT {w} 1 AND 2",
    "a BETWEEN 1 {w} 2",
    "NOT {w}",
    "{w} NOT NULL",
    "a <=> {w}",
    "a {w} NULL",
    "a IS NULL {w} b",
    "a NOT IN ({w})",
    "a LIKE 'x' ESCAPE {w}",
    "a LIKE {w} 'x'",
    "a RLIKE {w}",
    "sum(a) OVER (ORDER BY b {w})",
    "sum(a) OVER (ORDER BY b NULLS {w})",
    "sum(a) OVER (ORDER BY b ROWS {w} PRECEDING)",
    "sum(a) OVER (PARTITION BY {w} ORDER BY b)",
    "sum(a) OVER ({w})",
    "sum(a) OVER (ORDER BY b RANGE BETWEEN {w} AND CURRENT ROW)",
    "sum(a) OVER (ORDER BY b ROWS BETWEEN 1 PRECEDING AND 1 {w})",
    "{w}.{w}",
    "a.{w}.b",
    "a[{w}]",
    "({w}).f",
    "CASE WHEN a THEN {w} END",
    "CASE a WHEN {w} THEN 1 ELSE {w} END",
    "a COLLATE {w}",
    "upper({w} => a)",
    "struct(a AS {w})",
    "struct({w} AS a)",
    "struct({w} a)",
    "named_struct('x', {w})",
    "count(DISTINCT {w})",
    "count({w} a)",
    "first(a {w} NULLS)",
    "-{w}",
    "a + {w} b",
    "a << {w}",
    "a || {w}",
    "({w})",
    "({w}, a)",
    "a = ({w})",
    "{w} = {w}",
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


def _kind(node: Any) -> str:
    return str(node.get("class", "")).rsplit(".", 1)[-1] if isinstance(node, dict) else ""


def _expression(parser: Any, text: str) -> tuple[Any, list[dict[str, Any]]] | None:
    """Spark's parse of ``text`` as one expression: (node, children) from the top, and its nodes in a row.
    None when Spark does not read it."""
    try:
        nodes = json.loads(parser.parseExpression(text).toJSON())
    except Exception:
        return None

    def build(i: int) -> tuple[Any, int]:
        kids, j = [], i + 1
        for _ in range(int(nodes[i].get("num-children", 0))):
            kid, j = build(j)
            kids.append(kid)
        return (nodes[i], kids), j

    return build(0)[0], nodes


def _alike(o: Any) -> Any:
    """Spark's parse without what differs between two texts it reads the same way: the ids it gives out anew
    for every parse, and the case of a function's name and of EXTRACT's field."""
    if isinstance(o, dict):
        out = {k: _alike(v) for k, v in o.items() if k not in ("exprId", "resultId")}
        if _kind(out) in CALLS:
            out.update(
                {k: v.lower() for k, v in out.items() if k in ("nameParts", "name") and isinstance(v, str)}
            )
        return out
    if isinstance(o, list):
        row = [_alike(v) for v in o]
        for call, field in itertools.pairwise(row):
            if _kind(call) in CALLS and call.get("nameParts") == "[extract]" and isinstance(field, dict):
                field["value"] = str(field.get("value")).lower()
        return row
    return re.sub(r"\[B@[0-9a-f]+", "[B@", o) if isinstance(o, str) else o


def _names(v: Any) -> list[str]:
    return [p for p in str(v).strip("[]").split(", ") if p]


def _spark_reads(top: Any) -> tuple[set[str], set[str]]:
    """The columns and the functions in Spark's parse. A lambda's own variable is not a column."""
    columns: set[str] = set()
    functions: set[str] = set()

    def visit(tree: Any, variables: frozenset[str]) -> None:
        node, kids = tree
        kind = _kind(node)
        if kind == "LambdaFunction":  # its body, then its variables
            own = {_names(k[0]["nameParts"])[0].lower() for k in kids[1:]}
            visit(kids[0], variables | own)
            return
        if kind in ("UnresolvedAttribute", "UnresolvedNamedLambdaVariable"):
            parts = _names(node["nameParts"])
            if kind == "UnresolvedAttribute" or parts[0].lower() not in variables:
                columns.add(".".join(parts).lower())
        elif kind in ("UnresolvedStar", "UnresolvedRegex"):
            columns.add("*")
        elif kind in CALLS:
            functions.add(_name(node.get("nameParts") or node.get("name") or node.get("multipartIdentifier")))
        for kid in kids:
            visit(kid, variables)

    visit(top, frozenset())
    return columns, functions


def _check_reads(tree: exp.Expr) -> tuple[set[str], set[str]]:
    """The columns and the functions in the check's tree, named the way Spark names them."""
    columns: set[str] = set()
    functions: set[str] = set()
    for col in tree.find_all(exp.Column):
        if isinstance(col.this, exp.Star):
            columns.add("*")
            continue
        parts = [p.name for p in col.parts]
        node: exp.Expr = col
        while (
            isinstance(node.parent, exp.Dot)
            and node.arg_key == "this"
            and isinstance(node.parent.expression, exp.Identifier)
        ):
            node = node.parent
            parts.append(node.expression.name)  # a field inside the column
        columns.add(".".join(parts).lower())
    for call in tree.find_all(exp.Anonymous):
        parts = [call.name]
        left = call.parent.this if isinstance(call.parent, exp.Dot) and call.arg_key == "expression" else None
        while left is not None:  # catalog.schema.function(...)
            parts.insert(0, left.expression.name if isinstance(left, exp.Dot) else left.name)
            left = left.this if isinstance(left, exp.Dot) else None
        functions.add(".".join(parts).lower())
    return columns, functions


def test_spark_reads_the_columns_and_functions_the_check_sees(parser: Any) -> None:
    """What the check passes, Spark reads as the check does: the text that is written back means what the
    typed text means, every column Spark reads is a column in the check's tree and the other way round, and
    so is every function. Who may see a mapped column is worked out from those columns."""
    texts = [shape.format(w=word) for word, shape in itertools.product(WORDS, EXPRESSIONS)]
    texts += [shape.format(w=word) for word, shape in itertools.product(TYPED_WORDS, TYPED_EXPRESSIONS)]
    compared = 0
    wrong: list[tuple[Any, ...]] = []
    for text in texts:
        try:
            tree = sqlsafe.parse_one(text)
            sqlsafe.check_expression(tree)
            written = sqlsafe.render(tree)
        except sqlsafe.UnsafeSQL:
            continue
        typed, run = _expression(parser, text), _expression(parser, written)
        if run is None:  # syntax only Databricks has, such as a::INT: this Spark reads neither text
            if typed is not None:
                wrong.append((text, written, "Spark reads only what was typed"))
            continue
        compared += 1
        if typed is None:
            wrong.append((text, written, "Spark reads only what is written"))
        elif _alike(typed[1]) != _alike(run[1]) and not sqlread.bare_words(tree):
            wrong.append((text, written, "Spark reads the two another way"))
        columns, functions = _spark_reads(run[0])
        seen, called = _check_reads(tree)
        if columns != seen or functions - called or functions - BUILTINS:
            wrong.append((text, written, sorted(columns ^ seen), sorted(functions - called)))
    assert compared > 5000  # the comparison is not empty
    assert not wrong, wrong[:5]


# What a person may type over the table below. Each used to be stored and run as other text.
VALUES = [
    "ORD_DT - INTERVAL 1 YEAR 2 MONTHS",
    "ORD_DT + INTERVAL '3' DAY",
    "TS - INTERVAL 1 DAY 2 HOURS",
    "AMT * 1.5BD",
    "QTY + 2L",
    "STS <=> 'ab'",
    "SUBSTRING(STS FROM 2 FOR 3)",
    "position('b' IN STS)",
    "trim(BOTH 'x' FROM STS)",
    "nvl(STS, 'n/a')",
    "date_trunc('month', TS)",
    "dateadd(DAY, 1, ORD_DT)",
    "timestampadd(HOUR, 1, TS)",
    "timestampdiff(HOUR, TS, TS + INTERVAL 5 HOURS)",
    "regexp_extract(STS, '([a-z]+)', 1)",
    "instr(STS, 'b')",
    "mod(QTY, 3)",
    "int(AMT)",
    "string(AMT)",
    "STS NOT IN ('ab', 'b')",
    "STS IS NOT NULL",
    "named_struct('x', STS)",
    "+AMT",
    ".5 * AMT",
    "ORD_DT < DATE '2024-01-05'",
    "TS > TIMESTAMP '2024-01-05 10:00:00'",
    "transform(TAGS, X -> x + QTY)",
    "aggregate(TAGS, 0, (acc, x) -> ACC + x)",
    "filter(TAGS, x -> x > 1)",
    "CAST(AMT AS DECIMAL(10, 2))",
    "CASE WHEN AMT > 0 THEN 'pos' ELSE 'neg' END",
    "STS LIKE 'a%' OR NOT STS RLIKE '^x'",
    "date_format(ORD_DT, 'yyyyMMdd')",
    "extract(YEAR FROM ORD_DT)",
    "ORD_DT < CURRENT_DATE",
    "from_utc_timestamp(TS, 'Europe/Berlin')",
    "first_value(STS) IGNORE NULLS OVER (ORDER BY ID)",
    "rank() OVER (ORDER BY AMT DESC NULLS LAST)",
    "sum(AMT) OVER (ORDER BY ID ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
]


def test_what_runs_gives_the_values_of_what_was_typed() -> None:
    spark = get_spark()
    spark.createDataFrame(
        [
            (1, "ab", 12.5, dt.date(2024, 3, 15), dt.datetime(2024, 3, 15, 10, 30), [1, 2, 3], 4),
            (2, "xbx", -3.0, dt.date(2023, 12, 31), dt.datetime(2023, 12, 31, 23, 59, 59), [], 7),
            (3, None, None, None, None, None, None),
            (4, "", 0.0, dt.date(2024, 2, 29), dt.datetime(2024, 2, 29, 0, 0), [5, None], 0),
        ],
        "ID INT, STS STRING, AMT DOUBLE, ORD_DT DATE, TS TIMESTAMP, TAGS ARRAY<INT>, QTY INT",
    ).createOrReplaceTempView("gaia_as_typed")
    columns = {"m": {"ID", "STS", "AMT", "ORD_DT", "TS", "TAGS", "QTY"}}

    def values(sql: str) -> list[Any]:
        return [r.v for r in spark.sql(f"SELECT {sql} AS v FROM gaia_as_typed AS m ORDER BY m.ID").collect()]

    for typed in VALUES:
        run = qualify_expr(typed, columns)[0]
        assert values(run) == values(typed), (typed, run)
        assert values(sqlsafe.checked_expression(typed)) == values(typed), typed
    # What this is for: the writer GAIA had took the 2 months off the length of time and added them.
    run = qualify_expr("ORD_DT - INTERVAL 1 YEAR 2 MONTHS", columns)[0]
    assert values(run)[0] == dt.date(2023, 1, 15)
    assert values("m.ORD_DT - INTERVAL '1' YEAR + INTERVAL '2' MONTHS")[0] == dt.date(2023, 5, 15)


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
    with pytest.raises(ExprError, match="does not parse"):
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
