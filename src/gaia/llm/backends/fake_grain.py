"""Deterministic stand-ins for the grain and row filter prompts (tests and the local demo)."""

from __future__ import annotations

import re
from typing import Any


def grain(ctx: dict[str, Any]) -> dict[str, Any]:
    out = []
    for s in ctx.get("sources") or []:
        keys = s.get("unique_keys") or []
        out.append(
            {
                "asset_id": s["asset_id"],
                "statement": f"one row per {s.get('business_names') or ' and '.join(keys).lower()}"
                if keys
                else "no unique key",
                "keys": keys,
            }
        )
    t = ctx.get("target") or {}
    rep = ctx.get("key_repeats") or {}
    fits = bool(ctx.get("measured_fit", True))
    per = (rep.get("rows") or 0) / max(rep.get("distinct_keys") or 1, 1)
    return {
        "sources": out,
        "target_statement": t.get("grain") or "one row per " + " and ".join(t.get("business_key") or []),
        "fits": fits,
        "explanation": "They fit."
        if fits
        else f"Each target row gathers about {per:.1f} source rows, so the source rows must be aggregated.",
        "confidence": 0.8,
    }


def row_filters(ctx: dict[str, Any]) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    flagged: set[str] = set()
    for o in ctx.get("observations") or []:
        if o["kind"] != "flag":
            continue
        values = {str(v["value"]).upper() for v in o.get("values") or [] if v["value"] is not None}
        yes = next((y for y in ("Y", "TRUE", "1") if y in values), None)
        if not yes:
            continue
        col = o["column"]
        deleted = "DEL" in col.upper() or "PURGE" in col.upper() or "VOID" in col.upper()
        out.append(
            {
                "asset_id": o["asset_id"],
                "filter_sql": f"COALESCE(UPPER(CAST({col} AS STRING)), 'N') <> '{yes}'",
                "description": "Leave out deleted rows" if deleted else "Leave out test records",
                "kind": "soft_deletes" if deleted else "test_records",
                "rationale": f"{col} marks rows that aren't real business records.",
                "confidence": 0.85,
            }
        )
        flagged.add(o["asset_id"].lower())
    for o in ctx.get("observations") or []:
        if o["kind"] == "test_values" and o["asset_id"].lower() not in flagged:
            out.append(
                {
                    "asset_id": o["asset_id"],
                    "filter_sql": f"NOT COALESCE({o['test_rows']}, FALSE)",
                    "description": "Leave out test records",
                    "kind": "test_records",
                    "rationale": f"{o['rows_matching']} rows have test values in {o['column']}, "
                    f"for example {o.get('example')!r}.",
                    "confidence": 0.6,
                }
            )
    return {"filters": out}


def purpose_conditions(ctx: dict[str, Any]) -> dict[str, Any]:
    """Sentences with "leave out" or "only": covered by a filter that shares a word, else a value they name."""
    out: list[dict[str, Any]] = []
    for part in re.split(r"(?<=[.;])\s+", str(ctx.get("purpose") or "")):
        if not (hit := re.search(r"\b(leave out|without|only)\b", part, re.I)):
            continue
        plain = {"leave", "out", "without", "only", "rows", "use", "the", "and", "who", "are", "any"}
        words = {w for w in re.findall(r"[a-z]+", part.lower()) if len(w) > 2} - plain
        c: dict[str, Any] = {"words": part, "confidence": 0.8}
        for f in ctx.get("filters") or []:
            text = f"{f['says']} {f['keeps']}".lower()
            if any(w[:4] in text for w in words):
                c["covered_by"] = f["id"]
        for s in ctx.get("sources") or []:
            for col in s["columns"]:
                v = next((x["value"] for x in col["top_values"] if str(x["value"]).lower() in words), None)
                if v and "covered_by" not in c and "filter_sql" not in c:
                    test = f"{col['name']} = '{v}'"
                    c |= {
                        "asset_id": s["asset_id"],
                        "filter_sql": test if hit[1].lower() == "only" else f"NOT COALESCE({test}, FALSE)",
                        "description": part.strip(" ."),
                        "reason": f"{col['name']} shows it.",
                    }
        out.append(c)
    return {"conditions": out}


def row_filter_draft(ctx: dict[str, Any]) -> dict[str, Any]:
    """A yes/no flag column whose name shares a word with the request, else a question."""
    words = str(ctx.get("request") or "")
    lower = words.lower()
    for c in ctx.get("columns") or []:
        parts = [p for p in c["name"].lower().split("_") if len(p) > 3]
        yes = next((v["value"] for v in c.get("top_values") or [] if v["value"] in ("Y", "1", "TRUE")), None)
        if yes and any(p in lower for p in parts):
            return {
                "filter_sql": f"COALESCE({c['name']}, 'N') <> '{yes}'",
                "description": words,
                "rationale": f"{c['name']} marks these rows.",
                "confidence": 0.8,
            }
    return {"question": "Which column marks these rows?", "confidence": 0.2}
