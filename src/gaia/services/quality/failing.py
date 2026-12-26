"""The list of failing rules as somebody works through it: the most serious first, and the same problem in the
copies of one table (its development and production version) as one."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

WHOLE = ("freshness", "row_count_change")
_TRIAL = re.compile(r"(^|_)(dev|development|test|tests|qa|stag|staging|sandbox|tmp)($|_)", re.IGNORECASE)
_LIVE = re.compile(r"(^|_)(prod|production|live)($|_)", re.IGNORECASE)

EVERYTHING = "Everything"
READY = "A correction to approve"
RULE = "The rule may be out of date"
LATE = "Late or incomplete tables"
VALUES = "Wrong or missing values"
BROKEN = "Couldn't be checked"
KINDS = (EVERYTHING, READY, RULE, LATE, VALUES, BROKEN)

Row = Mapping[str, Any]


def weight(r: Row, rule: Row, *, done: bool = False, broken: bool = False) -> tuple[int, ...]:
    """Smaller comes first: what isn't settled, then errors before warnings, a table nobody loads before single
    rows, and many rows before few. A rule that couldn't be checked says nothing about the data, so it is last."""
    return (
        done,
        broken,
        rule.get("severity") != "error",
        rule.get("rule_type") not in WHOLE,
        -int(r.get("rows_failed") or 0),
    )


def _copy_of(asset: str) -> int:
    schema = asset.split(".")[-2] if asset.count(".") else ""
    return 2 if _TRIAL.search(schema) else 1 if _LIVE.search(schema) else 0


def grouped(
    rows: Sequence[dict[str, Any]], rules: Mapping[str, Row], weights: Mapping[str, tuple[int, ...]]
) -> list[list[dict[str, Any]]]:
    """The failing results, one list per problem. The first of a list is the table people work with, the others are
    its copies: the same table name, in a development or production schema, with the same rule."""
    by: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in rows:
        rid, aid = str(r["rule_id"]), str(r["asset_id"])
        rule = rules.get(rid, {})
        same = (aid.rsplit(".", 1)[-1].lower(), str(rule.get("rule_type")), rid.split(":", 1)[-1].lower())
        by.setdefault(same, []).append(r)
    out: list[list[dict[str, Any]]] = []
    for some in by.values():
        some = sorted(some, key=lambda r: (_copy_of(str(r["asset_id"])), str(r["asset_id"])))
        first = [r for r in some if not _copy_of(str(r["asset_id"]))]
        if len(first) > 1:  # two systems that happen to share a table name are two problems
            out += [[r] for r in first]
            some = [r for r in some if r not in first]
        if some:
            out.append(some)
    return sorted(out, key=lambda x: (min(weights[str(r["rule_id"])] for r in x), str(x[0]["rule_id"])))


def kind_of(rule: Row, *, waiting: Collection[Any], fixes: Collection[Any], broken: bool) -> str:
    """What someone can do about it, for the filter above the list."""
    if broken:
        return BROKEN
    if waiting:
        return READY
    if fixes:
        return RULE
    return LATE if rule.get("rule_type") in WHOLE else VALUES
