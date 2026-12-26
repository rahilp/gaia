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
from gaia.services.semantics.today import kind_of, same_as_official
from gaia.services.semantics.words import condition_words, formula_words

log = logging.getLogger(__name__)
_AGGREGATES = (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Median, exp.Count, exp.CountIf)
_BLANKS_GO = (exp.Avg, exp.Median)  # a sum is the same with a blank in it, an average isn't


@dataclass(frozen=True)
class _Part:
    """One aggregate of a formula."""

    kind: str
    column: str  # the column it reads, "" for anything else
    where: str  # the condition its rows must meet, as SQL
    average: bool


def _case(n: exp.Expr) -> tuple[str, exp.Expr]:
    """``CASE WHEN a THEN b [ELSE 0] END`` inside an aggregate: (a, b). An average counts the zeros, so only a sum
    leaves the other rows out with ``ELSE 0``."""
    inner = n.this.unnest() if isinstance(n.this, exp.Expression) else n.this
    if not isinstance(inner, exp.Case) or inner.this is not None or len(inner.args["ifs"]) != 1:
        return "", inner
    other = inner.args.get("default")
    nothing = other is None or isinstance(other, exp.Null)
    zero = isinstance(other, exp.Literal) and str(other.this) == "0" and isinstance(n, exp.Sum)
    if not nothing and not zero:
        return "", inner
    one = inner.args["ifs"][0]
    return one.this.sql(dialect="databricks"), one.args["true"].unnest()


def parts(sql: str) -> list[_Part]:
    """The aggregates of a formula, each once. Empty when it can't be read."""
    try:
        tree = sqlglot.parse_one(sql, dialect="databricks")
    except Exception:
        return []
    out = []
    for n in tree.find_all(*_AGGREGATES):
        some = []
        if isinstance(n.parent, exp.Filter):
            some.append(n.parent.expression.this.sql(dialect="databricks"))
        if isinstance(n, exp.CountIf):
            some.append(n.this.sql(dialect="databricks"))
            what: exp.Expr | None = None
        else:
            when, what = _case(n)
            some += [when] if when else []
        out.append(
            _Part(
                type(n).__name__,
                what.name.lower() if isinstance(what, exp.Column) else "",
                " AND ".join(f"({x})" if len(some) > 1 else x for x in some),
                isinstance(n, _BLANKS_GO),
            )
        )
    return list(dict.fromkeys(out))


def _n(x: int) -> str:
    return f"{x:,} row{'' if x == 1 else 's'}"


def says(g: Gaia, asset: str, sql: str, names: Mapping[str, str], *, count: bool = True) -> list[str]:
    """A sentence for each thing the formula leaves out. ``count``: with how many rows of today's table that are."""
    found = parts(sql)
    if not found:
        return []
    q = lambda c: "`" + c.replace("`", "``") + "`"  # noqa: E731
    wanted = ["COUNT(*) AS n"]
    for i, p in enumerate(found):
        cond = f"({p.where})" if p.where else "TRUE"
        wanted.append(f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END) AS w{i}")
        if p.column and p.average:
            wanted.append(f"SUM(CASE WHEN {cond} AND {q(p.column)} IS NULL THEN 1 ELSE 0 END) AS b{i}")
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
            line = f"Only rows where {condition_words(p.where, names)} count"
            if rows:
                left = rows - int(got[f"w{i}"] or 0)
                line += f": {rows - left:,} of {rows:,} ({share(rows - left, rows)}). The other {_n(left)} are left out"
            out.append(line + ".")
        if rows and p.column and p.average:
            blank, zero = int(got[f"b{i}"] or 0), int(got[f"z{i}"] or 0)
            if blank:
                out.append(f"{_n(blank)} without {called} {'is' if blank == 1 else 'are'} left out.")
            if zero:
                out.append(f"{_n(zero)} where {called} is 0 {'counts' if zero == 1 else 'count'}, as 0.")
    if rows and not any(p.where for p in found):
        out.insert(0, f"It looks at all {_n(rows)} of the table.")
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
    read = {(p.kind, p.column) for p in mine if p.column}
    for k in others:
        theirs = str(k.get("expression_sql") or "")
        if str(k["source_asset"]).lower() != asset.lower() or not theirs or same_formula(theirs, sql):
            continue
        # the same calculation over the same column: only the rows that count can differ
        column = bool(read) and read == {(p.kind, p.column) for p in parts(theirs) if p.column}
        column = column and kind_of(str(k["name"]), theirs) == kind_of(name, sql)
        if not column and same_as_official(name, asset, [k], sql) is None:
            continue
        said = _STATE.get(str(k.get("status")), "")
        return k, (
            f"“{k['name']}”{said} is about nearly the same thing and counts differently, so the two show different "
            f"numbers. That one: {formula_words(theirs, names)}. This one: {formula_words(sql, names)}. Gaia "
            "recommends keeping one of them, or giving this one a name that says how it differs."
        )
    return None
