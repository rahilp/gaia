"""Measure SQL helpers: turn a variant into one aggregate expression, and check one runs."""

from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from gaia.domain.assets import AssetRef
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


def measure_columns(g: Gaia, asset: str) -> set[str]:
    return {c.name for c in g.collector.describe(AssetRef.parse(asset)).columns}


def check_measure(g: Gaia, asset: str, sql: str) -> str:
    """Parse, check columns and aggregation, then run it once over the table. Returns the SQL unqualified."""
    try:
        tree = sqlglot.parse_one(sql, dialect="databricks")
    except SqlglotError as e:
        raise SQLCheckError(f"doesn't parse: {str(e).splitlines()[0]}") from e
    if tree is None or not any(True for _ in tree.find_all(exp.AggFunc)):
        raise SQLCheckError("a KPI must be an aggregate (SUM, COUNT, AVG ...)")
    try:
        qualified, _ = qualify_expr(sql, {"source": measure_columns(g, asset)})
    except ExprError as e:
        raise SQLCheckError(str(e)) from e
    try:
        g.engine.sql(f"SELECT {qualified} AS v FROM {g.engine.table_name(AssetRef.parse(asset))} AS source")
    except Exception as e:
        raise SQLCheckError(str(e).splitlines()[0][:200]) from e
    return sql


def measure_value(g: Gaia, asset: str, sql: str) -> Any:
    rows = g.engine.sql(f"SELECT {sql} AS v FROM {g.engine.table_name(AssetRef.parse(asset))} AS source")
    return rows[0]["v"] if rows else None
