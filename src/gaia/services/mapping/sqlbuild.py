"""SQL pieces shared by proposal validation and code generation: safe expressions and the FROM clause."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable
from typing import Any

from sqlglot import exp

from gaia.domain.assets import AssetRef, ColumnSchema
from gaia.services import sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project
from gaia.services.profiling import _q


class ExprError(ValueError):
    """A transform expression GAIA won't run (doesn't parse, unknown column, subquery, DDL, a function that
    reaches outside the data)."""


def qualify_expr(
    expr: str, columns_by_alias: dict[str, set[str]], *, refs: Collection[str] = ()
) -> tuple[str, set[str]]:
    """Parse a Spark SQL expression, qualify bare columns with their source alias and check every column.

    Returns the rewritten expression and the aliases it reads. Run the returned expression, not ``expr``: it is
    the one statement that was checked, without comments (``sqlsafe``). ``refs`` (``sqlsafe.MAPPING_REFS``)
    is only for text that is stored with its RULE('id') or CODE_MAP('id', value) references: SQL that runs has
    them replaced first, and one left in it is refused here like any function that isn't built in.
    """
    try:
        tree = sqlsafe.parse_one(expr)
        sqlsafe.check_expression(tree, refs)
    except sqlsafe.UnsafeSQL as e:
        raise ExprError(str(e)) from e
    lower = {a.lower(): {c.lower(): c for c in cols} for a, cols in columns_by_alias.items()}
    if clash := sqlsafe.same_named_column(tree, [c for cols in lower.values() for c in cols]):
        raise ExprError(clash)
    used: set[str] = set()
    for col in list(tree.find_all(exp.Column)):
        name = col.name.lower()
        table = col.table.lower() if col.table else ""
        if col.args.get("db") or col.args.get("catalog"):
            # Every source has a short name in the FROM, so Spark doesn't read a.b.c as column c of b: it
            # reads column b of a, or a column a, and a field inside it.
            written = ".".join(p.name for p in col.parts)
            raise ExprError(f"unknown column {written}: a column is written source.column")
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
    return sqlsafe.render(tree), used


def checked(sql: str, what: str) -> str:
    """One expression that reaches nothing but the rows it is given (``sqlsafe``), re-rendered without comments.
    For a join condition or a join filter, which a person can type or edit while approving: unlike
    ``qualify_expr`` it leaves column names to the engine."""
    try:
        tree = sqlsafe.parse_one(sql)
        sqlsafe.check_expression(tree)
    except sqlsafe.UnsafeSQL as e:
        raise ExprError(f"{what}: {e}") from e
    return sqlsafe.render(tree)


# Types Spark can sort by as they are, and types it can only sort by as text (a map, and what may hold one).
_SORTS = frozenset(
    "string char varchar tinyint byte smallint short int integer bigint long float real double decimal dec "  # noqa: SIM905
    "numeric date timestamp timestamp_ntz timestamp_ltz boolean binary".split()
)
_SORTS_AS_TEXT = frozenset({"array", "struct", "map", "variant"})


def tie_break(columns: Iterable[ColumnSchema]) -> str:
    """The end of an ORDER BY that picks one row among several: every column of the table, so two rows that
    tie on what comes before are told apart by what they hold, and the same row is picked on every run. Rows
    that still tie are the same row twice. Starts with a comma, or is empty for no columns."""
    by = []
    for c in columns:
        kind = re.split(r"[^a-z_]", c.data_type.strip().lower(), maxsplit=1)[0]
        if kind in _SORTS:
            by.append(_q(c.name))
        elif kind in _SORTS_AS_TEXT:
            by.append(f"CAST({_q(c.name)} AS STRING)")
    return "".join(f", {x}" for x in by)


def one_row_per_key(table: str, keys: list[str], newest: str | None, columns: Iterable[ColumnSchema]) -> str:
    """``table`` with one row for each value of its key columns: the one with the greatest ``newest`` if a
    column is named, and among rows that tie the first by every column (``tie_break``). Without that last
    part Spark may keep another row each time the join runs."""
    part = ", ".join(_q(k) for k in keys) or "1"
    first = f"{_q(newest)} DESC NULLS LAST, " if newest else ""
    named = {k.lower() for k in [*keys, newest or ""]}
    rest = tie_break(c for c in columns if c.name.lower() not in named)
    return (
        f"(SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {part} "
        f"ORDER BY {first}{part}{rest}) AS _gaia_rn FROM {table}) WHERE _gaia_rn = 1)"
    )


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
    """``FROM driving JOIN ...``. Raises ``ExprError`` for a join condition or filter GAIA won't run."""
    aliases = project.aliases()
    base = g.engine.table_name(AssetRef.parse(driving))
    if sample_rows:
        base = f"(SELECT * FROM {base} LIMIT {int(sample_rows)})"
    lines = [f"FROM {base} AS {aliases[driving]}"]
    for j in joins:
        t = g.engine.table_name(AssetRef.parse(str(j["right_asset"])))
        jt = "LEFT JOIN" if j["join_type"] == "left" else "INNER JOIN"
        if applied_fix(j) == "dedupe":
            keys = [str(rc) for _, rc in json.loads(j.get("keys_json") or "[]")]
            by = _fix(j).get("order_by")
            schema = g.collector.describe(AssetRef.parse(str(j["right_asset"])))
            t = one_row_per_key(t, keys, str(by) if by else None, schema.columns)
        on = checked(str(j["condition_sql"]), "join condition")
        if j.get("join_filter_sql"):
            on += f" AND ({checked(str(j['join_filter_sql']), 'join filter')})"
        lines.append(f"{jt} {t} AS {aliases[str(j['right_asset'])]} ON {on}")
    return "\n".join(lines)


def _fix(j: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(j.get("fix_json") or "{}") or {}
    except (TypeError, ValueError):
        return {}


def applied_fix(j: dict[str, Any]) -> str | None:
    return _fix(j).get("applied")
