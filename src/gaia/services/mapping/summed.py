"""The table that adds a value up first, for a target whose rows find several rows of a joined table.

A join uses one row for each key, so a quantity read through it counts one line of an order and not the others. Gaia
recommends a table with the total for each key; this writes that table's description, so one button can start it."""

from __future__ import annotations

import re
from typing import Any

import yaml
from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.mapping import load_target_model
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.joins import APPROVED, _edge_from_row, current_joins
from gaia.services.mapping.project import Project

SAFE = re.compile(r"[^a-z0-9]+")


def _name(text: str) -> str:
    out = SAFE.sub("_", text.lower()).strip("_") or "value"
    return f"c_{out}" if out[0].isdigit() else out


def advised(row: dict[str, Any]) -> dict[str, str]:
    """{"table", "column"} when Gaia recommends adding this column's value up in a table of its own first."""
    got = (items.loads(row.get("validation_json"), {}) or {}).get("add_up_first") or {}
    return {k: str(got[k]) for k in ("table", "column")} if {"table", "column"} <= set(got) else {}


def _join(g: Gaia, project: Project, asset: str) -> dict[str, Any] | None:
    """The join that brings this table in. One that was turned down doesn't count."""
    live = [
        j
        for j in current_joins(g, project)
        if str(j["right_asset"]).lower() == asset.lower() and j["status"] in (*APPROVED, *items.WAITING)
    ]
    return next((j for j in live if j["status"] in APPROVED), live[0] if live else None)


def left_out(g: Gaia, project: Project, asset: str) -> list[tuple[str, str]]:
    """(condition, words) of what decides already which rows of this table count: the join's own condition and the
    approved filters. The table that adds them up needs the same, or it counts rows somebody left out."""
    from gaia.services.mapping import filters

    alias = project.aliases()[asset]
    out = []
    j = _join(g, project, asset)
    if j and (own := _edge_from_row(j).own_filter):
        out.append((_plain(own, alias), "Same rows as the join"))
    key = filters._joined_key(g, project, asset)
    for f in filters.current(g, project, approved_only=True):
        if str(f["asset_id"]).lower() == asset.lower():
            sql = filters.bare(str(f["filter_sql"]), key)
            out.append((_plain(sql, alias), str(f.get("description") or "Row filter")))
    return out


def _plain(sql: str, alias: str) -> str:
    """The condition without the table's name before its columns: the new project can call the table something else."""
    tree = sqlsafe.parse_one(sql)
    for c in tree.find_all(exp.Column):
        if len(c.parts) > 1 and c.parts[0].name.lower() == alias.lower():
            c.set(next(k for k in ("catalog", "db", "table") if c.args.get(k)), None)
    return sqlsafe.render(tree)


def described(g: Gaia, project: Project, row: dict[str, Any]) -> tuple[str, str, str]:
    """(project name, the target as YAML, its source table) for the table that adds up what ``row`` reads."""
    said = advised(row)
    if not said:
        raise ValueError("Gaia doesn't recommend a table of its own for this column any more.")
    asset = said["table"]
    join = _join(g, project, asset) or {}
    keys = [str(rc) for _, rc in items.loads(join.get("keys_json"), []) or []]
    types = {c.lower(): str(t).lower() for c, t in (SchemaCache(g).columns(asset) or {}).items()}
    if not keys or any(k.lower() not in types for k in keys):
        raise ValueError(f"Gaia can't tell which column of {AssetRef.parse(asset).table} to add up by.")
    column = project.model.column(str(row["target_column"]))
    total = _name(str(row["target_column"]))
    # the keys keep the names they have, so the new table joins where the old one did
    cols: list[dict[str, Any]] = [
        {"name": _name(k), "type": _type(types[k.lower()]), "required": True, "business_key": True}
        for k in keys
    ]
    cols.append(
        {
            "name": f"total_{total}" if total in {c["name"] for c in cols} else total,
            "type": column.type if column else _type(types.get(said["column"].lower(), "double")),
            "description": f"The sum of {said['column']} over the rows of {AssetRef.parse(asset).table} with this "
            f"{' and '.join(keys)}",
        }
    )
    table = AssetRef.parse(asset).table
    name = _name(f"{total}_by_{'_'.join(keys)}")
    text = yaml.safe_dump(
        {
            "target": name,
            "description": f"One row for each {' and '.join(keys)} of {table}, with {total} added up.",
            "write_mode": "table",
            "columns": cols,
        },
        sort_keys=False,
        allow_unicode=True,
    )
    load_target_model(text)
    return name, text, asset


def _type(source: str) -> str:
    """The source column's type as a target may have it."""
    base = source.split("(")[0].strip()
    if base == "decimal" and re.fullmatch(r"decimal\(\d+,\s*\d+\)", source):
        return source
    if base in ("int", "integer", "smallint", "tinyint"):
        return "int"
    if base in ("long", "bigint"):
        return "bigint"
    return base if base in ("date", "double", "boolean") else "timestamp" if base[:4] == "time" else "string"
