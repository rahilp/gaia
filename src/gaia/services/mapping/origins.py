"""Where the columns of a table Gaia built came from, and which tables that lets it join.

A table that adds up receipt lines is asked for as ``transaction_id``, made from TXN_ID. The receipts have a TXN_ID and
no ``transaction_id``, so by its names alone the new table joins to nothing, although Gaia wrote both sides down."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

from gaia.domain.assets import AssetRef
from gaia.domain.keys import GROUPING_NAME, columns_of, generic_key, key_name
from gaia.domain.nested import table_and_column
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED, SchemaCache

Column = tuple[str, str]  # (table, column), as Gaia wrote them
COPIED = ("direct", "rename", "cast")  # the value is the one of the source
DEPTH = 4  # a table made from a table made from a table


@dataclass(frozen=True)
class Link:
    left: str
    right: str
    pairs: list[tuple[str, str]]
    said: str


def made_from(g: Gaia, asset_id: str, depth: int = DEPTH) -> dict[str, list[Column]]:
    """Column of a built table -> the source columns whose value it holds, nearest first. {} for any other table."""
    if not depth or not g.store.table_exists("gaia_map_artifacts"):
        return {}
    out: dict[str, list[Column]] = {}
    for pid in _projects(g, asset_id):
        for m in g.store.select("gaia_mappings", {"project_id": pid, "is_current": True}):
            refs = items.loads(m.get("source_refs_json"), []) or []
            if m["status"] not in APPROVED or m.get("transform_type") not in COPIED or len(refs) != 1:
                continue
            out.setdefault(str(m["target_column"]), []).append(table_and_column(str(refs[0])))
    for table in {t for cols in out.values() for t, _ in cols}:
        further = {c.lower(): x for c, x in made_from(g, table, depth - 1).items()}
        for cols in out.values():
            cols += [y for t, c in list(cols) if t == table for y in further.get(c.lower(), [])]
    return out


def _projects(g: Gaia, asset_id: str) -> list[str]:
    """The mapping projects whose approved code builds this table."""
    return sorted(
        {
            str(a["project_id"])
            for a in g.store.select("gaia_map_artifacts", {"is_current": True})
            if str(a.get("target_object") or "").lower() == asset_id.lower() and a["status"] in APPROVED
        }
    )


def _identify(g: Gaia, asset_id: str) -> set[str]:
    """The columns that identify a row of a table Gaia built."""
    return {
        str(t["target_column"])
        for pid in _projects(g, asset_id)
        for t in g.store.select("gaia_map_target_columns", {"project_id": pid})
        if t.get("is_business_key")
    }


def _key(asset: str, column: str) -> Column:
    return asset.lower(), column.lower()


def _known_pairs(g: Gaia) -> set[frozenset[Column]]:
    """Columns that hold the same key by a relationship or a join somebody approved."""
    out: set[frozenset[Column]] = set()
    if g.store.table_exists("gaia_table_keys"):
        for r in g.store.select("gaia_table_keys", {"kind": "foreign", "is_current": True}):
            if r["status"] in APPROVED:
                there = items.loads(r.get("ref_columns_json"), []) or []
                for a, b in zip(columns_of(r), there, strict=False):
                    out.add(frozenset((_key(str(r["asset_id"]), a), _key(str(r["ref_asset"]), str(b)))))
    for j in g.store.select("gaia_map_joins", {"is_current": True}):
        if j["status"] in APPROVED:
            for a, b in items.loads(j.get("keys_json"), []) or []:
                out.add(frozenset((_key(str(j["left_asset"]), str(a)), _key(str(j["right_asset"]), str(b)))))
    return out


def links(g: Gaia, sources: list[str]) -> list[Link]:
    """How a table Gaia built joins to the others of a project, by the key its columns were made from."""
    made = {a: made_from(g, a) for a in sources}
    if not any(made.values()):
        return []
    known, schemas = _known_pairs(g), SchemaCache(g)

    @cache
    def same(x: Column, y: Column) -> bool:
        if _key(*x) == _key(*y) or frozenset((_key(*x), _key(*y))) in known:
            return True
        c = x[1]
        return (
            c.lower() == y[1].lower() and key_name(c) and not generic_key(c) and not GROUPING_NAME.search(c)
        )

    out = []
    for i, a in enumerate(sources):
        for b in sources[i + 1 :]:
            left, right = (a, b) if made[a] else (b, a)
            if not made[left]:
                continue
            there = {
                c: [(right, c), *next((v for k, v in made[right].items() if k.lower() == c.lower()), [])]
                for c in schemas.columns(right) or {}
            }
            found: list[tuple[str, str, Column]] = []
            for col, froms in made[left].items():
                hit = next(
                    (
                        (x, d)
                        for x in froms
                        for d, ys in there.items()
                        if any(same(x, y) for y in ys) and all(d != p[1] for p in found)
                    ),
                    None,
                )
                if hit is not None and key_name(hit[0][1]):
                    found.append((col, hit[1], hit[0]))
            # by what identifies its rows; without that, by one column, since any other can be blank or differ
            found = [f for f in found if f[0] in _identify(g, left)] or found[:1]
            if found:
                col, there_too, (table, was) = found[0]
                out.append(
                    Link(
                        left,
                        right,
                        [(c, d) for c, d, _ in found],
                        f"{col} of {AssetRef.parse(left).table} was made from {AssetRef.parse(table).table}.{was}, "
                        f"the key that {there_too} of {AssetRef.parse(right).table} holds too",
                    )
                )
    return out
