"""AI first draft of a target table from its sources and the goal (D-098). Returns builder rows; saves nothing."""

from __future__ import annotations

import re
from typing import Any

from gaia.domain.mapping import TargetColumn, TargetDraftResponse, TargetModel

MAX_COLUMNS_PER_SOURCE = 80
APPROVED = ("approved", "published")


def context(
    g: Any, sources: list[str], goal: str, *, table: str = "", one_row_is: str = ""
) -> dict[str, Any]:
    """Column names and types; business names and meanings only once people approved them (D-094 #4). ``table``
    and ``one_row_is`` are what the person already decided: the draft is for that table (D-222)."""
    rows = [
        r for r in g.store.select("gaia_column_meanings", {"is_current": True}) if r["asset_id"] in sources
    ]
    out = []
    for a in sources:
        cols = []
        for r in [r for r in rows if r["asset_id"] == a][:MAX_COLUMNS_PER_SOURCE]:
            c = {"column": r["column_name"], "type": r.get("data_type") or "string"}
            if r.get("status") in APPROVED:
                c["business_name"] = r.get("business_name") or ""
                c["meaning"] = r.get("description") or ""
            cols.append(c)
        out.append({"table": a, "columns": cols})
    said = {"table": table.strip()[:200], "one_row_is": one_row_is.strip()[:300]}
    return {"goal": goal[:500], **{k: v for k, v in said.items() if v}, "sources": out}


def draft_target(g: Any, sources: list[str], goal: str) -> TargetModel:
    """Ask the model for a draft and check it like a typed target. Raises on AI failure or an unusable draft."""
    return draft_target_call(g, sources, goal)[0]


def draft_target_call(
    g: Any, sources: list[str], goal: str, *, table: str = "", one_row_is: str = ""
) -> tuple[TargetModel, str | None]:
    """``draft_target`` plus the id of the AI call that drafted it, for the project's lineage (D-132)."""
    from gaia.llm import templates

    ctx = context(g, sources, goal, table=table, one_row_is=one_row_is)
    if not any(s["columns"] for s in ctx["sources"]):
        raise ValueError("Gaia hasn't described these tables' columns yet. Run Meanings first.")
    gateway = g.gateway(run_id=None, module="mapping")
    out: TargetDraftResponse = gateway.complete_json(
        "target_draft", templates.render("target_draft", ctx), TargetDraftResponse, max_tokens=3000
    )
    call = getattr(gateway, "last_call", None)
    known = {  # catalog.schema.table.column, schema.table.column or table.column
        ".".join([*s["table"].split(".")[-n:], c["column"]]).lower()
        for s in ctx["sources"]
        for c in s["columns"]
        for n in (1, 2, 3)
    }
    cols, seen = [], set()
    for c in out.columns:
        name = _ident(c.name)
        if not name or name in seen or not any(f.lower() in known for f in c.from_columns):
            continue  # unnamed, repeated, or not traceable to a source column
        seen.add(name)
        cols.append(
            {
                "name": name,
                "type": _type(c.type),
                "required": c.required or c.business_key,
                "business_key": c.business_key,
                "description": c.description,
            }
        )
    if not cols:
        raise ValueError("Gaia's draft had no columns it could trace to these sources. Add them by hand.")
    model = TargetModel.model_validate(
        {
            "target": _ident(out.target) or "new_table",
            "description": out.description,
            "grain": out.grain,
            "columns": cols,
        }
    )
    return model, (call.call_id if call else None)


SAME_TYPE = {
    "varchar": "string", "char": "string", "text": "string", "integer": "int", "long": "bigint",
    "tinyint": "smallint", "real": "float", "numeric": "decimal", "number": "decimal", "datetime": "timestamp",
    "timestamp_ntz": "timestamp", "bool": "boolean",
}  # fmt: skip


def _type(s: str | None) -> str:
    """The drafted type as one a target can have; a type Gaia doesn't know becomes text, for a person to set."""
    m = re.fullmatch(r"([a-z_]+)\s*(\(\s*\d+\s*(?:,\s*\d+\s*)?\))?.*", (s or "").strip().lower())
    base = SAME_TYPE.get(m.group(1), m.group(1)) if m else "string"
    size = (m.group(2) or "").replace(" ", "") if m and base in ("string", "decimal") else ""
    try:
        return TargetColumn(name="x", type=base + size).type
    except ValueError:
        return "string"


def _ident(s: str) -> str:
    v = re.sub(r"[^a-z0-9_]+", "_", s.strip().lower()).strip("_")
    return ("c_" + v) if v[:1].isdigit() else v
