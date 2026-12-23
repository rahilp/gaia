"""Fake ``match_things`` and ``match_plan`` answers, from the evidence in the context only."""

from __future__ import annotations

import re
from typing import Any

from gaia.llm.backends.fake_describe import _singular


def _noun(t: dict[str, Any]) -> str:
    name = str(t.get("called") or t["table"].rsplit(".", 1)[-1])
    words = [w for w in re.split(r"[\W_]+", name) if w and not w.isdigit()]
    generic = {"master", "mstr", "list", "dim", "table", "tbl", "data", "records", "current"}
    kept = [w for w in words if w.lower() not in generic] or words or [name]
    return _singular(kept[-1])


def match_things(ctx: dict[str, Any]) -> dict[str, Any]:
    known = {_singular(str(n)): str(n) for n in ctx.get("things_so_far") or []}
    names = {t["table"]: known.get(_noun(t), f"{_noun(t)}s") for t in ctx["tables"]}
    return {
        "tables": [
            {
                "table": t["table"],
                "system": t["table"].split(".")[1],
                "tracks": [{"thing": names[t["table"]], "columns": [], "one_row_each": True}],
            }
            for t in ctx["tables"]
        ],
        "things": [
            {"name": n, "description": f"Every {n} the company knows."} for n in sorted(set(names.values()))
        ],
    }


_KIND = {"name": "name", "email": "email", "phone": "phone", "date": "date", "address": "text"}


def match_plan(ctx: dict[str, Any]) -> dict[str, Any]:
    tables = {t["table"]: t for t in ctx["tables"]}
    sources = []
    for aid, t in tables.items():
        ids = [c for c in t["columns"] if c.get("kind") == "identifier"]
        best = max(ids or t["columns"], key=lambda c: float(c.get("own_value_share") or 0))
        key = list(t.get("declared_key") or []) or [best["column"]]
        sources.append({"table": aid, "system": t.get("system") or "", "key_columns": key[:4]})
    fields: list[dict[str, Any]] = []
    used: set[tuple[str, str]] = set()
    for s in ctx.get("shared_values") or []:  # the columns that hold the same values
        a, b = (s["table_a"], s["column_a"]), (s["table_b"], s["column_b"])
        if s["shared"] / max(1, min(s["values_a"], s["values_b"])) < 0.3 or {a, b} <= used:
            continue
        got = next((f for f in fields if any((c["table"], c["columns"][0]) in (a, b) for c in f["columns"])), None)  # fmt: skip
        kinds = {c["column"]: c.get("kind") for t in (a[0], b[0]) for c in tables[t]["columns"]}
        if got is None:
            got = {"name": a[1], "kind": _KIND.get(str(kinds.get(a[1])), "id"), "columns": []}
            fields.append(got)
        for t, c in (a, b):
            if t not in {x["table"] for x in got["columns"]} and (t, c) not in used:
                got["columns"].append({"table": t, "columns": [c]})
                used.add((t, c))
    for kind, how in _KIND.items():  # and the ones that mean the same
        cols = {
            aid: next((c["column"] for c in t["columns"] if c.get("kind") == kind and (aid, c["column"]) not in used), None)
            for aid, t in tables.items()
        }  # fmt: skip
        found = [{"table": a, "columns": [c]} for a, c in cols.items() if c]
        if len(found) > 1:
            fields.append({"name": kind, "kind": how, "columns": found})
    fields = [f for f in fields if len(f["columns"]) > 1]
    rules: list[dict[str, Any]] = [
        {"parts": [{"field": f["name"], "how": "exact"}], "outcome": "same"}
        for f in fields
        if f["kind"] in ("id", "email")
    ][:2]
    rules += [
        {"parts": [{"field": f["name"], "how": "similar"}], "outcome": "ask"}
        for f in fields
        if f["kind"] == "name"
    ][:1]
    return {
        "sources": sources,
        "fields": fields,
        "rules": rules,
        "confidence": 0.8 if fields else 0.4,
        "evidence": [f"{len(ctx.get('shared_values') or [])} pairs of columns share values"],
        "question_for_owner": None,
    }
