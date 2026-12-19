"""Heuristic answer for ``business_rules.v1`` in the fake backend. Reads only the prompt context.

Finds simple predicates (``col IN ('A', 'F')``, ``col = 'A'``, ``col <> 'Y'``) in repeated query logic, in
pasted SQL, or in notes that name a column's business name and quote codes, and turns each into a rule.
"""

from __future__ import annotations

import re
from typing import Any

_PRED = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(=|<>|!=|NOT\s+IN|IN)\s*(\('[^)]*'\)|'[^']*')", re.IGNORECASE
)
_CODES = re.compile(r"\b(?:status|code)s?\s+((?:[A-Z]\b(?:\s*(?:,|or|and)\s*)?)+)", re.IGNORECASE)


def _col(columns: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((c for c in columns if c["ref"].split(".")[-1].lower() == name.lower()), None)


def _label(col: dict[str, Any]) -> str:
    return str(col.get("business_name") or col["ref"].split(".")[-1].replace("_", " ").title())


def _rule(col: dict[str, Any], op: str, values: str, excerpt: str, conf: float) -> dict[str, Any]:
    codes = re.findall(r"'([^']*)'", values)
    label = _label(col)
    op_u = re.sub(r"\s+", " ", op.upper())
    negate = op_u in ("<>", "!=", "NOT IN")
    if "status" in label.lower() and not negate:
        name = "Active " + label.lower().replace(" status", "").replace("status", "").strip() or "Active"
        if codes == ["A"]:
            name += " (status A only)"
        statement = (
            f"A {label.lower().replace(' status', '')} counts as active when {label} is {' or '.join(codes)}."
        )
        rtype = "classification"
    else:
        name = f"{label} {'excludes' if negate else 'is'} {' or '.join(codes)}"
        statement = (
            f"Only rows where {label} {'is not' if negate else 'is'} {' or '.join(codes)} are in scope."
        )
        rtype = "filter"
    sql_vals = ", ".join(f"'{c}'" for c in codes)
    sql_op = (
        ("NOT IN" if negate else "IN")
        if len(codes) != 1 or op_u in ("IN", "NOT IN")
        else ("<>" if negate else "=")
    )
    expr = f"{{value}} {sql_op} ({sql_vals})" if "IN" in sql_op else f"{{value}} {sql_op} {sql_vals}"
    return {
        "name": name.strip(),
        "statement": statement,
        "rule_type": rtype,
        "expression_sql": expr,
        "inputs": [{"name": "value", "term": label, "column": col["ref"]}],
        "rationale": f"The same condition on {label} decides which rows count.",
        "confidence": conf,
        "source_excerpt": excerpt,
    }


def business_rules(ctx: dict[str, Any]) -> dict[str, Any]:
    columns = ctx.get("columns") or []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(r: dict[str, Any] | None) -> None:
        if r and r["expression_sql"] + r["inputs"][0]["column"] not in seen:
            seen.add(r["expression_sql"] + r["inputs"][0]["column"])
            out.append(r)

    texts = [(s["sql"], 0.85) for s in ctx.get("snippets") or []]
    if ctx.get("origin") == "existing_code":
        texts.append((ctx.get("text") or "", 0.75))
    for text, conf in texts:
        for m in _PRED.finditer(text):
            col = _col(columns, m.group(1))
            if col:
                add(_rule(col, m.group(2), m.group(3), m.group(0), conf))
    if ctx.get("origin") == "workshop_notes":
        for sentence in re.split(r"(?<=[.!?])\s+", ctx.get("text") or ""):
            hit = _CODES.search(sentence)
            if not hit:
                continue
            codes = re.findall(r"\b([A-Z])\b", hit.group(1))
            words = set(re.findall(r"[a-z]+", sentence.lower()))
            col = next(
                (
                    c
                    for c in columns
                    if c.get("business_name")
                    and "status" in str(c["business_name"]).lower()
                    and set(str(c["business_name"]).lower().split()) & words - {"status"}
                ),
                None,
            )
            if col and codes:
                add(_rule(col, "IN", "(" + ", ".join(f"'{c}'" for c in codes) + ")", sentence.strip(), 0.7))
    return {"rules": out}
