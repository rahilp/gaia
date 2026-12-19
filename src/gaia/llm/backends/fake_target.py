"""Fake `target_draft` responder: one target column per distinct business name across the sources."""

from __future__ import annotations

import re
from typing import Any


def target_draft(ctx: dict[str, Any]) -> dict[str, Any]:
    cols: dict[str, dict[str, Any]] = {}
    for s in ctx.get("sources") or []:
        for c in s.get("columns") or []:
            label = c.get("business_name") or c["column"]
            name = re.sub(r"[^a-z0-9]+", "_", str(label).lower()).strip("_") or c["column"].lower()
            if name in ("load_ts", "loaded_at", "batch_id", "row_hash"):
                continue
            ref = f"{s['table']}.{c['column']}"
            if name in cols:
                cols[name]["from_columns"].append(ref)
                continue
            key = not any(v["business_key"] for v in cols.values()) and name.endswith("_id")
            cols[name] = {
                "name": name,
                "type": "string" if "char" in str(c.get("type")).lower() else str(c.get("type") or "string"),
                "required": key,
                "business_key": key,
                "description": c.get("meaning") or f"{label} from {s['table']}.",
                "from_columns": [ref],
            }
    words = re.findall(r"[a-z]+", str(ctx.get("goal") or "").lower())
    noun = next(
        (w for w in words if w not in {"build", "a", "an", "the", "clean", "table", "from", "and"}), "entity"
    )
    return {
        "target": f"{noun}",
        "description": f"One row per {noun}.",
        "grain": f"one row per {noun}",
        "columns": list(cols.values())[:40],
    }
