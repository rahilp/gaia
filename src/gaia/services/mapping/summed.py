"""The table that adds a value up first, for a target whose rows find several rows of a joined table.

A join uses one row for each key, so a quantity read through it counts one line of an order and not the others. Gaia
recommends a table with the total for each key; this writes that table's description, so one button can start it."""

from __future__ import annotations

import re
from typing import Any

import yaml

from gaia.domain.assets import AssetRef
from gaia.domain.mapping import load_target_model
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.joins import current_joins
from gaia.services.mapping.project import Project

SAFE = re.compile(r"[^a-z0-9]+")


def _name(text: str) -> str:
    out = SAFE.sub("_", text.lower()).strip("_") or "value"
    return f"c_{out}" if out[0].isdigit() else out


def advised(row: dict[str, Any]) -> dict[str, str]:
    """{"table", "column"} when Gaia recommends adding this column's value up in a table of its own first."""
    got = (items.loads(row.get("validation_json"), {}) or {}).get("add_up_first") or {}
    return {k: str(got[k]) for k in ("table", "column")} if {"table", "column"} <= set(got) else {}


def described(g: Gaia, project: Project, row: dict[str, Any]) -> tuple[str, str, str]:
    """(project name, the target as YAML, its source table) for the table that adds up what ``row`` reads."""
    said = advised(row)
    if not said:
        raise ValueError("Gaia doesn't recommend a table of its own for this column any more.")
    asset = said["table"]
    keys = next(
        (
            [str(rc) for _, rc in items.loads(j.get("keys_json"), []) or []]
            for j in current_joins(g, project)
            if str(j["right_asset"]).lower() == asset.lower()
        ),
        [],
    )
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
            "description": f"The sum of {said['column']} over all rows of {AssetRef.parse(asset).table} with this "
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
