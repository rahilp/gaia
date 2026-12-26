"""A target built from matched records (D-232): the match table says which records are the same thing, so each
list becomes a branch joined to its own rows of it, and the match ID is the key the branches are merged on."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gaia.domain.assets import AssetRef
from gaia.domain.matching import MatchSource
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.matching.normal import as_text
from gaia.services.matching.paths import BadPath, dotted, resolve
from gaia.services.profiling import _q
from gaia.services.sqlsafe import text_literal

if TYPE_CHECKING:
    from gaia.services.mapping.joins import JoinEdge
    from gaia.services.mapping.project import Project

MATCH_ID, SOURCE_KEY, SOURCE_TABLE = "match_id", "source_key", "source_table"


@dataclass
class Matched:
    table: str  # the match table, as the project names it
    lists: dict[str, MatchSource] = field(default_factory=dict)  # the project's sources it matched


def matched(g: Gaia, project: Project) -> Matched | None:
    """The project's match table and which of its other sources that table matched."""
    from gaia.services.matching import sets

    if len(project.sources) < 2 or not g.store.table_exists("gaia_match_sets"):
        return None
    mine = {a.lower(): a for a in project.sources}
    for row in sets.current(g):
        table = mine.get(str(row.get("target_object") or "").lower())
        if not table or not row.get("written_at"):
            continue
        lists = {}
        for s in sets.plan_of(row).sources:
            if s.asset.lower() in mine and s.asset.lower() != table.lower():
                with contextlib.suppress(
                    BadPath
                ):  # its records are inside a list: no plain join reaches them
                    key_sql(g, s)
                    lists[mine[s.asset.lower()]] = s
        if lists:
            return Matched(table, lists)
    return None


def key_sql(g: Gaia, s: MatchSource) -> str:
    """A record's key as matching wrote it in ``source_key``, over the alias ``{t}``: text, and JSON when the
    key has several columns. A number is compared as text, so a key of another table never has to be one."""
    columns = SchemaCache(g).columns(s.asset) or {}
    parts = []
    for name in s.key:
        step = resolve(columns, name)
        if step.listed:
            raise BadPath(f"{name} is inside a list")
        parts.append(f"nullif(trim({as_text(dotted('{t}', step.row), step.kind, 'id')}), '')")
    if len(parts) == 1:
        return parts[0]
    return f"to_json(struct({', '.join(f'{x} AS {_q(k)}' for x, k in zip(parts, s.key, strict=True))}))"


def edge(g: Gaia, project: Project, m: Matched, asset: str) -> JoinEdge:
    """A list joined to its own rows of the match table, on the key written there."""
    from gaia.services.mapping.joins import JoinEdge, colref

    key = m.lists[asset].key
    name = AssetRef.parse(m.table).table
    mine = f"{colref(project.aliases()[m.table], SOURCE_TABLE)} = {text_literal(m.lists[asset].asset)}"
    return JoinEdge(
        asset,
        key[0],
        m.table,
        SOURCE_KEY,
        extra_keys=[(k, SOURCE_KEY) for k in key[1:]],
        left_sql=key_sql(g, m.lists[asset]),
        join_filter=mine,
        own_filter=mine,
        evidence=[f"Gaia wrote {name}: it holds the match ID of every {AssetRef.parse(asset).table} record"],
    )


def branches(g: Gaia, project: Project) -> dict[str, list[str]]:
    """One branch for each matched list, with the match table and the list's own system's other tables. A table
    that holds many rows for one record, such as its orders, refers to the thing and isn't a list of it."""
    keys = project.model.business_keys
    m = matched(g, project)
    if m is None or len(keys) != 1 or project.model.one_row_per:
        return {}
    lists = [a for a, s in m.lists.items() if _one_row_each(g, a, s)]
    if len(lists) < 2:
        return {}
    schemas = [AssetRef.parse(a).schema_.lower() for a in lists]
    out: dict[str, list[str]] = {}
    for a, schema in zip(lists, schemas, strict=True):
        alone = schemas.count(schema) == 1
        others = [
            o
            for o in project.sources
            if alone and o not in m.lists and o != m.table and AssetRef.parse(o).schema_.lower() == schema
        ]
        out[schema if alone else f"{schema}_{AssetRef.parse(a).table.lower()}"] = [a, *others, m.table]
    return out


def _one_row_each(g: Gaia, asset: str, s: MatchSource) -> bool:
    from gaia.services.mapping.grain import coarser

    row: dict[str, Any] = g.engine.sql(
        f"SELECT COUNT(k) AS n, COUNT(DISTINCT k) AS d FROM (SELECT {key_sql(g, s).replace('{t}', 't')} AS k "
        f"FROM {g.engine.table_name(AssetRef.parse(asset))} t) x"
    )[0]
    return not coarser(int(row["n"] or 0), int(row["d"] or 0))


def branch_list(g: Gaia, project: Project) -> str | None:
    """The list a branch starts from."""
    m = matched(g, project) if project.branch else None
    return next(iter(m.lists)) if m else None
