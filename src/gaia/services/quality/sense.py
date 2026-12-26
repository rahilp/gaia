"""Whether a quality rule makes sense for its table at all, before anyone counts rows.

A table of rows that were set aside is empty on a good day, so no rule may expect new rows in it. And a rule can't
call something wrong that one of the company's business rules, approved or still waiting, counts as normal: "actual is
never before scheduled" contradicts "on time is actual at or before scheduled". Nothing here reads a table.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from gaia.domain.contracts import RuleSpec
from gaia.services import items
from gaia.services.container import Gaia

_ASIDE = re.compile(
    r"(^|_)(quarantined?|rejects?|rejected(_rows|_records)?|bad_(rows|records)|failed_rows|dead_letters?|key_check)$",
    re.IGNORECASE,
)
_ASIDE_COLUMN = "_gaia_quarantined_at"
SET_ASIDE = "the table holds rows that were set aside or failed a check, and on a good day none arrive"

_SIGNS = {"<": {"<"}, "<=": {"<", "="}, ">": {">"}, ">=": {">", "="}, "=": {"="}}
_TURNED = {"<": ">", ">": "<", "=": "="}
_ONE = r"(?:`?\w+`?\.)?`?(\w+)`?"
_CONDITION = re.compile(rf"\s*{_ONE}\s*(<=|>=|<|>)\s*{_ONE}\s*")
_COMPARED = re.compile(r"\{(\w+)\}\s*(<=|>=|<|>)\s*\{(\w+)\}")
_GONE = ("rejected", "retired", "superseded")
_BOTH_WAYS = ("classification", "derivation")  # these sort rows into kinds, and both kinds are normal


def set_aside(table: str, columns: Iterable[str] = ()) -> bool:
    """A table of rows a pipeline kept out, or of keys that failed a check."""
    return bool(_ASIDE.search(table)) or any(c.lower() == _ASIDE_COLUMN for c in columns)


@dataclass(frozen=True)
class Compared:
    """One comparison of two columns of a table in a business rule."""

    name: str
    columns: tuple[str, str]
    signs: frozenset[
        str
    ]  # which of <, = and > the business rule speaks of, the first column against the second
    both: bool


def compared_in(g: Gaia, asset_id: str) -> list[Compared]:
    """What the business rules that stand or wait say about two columns of this table."""
    if not g.store.table_exists("gaia_business_rules"):
        return []
    out = []
    for r in g.store.select("gaia_business_rules", {"is_current": True}):
        # a filter can be there to keep the wrong rows out, so it doesn't say that they are normal
        if r["status"] in _GONE or r.get("rule_type") == "filter":
            continue
        cols = {}
        for i in items.loads(r.get("inputs_json"), []) or []:
            table, _, col = str(i.get("column") or "").rpartition(".")
            if table.lower() == asset_id.lower():
                cols[str(i.get("name"))] = col.lower()
        for a, op, b in _COMPARED.findall(str(r.get("expression_sql") or "")):
            if a in cols and b in cols:
                both = r.get("rule_type") in _BOTH_WAYS
                out.append(Compared(str(r["name"]), (cols[a], cols[b]), frozenset(_SIGNS[op]), both))
    return out


def _sides(rule: RuleSpec) -> tuple[str, str, str] | None:
    p = rule.params
    if rule.type == "column_comparison":
        got = (str(p.get("left") or rule.column or ""), str(p.get("op") or ""), str(p.get("right") or ""))
    elif rule.type == "custom_sql" and (m := _CONDITION.fullmatch(str(p.get("row_condition") or ""))):
        got = (m[1], m[2], m[3])
    else:
        return None
    return (got[0].lower(), got[1], got[2].lower()) if got[1] in _SIGNS else None


def contradicts(rule: RuleSpec, said: Iterable[Compared]) -> str | None:
    """Why this rule can't stand beside the business rules: rows it calls wrong are normal for one of them."""
    sides = _sides(rule)
    if sides is None:
        return None
    left, op, right = sides
    wrong = {"<", "=", ">"} - _SIGNS[op]
    for c in said:
        if c.columns == (left, right):
            signs = set(c.signs)
        elif c.columns == (right, left):
            signs = {_TURNED[s] for s in c.signs}
        else:
            continue
        if c.both or signs & wrong:
            return f"the business rule “{c.name}” counts rows that break it as normal"
    return None


def senseless(rule: RuleSpec, table: str, columns: Iterable[str], said: Iterable[Compared]) -> str | None:
    """Why nobody should be asked about this rule, from what the table is for. None when it makes sense."""
    stamp = str(rule.params.get("timestamp_column") or "")
    if rule.type == "freshness" and set_aside(table, [*columns, stamp]):
        return SET_ASIDE
    return contradicts(rule, said)
