"""Which rows a KPI counts and which it leaves out, and the KPIs of the same table that count differently.

"Average wait" over all stops and over the stops with a wait are both right, and give two numbers. The formula says
which it is, so Gaia says it in words before anyone approves it. Only counts leave the table, never a value."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.rule_words import share
from gaia.domain.scrub import scrub_error
from gaia.services.container import Gaia
from gaia.services.semantics.today import kind_of, same_words
from gaia.services.semantics.words import condition_words, formula_words

log = logging.getLogger(__name__)
_AGGREGATES = (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Median, exp.Count, exp.CountIf)
_AVERAGES = (exp.Avg, exp.Median)  # a sum is the same with a blank in it, an average isn't
_SIMPLE = (  # what never leaves a row out by itself, but for a blank
    exp.Column, exp.Identifier, exp.Literal, exp.Star, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Neg, exp.Paren,
    exp.Coalesce, exp.Cast, exp.TryCast, exp.DataType, exp.Round,
)  # fmt: skip


@dataclass(frozen=True)
class _Part:
    """One aggregate of a formula."""

    kind: str
    column: str  # the column it reads, "" for anything else
    where: str  # the condition its rows must meet, as SQL
    average: bool  # a 0 in its column changes it
    skips: bool = False  # it leaves out rows whose column is blank
    clear: bool = True  # whether this says all about which rows it counts


def _if(n: exp.Expr, inner: exp.Expr) -> tuple[str, exp.Expr]:
    """``CASE WHEN a THEN b [ELSE 0] END`` or ``IF(a, b[, 0])`` inside an aggregate: (a, b). An average counts the
    zeros, so only a sum leaves the other rows out with a 0."""
    if isinstance(inner, exp.Case) and inner.this is None and len(inner.args["ifs"]) == 1:
        one, other = inner.args["ifs"][0], inner.args.get("default")
    elif isinstance(inner, exp.If):
        one, other = inner, inner.args.get("false")
    else:
        return "", inner
    nothing = other is None or isinstance(other, exp.Null)
    zero = isinstance(other, exp.Literal) and str(other.this) == "0" and isinstance(n, exp.Sum)
    if not nothing and not zero:
        return "", inner
    return one.this.sql(dialect="databricks"), one.args["true"].unnest()


def parts(sql: str) -> list[_Part]:
    """The aggregates of a formula, each once. Empty when it can't be read."""
    try:
        tree = sqlglot.parse_one(sql, dialect="databricks")
    except Exception:
        return []
    out = []
    for n in tree.find_all(exp.AggFunc):
        some = []
        if isinstance(n.parent, exp.Filter):
            some.append(n.parent.expression.this.sql(dialect="databricks"))
        what, kind, clear = n.this, type(n).__name__, isinstance(n, _AGGREGATES)
        if isinstance(what, exp.Distinct):
            kind, clear = f"{kind}Distinct", clear and len(what.expressions) == 1
            what = what.expressions[0]
        if isinstance(n, exp.CountIf):
            some.append(n.this.sql(dialect="databricks"))
            what = None
        elif isinstance(what, exp.Expression):
            when, what = _if(n, what.unnest())
            some += [when] if when else []
        column = what.name.lower() if isinstance(what, exp.Column) else ""
        skips = isinstance(n, (*_AVERAGES, exp.Count))
        if what is not None:
            clear = clear and not n.expressions and all(isinstance(x, _SIMPLE) for x in what.walk())
            # which rows are blank in a calculation isn't counted
            clear = clear and not (skips and not column and any(what.find_all(exp.Column)))
        out.append(
            _Part(
                kind,
                column,
                " AND ".join(f"({x})" if len(some) > 1 else x for x in some),
                isinstance(n, _AVERAGES),
                skips and bool(column),
                clear,
            )
        )
    return list(dict.fromkeys(out))


def _n(x: int) -> str:
    return f"{x:,} row{'' if x == 1 else 's'}"


def says(g: Gaia, asset: str, sql: str, names: Mapping[str, str], *, count: bool = True) -> list[str]:
    """A sentence for each thing the formula leaves out. ``count``: with how many rows of today's table that are.
    Nothing when a part of it can't be said for sure. "Left out" is said only when no part counts those rows."""
    found = parts(sql)
    if not found or not all(p.clear for p in found):
        return []
    together = len({p.where for p in found}) == 1
    same = together and len({p.column for p in found}) == 1
    q = lambda c: "`" + c.replace("`", "``") + "`"  # noqa: E731
    wanted = ["COUNT(*) AS n"]
    for i, p in enumerate(found):
        cond = f"({p.where})" if p.where else "TRUE"
        wanted.append(f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END) AS w{i}")
        if p.skips:
            wanted.append(f"SUM(CASE WHEN {cond} AND {q(p.column)} IS NULL THEN 1 ELSE 0 END) AS b{i}")
        if p.column and p.average:
            wanted.append(
                f"SUM(CASE WHEN {cond} AND TRY_CAST({q(p.column)} AS DOUBLE) = 0 THEN 1 ELSE 0 END) AS z{i}"
            )
    got: Row = {}
    if count:
        try:
            table = g.engine.table_name(AssetRef.parse(asset))
            got = g.engine.sql(f"SELECT {', '.join(wanted)} FROM {table}")[0]
        except Exception as e:  # the words are true without the counts
            log.info("rows of a KPI on %s not counted: %s", asset, scrub_error(e, 200))
    rows = int(got.get("n") or 0)
    out: list[str] = []
    for i, p in enumerate(found):
        called = names.get(p.column) or p.column
        if p.where:
            which = condition_words(p.where, names)
            line = (
                f"Only rows where {which} count" if together else f"One part counts only rows where {which}"
            )
            if rows:
                left = rows - int(got[f"w{i}"] or 0)
                line += f": {rows - left:,} of {rows:,} ({share(rows - left, rows)})"
                line += f". The other {_n(left)} are left out" if together and left else ""
            out.append(line + ".")
        if rows and p.skips and (blank := int(got[f"b{i}"] or 0)):
            be = "is" if blank == 1 else "are"
            out.append(
                f"{_n(blank)} without {called} {be} left out."
                if same
                else f"One part leaves out {_n(blank)} without {called}."
            )
        if rows and p.column and p.average and (zero := int(got[f"z{i}"] or 0)):
            out.append(f"{_n(zero)} where {called} is 0 {'counts' if zero == 1 else 'count'}, as 0.")
    if rows and not any(p.where for p in found):
        out.insert(0, f"It looks at all {_n(rows)} of the table.")
    elif rows and not all(p.where for p in found):
        out.append(f"Another part looks at all {_n(rows)} of the table.")
    return list(dict.fromkeys(out))


_STATE = {
    "rejected": ", which was rejected,",
    "retired": ", which is retired,",
    "draft": ", which you drafted a moment ago,",
}


def beside(
    name: str, asset: str, sql: str, others: Sequence[Row], names: Mapping[str, str]
) -> tuple[Row, str] | None:
    """Another KPI of this table about the same thing that is calculated differently, and a sentence that says so.
    ``others``: every KPI and draft of the table, the most important first."""
    from gaia.services.review import same_formula

    mine = parts(sql)
    if not mine:
        return None
    read, rows = {(p.kind, p.column) for p in mine}, {p.where for p in mine}
    for k in others:
        theirs, called = str(k.get("expression_sql") or ""), str(k["name"])
        if str(k["source_asset"]).lower() != asset.lower() or not theirs or same_formula(theirs, sql):
            continue
        its = parts(theirs)
        near, its_rows = same_words(name, called), {p.where for p in its}
        # the same calculation over the same column: only the rows that count can differ
        column = any(c for _, c in read) and read == {(p.kind, p.column) for p in its}
        if any(rows) and any(its_rows) and rows != its_rows:
            column = False  # paid and refunded amounts are two things, unless they have one name
        elif any(rows) != any(its_rows):  # "Late order amount" beside "Order amount" says how it differs
            column = column and (near if any(rows) else same_words(called, name)) != 1
        if (not column and near != 2) or kind_of(called, theirs) != kind_of(name, sql):
            continue
        said = _STATE.get(str(k.get("status")), "")
        return k, (
            f"“{k['name']}”{said} is about nearly the same thing and counts differently, so the two show different "
            f"numbers. That one: {formula_words(theirs, names)}. This one: {formula_words(sql, names)}. Gaia "
            "recommends keeping one of them, or giving this one a name that says how it differs."
        )
    return None
