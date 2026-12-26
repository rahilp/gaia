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
    root = exp.Paren(this=tree)  # so a column that is the whole expression can be replaced too
    for col in list(tree.find_all(exp.Column)):
        # Every source has a short name in the FROM, so Spark reads a.b.c as column b of a and the field c in
        # it, or as a column a and a field in a field. Whether the field exists is the engine's to say.
        parts: list[Any] = list(col.parts)
        first = parts[0].name.lower()
        written = ".".join(p.name for p in parts)
        if len(parts) > 1 and first in lower:
            if parts[1].name.lower() not in lower[first]:
                raise ExprError(f"unknown column {written}")
            alias, name, inside = first, parts[1].name.lower(), parts[2:]
        else:
            owners = [a for a, cols in lower.items() if first in cols]
            if len(owners) != 1:
                if len(parts) > 1:
                    raise ExprError(
                        f"unknown column {written}: a column is written source.column, and a field inside it "
                        "source.column.field"
                    )
                raise ExprError(f"column {written} is {'ambiguous' if owners else 'unknown'}; qualify it")
            alias, name, inside = owners[0], first, parts[1:]
        _replace(col, [exp.to_identifier(alias), exp.to_identifier(lower[alias][name]), *inside])
        used.add(alias)
    if many := next(
        (c.name for c in tree.find_all(exp.Anonymous) if c.name.lower() in sqlsafe.MANY_ROWS), None
    ):
        raise ExprError(
            f"{many.lower()}() makes several rows of one. For a row for each item of a list, choose the list under "
            '"One row for each item in" on the target, and use its item here'
        )
    return sqlsafe.render(root.this), used


def _replace(col: exp.Column, parts: list[exp.Identifier]) -> None:
    """Write ``col`` as these parts. The parser keeps four in a column and the rest around it."""
    names = [p.copy() for p in parts]
    head = dict(zip(("this", "table", "db", "catalog"), reversed(names[:4]), strict=False))
    node: exp.Expr = exp.Column(**head)
    for p in names[4:]:
        node = exp.Dot(this=node, expression=p)
    col.replace(node)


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


def one_row_per_key(
    table: str, keys: list[str], newest: str | None, columns: Iterable[ColumnSchema], *, others: bool = False
) -> str:
    """``table`` with one row for each value of its key columns: the one with the greatest ``newest`` if a
    column is named, and among rows that tie the first by every column (``tie_break``). Without that last
    part Spark may keep another row each time the join runs. ``others``: the rows that aren't kept instead."""
    part = ", ".join(_q(k) for k in keys) or "1"
    first = f"{_q(newest)} DESC NULLS LAST, " if newest else ""
    named = {k.lower() for k in [*keys, newest or ""]}
    rest = tie_break(c for c in columns if c.name.lower() not in named)
    return (
        f"(SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {part} "
        f"ORDER BY {first}{part}{rest}) AS _gaia_rn FROM {table}) WHERE _gaia_rn {'>' if others else '='} 1)"
    )


# How many rows of a joined table belong to a row, whatever its join keeps of them: ``<alias>_count.rows_found``.
FOUND = "rows_found"


def count_alias(alias: str) -> str:
    return f"{alias}_count"


def counted_assets(project: Project, aliases_used: Iterable[str]) -> set[str]:
    """The sources whose matching rows an expression counts, by the aliases ``qualify_expr`` says it reads."""
    names = {a.lower() for a in project.aliases().values()}
    used = {a.lower() for a in aliases_used}
    return {
        asset
        for asset, alias in project.aliases().items()
        if (c := count_alias(alias).lower()) in used and c not in names
    }


def asset_by_alias(project: Project) -> dict[str, str]:
    """Alias -> source, with the aliases that count a source's rows."""
    own = {alias: asset for asset, alias in project.aliases().items()}
    return {**{count_alias(alias): asset for alias, asset in own.items()}, **own}


def with_counts(path: list[dict[str, Any]], counted: Collection[str]) -> list[dict[str, Any]]:
    """The joins of ``path``, with the ones marked that ``from_clause`` also counts the matching rows of."""
    want = {a.lower() for a in counted}
    return [{**j, "count_rows": True} if str(j["right_asset"]).lower() in want else j for j in path]


def _count_join(condition: str, table: str, alias: str, only: str) -> str:
    """A second join to the same table with one row for each key: how many rows it has for it."""
    try:
        tree = sqlsafe.parse_one(checked(condition, "join condition"))
    except sqlsafe.UnsafeSQL as e:
        raise ExprError(f"join condition: {e}") from e
    count = count_alias(alias)

    def mine(e: exp.Expr) -> bool | None:
        """Whether an expression reads only the joined table: False for only others, None for both or neither."""
        read = {c.table.lower() == alias.lower() for c in e.find_all(exp.Column)}
        return read.pop() if len(read) == 1 else None

    keys: dict[str, str] = {}  # what the rows are counted by, and its name
    on: list[str] = []
    where = [only] if only else []
    whole = tree.unnest()
    for part in whole.flatten() if isinstance(whole, exp.And) else [whole]:
        part = part.unnest()
        if mine(part):
            where.append(f"({sqlsafe.render(part)})")
            continue
        sides = (part.this, part.expression) if isinstance(part, exp.EQ | exp.NullSafeEQ) else ()
        own = [x for x in sides if mine(x)]
        other = [x for x in sides if mine(x) is False]
        if len(own) != 1 or len(other) != 1:
            # with a range or an OR a row finds rows of several keys, and would come out once for each of them
            raise ExprError(
                f"the rows of {alias} can only be counted when the join says which columns are equal"
            )
        by = own[0].unnest()
        name = _q(by.name) if isinstance(by, exp.Column) else f"_gaia_key{len(keys) + 1}"
        same = "<=>" if isinstance(part, exp.NullSafeEQ) else "="
        keys[sqlsafe.render(by)] = name
        on.append(f"{sqlsafe.render(other[0])} {same} {count}.{name}")
    if not keys:
        raise ExprError(f"the join to {alias} has no key to count its rows by")
    return (
        f"LEFT JOIN (SELECT {', '.join(k if k.endswith(n) else f'{k} AS {n}' for k, n in keys.items())}, "
        f"COUNT(*) AS {FOUND} FROM {table} AS {alias}"
        + (f" WHERE {' AND '.join(where)}" if where else "")
        + f" GROUP BY {', '.join(keys)}) {count} ON {' AND '.join(on)}"
    )


def join_path(joins: list[dict[str, Any]], driving: str, needed: set[str]) -> list[dict[str, Any]]:
    """The joins needed to reach every asset in ``needed`` from ``driving``, in a valid order."""
    by_right = {str(j["right_asset"]).lower(): j for j in joins}
    want: list[dict[str, Any]] = []
    for asset in sorted(needed):  # always the same: another order would be other code, that nobody approved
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


# The joins Gaia builds. The main table is always on the left: the target's key comes from it, so a join that
# kept rows of the other table without a main row (right, full) would add rows that have no key.
JOIN_TYPES: dict[str, str] = {"left": "LEFT JOIN", "inner": "INNER JOIN"}


def join_type(j: dict[str, Any]) -> str:
    """The join's type as stored, lower case. Raises ``ExprError`` for one Gaia doesn't build: until D-198 such
    a join was written as an inner join, whatever its reviewer had picked."""
    jt = str(j.get("join_type") or "").strip().lower()
    if jt not in JOIN_TYPES:
        right = AssetRef.parse(str(j["right_asset"])).table
        raise ExprError(
            f"the join to {right} is a {jt or 'blank'} join, and Gaia builds left and inner joins: open the "
            "join and choose one"
        )
    return jt


def read_from(g: Gaia, project: Project, asset_id: str) -> AssetRef:
    """The table the code reads for a source: its corrected copy when a person chose that (D-218)."""
    from gaia.services.mapping.target import write_mode
    from gaia.services.quality import corrected_use

    got = corrected_use.source(g, corrected_use.PROJECT, project.project_id, asset_id)
    # chosen while the mapping still loaded another way
    if got.asset_id.lower() != asset_id.lower() and write_mode(g, project.model) == "append":
        raise ExprError(
            f"{AssetRef.parse(asset_id).table} is read from its corrected copy, but {corrected_use.ONLY_NEW}. "
            "On the Quality page choose Use the loaded data, or let the mapping load another way"
        )
    return got


def main_table(
    g: Gaia,
    project: Project,
    driving: str,
    sample_rows: int | None = None,
    *,
    without_copies: bool | None = None,
) -> str:
    """What the FROM starts with: the driving table, or a sample of it, with a row per item of its list when the
    target asks for that (D-215). ``without_copies``: one of each exact copy; None: what a person decided."""
    from gaia.services.mapping import copies
    from gaia.services.mapping.listrows import list_rows, read_as_rows

    base = g.engine.table_name(read_from(g, project, driving))
    if sample_rows:
        base = f"(SELECT * FROM {base} LIMIT {int(sample_rows)})"
    elif copies.left_out(g, project, driving) if without_copies is None else without_copies:
        base = copies.one_of_each(g, driving, base)
    rows = list_rows(g, project)
    if rows is None:
        return base
    if rows.asset_id.lower() != driving.lower():
        raise ExprError(
            f"a row for each item of {rows.path[-1]} needs {AssetRef.parse(rows.asset_id).table} as the main table"
        )
    return read_as_rows(base, rows)


def from_clause(
    g: Gaia,
    project: Project,
    driving: str,
    joins: list[dict[str, Any]],
    *,
    sample_rows: int | None = None,
    narrowed: dict[str, list[str]] | None = None,
    row_id: str | None = None,
    without_copies: bool | None = None,
) -> str:
    """``FROM driving JOIN ...``. Raises ``ExprError`` for a join condition or filter GAIA won't run.

    ``narrowed``: joined table (asset id, lower case) -> the approved row filters that read only that table,
    each a checked expression over the table's alias. They narrow the table before it is joined, so which
    main rows stay is decided by the join's own type: a left join keeps a main row whose only matches were
    filtered out, an inner join leaves it out. When the join keeps one row per key, that row is picked among
    the rows the filters keep.
    ``row_id``: also give every row of the driving table a number under this name, to count them by.
    ``without_copies``: as for ``main_table``."""
    aliases = project.aliases()
    base = main_table(g, project, driving, sample_rows, without_copies=without_copies)
    if row_id:
        base = f"(SELECT *, monotonically_increasing_id() AS {row_id} FROM {base})"
    lines = [f"FROM {base} AS {aliases[driving]}"]
    for j in joins:
        right = str(j["right_asset"])
        t = g.engine.table_name(read_from(g, project, right))
        jt = JOIN_TYPES[join_type(j)]
        by_filters = (narrowed or {}).get(right.lower(), [])
        only = " AND ".join(by_filters)
        dedupe = applied_fix(j) == "dedupe"
        if dedupe:
            keys = [str(rc) for _, rc in json.loads(j.get("keys_json") or "[]")]
            by = _fix(j).get("order_by")
            schema = g.collector.describe(AssetRef.parse(right))
            own = [f"({checked(str(j['join_filter_sql']), 'join filter')})"] if filters_first(j) else []
            if kept := [*own, *by_filters]:  # the row kept for a key is one the filters keep
                t = f"(SELECT * FROM {t} AS {aliases[right]} WHERE {' AND '.join(kept)})"
            t = one_row_per_key(t, keys, str(by) if by else None, schema.columns)
        on = checked(str(j["condition_sql"]), "join condition")
        if j.get("join_filter_sql") and not (dedupe and filters_first(j)):
            on += f" AND ({checked(str(j['join_filter_sql']), 'join filter')})"
        if only and not dedupe:
            on += f" AND {only}"
        lines.append(f"{jt} {t} AS {aliases[right]} ON {on}")
        if j.get("count_rows"):
            base = g.engine.table_name(read_from(g, project, right))
            lines.append(_count_join(str(j["condition_sql"]), base, aliases[right], only))
    return "\n".join(lines)


def _fix(j: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(j.get("fix_json") or "{}") or {}
    except (TypeError, ValueError):
        return {}


def filters_first(j: dict[str, Any]) -> bool:
    """Whether the one row for each key is picked among the rows the join's own filter keeps. A join stored before the
    two worked together doesn't say so: it keeps filtering after the pick, as it was approved."""
    return bool(j.get("join_filter_sql")) and "own_filter" in _fix(j)


def applied_fix(j: dict[str, Any]) -> str | None:
    return _fix(j).get("applied")
