"""Heuristic answer for ``kpi_differences.v1`` in the fake backend. Reads only the prompt context."""

from __future__ import annotations

import re
from typing import Any

_AGG = {"SUM": "Total", "AVG": "Average", "MIN": "Lowest", "MAX": "Highest", "COUNT": "Number of"}
_IDENT = re.compile(r"\b[A-Za-z_]\w*\b")
_KEYWORDS = {
    "SUM",
    "AVG",
    "MIN",
    "MAX",
    "COUNT",
    "DISTINCT",
    "COALESCE",
    "AND",
    "OR",
    "IN",
    "NOT",
    "NULL",
    "IS",
    "FILTER",
    "WHERE",
    "CASE",
    "WHEN",
    "THEN",
    "ELSE",
    "END",
}


def _cols(text: str) -> set[str]:
    return {w for w in _IDENT.findall(re.sub(r"'[^']*'", "", text)) if w.upper() not in _KEYWORDS}


def _human(text: str, names: dict[str, str]) -> str:
    out = re.sub(r"COALESCE\((\w+), 0\)", r"\1", text)
    return _IDENT.sub(lambda m: names.get(m.group(0), m.group(0)), out)


def _phrase(expr: str, names: dict[str, str]) -> str:
    m = re.match(r"(\w+)\((DISTINCT\s+)?(.*)\)$", expr.strip(), re.IGNORECASE | re.DOTALL)
    if not m:
        return _human(expr, names)
    agg, distinct, inner = m.group(1).upper(), m.group(2), m.group(3)
    word = "Number of distinct" if agg == "COUNT" and distinct else _AGG.get(agg, agg.title())
    inner_h = _human(inner, names).replace(" - ", " minus ").replace(" + ", " plus ")
    return f"{word} {inner_h}" if inner.strip() != "*" else f"{word} rows"


def _differences(base: dict[str, Any], v: dict[str, Any], names: dict[str, str]) -> list[str]:
    out: list[str] = []
    b_cols, v_cols = _cols(base["expression"]), _cols(v["expression"])
    for c in sorted(v_cols - b_cols):
        sub = re.search(rf"-\s*(COALESCE\()?{re.escape(c)}\b", v["expression"])
        out.append(f"{'subtract' if sub else 'also use'} {names.get(c, c)}")
    for c in sorted(b_cols - v_cols):
        out.append(f"leave out {names.get(c, c)}")
    if not out and base["expression"] != v["expression"]:
        out.append(f"use {_human(v['expression'], names)}")
    bf, vf = set(base["filters"]), set(v["filters"])
    if bf != vf:
        if vf:
            out.append("count only rows where " + " and ".join(_human(f, names) for f in sorted(vf)))
        else:
            out.append("count every row, with no filter")
    bt, vt = base.get("time_column"), v.get("time_column")
    if (bt or "") != (vt or "") and vt:
        out.append(f"date it by {names.get(vt, vt)}" + (f" instead of {names.get(bt, bt)}" if bt else ""))
    return out


def kpi_differences(ctx: dict[str, Any]) -> dict[str, Any]:
    variants = ctx.get("variants") or []
    names = {c: str(m.get("business_name") or c) for c, m in (ctx.get("columns") or {}).items()}
    base = variants[0]
    total = sum(int(v["usage_count"]) for v in variants)
    kpi = str(ctx.get("kpi_name") or "This KPI")
    head = f"{base['usage_count']} of {total} uses take {_human(base['expression'], names)}"
    if base["filters"]:
        head += " where " + " and ".join(_human(f, names) for f in base["filters"])
    if base.get("time_column"):
        head += f" by {names.get(base['time_column'], base['time_column'])}"
    parts = []
    for v in variants[1:]:
        d = _differences(base, v, names)
        if d:
            parts.append(f"{v['usage_count']} {', '.join(d)}")
    summary = head + "." + (" " + "; ".join(parts) + "." if parts else " Every use agrees.")
    definition = f"{kpi}: {_phrase(base['expression'], names)}"
    if base["filters"]:
        definition += ", counting only rows where " + " and ".join(_human(f, names) for f in base["filters"])
    if base.get("time_column"):
        definition += f", dated by {names.get(base['time_column'], base['time_column'])}"
    dims: list[str] = []
    if base.get("time_column"):
        dims.append(base["time_column"])
    for v in variants:
        for gr in v.get("grain") or {}:
            if "." not in gr and _IDENT.fullmatch(gr) and gr not in dims:
                dims.append(gr)
    share = int(base["usage_count"]) / total if total else 1.0
    return {
        "diff_summary": summary,
        "proposed_definition": definition + ".",
        "proposed_sql": base["sql"],
        "proposed_dimensions": dims[:4],
        "recommended_variant": base["variant_id"],
        "rationale": f"{base['variant_id']} is the most used version ({base['usage_count']} of {total} uses); "
        "the owner should confirm it matches how the business reports this KPI.",
        "confidence": round(min(0.9, 0.5 + 0.4 * share), 2),
    }


def kpi_formula(ctx: dict[str, Any]) -> dict[str, Any]:
    """Like a careful model: only formulas whose columns are all listed. Handles ``DIVIDE`` with a fallback
    argument and ``IFERROR`` around one aggregate, which the rule-based translator leaves out."""
    import re

    from gaia.readers.formulas import Unsupported, translate_dax

    formula = str(ctx.get("formula") or "")
    m = re.fullmatch(r"\s*IFERROR\s*\((.*),\s*[^,()]+\)\s*", formula, re.S | re.I)
    if ctx.get("language") == "dax" and m:
        try:
            t = translate_dax(m.group(1))
        except Unsupported as e:
            return {"supported": False, "note": str(e)}
        cols = {c.lower() for c in ctx.get("columns") or []}
        used = {c.lower() for c in re.findall(r"`([^`]+)`", t.expression)}
        if used <= cols:
            return {
                "supported": True,
                "sql_expression": t.expression,
                "filters": t.filters,
                "tables": sorted(t.tables),
            }
    return {"supported": False, "note": "depends on report context or on columns not listed"}


def kpi_draft(ctx: dict[str, Any]) -> dict[str, Any]:
    """Totals, averages and counts of the columns the sentence names, and one of them divided by another."""
    import re

    words = re.sub(r"[^a-z0-9]+", " ", str(ctx.get("request") or "").lower()).strip()
    cols = ctx.get("columns") or []

    def column(part: str) -> str | None:
        best = ("", None)
        for c in cols:
            for label in (str(c.get("business_name") or ""), str(c["name"]).replace("_", " ")):
                x = label.lower()
                if x and (f" {x} " in f" {part} " or f" {x}s " in f" {part} ") and len(x) > len(best[0]):
                    best = (x, c["name"])
        return best[1]

    def one(part: str) -> str | None:
        c = column(part)
        if c is None:
            return None
        if re.search(r"\b(number of|count|how many)\b", part):
            return f"COUNT(DISTINCT {c})"
        return f"AVG({c})" if re.search(r"\baverage\b", part) else f"SUM({c})"

    a, over, b = words.partition(" divided by ")
    top, bottom = one(a), one(b) if over else None
    if top is None or (over and bottom is None):
        return {"question": "Which columns of this table does the number come from?"}
    said = str(ctx["request"]).strip().rstrip(".")
    split = [
        c["name"]
        for c in cols
        if (c.get("semantic_type") in ("category", "status", "code")) and not c.get("sensitive")
    ]
    return {
        "expression_sql": f"{top} / NULLIF({bottom}, 0)" if over else top,
        "definition": said[:1].upper() + said[1:] + ".",
        "dimensions": split[:2],
    }


def kpi_fix(ctx: dict[str, Any]) -> dict[str, Any]:
    """Retry the certified calculation without its breakdown columns, else ask the owner."""
    first, again = ctx["tried"][0], len(ctx["tried"]) > 1
    ok = bool(first["dimensions"]) and not again
    return {
        "fixable": ok,
        "expression_sql": first["expression_sql"] if ok else None,
        "dimensions": [],
        "rationale": "The breakdown columns couldn't be built, so this leaves them out."
        if ok
        else "No calculation over these columns keeps the meaning.",
        "confidence": 0.6 if ok else 0.3,
        "question_for_owner": None if ok else f"How should {ctx['name']} be calculated now?",
    }
