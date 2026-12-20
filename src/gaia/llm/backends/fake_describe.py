"""Fake ``table_description`` answers: built only from the names, meanings and stats in the context."""

from __future__ import annotations

from typing import Any

from gaia.llm.backends.fake_heuristics import UPPER_WORDS, _table_name

SOURCES = {"crm": "CRM", "pos": "point of sale", "erp": "ERP"}


def _singular(name: str) -> str:
    last = name.split()[-1] if name.split() else name
    if last.endswith("ies"):
        stem = last[:-3] + "y"
    elif last.endswith(("sses", "xes", "ches", "shes")):
        stem = last[:-2]
    elif last.endswith("s") and not last.endswith("ss"):
        stem = last[:-1]
    else:
        stem = last
    return " ".join([*name.split()[:-1], stem]).lower()


def table_description(ctx: dict[str, Any]) -> dict[str, Any]:
    table = str(ctx["table"])
    named = ctx.get("table_name") or {}
    name = str(named.get("business_name") or _table_name(table))
    cols = ctx.get("columns") or []
    by_name = {str(c["name"]).lower(): c for c in cols}
    keys = [k for k in ctx.get("keys") or [] if str(k).lower() in by_name]

    def label(c: dict[str, Any]) -> str:
        return str(c.get("business_name") or c["name"])

    key_labels = [
        f"{label(by_name[k.lower()])} ({k})" if by_name[k.lower()].get("business_name") else k for k in keys
    ]
    grain = f"one row per {_singular(name)}"
    others = [label(c) for c in cols if str(c["name"]) not in keys and c.get("business_name")][:3]
    schema = str(ctx.get("schema") or "").lower()
    source = SOURCES.get(schema, UPPER_WORDS.get(schema, ""))
    first = f"One row per {_singular(name)}{f' in the {source}' if source else ''}"
    first += f", identified by {' and '.join(key_labels)}." if key_labels else "."
    rows = ctx.get("row_count")
    second = f" {name} with {', '.join(others)}" if others else f" {name}"
    second += f", about {int(rows):,} rows." if rows else "."
    notes = ctx.get("quality_notes") or []
    third = f" Note: {notes[0]}." if notes else ""
    drafts = sum(1 for c in cols if c.get("meaning_status") != "approved")
    conf = 0.9 if cols and not drafts else (0.8 if named.get("status") == "approved" else 0.72)
    evidence = [f"table named {name}"]
    if keys:
        evidence.append(f"keys: {', '.join(keys)}")
    if source:
        evidence.append(f"schema {schema} suggests the {source} system")
    if ctx.get("upstream_tables"):
        evidence.append(f"fed by {ctx['upstream_tables'][0]}")
    return {
        "description": (first + second + third).strip(),
        "grain": grain,
        "key_columns": keys,
        "source_system": source,
        "confidence": conf,
        "evidence": evidence[:5],
    }
