"""SQL pieces shared by proposal validation and code generation: safe expressions and the FROM clause."""

from __future__ import annotations

import json
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project
from gaia.services.profiling import _q

_DISALLOWED = (
    exp.Select,
    exp.Subquery,
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Command,
)


class ExprError(ValueError):
    """A transform expression GAIA won't run (doesn't parse, unknown column, subquery, DDL)."""


def qualify_expr(expr: str, columns_by_alias: dict[str, set[str]]) -> tuple[str, set[str]]:
    """Parse a Spark SQL expression, qualify bare columns with their source alias and check every column.

    Returns the rewritten expression and the aliases it reads.
    """
    try:
        tree = sqlglot.parse_one(expr, read="spark")
    except sqlglot.errors.ParseError as e:
        raise ExprError(f"does not parse: {e}") from e
    if tree is None or isinstance(tree, _DISALLOWED) or any(tree.find_all(*_DISALLOWED)):
        raise ExprError("must be a single expression without subqueries or statements")
    lower = {a.lower(): {c.lower(): c for c in cols} for a, cols in columns_by_alias.items()}
    used: set[str] = set()
    for col in list(tree.find_all(exp.Column)):
        name = col.name.lower()
        table = col.table.lower() if col.table else ""
        if table:
            if table not in lower or name not in lower[table]:
                raise ExprError(f"unknown column {col.table}.{col.name}")
            alias = table
        else:
            owners = [a for a, cols in lower.items() if name in cols]
            if len(owners) != 1:
                raise ExprError(f"column {col.name} is {'ambiguous' if owners else 'unknown'}; qualify it")
            alias = owners[0]
            col.set("table", exp.to_identifier(alias))
        col.set("this", exp.to_identifier(lower[alias][name]))
        used.add(alias)
    return tree.sql(dialect="spark"), used


def join_path(joins: list[dict[str, Any]], driving: str, needed: set[str]) -> list[dict[str, Any]]:
    """The joins needed to reach every asset in ``needed`` from ``driving``, in a valid order."""
    by_right = {str(j["right_asset"]).lower(): j for j in joins}
    want: list[dict[str, Any]] = []
    for asset in needed:
        cur = asset.lower()
        chain = []
        while cur != driving.lower():
            j = by_right.get(cur)
            if j is None:
                raise ExprError(f"no approved join reaches {asset} from {driving}")
            chain.append(j)
            cur = str(j["left_asset"]).lower()
        for j in reversed(chain):
            if j not in want:
                want.append(j)
    # order so every join's left side is already in scope
    ordered, have = [], {driving.lower()}
    while want:
        nxt = next(j for j in want if str(j["left_asset"]).lower() in have)
        ordered.append(nxt)
        have.add(str(nxt["right_asset"]).lower())
        want.remove(nxt)
    return ordered


def from_clause(
    g: Gaia, project: Project, driving: str, joins: list[dict[str, Any]], *, sample_rows: int | None = None
) -> str:
    aliases = project.aliases()
    base = g.engine.table_name(AssetRef.parse(driving))
    if sample_rows:
        base = f"(SELECT * FROM {base} LIMIT {int(sample_rows)})"
    lines = [f"FROM {base} AS {aliases[driving]}"]
    for j in joins:
        t = g.engine.table_name(AssetRef.parse(str(j["right_asset"])))
        jt = "LEFT JOIN" if j["join_type"] == "left" else "INNER JOIN"
        if applied_fix(j) == "dedupe":
            part = ", ".join(_q(str(rc)) for _, rc in json.loads(j.get("keys_json") or "[]")) or "1"
            by = _fix(j).get("order_by")
            newest = f"{_q(str(by))} DESC NULLS LAST, " if by else ""
            t = (
                f"(SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {part} ORDER BY {newest}{part}) AS _gaia_rn "
                f"FROM {t}) WHERE _gaia_rn = 1)"
            )
        on = str(j["condition_sql"])
        if j.get("join_filter_sql"):
            on += f" AND ({j['join_filter_sql']})"
        lines.append(f"{jt} {t} AS {aliases[str(j['right_asset'])]} ON {on}")
    return "\n".join(lines)


def _fix(j: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(j.get("fix_json") or "{}") or {}
    except (TypeError, ValueError):
        return {}


def applied_fix(j: dict[str, Any]) -> str | None:
    return _fix(j).get("applied")
