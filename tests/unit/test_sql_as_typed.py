"""Typed SQL is kept as it was typed (D-196).

The check used to store and run what sqlglot's Spark writer made of a text, and that writer translates: it
turned ``to_char(d, 'yyyyMMdd')`` into ``CAST(d AS STRING)`` and ``d - INTERVAL 1 YEAR 2 MONTHS`` into
``d - INTERVAL '1' YEAR + INTERVAL '2' MONTHS``, so what ran was not what a person had approved.
``sqlread`` reads a text without translating it and writes it back in the same words, and
``sqlsafe.parse_one`` refuses the text it can't keep. No Spark needed here;
``tests/e2e/test_sql_check_e2e.py`` compares the reader with Spark's own parser and with the values Spark
computes.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services import sqlsafe
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.quality.compiler import RuleCompileError, compile_rule

COLS = {"m": {"MBR_ID", "STS", "AMT", "ORD_DT", "TAGS"}}

# What a person types, and the same text with each column under its source's name: what runs. Every one of
# these used to be stored and run as something else.
TYPED = [
    ("to_char(ORD_DT, 'yyyyMMdd')", "TO_CHAR(m.ORD_DT, 'yyyyMMdd')"),  # was CAST(ORD_DT AS STRING)
    ("ORD_DT - INTERVAL 1 YEAR 2 MONTHS", "m.ORD_DT - INTERVAL 1 YEAR 2 MONTHS"),  # was - 1 YEAR + 2 MONTHS
    ("ORD_DT + INTERVAL '3' DAY", "m.ORD_DT + INTERVAL '3' DAY"),
    ("AMT * 1.5BD", "m.AMT * 1.5BD"),
    ("AMT + 2L", "m.AMT + 2L"),
    ("STS <=> MBR_ID", "m.STS <=> m.MBR_ID"),
    ("SUBSTRING(STS FROM 2 FOR 3)", "SUBSTRING(m.STS FROM 2 FOR 3)"),
    ("position('a' IN STS)", "POSITION('a' IN m.STS)"),
    ("AMT::INT", "m.AMT::INT"),
    ("nvl(STS, 'n/a')", "NVL(m.STS, 'n/a')"),
    ("ifnull(STS, 'n/a')", "IFNULL(m.STS, 'n/a')"),
    ("date_trunc('month', ORD_DT)", "DATE_TRUNC('month', m.ORD_DT)"),
    ("dateadd(DAY, 1, ORD_DT)", "DATEADD(DAY, 1, m.ORD_DT)"),
    ("timestampadd(HOUR, 1, ORD_DT)", "TIMESTAMPADD(HOUR, 1, m.ORD_DT)"),
    ("regexp_extract(STS, '(\\\\d+)', 1)", "REGEXP_EXTRACT(m.STS, '(\\\\d+)', 1)"),
    ("regexp_like(STS, 'a')", "REGEXP_LIKE(m.STS, 'a')"),
    ("substr(STS, 1, 3)", "SUBSTR(m.STS, 1, 3)"),
    ("char_length(STS)", "CHAR_LENGTH(m.STS)"),
    ("instr(STS, 'a')", "INSTR(m.STS, 'a')"),
    ("mod(AMT, 3)", "MOD(m.AMT, 3)"),
    ("int(STS)", "INT(m.STS)"),
    ("string(AMT)", "STRING(m.AMT)"),
    ("STS NOT IN ('a', 'b')", "m.STS NOT IN ('a', 'b')"),
    ("STS IS NOT NULL", "m.STS IS NOT NULL"),
    ("named_struct('x', STS)", "NAMED_STRUCT('x', m.STS)"),
    ("AMT << 2", "m.AMT << 2"),
    ("+AMT", "+m.AMT"),
    (".5", ".5"),
    ("DATE '2024-01-05'", "DATE '2024-01-05'"),
    ("TIMESTAMP '2024-01-05 10:00:00'", "TIMESTAMP '2024-01-05 10:00:00'"),
    ("first(STS, true)", "FIRST(m.STS, TRUE)"),
    ("rank() OVER (ORDER BY AMT DESC NULLS LAST)", "RANK() OVER (ORDER BY m.AMT DESC NULLS LAST)"),
    ("from_utc_timestamp(ORD_DT, 'Europe/Berlin')", "FROM_UTC_TIMESTAMP(m.ORD_DT, 'Europe/Berlin')"),
    ("array_agg(STS)", "ARRAY_AGG(m.STS)"),
    ("current_date()", "CURRENT_DATE()"),
]


@pytest.fixture(autouse=True)
def _no_extra_functions() -> Iterator[None]:
    sqlsafe.allow_functions(())
    yield
    sqlsafe.allow_functions(())


def _refused(sql: str) -> str:
    with pytest.raises(sqlsafe.UnsafeSQL) as e:
        sqlsafe.checked_expression(sql)
    return str(e.value)


def _schema(*names: str) -> TableSchema:
    return TableSchema(
        asset=AssetRef.parse("c.pos.txn_hdr"),
        columns=[ColumnSchema(name=n, data_type="string") for n in names],
    )


# -- what is stored and what runs --------------------------------------------------------------------------


@pytest.mark.parametrize(("typed", "run"), TYPED)
def test_a_formula_is_stored_letter_for_letter(typed: str, run: str) -> None:
    assert sqlsafe.checked_expression(typed) == typed


@pytest.mark.parametrize(("typed", "run"), TYPED)
def test_what_runs_is_the_typed_text_with_its_columns_named(typed: str, run: str) -> None:
    assert qualify_expr(typed, COLS)[0] == run


def test_only_a_comment_and_a_closing_semicolon_are_left_out() -> None:
    assert sqlsafe.checked_expression("to_char(ORD_DT, 'yyyyMMdd') -- a key") == "TO_CHAR(ORD_DT, 'yyyyMMdd')"
    assert sqlsafe.checked_expression("/* why */ nvl(STS, 'n/a');") == "NVL(STS, 'n/a')"


def test_the_reader_and_this_sqlglot_fit_together() -> None:
    from gaia.services import sqlread

    assert sqlread.BROKEN is None  # every SQL check refuses everything while this is set


@pytest.mark.parametrize(
    ("sql", "read_as"),
    [
        ("AMT = 1 IS NULL", "(AMT = 1) IS NULL"),  # Spark groups it this way too; Gaia asks for the brackets
        ("count(ALL STS)", "COUNT(STS)"),
        ("STS NOT IN ('a') IS NULL", "(STS NOT IN ('a')) IS NULL"),
        ("STS as", "STS"),  # to Spark: the column, renamed to "as"
        ("trim(as)", "TRIM()"),
        ("transform(TAGS, as -> upper(as))", "UPPER()"),
    ],
)
def test_text_that_can_not_be_kept_is_refused_with_how_it_was_read(sql: str, read_as: str) -> None:
    why = _refused(sql)
    assert "can't be kept as it is written" in why
    assert read_as in why


# -- where Spark reads a text another way than its parts suggest --------------------------------------------


@pytest.mark.parametrize(
    ("sql", "why"),
    [
        ("AMT + NOT STS", "parse"),  # to Spark: a column named not, and STS as a new name for the sum
        ("STS = NOT AMT", "parse"),
        ("STS LIKE NOT AMT", "parse"),
        ("- NOT AMT", "parse"),
        ("current_date.x", "no fields"),
        ("(STS).f", "in brackets before a dot"),  # to Spark: STS.f, which is column f of a table STS
        ("((m.STS)).f", "in brackets before a dot"),
        ("1.5a", "isn't a number"),  # to Spark: the number 1, a dot and a name 5a
        ("0x1F", "isn't a number"),
        ("'it''s'", "Two texts"),  # to Spark: its
        ("trim(distinct)", "DISTINCT with nothing after it"),  # to Spark: a column named distinct
        ("struct(distinct STS)", "DISTINCT in STRUCT"),  # to Spark: a column named distinct, renamed to STS
        ("last_value(STS IGNORE NULLS)", "IGNORE NULLS"),
        ("first(STS RESPECT NULLS)", "RESPECT NULLS"),
        ("user(STS)", "takes nothing"),  # to Spark: USER, renamed to STS
        ("current_date(STS)", "takes nothing"),
        ("STS IS NULL IS NULL", "one condition right after another"),
        ("AMT BETWEEN 1 AND 2 IS NULL", "one condition right after another"),
        ("STS LIKE 'a%' ESCAPE '!' IS NULL", "one condition right after another"),
        ("not()", "empty brackets"),
        ("CAST(STS AS VARCHAR)", "needs a length"),
        ("CAST(STS AS ARRAY<CHAR>)", "needs a length"),
        ("CAST(STS AS TEXT)", "isn't a Spark SQL type"),
        ("CAST(AMT AS INT64)", "isn't a Spark SQL type"),
        ("CAST(STS AS TIMESTAMP WITH TIME ZONE)", "isn't a type as Spark SQL writes one"),
        ("INTERVAL AMT DAY", "INTERVAL"),
    ],
)
def test_text_spark_reads_another_way_is_refused(sql: str, why: str) -> None:
    assert why in _refused(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "NOT STS = MBR_ID",
        "AMT > 0 AND NOT STS = 'X' OR !(AMT > 1)",
        "NOT NOT AMT > 0",
        "NOT STS IS NULL",
        "coalesce(NOT AMT > 0, false)",
        "CASE WHEN NOT AMT > 0 THEN 1 END",
        "(STS IS NULL) IS NULL",
        "STS LIKE 'a%' ESCAPE '!'",
        "first(STS IGNORE NULLS)",
        "any_value(STS IGNORE NULLS)",
        "last_value(STS) IGNORE NULLS OVER (ORDER BY AMT)",
        "lag(AMT, 1) RESPECT NULLS OVER (ORDER BY ORD_DT)",
        "count(DISTINCT STS, MBR_ID)",
        "(AMT + 1).f",
        "named_struct('x', STS).x",
        "TAGS[0].f",
        "m.STS.f",
        "CAST(STS AS VARCHAR(10))",
        "CAST(STS AS STRUCT<x: DECIMAL(10, 2), y: VARCHAR(5)>)",  # a size inside a type is not a call
        "CAST(STS AS MAP<STRING, NUMERIC(10, 2)>)",
        "STS::ARRAY<CHAR(3)>",
        "user()",
        "2a + 1e5a",  # names to Spark, as here
    ],
)
def test_the_same_forms_written_the_way_spark_has_them_pass(sql: str) -> None:
    assert sqlsafe.checked_expression(sql) == sql


def test_a_size_only_makes_a_type_where_the_text_has_that_type() -> None:
    for sql in ("CAST(STS AS ARRAY<VARCHAR(5)>) || varchar(5)", "CAST(varchar(5) AS ARRAY<VARCHAR(5)>)"):
        assert "varchar() isn't one of the built-in functions" in _refused(sql)
    assert "numeric() isn't one of the built-in functions" in _refused("numeric(10, 2)")


# -- CURRENT_DATE without brackets --------------------------------------------------------------------------


def test_a_function_without_brackets_is_stored_and_run_with_them() -> None:
    # Without them Spark reads a column of that name where the table has one, on some engines only.
    assert sqlsafe.checked_expression("ORD_DT < CURRENT_DATE") == "ORD_DT < CURRENT_DATE()"
    assert sqlsafe.checked_expression("coalesce(STS, current_user)") == "COALESCE(STS, CURRENT_USER())"
    assert qualify_expr("ORD_DT < current_timestamp", COLS)[0] == "m.ORD_DT < CURRENT_TIMESTAMP()"
    assert sqlsafe.standalone("CURRENT_DATE") == "CURRENT_DATE()"
    assert sqlsafe.checked_expression("ORD_DT < current_date()") == "ORD_DT < current_date()"


def test_it_is_refused_where_a_column_has_its_name() -> None:
    cols = {"m": {"ORD_DT", "current_date"}}
    with pytest.raises(ExprError, match="both a function and a column"):
        qualify_expr("ORD_DT < CURRENT_DATE", cols)
    assert qualify_expr("ORD_DT < current_date()", cols)[0] == "m.ORD_DT < CURRENT_DATE()"
    assert qualify_expr("ORD_DT < `current_date`", cols)[0] == "m.ORD_DT < m.current_date"
    assert qualify_expr("ORD_DT < m.current_date", cols)[0] == "m.ORD_DT < m.current_date"
    rule = RuleSpec(id="r", type="custom_sql", params={"row_condition": "ORD_DT < CURRENT_DATE"})
    with pytest.raises(RuleCompileError, match="both a function and a column"):
        compile_rule(rule, _schema("ORD_DT", "current_date"), "`c`.`pos`.`txn_hdr`")
    assert "CURRENT_DATE()" in (compile_rule(rule, _schema("ORD_DT"), "`c`.`pos`.`txn_hdr`").fail_expr or "")


# -- which names are columns --------------------------------------------------------------------------------


def test_a_lambda_variable_is_not_a_column_whatever_its_case() -> None:
    # Spark matches x to X the way it matches column names. It used to be looked up as a column and refused.
    assert qualify_expr("transform(TAGS, X -> x + 1)", COLS)[0] == "TRANSFORM(m.TAGS, X -> x + 1)"
    assert qualify_expr("transform(TAGS, x -> x + AMT)", COLS)[0] == "TRANSFORM(m.TAGS, x -> x + m.AMT)"
    assert (
        qualify_expr("aggregate(TAGS, 0, (acc, x) -> ACC + X)", COLS)[0]
        == "AGGREGATE(m.TAGS, 0, (acc, x) -> ACC + X)"
    )
    with pytest.raises(ExprError, match="column y is unknown"):
        qualify_expr("transform(TAGS, x -> x + y)", COLS)


def test_what_comes_before_a_column_name_is_its_source_and_after_it_a_field() -> None:
    # Every source has a short name in the FROM, so to Spark x.m.STS is not column STS of m: it is the field STS
    # inside column m of x (D-215), and that is how it is read and checked.
    cols = {"m": {"STS"}, "x": {"m"}}
    assert qualify_expr("x.m.STS", cols) == ("x.m.STS", {"x"})
    with pytest.raises(ExprError, match=r"a column is written source\.column"):
        qualify_expr("c.pos.m.STS", cols)
    assert qualify_expr("m.STS || x.m", cols)[0] == "m.STS || x.m"


# -- aggregates, for a KPI's formula ------------------------------------------------------------------------


def test_an_aggregate_is_known_by_its_name() -> None:
    from gaia.services.sql_builtins import AGGREGATES, BUILTINS

    assert AGGREGATES <= BUILTINS
    for sql in ("sum(AMT)", "COUNT(*)", "listagg(STS, ',')", "1 + max_by(STS, AMT)", "percentile_cont(0.5)"):
        assert sqlsafe.has_aggregate(sqlsafe.parse_one(sql)), sql
    for sql in ("upper(STS)", "AMT + 1", "row_number() OVER (ORDER BY AMT)", "`sum`", "summary(AMT)"):
        assert not sqlsafe.has_aggregate(sqlsafe.parse_one(sql)), sql


@pytest.mark.parametrize(
    ("text", "row_wise"),
    [
        ("a.v", True),
        ("CAST(a.v AS STRING)", True),
        ("(CASE CAST(a.s AS STRING) WHEN 'x' THEN 'ex' ELSE NULL END)", True),
        ("transform(a.arr, x -> x + a.v)", True),
        ("concat(a.s, uuid())", True),
        ("a.window", True),  # a column of that name, not the time window
        ("a.first", True),
        ("max(a.v)", False),
        ("`max`(a.v)", False),
        ("first_value(a.v)", False),
        ("sum(a.v) OVER (PARTITION BY a.k)", False),
        ("lag(a.v) OVER (PARTITION BY a.k ORDER BY a.ts)", False),
        ("row_number() OVER (ORDER BY a.v)", False),
        ("explode(a.arr)", False),
        ("upper(json_tuple(a.s, 'a'))", False),
        ("stack(2, a.v, a.k)", False),
        ("window(a.ts, '5 minutes')", False),
    ],
)
def test_only_a_value_of_one_row_can_stand_in_another_order(text: str, row_wise: bool) -> None:
    """The ORDER BY that picks one row for a key names the target row's own expressions (D-196). One that
    counts over rows, has its own OVER, or makes several rows of one would stop the statement there."""
    assert sqlsafe.row_wise(sqlsafe.parse_one(text)) is row_wise
