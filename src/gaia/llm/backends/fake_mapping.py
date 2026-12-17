"""Heuristic answer for ``mappings.v1`` in the fake backend. Reads only the prompt context."""

from __future__ import annotations

import re
from typing import Any

_FAMILY = [
    ("string", ("string", "varchar", "char")),
    ("number", ("int", "bigint", "smallint", "tinyint", "double", "float", "decimal")),
    ("timestamp", ("timestamp",)),
    ("date", ("date",)),
    ("boolean", ("bool",)),
]


def _fam(t: str | None) -> str:
    t = (t or "").lower()
    for name, prefixes in _FAMILY:
        if t.startswith(prefixes):
            return name
    return "other"


def _listed(desc: str | None) -> list[str]:
    parts = [p.strip() for p in (desc or "").split(",")]
    if len(parts) >= 2 and all(re.fullmatch(r"[A-Za-z0-9_ -]{1,30}", p) for p in parts):
        return parts
    return []


def _lookup_case(expr: str, listed: list[str], values: list[str]) -> str | None:
    codes = {v.upper(): v for v in values if v}
    if not codes or not all(len(v) == 1 for v in codes):
        return None
    whens = []
    for x in listed:
        code = codes.get(x[:1].upper())
        if code is None:
            return None
        whens.append(f"WHEN '{code}' THEN '{x}'")
    return f"CASE {expr} {' '.join(whens)} END"


def mappings(ctx: dict[str, Any]) -> dict[str, Any]:
    driving = ctx.get("driving_source")
    min_score = float(ctx.get("min_candidate_score") or 0.35)
    many_to_one = {j["right"] for j in ctx.get("join_plan", []) if j.get("cardinality") == "many_to_one"}
    out: list[dict[str, Any]] = []
    for col in ctx.get("columns", []):
        cands = col.get("candidates") or []
        name, desc = col["name"], col.get("description") or ""
        if not cands or cands[0]["score"] < min_score:
            out.append(
                {
                    "target_column": name,
                    "source_refs": [],
                    "transform_type": "unmapped",
                    "transform_expr": None,
                    "rationale": "No source column is a convincing match.",
                    "confidence": 0.3,
                    "question_for_owner": f"Which source holds {name}?",
                }
            )
            continue
        top = cands[0]
        expr, ttype = top["alias_ref"], "direct"
        listed = _listed(desc)
        values = [str(v.get("value")) for v in top.get("top_values", []) if v.get("value") is not None]
        case = _lookup_case(expr, listed, values) if listed else None
        if case:
            expr, ttype = case, "lookup"
        elif re.search(r"\b0 when\b|\bdefault\b", desc.lower()) and (top.get("null_pct") or 0) > 0:
            expr, ttype = f"COALESCE({expr}, 0)", "default"
        elif top["asset"] != driving and top["asset"] in many_to_one:
            ttype = "lookup"
        elif _fam(col.get("data_type")) != _fam(top.get("data_type")) and not (
            _fam(col.get("data_type")) == "number" and _fam(top.get("data_type")) == "number"
        ):
            expr, ttype = f"CAST({expr} AS {col['data_type'].upper()})", "cast"
        conf = round(min(0.95, 0.45 + 0.5 * float(top["score"])), 2)
        question = None
        if len(cands) > 1 and cands[1]["score"] > float(top["score"]) - 0.03:
            conf = round(conf - 0.2, 2)
            question = f"{name}: {top['ref']} or {cands[1]['ref']}?"
        out.append(
            {
                "target_column": name,
                "source_refs": [top["ref"]],
                "transform_type": ttype,
                "transform_expr": expr,
                "rationale": f"{top.get('business_name') or top['ref']} is the best match for {name} ({top['score']:.2f}).",
                "confidence": conf,
                "question_for_owner": question,
            }
        )
    return {"target_entity": ctx.get("target_entity", ""), "mappings": out}
