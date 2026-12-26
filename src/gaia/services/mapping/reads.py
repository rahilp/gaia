"""Which source columns a mapping reads, taken from its SQL (D-215).

A mapping names its sources twice: in ``source_refs`` and in its expression. The model writes both, and masking,
Governance's tags, schema changes and the comparison with the source go by the first, while the target is filled by
the second. So the expression decides, and a source the model names but doesn't read is a question."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.nested import Path, parts_of, ref_of, written
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping.listrows import ListRows
from gaia.services.mapping.project import Project
from gaia.services.mapping.sqlbuild import FOUND, count_alias, counted_assets

COPIES = ("direct", "rename", "cast")  # one source column, its value carried over


@dataclass(frozen=True)
class Read:
    alias: str
    path: Path  # the column, and the fields down to what is read
    copied: bool  # the whole expression is this field and nothing else


def reads(expr: str | None) -> list[Read]:
    """Every column in an expression, with the fields it goes on to: ``a.b.c``, ``a.b['c']`` and ``a.b[0].c`` (which
    reads ``b``: an item of a list has no name of its own). The first name is taken for the table's alias."""
    try:
        tree = sqlsafe.parse_one(expr) if expr and expr.strip() else None
    except sqlsafe.UnsafeSQL:
        return []
    out = []
    for col in tree.find_all(exp.Column) if tree is not None else []:
        names = [p.name for p in col.parts]
        node: exp.Expr = col
        named = True
        while named and isinstance(up := node.parent, exp.Dot | exp.Bracket) and up.this is node:
            key = up.expression if isinstance(up, exp.Dot) else (up.expressions or [None])[0]
            if isinstance(key, exp.Identifier) or (isinstance(key, exp.Literal) and key.is_string):
                names.append(key.name)
                node = up
            else:
                named = False
        out.append(Read(names[0], tuple(names[1:]), named and node is tree))
    return out


def _list_of(project: Project) -> tuple[str, Path] | None:
    """(table, path) of the list the target has a row per item of."""
    parts = parts_of(project.model.one_row_per or "")
    for asset, alias in project.aliases().items():
        for head in (asset.split("."), [alias]):
            if len(parts) > len(head) and [p.lower() for p in parts[: len(head)]] == [
                h.lower() for h in head
            ]:
                return asset, tuple(parts[len(head) :])
    return None


def _assets(project: Project) -> dict[str, list[str]]:
    """Alias -> the tables it can stand for. A branch of a union has fewer tables, and so shorter aliases."""
    out: dict[str, list[str]] = {}
    for a in project.sources:
        r = AssetRef.parse(a)
        for alias in {r.table.lower(), f"{r.schema_.lower()}_{r.table.lower()}"}:
            out.setdefault(alias, []).append(a)
    for a, alias in project.aliases().items():
        out[alias.lower()] = [a]
    return out


def read_refs(expr: str | None, project: Project) -> list[str]:
    """The references an expression reads. A name without its table counts for every source."""
    known, listed = _assets(project), _list_of(project)
    out: list[str] = []
    for r in reads(expr):
        if counts_found(r.alias, r.path):
            continue  # a number of rows, not a column of the table
        path = r.path
        owners = known.get(r.alias.lower()) if path else None
        if owners is None:
            owners, path = list(project.sources), (r.alias, *path)
        for asset in owners:
            at = path
            if listed and listed[0] == asset:
                name = path[0].rstrip("_").lower()
                for end in ("item", "position"):
                    if name == f"{listed[1][-1]}_{end}".lower():
                        at = (*listed[1], end, *path[1:])
            out.append(ref_of(*asset.split("."), *at))
    return list(dict.fromkeys(out))


def row_refs(mapping: dict[str, Any], project: Project | None) -> list[str]:
    """Everything a stored mapping reads: what it says, and what its SQL does (a person may have edited it)."""
    said = [str(r) for r in items.loads(mapping.get("source_refs_json"), []) or []]
    read = read_refs(mapping.get("transform_expr"), project) if project is not None else []
    have = {_key(r) for r in said}
    return [*said, *(r for r in read if _key(r) not in have)]


def counts_found(alias: str, path: Path) -> bool:
    """``cust_addr_count.rows_found``: how many rows of a joined table belong to the row (``sqlbuild``)."""
    return path == (FOUND,) and alias.lower().endswith(count_alias(""))


def only_counts(expr: str | None) -> bool:
    """Every column in it is counted: how many loyalty numbers there are says nothing about whose they are."""
    try:
        tree = sqlsafe.parse_one(expr) if expr and expr.strip() else None
    except sqlsafe.UnsafeSQL:
        return False
    cols = list(tree.find_all(exp.Column)) if tree is not None else []
    return bool(cols) and all(_counted(c) or counts_found(c.table, (c.name,)) for c in cols)


def _counted(node: exp.Expr) -> bool:
    while (up := node.parent) is not None:
        # sqlsafe reads every call by the name it was written with
        name = str(up.this) if isinstance(up, exp.Anonymous) else up.key
        if name.lower().replace("_", "") in ("count", "countif", "approxcountdistinct", "approxdistinct"):
            return True
        node = up
    return False


def shown_refs(mapping: dict[str, Any], project: Project | None) -> list[str]:
    """The sources whose values the target column can show: none when it only counts them."""
    return [] if only_counts(mapping.get("transform_expr")) else row_refs(mapping, project)


def _key(ref: str) -> tuple[str, ...]:
    return tuple(p.lower() for p in parts_of(ref))


def canonical(refs: Iterable[str], known: Collection[str]) -> tuple[list[str], list[str]]:
    """(the references as Gaia writes them, those it doesn't know), whatever case and backticks the model used."""
    # A name with a dot may be written without backticks, unless that is how a field of another column is written.
    index = {tuple(".".join(_key(k)).split(".")): k for k in sorted(known)} | {_key(k): k for k in known}
    good, bad = [], []
    for r in refs:
        k = index.get(_key(r)) or index.get(tuple(str(r).lower().split(".")))
        good.append(k) if k else bad.append(r)
    return list(dict.fromkeys(good)), bad


def settle(said: list[str], read: list[str], known: Collection[str]) -> tuple[list[str], list[str]]:
    """(what the mapping reads, the sources it names and doesn't read). ``orders`` said and ``orders.city`` read is
    the same source, named less exactly. A field Gaia has no entry for (a key of a map) counts as its column."""
    index = {_key(k): k for k in known}
    exact = []
    for r in read:
        k = _key(r)
        while len(k) > 4 and k not in index:
            k = k[:-1]
        exact.append(index.get(k, r))
    exact = list(dict.fromkeys(exact))
    keys = [_key(r) for r in exact]
    unread = [s for s in said if not any(k[: len(_key(s))] == _key(s) for k in keys)]
    return [*exact, *(s for s in unread if s not in exact)], unread


def as_sql(ref: str, aliases: dict[str, str], rows: ListRows | None = None) -> str | None:
    """How a reference is read: ``alias.column.field``, or the item of the list the target has a row for."""
    parts = parts_of(ref)
    asset, path = ".".join(parts[:3]).lower(), tuple(parts[3:])
    alias = {a.lower(): v for a, v in aliases.items()}.get(asset)
    if alias is None or not path:
        return None
    if rows is not None and rows.asset_id.lower() == asset and len(path) > (n := len(rows.path)):
        added = {"item": rows.item, "position": rows.position}.get(path[n])
        if added and [p.lower() for p in path[:n]] == [p.lower() for p in rows.path]:
            path = (added, *path[n + 1 :])
    return f"{alias}.{written(path)}"


def _over_many_rows(sql: str) -> bool:
    """The expression turns many rows into one, as SUM does; over a window it keeps the rows as they are."""
    # read by the dialect, which knows the functions: sqlsafe's own reading keeps every one as it was typed
    tree = sqlglot.parse_one(sql, dialect="databricks")
    return any(not f.find_ancestor(exp.Window) for f in tree.find_all(exp.AggFunc))


def _refs_after(row: dict[str, Any], sql: str, project: Project) -> list[str]:
    """What the SQL reads, with the key a joined table's rows are counted by."""
    counted = {a.lower() for a in counted_assets(project, {r.alias for r in reads(sql)})}
    try:
        had = items.loads(row.get("source_refs_json"), []) if counted else []
    except ValueError:  # typed text that isn't a list
        had = []
    kept = [
        str(r)
        for r in (had if isinstance(had, list) else [])
        if ".".join(parts_of(str(r))[:3]).lower() in counted
    ]
    return list(dict.fromkeys([*read_refs(sql, project), *kept]))


def after_edit(g: Gaia, row: dict[str, Any], sql: str) -> dict[str, Any]:
    """What a mapping's SQL, rewritten by a person, changes on its row: the sources it reads, and no check results
    of the SQL before it (D-227). Refuses a column the sources don't have, in words."""
    from gaia.services.mapping.grain import aggregation_id
    from gaia.services.mapping.listrows import source_columns
    from gaia.services.mapping.project import load_project
    from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
    from gaia.services.mapping.union import union_branches

    project = load_project(g, str(row["project_id"]))
    if branch := row.get("branch_id"):
        project = next((b for b in union_branches(g, project) if b.item_prefix == str(branch)), project)
    try:
        qualify_expr(sql, source_columns(g, project), refs=sqlsafe.MAPPING_REFS)
    except ExprError as e:
        raise ValueError(f"Gaia can't use the expression: {str(e).rstrip('.')}.") from e
    if _over_many_rows(sql) and not items.get_current(g.store, "map_aggregation", aggregation_id(project)):
        raise ValueError(
            f"The SQL turns many rows into one, but each row of {project.entity} comes from one source row. "
            "Take that part out, or ask an engineer to change what one row means first."
        )
    out: dict[str, Any] = {
        "source_refs_json": items.dumps(_refs_after(row, sql, project)),
        "validation_json": None,
        "sample_null_rate": None,
        "sample_type_ok": None,
    }
    measured = ("sample of ", "expression does not run", "repaired: ")  # said of the SQL that is replaced
    ev = items.loads(row.get("evidence_json"), []) or []
    if any(str(x).startswith(measured) for x in ev):
        out["evidence_json"] = items.dumps([x for x in ev if not str(x).startswith(measured)])
    read = reads(sql)
    copy = len(read) == 1 and read[0].copied
    if copy and row.get("transform_type") in ("unmapped", "derive", "constant"):
        out["transform_type"] = "direct"
    elif not copy and row.get("transform_type") in (
        "direct",
        "rename",
        "unmapped",
        *(("constant",) if read else ()),
    ):
        out["transform_type"] = "derive"
    was, now = _names_of(row.get("source_refs_json")), _names_of(out["source_refs_json"])
    if {x.lower() for x in was} != {x.lower() for x in now}:
        # the reasons, the percentage and the question were about the source it no longer reads
        said = f"reads {', '.join(now) or 'no source column'} now"
        out |= {
            "evidence_json": items.dumps([f"{said}, in place of {', '.join(was)}" if was else said]),
            "rationale": None,
            "confidence": None,
            "question_for_owner": None,
        }
    return out


def _names_of(refs_json: Any) -> list[str]:
    try:
        refs = items.loads(refs_json, []) or []
    except ValueError:
        return []
    return [".".join(parts_of(str(r))[2:]) for r in refs] if isinstance(refs, list) else []


def one_source(sql: str | None) -> str | None:
    """The one column some SQL reads, as its table's short name and its own (``orders.id``), or None."""
    read = list(dict.fromkeys((r.alias, r.path) for r in reads(sql)))
    return f"{read[0][0]}.{written(read[0][1])}" if len(read) == 1 and read[0][1] else None


def with_source(sql: str | None, column: str) -> str:
    """The SQL with its one source column replaced by ``column``. A mapping without SQL becomes a plain copy of it."""
    if one_source(sql) is None:
        return column
    tree = sqlsafe.parse_one(str(sql))
    new = sqlsafe.parse_one(column)
    for node in [_whole(c) for c in tree.find_all(exp.Column)]:
        if node is tree:
            return column
        node.replace(new.copy())
    return sqlsafe.render(tree)


def _whole(col: exp.Expr) -> exp.Expr:
    """The column with the fields inside it that are read by name: all of ``a.b.c`` or ``a.b['c']``."""
    node = col
    while isinstance(up := node.parent, exp.Dot | exp.Bracket) and up.this is node:
        key = up.expression if isinstance(up, exp.Dot) else (up.expressions or [None])[0]
        if not (isinstance(key, exp.Identifier) or (isinstance(key, exp.Literal) and key.is_string)):
            break
        node = up
    return node
