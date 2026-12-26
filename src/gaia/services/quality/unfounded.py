"""Rules a model drafts with no better reason than today's rows: a limit, a step or a relation that nobody stated.

Every row follows such a rule on the day it is drafted, so a test run can't find it out, and the next correct row
breaks it. What counts as a reason: the meaning of a number (not below 0, at most 100%, 12 months), a comment on the
column or its table, a business rule, and the table's keys. Nothing here reads the table."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.domain.assets import TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.domain.rule_agree import Unclear, linear, words
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.quality.rules import default_rule_slug, spec_from_row

NATURAL = {0.0, 1.0}  # not negative, at least one, at most the whole
_BY_NAME = {  # limits a kind of number has wherever it is used
    "month": {12.0},
    "quarter": {4.0},
    "week": {52.0, 53.0},
    "weekday": {6.0, 7.0},
    "day": {31.0, 365.0, 366.0},
    "hour": {23.0, 24.0},
    "minute": {59.0, 60.0},
    "second": {59.0, 60.0},
    "latitude": {-90.0, 90.0},
    "lat": {-90.0, 90.0},
    "longitude": {-180.0, 180.0},
    "lon": {-180.0, 180.0},
    "lng": {-180.0, 180.0},
    **{w: {100.0} for w in ("percentage", "percent", "pct", "rate", "ratio", "share", "score")},
}
_PLANNED = re.compile(
    r"terminat|end$|ends$|expir|expected|due$|plan|schedul|estimat|eta$|target|renewal|next$|until$|thr(o)?u(gh)?$|"
    r"effective|promised|requested|appointment|departure|maturity|valid$|deadline|forecast|projected|retire|leave$|start$"
)  # a word of a date's name
_MEASURES = {"amount", "quantity", "percentage"}
_KEYS = {"identifier", "foreign_key"}
_GONE = ("rejected", "retired", "superseded")
ONLY_TODAY = "its limits are only taken from today's values, and nothing says that others are wrong"


@dataclass
class Said:
    """What is known about a table besides its rows."""

    numbers: set[float] = field(default_factory=set)  # in a comment or a business rule
    together: list[set[str]] = field(default_factory=list)  # columns one business rule speaks of
    sums: list[tuple[str, set[str]]] = field(default_factory=list)  # a total and its parts, from another rule
    columns: dict[str, set[float]] = field(default_factory=dict)  # in a column's approved meaning


def _numbers(text: object) -> set[float]:
    return {float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", str(text or ""))}


def _bare(n: exp.Expr) -> exp.Expr:
    """Without what only guards or rounds a value."""

    def inner(x: exp.Expr) -> exp.Expr:
        while isinstance(x, exp.Round | exp.Coalesce | exp.Cast | exp.Paren) and isinstance(x.this, exp.Expr):
            x = x.this
        return x

    return n.copy().transform(inner)


def _parse(sql: str) -> exp.Expr | None:
    try:
        return _bare(sqlglot.parse_one(sql, read="databricks"))
    except (sqlglot.errors.SqlglotError, ValueError):
        return None


def _over(a: exp.Expr, b: exp.Expr) -> dict[str, float] | None:
    """The columns of ``a - b`` and how often each counts."""
    try:
        (x, _, _), (y, _, _) = linear(a), linear(b)
    except (Unclear, ValueError):
        return None
    return {c: v for c in {**x, **y} if (v := x.get(c, 0) - y.get(c, 0))}


def _total(parts: Mapping[str, float]) -> tuple[str, set[str]] | None:
    """The one column on one side of two or more others: "total" and its parts."""
    up, down = [c for c, v in parts.items() if v == 1], [c for c, v in parts.items() if v == -1]
    if len(up) + len(down) != len(parts) or len(parts) < 3 or 1 not in (len(up), len(down)):
        return None
    one, rest = (up, down) if len(up) == 1 else (down, up)
    return one[0], set(rest)


def total_in(rule: RuleSpec) -> tuple[str, set[str]] | None:
    """The total and its parts of a rule that says "total = a + b", also with a small difference allowed."""
    tree = _parse(str(rule.params.get("row_condition") or "")) if rule.type == "custom_sql" else None
    if isinstance(tree, exp.EQ):
        got = _over(tree.this, tree.expression)
    elif isinstance(tree, exp.LT | exp.LTE) and isinstance(tree.this, exp.Abs):
        got = _over(tree.this.this, exp.Literal.number(0))
    else:
        return None
    return _total(got) if got else None


def known_about(g: Gaia, asset_id: str, schema: TableSchema) -> Said:
    out = Said()
    texts = [schema.comment or "", *(c.comment or "" for c in schema.columns)]
    if g.store.table_exists("gaia_business_rules"):
        for r in g.store.select("gaia_business_rules", {"is_current": True}):
            inputs = [str(i.get("column") or "") for i in items.loads(r.get("inputs_json"), []) or []]
            mine = {
                c.rpartition(".")[2].lower()
                for c in inputs
                if c.rpartition(".")[0].lower() == asset_id.lower()
            }
            if mine and r["status"] not in _GONE:
                texts.append(str(r.get("statement") or ""))
                out.together.append(mine)
    out.numbers = {x for t in texts for x in _numbers(t)}
    for r in g.store.select("gaia_dq_rules", {"asset_id": asset_id, "is_current": True}):
        if r["status"] not in _GONE and (total := total_in(spec_from_row(r))):
            out.sums.append(total)
    return out


def _reason(x: Any, column: str, said: Said, called: str) -> bool:
    """Whether anything but today's rows gives this limit."""
    try:
        n = float(x)
    except (TypeError, ValueError):
        return True
    named = [w.removesuffix("s") for w in [*words(column), *words(called)]]
    stated = said.numbers | said.columns.get(column.lower(), set())
    return n in NATURAL or abs(n) in stated or any(n in _BY_NAME.get(w, ()) for w in named)


def _number(n: exp.Expr) -> str | None:
    n = n.unnest()
    if isinstance(n, exp.Neg) and isinstance(n.this, exp.Literal):
        return f"-{n.this.this}"
    return str(n.this) if isinstance(n, exp.Literal) and not n.is_string else None


def _guessed_sql(tree: exp.Expr, said: Said, called: Mapping[str, str]) -> bool:
    """A step ("a multiple of 15") or a limit on one column that nothing gives a reason for."""
    if any(_number(m.expression) not in (None, "1") for m in tree.find_all(exp.Mod)):
        stated = said.numbers.union(
            *(said.columns.get(c.name.lower(), ()) for c in tree.find_all(exp.Column))
        )
        return not any(float(_number(m.expression) or 0) in stated for m in tree.find_all(exp.Mod))
    for part in tree.flatten() if isinstance(tree, exp.And) else [tree]:
        p = part.unnest()
        if isinstance(p, exp.Between):
            col, limits = p.this.unnest(), [_number(p.args["low"]), _number(p.args["high"])]
        elif isinstance(p, exp.GT | exp.GTE | exp.LT | exp.LTE):
            a, b = p.this.unnest(), p.expression.unnest()
            col, limits = (a, [_number(b)]) if isinstance(a, exp.Column) else (b, [_number(a)])
        else:
            continue
        if isinstance(col, exp.Column) and any(
            x is not None and not _reason(x, col.name, said, called.get(col.name.lower(), "")) for x in limits
        ):
            return True
    return False


def unfounded(
    rule: RuleSpec,
    meanings: Mapping[str, Mapping[str, Any]],
    said: Said,
    own_key: Collection[str] = (),
    links: Iterable[str] = (),
) -> str | None:
    """Why a rule a model drafted has no reason but today's rows. Takes such a limit off a range that has another one
    with a reason. ``meanings``: column in lower case -> its meaning."""
    kind = {c: str(m.get("semantic_type") or "") for c, m in meanings.items()}
    # "percentage" is a word of its name too
    called = {c: f"{m.get('business_name') or ''} {kind[c]}" for c, m in meanings.items()}
    # a draft of a meaning can repeat today's values, an approved one is a reason
    approved = {c: m for c, m in meanings.items() if m.get("status") in ("approved", "published")}
    said = replace(said, columns={c: _numbers(m.get("description")) for c, m in approved.items()})
    col = str(rule.column or "").lower()
    if rule.type == "range":
        limits = {k: rule.params[k] for k in ("min", "max") if rule.params.get(k) is not None}
        gone = [k for k, v in limits.items() if not _reason(v, col, said, called.get(col, ""))]
        if len(gone) == len(limits):
            return ONLY_TODAY
        if gone:
            rule.params = {k: v for k, v in rule.params.items() if k not in gone and v is not None}
            rule.id = default_rule_slug(rule)
        return None
    if rule.type == "not_future" and any(map(_PLANNED.match, [*words(col), *words(called.get(col, ""))])):
        return "such a date can be planned, so one in the future is normal"
    if rule.type == "unique_combination" and own_key:
        cols = {str(c).lower() for c in rule.params.get("columns") or []}
        if not cols & {*own_key, *links} and not any(kind.get(c) in _KEYS for c in cols):
            return f"{' and '.join(own_key)} identifies a row, and two different rows can share these values"
        return None
    if rule.type == "column_comparison":
        left, op, right = (str(rule.params.get(k) or "").lower() for k in ("left", "op", "right"))
        big, small = (
            (left, right) if op.startswith(">") else (right, left) if op.startswith("<") else ("", "")
        )
        if any(big == total and small in parts for total, parts in said.sums):
            return "another rule says what the total is made of, and this follows from it"
        return None
    if rule.type != "custom_sql":
        return None
    tree = _parse(str(rule.params.get("row_condition") or ""))
    if tree is None:
        return None
    if _guessed_sql(tree, said, called):
        return ONLY_TODAY
    if isinstance(tree, exp.GT | exp.GTE | exp.LT | exp.LTE):
        got = _over(tree.this, tree.expression) or {}
        if (
            _total(got)
            and all(kind.get(c) in _MEASURES for c in got)
            and not any(set(got) <= x for x in said.together)
        ):
            return "nobody says that one of these amounts has to cover the others"
    return None
