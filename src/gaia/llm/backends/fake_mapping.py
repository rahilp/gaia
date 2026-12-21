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
        ref = None
        if case and "code_map" in (ctx.get("transform_types") or []):
            known = {r["name"]: r for r in ctx.get("reference_tables") or []}
            ref = next(
                (n for n, r in known.items() if r.get("source_column", "").lower() == top["ref"].lower()),
                name.replace("_", "-"),
            )
            expr, ttype = f"CODE_MAP('{ref}', {expr})", "code_map"
        elif case:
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
                "ref_table": ref,
                "rationale": f"{top.get('business_name') or top['ref']} is the best match for {name} ({top['score']:.2f}).",
                "confidence": conf,
                "question_for_owner": question,
            }
        )
    return {"target_entity": ctx.get("target_entity", ""), "mappings": out}


def crosswalks(ctx: dict[str, Any]) -> dict[str, Any]:
    """Codes translate to the listed target value with the same first letter; anything else is unknown."""
    target = ctx.get("target_column") or {}
    listed = _listed(target.get("description"))
    by_letter = {x[:1].upper(): x for x in listed}
    out = []
    for o in ctx.get("observed", []):
        code = str(o["code"])
        hit = by_letter.get(code[:1].upper()) if len(code) == 1 else None
        out.append(
            {
                "source_code": code,
                "target_value": hit,
                "rationale": f"{code} is the first letter of {hit}"
                if hit
                else f"No listed value fits {code}.",
                "confidence": 0.85 if hit else 0.3,
            }
        )
    return {
        "description": f"Translates {ctx.get('source')} codes to {target.get('name')} values.",
        "default_value": "unknown",
        "values": out,
    }


def join_fix(ctx: dict[str, Any]) -> dict[str, Any]:
    """The measured option that keeps the most matches and wasn't rejected."""
    no = {r["fix"] for r in ctx.get("rejected_before") or []}
    ok = [o for o in ctx.get("options") or [] if o["what_it_does"] not in no]
    if not ok:
        return {"choice": "none", "rationale": "Nothing tells the matching rows apart.", "confidence": 0.3}
    best = max(ok, key=lambda o: o["left_rows_matched"])
    return {
        "choice": "option",
        "option_id": best["id"],
        "rationale": f"{best['what_it_does']}: it keeps the most matches, so one row stays one row.",
        "confidence": 0.8,
    }


def mapping_fix(ctx: dict[str, Any]) -> dict[str, Any]:
    """Cast the first candidate to the target's type, else say it can't be filled."""
    cols = {c["name"]: c for c in ctx.get("columns") or []}
    out: list[dict[str, Any]] = []
    for f in ctx.get("failed") or []:
        c = cols.get(f["target_column"]) or {}
        top = next(iter(c.get("candidates") or []), None)
        expr = f"try_cast({top['alias_ref']} AS {str(c['data_type']).upper()})" if top else None
        done = expr is None or any(t["transform_expr"] == expr for t in f["tried"])
        out.append(
            {
                "target_column": f["target_column"],
                "source_refs": [] if done or not top else [top["ref"]],
                "transform_type": "unmapped" if done else "cast",
                "transform_expr": None if done else expr,
                "rationale": "The first expression failed, so this converts the source column directly.",
                "confidence": 0.3 if done else 0.7,
                "question_for_owner": f"How should {f['target_column']} be filled?" if done else None,
            }
        )
    return {"target_entity": ctx.get("target_entity", ""), "mappings": out}


def code_fix(ctx: dict[str, Any]) -> dict[str, Any]:
    """Trim a value that is too long, else ask the owner."""
    out: list[dict[str, Any]] = []
    for f in ctx.get("failed") or []:
        first = str(f["tried"][0]["transform_expr"])
        trim = "longer than" in f["tried"][0]["error"] and len(f["tried"]) == 1
        out.append(
            {
                "target_column": f["target_column"],
                "source_refs": f["source_refs"] if trim else [],
                "transform_type": "standardize" if trim else "unmapped",
                "transform_expr": f"TRIM({first})" if trim else None,
                "rationale": "Extra spaces made some values too long, so this removes them."
                if trim
                else "No expression over these columns passes the check.",
                "confidence": 0.7 if trim else 0.3,
                "question_for_owner": None if trim else f"How should {f['name']} be filled?",
            }
        )
    return {"target_entity": ctx.get("target_entity", ""), "mappings": out}
