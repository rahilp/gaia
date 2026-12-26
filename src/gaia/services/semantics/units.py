"""What a KPI's number is counted in: minutes, USD, %, members. A number without it can't be read.

The model names it with the formula. For a formula it didn't write, or a KPI from before there was a unit, it is read
from the formula and the units of its columns. What that doesn't show is left empty, never made up."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.services.container import Gaia
from gaia.services.semantics.today import PERCENT, bare, one_or_nothing

LONGEST = 40
_KEYS = frozenset({"id", "ids", "key", "code", "no", "nr", "num", "number", "identifier"})


def clean(unit: Any) -> str:
    said = " ".join(str(unit or "").split()).strip(" .")[:LONGEST]
    return PERCENT if said.lower() in ("percent", "percentage", "pct") else said


def guess(sql: str, units: Mapping[str, str], names: Mapping[str, str]) -> str:
    """``units`` and ``names``: column, in lower case -> its unit, and what people call it."""
    try:
        return clean(_of(sqlglot.parse_one(sql, dialect="databricks"), units, names))
    except Exception:  # half typed
        return ""


def guess_for(g: Gaia, asset: str, sql: str) -> str:
    rows = [
        r
        for r in g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        if r["status"] not in ("rejected", "retired")
    ]
    return guess(
        sql,
        {str(r["column_name"]).lower(): str(r["unit"]) for r in rows if r.get("unit")},
        {str(r["column_name"]).lower(): str(r["business_name"]) for r in rows if r.get("business_name")},
    )


def _of(n: Any, units: Mapping[str, str], names: Mapping[str, str]) -> str:
    n = bare(n)
    if isinstance(n, exp.Filter):
        return _of(n.this, units, names)
    if isinstance(n, exp.Mul):  # only 100 times a part of a whole is one still
        return PERCENT if (x := _scaled(n)) is not n and _of(x, units, names) == PERCENT else ""
    if isinstance(n, exp.Div):
        top, under = _of(_scaled(bare(n.this)), units, names), _of(n.expression, units, names)
        if top == under != "":
            return PERCENT
        if under == "rows":
            return top
        return f"{top} per {_single(under)}" if top and under else ""
    if isinstance(n, exp.Add | exp.Sub):
        top, under = _of(n.this, units, names), _of(n.expression, units, names)
        return top if top == under else ""
    if isinstance(n, exp.CountIf) or (isinstance(n, exp.Sum) and one_or_nothing(n.this)):
        return "rows"
    if isinstance(n, exp.Avg) and one_or_nothing(n.this):
        return PERCENT
    if isinstance(n, exp.Count):
        if not isinstance(n.this, exp.Distinct):
            return "rows"
        columns = {c.name.lower() for c in n.this.find_all(exp.Column)}
        return _things(names.get(columns.pop(), "")) if len(columns) == 1 else ""
    if isinstance(n, exp.Sum | exp.Avg | exp.Min | exp.Max | exp.Median):
        if n.find(exp.Mul, exp.Div):
            return ""  # gallons times a price is neither
        asked = {id(c) for i in n.find_all(exp.If) for c in i.this.find_all(exp.Column)}
        found = {units.get(c.name.lower(), "") for c in n.find_all(exp.Column) if id(c) not in asked}
        return found.pop() if len(found) == 1 else ""
    return ""


def _scaled(n: Any) -> Any:
    """What is multiplied by 100, or by 1.0 to get a fraction. Anything else stays as it is."""
    if isinstance(n, exp.Mul):
        for x, other in ((n.this, n.expression), (n.expression, n.this)):
            if bare(x).name in ("100", "100.0", "1", "1.0"):
                return other
    return n


def _things(name: str) -> str:
    """ "Member ID" counted: members. Nothing for a column that has no name yet: a code isn't a word."""
    words = name.lower().split()
    while words and words[-1] in _KEYS:
        words.pop()
    if not words:
        return ""
    said = " ".join(words)
    if said.endswith("s"):
        return said
    return re.sub(r"(?<=[^aeiou])y$", "ie", said) + "s"


def _single(things: str) -> str:
    if things.endswith("ies"):
        return things[:-3] + "y"
    return things[:-1] if things.endswith("s") and not things.endswith("ss") else things
