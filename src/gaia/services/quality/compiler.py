"""Rule compiler (spec 9.5): turns a ``RuleSpec`` into Spark SQL.

Row rules compile to a *fail expression*: a boolean that is true for a row that breaks the rule. The
executor sums every row rule's fail expression in one aggregate pass per asset. Dataset rules compile
to their own small query (or to an aggregate that joins the same pass, for freshness).

Every column name is checked against the table schema and backtick-quoted; every literal goes through
``_lit``. Custom SQL goes through ``sqlsafe``: a row condition may only use this table's columns, a dataset
query may only read this table, neither may call a function that reaches outside the data, and what runs is
the checked statement, not the text that was given.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp

from gaia.domain.assets import TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services import sqlsafe
from gaia.services.profiling import _lit, _q

ROW_TYPES = {
    "not_null",
    "accepted_values",
    "range",
    "pattern",
    "max_length",
    "not_future",
    "column_comparison",
}
DATASET_TYPES = {"unique", "unique_combination", "referential", "freshness", "row_count_change"}
OPS = {">=", ">", "<=", "<", "=", "!="}
DIMENSION = {
    "not_null": "completeness",
    "accepted_values": "validity",
    "range": "validity",
    "pattern": "validity",
    "max_length": "validity",
    "not_future": "validity",
    "column_comparison": "validity",
    "custom_sql": "validity",
    "unique": "uniqueness",
    "unique_combination": "uniqueness",
    "referential": "consistency",
    "freshness": "timeliness",
    "row_count_change": "timeliness",
}


class RuleCompileError(ValueError):
    """The rule can't run against this table (unknown column, bad params, unsafe SQL)."""


@dataclass
class Compiled:
    rule: RuleSpec
    kind: str  # "row" | "dataset" | "freshness"
    fail_expr: str | None = None  # row rules
    columns: list[str] = field(default_factory=list)  # columns shown in failure samples
    count_sql: str | None = None  # dataset rules: returns checked, failed
    sample_sql: str | None = None  # dataset rules: failing examples
    age_expr: str | None = None  # freshness: hours since the latest value, computed in the row pass

    @property
    def dimension(self) -> str:
        return DIMENSION[self.rule.type]


def is_row_rule(rule: RuleSpec) -> bool:
    if rule.type == "custom_sql":
        return "row_condition" in rule.params
    return rule.type in ROW_TYPES


def no_column(schema: TableSchema, name: str, what: str = "column") -> RuleCompileError:
    """Names the column that isn't there, without quotes: quoted text counts as a data value and is hidden (D-121)."""
    names = {c.name.lower(): c.name for c in schema.columns}
    near = difflib.get_close_matches(name.lower(), list(names), n=1, cutoff=0.75)
    said = f"The table {schema.asset.table} has no {what} {name}."
    return RuleCompileError(said + (f" Did you mean {names[near[0]]}?" if near else ""))


def _col(schema: TableSchema, name: str | None, what: str = "column") -> tuple[str, str]:
    if not name:
        raise RuleCompileError(f"{what} is required")
    c = schema.column(name)
    if c is None:
        raise no_column(schema, name)
    return _q(c.name), c.data_type.lower()


def _num_or_cast(value: Any, data_type: str) -> str:
    if isinstance(value, bool):
        raise RuleCompileError("boolean bounds are not supported")
    if isinstance(value, int | float):
        return repr(value)
    return f"CAST({_lit(str(value))} AS {data_type.upper()})"


def _is_date(t: str) -> bool:
    return t.startswith("date")


_PY_GROUP = re.compile(r"(?<!\\)((?:\\\\)*)\(\?P<([A-Za-z_]\w*)>")
_PY_BACKREF = re.compile(r"(?<!\\)((?:\\\\)*)\(\?P=([A-Za-z_]\w*)\)")


def _engine_regex(rx: str) -> str:
    """``rx`` as the engine reads it. The check above uses Python's regex and the engine uses Java's, which
    spells a named group ``(?<n>...)`` instead of ``(?P<n>...)`` and takes no underscore in the name. Nothing
    reads a group by name here, so each name is replaced by one both accept."""
    names: dict[str, str] = {}

    def group(m: re.Match[str]) -> str:
        names[m.group(2)] = f"g{len(names) + 1}"
        return f"{m.group(1)}(?<{names[m.group(2)]}>"

    out = _PY_GROUP.sub(group, rx)
    return _PY_BACKREF.sub(lambda m: f"{m.group(1)}\\k<{names.get(m.group(2), m.group(2))}>", out)


def _is_ts(t: str) -> bool:
    return t.startswith("timestamp")


def _check_custom(schema: TableSchema, sql: str) -> exp.Expr:
    try:
        tree = sqlsafe.parse_one(sql)
        sqlsafe.check_expression(tree)
    except sqlsafe.UnsafeSQL as e:
        raise RuleCompileError(f"custom row SQL {e}") from e
    names = {c.name.lower() for c in schema.columns}
    for c in tree.find_all(exp.Column):
        if c.name.lower() not in names:
            raise no_column(schema, c.name)
    if clash := sqlsafe.same_named_column(tree, names):
        raise RuleCompileError(f"custom row SQL: {clash}")
    return tree


def compile_rule(
    rule: RuleSpec, schema: TableSchema, table: str, *, ref_table: str | None = None
) -> Compiled:
    """``table`` is the engine's name for the asset; ``ref_table`` the referenced table (referential)."""
    p = rule.params
    t = rule.type
    if t == "not_null":
        c, _ = _col(schema, rule.column)
        blank = f" OR trim(CAST({c} AS STRING)) = ''" if p.get("treat_blank_as_null") else ""
        return Compiled(rule, "row", f"({c} IS NULL{blank})", [rule.column or ""])
    if t == "accepted_values":
        c, _ = _col(schema, rule.column)
        values = p.get("values")
        if not isinstance(values, list) or not values:
            raise RuleCompileError("accepted_values needs a non-empty `values` list")
        vals = ", ".join(_lit(str(v)) for v in values)
        return Compiled(
            rule, "row", f"({c} IS NOT NULL AND CAST({c} AS STRING) NOT IN ({vals}))", [rule.column or ""]
        )
    if t == "range":
        c, dt = _col(schema, rule.column)
        parts = []
        if p.get("min") is not None:
            op = ">" if p.get("exclusive_min") else ">="
            parts.append(f"NOT ({c} {op} {_num_or_cast(p['min'], dt)})")
        if p.get("max") is not None:
            op = "<" if p.get("exclusive_max") else "<="
            parts.append(f"NOT ({c} {op} {_num_or_cast(p['max'], dt)})")
        if not parts:
            raise RuleCompileError("range needs `min` and/or `max`")
        return Compiled(rule, "row", f"({c} IS NOT NULL AND ({' OR '.join(parts)}))", [rule.column or ""])
    if t == "pattern":
        c, _ = _col(schema, rule.column)
        rx = p.get("regex")
        if not isinstance(rx, str) or not rx:
            raise RuleCompileError("pattern needs `regex`")
        try:
            re.compile(rx)
        except re.error as e:
            raise RuleCompileError(f"bad regex: {e}") from e
        return Compiled(
            rule,
            "row",
            f"({c} IS NOT NULL AND NOT (CAST({c} AS STRING) RLIKE {_lit(_engine_regex(rx))}))",
            [rule.column or ""],
        )
    if t == "max_length":
        c, _ = _col(schema, rule.column)
        n = p.get("max")
        if not isinstance(n, int) or n < 0:
            raise RuleCompileError("max_length needs integer `max`")
        return Compiled(rule, "row", f"(length(CAST({c} AS STRING)) > {n})", [rule.column or ""])
    if t == "not_future":
        c, dt = _col(schema, rule.column)
        if _is_ts(dt):
            cond = f"{c} > current_timestamp()"
        elif _is_date(dt):
            cond = f"{c} > current_date()"
        else:  # text that isn't a date is no date in the future; a plain cast would stop the whole check
            cond = f"try_cast(CAST({c} AS STRING) AS DATE) > current_date()"
        return Compiled(rule, "row", f"({c} IS NOT NULL AND {cond})", [rule.column or ""])
    if t == "column_comparison":
        left = p.get("left") or rule.column
        right = p.get("right")
        op = p.get("op", ">=")
        if op not in OPS:
            raise RuleCompileError(f"op must be one of {sorted(OPS)}")
        lc, _ = _col(schema, left, "left column")
        rc, _ = _col(schema, right, "right column")
        sql_op = "<>" if op == "!=" else op
        if p.get("allow_null", True):
            expr = f"({lc} IS NOT NULL AND {rc} IS NOT NULL AND NOT ({lc} {sql_op} {rc}))"
        else:
            expr = f"({lc} IS NULL OR {rc} IS NULL OR NOT ({lc} {sql_op} {rc}))"
        return Compiled(rule, "row", expr, [str(left), str(right)])
    if t == "custom_sql":
        if "row_condition" in p:
            tree = _check_custom(schema, str(p["row_condition"]))
            cond = sqlsafe.render(tree)
            cols = sorted({c.name for c in tree.find_all(exp.Column)})
            real = [schema.column(c).name for c in cols if schema.column(c)]  # type: ignore[union-attr]
            return Compiled(rule, "row", f"(NOT coalesce(({cond}), false))", real)
        if "dataset_sql" in p:
            try:
                ds_tree = sqlsafe.parse_one(str(p["dataset_sql"]).replace("{table}", table))
                sqlsafe.check_query(ds_tree, table)
            except sqlsafe.UnsafeSQL as e:
                raise RuleCompileError(
                    f"dataset SQL {e}. It is one SELECT over {{table}} that returns a `passed` column"
                ) from e
            sql = sqlsafe.render(ds_tree)
            return Compiled(
                rule,
                "dataset",
                count_sql=f"SELECT 1 AS checked, CASE WHEN passed THEN 0 ELSE 1 END AS failed FROM ({sql}) q LIMIT 1",
            )
        raise RuleCompileError("custom_sql needs `row_condition` or `dataset_sql`")
    if t in ("unique", "unique_combination"):
        cols = [str(rule.column or "")] if t == "unique" else [str(c) for c in p.get("columns") or []]
        if not cols or any(not c for c in cols):
            raise RuleCompileError(f"{t} needs columns")
        qcols = [_col(schema, c)[0] for c in cols]
        key = qcols[0] if len(qcols) == 1 else f"struct({', '.join(qcols)})"
        nn = " AND ".join(f"{c} IS NOT NULL" for c in qcols)
        dup = (
            f"SELECT {', '.join(qcols)}, COUNT(*) AS n FROM {table} WHERE {nn} GROUP BY {', '.join(qcols)} "
            f"HAVING COUNT(*) > 1"
        )
        return Compiled(
            rule,
            "dataset",
            columns=[str(c) for c in cols],
            # failed = rows beyond the first for each repeated key
            count_sql=f"SELECT COUNT({key}) AS checked, COUNT({key}) - COUNT(DISTINCT {key}) AS failed FROM {table}",
            sample_sql=f"{dup} ORDER BY n DESC LIMIT {{limit}}",
        )
    if t == "referential":
        c, _ = _col(schema, rule.column)
        ref_col = p.get("ref_column")
        if not ref_table or not ref_col or not re.fullmatch(r"[A-Za-z0-9_]+", str(ref_col)):
            raise RuleCompileError("referential needs `ref_asset` and a plain `ref_column`")
        rcol = _q(str(ref_col))
        anti = (
            f"FROM {table} t LEFT ANTI JOIN (SELECT DISTINCT {rcol} AS k FROM {ref_table}) r "
            f"ON t.{c} = r.k WHERE t.{c} IS NOT NULL"
        )
        return Compiled(
            rule,
            "dataset",
            columns=[rule.column or ""],
            count_sql=(
                f"SELECT (SELECT COUNT({c}) FROM {table}) AS checked, (SELECT COUNT(*) {anti}) AS failed"
            ),
            sample_sql=f"SELECT t.{c} {anti} LIMIT {{limit}}",
        )
    if t == "freshness":
        col_name = p.get("timestamp_column") or rule.column
        c, dt = _col(schema, col_name, "timestamp column")
        hours = p.get("max_age_hours")
        if not isinstance(hours, int | float) or hours <= 0:
            raise RuleCompileError("freshness needs positive `max_age_hours`")
        ts = c if _is_ts(dt) else f"CAST({c} AS TIMESTAMP)" if _is_date(dt) else f"try_cast({c} AS TIMESTAMP)"
        age = f"(unix_timestamp(current_timestamp()) - unix_timestamp(MAX({ts}))) / 3600.0"
        return Compiled(rule, "freshness", columns=[str(col_name)], age_expr=age)
    if t == "row_count_change":
        pct = p.get("max_change_pct")
        if not isinstance(pct, int | float) or pct <= 0:
            raise RuleCompileError("row_count_change needs positive `max_change_pct`")
        return Compiled(rule, "dataset")  # evaluated from the row pass count and the previous run
    raise RuleCompileError(f"unsupported rule type {t}")
