"""Measure SQL helpers: turn a variant into one aggregate expression, and check one runs."""

from __future__ import annotations

import difflib
import re
from datetime import date
from typing import Any

from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.scrub import no_access, plain_error
from gaia.services import snapshot, sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr


class SQLCheckError(ValueError):
    """A measure GAIA won't certify: doesn't parse, isn't an aggregate, names unknown columns, or fails."""


def variant_sql(expression: str, filters: list[str]) -> str:
    """One measure expression: the aggregate, with the variant's filters as ``FILTER (WHERE ...)``."""
    if not filters:
        return expression
    cond = " AND ".join(f"({f})" if len(filters) > 1 else f for f in filters)
    return f"{expression} FILTER (WHERE {cond})"


def _column_types(g: Gaia, asset: str) -> dict[str, str]:
    """The table's columns and their types now, asked once for one page or one decision."""

    def ask() -> dict[str, str]:
        ref = AssetRef.parse(asset)
        if callable(only := getattr(g.collector, "columns", None)):
            return dict(only(ref))
        return {c.name: c.data_type for c in g.collector.describe(ref).columns}

    return snapshot.once(("columns", asset), ask)


def measure_columns(g: Gaia, asset: str) -> set[str]:
    return set(_column_types(g, asset))


embeddable = sqlsafe.embeddable


def check_expr(g: Gaia, asset: str, sql: str, columns: set[str] | None = None) -> str:
    """``sql`` as one expression over the table's own columns: no subquery, statement or function that reaches
    outside the data. Returns the text to store and run (unqualified, comments removed)."""
    try:
        qualify_expr(sql, {"source": columns if columns is not None else measure_columns(g, asset)})
        return sqlsafe.render(sqlsafe.parse_one(sql))
    except (ExprError, sqlsafe.UnsafeSQL) as e:
        raise SQLCheckError(str(e)) from e


def check_measure(g: Gaia, asset: str, sql: str) -> str:
    """Parse, check columns and aggregation, then run it once over the table. Returns the SQL unqualified:
    as given, or without its comments when it had any (``embeddable``)."""
    try:
        tree = sqlsafe.parse_one(sql)
    except sqlsafe.UnsafeSQL as e:
        raise SQLCheckError(str(e)) from e
    if not sqlsafe.has_aggregate(tree):
        raise SQLCheckError(_one_number(tree))
    try:
        have = measure_columns(g, asset)
        qualified, _ = qualify_expr(sql, {"source": have})
    except ExprError as e:
        raise SQLCheckError(_no_column(tree, have) or str(e)) from e
    try:
        g.engine.sql(f"SELECT {qualified} AS v FROM {g.engine.table_name(AssetRef.parse(asset))} AS source")
    except Exception as e:
        raise SQLCheckError(formula_error(e)) from e
    try:  # the stored text goes into the metric view as it is written, so it is checked as written too
        return sqlsafe.checked_expression(sql)
    except sqlsafe.UnsafeSQL as e:
        raise SQLCheckError(str(e)) from e


def checked_formula(g: Gaia, asset: str, sql: str) -> str:
    """The one check for a formula a person or Gaia wrote, wherever it is written: ``check_measure``, and that it
    gives a number. Raises ``ValueError`` with what is wrong; returns the text to store."""
    sql = check_measure(g, asset, sql)
    if why := not_a_number(g, asset, sql):
        raise SQLCheckError(why)
    return sql


_NO_COLUMN = re.compile(
    r"UNRESOLVED_COLUMN.*?with name (?P<name>`.+?`) cannot be resolved"
    r"(?:.*?Did you mean one of the following\? \[(?P<near>[^\]]*)\])?",
    re.S,
)
_DIVIDES = re.compile(r"DIVIDE_BY_ZERO|division by zero", re.I)


def _last(quoted: str) -> str:
    return re.findall(r"`([^`]+)`", quoted)[-1] if "`" in quoted else quoted.strip()


def formula_error(e: BaseException | str) -> str:
    """What the database said about a formula, in words the person who wrote it can use."""
    text = str(e)
    if m := _NO_COLUMN.search(text):
        name = _last(m["name"])
        near = [_last(x) for x in (m["near"] or "").split(",") if x.strip()]
        close = difflib.get_close_matches(name.lower(), [x.lower() for x in near], 1, 0.6)
        meant = next((x for x in near if close and x.lower() == close[0]), "")
        return f"This table has no column called {name}." + (f" Did you mean {meant}?" if meant else "")
    if _DIVIDES.search(text):
        return "The formula divides by zero. Put NULLIF(…, 0) around what it divides by."
    return no_access(text) or plain_error(text.strip())[:200]


def _one_number(tree: exp.Expr) -> str:
    col = tree.find(exp.Column)
    name = col.name if col is not None else "column"
    return (
        "A KPI is one number for the whole table, so its formula has to add up, average or count something. For "
        f"example SUM({name}) or AVG({name})."
    )


def _no_column(tree: exp.Expr, have: set[str]) -> str:
    """Which word of the formula isn't a column of the table, and the column it was probably meant to be."""
    known = {c.lower(): c for c in have}
    for col in tree.find_all(exp.Column):
        if len(col.parts) == 1 and col.name.lower() not in known:
            near = difflib.get_close_matches(col.name.lower(), list(known), 1, 0.6)
            return f"This table has no column called {col.name}." + (
                f" Did you mean {known[near[0]]}?" if near else ""
            )
    return ""


def read_from(g: Gaia, asset: str) -> AssetRef:
    """The table a table's KPIs are calculated on: its corrected copy when a person chose that (D-218)."""
    from gaia.services.quality import corrected_use

    return corrected_use.source(g, corrected_use.KPIS, asset, asset)


TEXT = ("string", "varchar", "char", "text")


def not_a_number(g: Gaia, asset: str, sql: str) -> str:
    """Why a formula doesn't give a number on today's data, or nothing. Adding up text gives nothing at all, and
    that isn't an error to the engine."""
    value = measure_value(g, asset, sql)
    if isinstance(value, str | date):
        return "This formula gives text or a date. A KPI has to be a number."
    if value is not None:
        return ""
    kinds = {name.lower(): kind.lower() for name, kind in _column_types(g, asset).items()}
    for node in sqlsafe.parse_one(sql).find_all(exp.Sum, exp.Avg):
        if isinstance(node.this, exp.Column) and kinds.get(node.this.name.lower(), "").startswith(TEXT):
            what = "added up" if isinstance(node, exp.Sum) else "averaged"
            return f"{node.this.name} holds text, so it can't be {what}. Pick a column with numbers."
    return ""


def measure_value(g: Gaia, asset: str, sql: str, *, table: str | None = None) -> Any:
    """The measure's value over the whole table (``table``: over this copy of it instead). ``sql`` is a stored formula, and one can reach the store
    without ``check_measure`` (an edit made while approving, a change copied from the platform), so it is
    checked again here and what runs is the checked expression."""
    try:
        tree = sqlsafe.parse_one(sql)
        sqlsafe.check_expression(tree)
    except sqlsafe.UnsafeSQL as e:
        raise SQLCheckError(str(e)) from e
    ref = AssetRef.parse(table) if table else read_from(g, asset)
    rows = g.engine.sql(f"SELECT {sqlsafe.render(tree)} AS v FROM {g.engine.table_name(ref)} AS source")
    return rows[0]["v"] if rows else None
