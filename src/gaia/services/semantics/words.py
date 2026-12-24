"""A KPI version in words: "Amount less Refund Amount, by Order Date, where Status is A".

What can't be said plainly keeps its SQL, with the columns' business names in it: a wrong sentence would be worse
than a formula. Column names are whatever the customer's are, spaces and symbols included."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import sqlglot
from sqlglot import exp

_AGG: dict[type[exp.Expression], str] = {
    exp.Sum: "Total",
    exp.Avg: "Average",
    exp.Min: "Lowest",
    exp.Max: "Highest",
    exp.Median: "Middle value of",
}
_COMPARE: dict[type[exp.Expression], str] = {
    exp.EQ: "is",
    exp.NEQ: "is not",
    exp.GT: "is more than",
    exp.GTE: "is at least",
    exp.LT: "is less than",
    exp.LTE: "is at most",
}


class _NoWords(Exception):
    pass


def _parse(sql: str) -> Any:
    try:
        return sqlglot.parse_one(sql, dialect="databricks")
    except Exception:
        return None


def with_names(sql: str, names: Mapping[str, str]) -> str:
    """The SQL itself, with each column by its business name."""
    tree = _parse(sql)
    if tree is None:
        return re.sub(r"\s+", " ", sql).strip()
    tree = exp.Paren(this=tree)  # so a formula that is only a column can be replaced too
    for c in list(tree.find_all(exp.Column)):
        if said := names.get(c.name.lower()):
            c.replace(exp.Var(this=said))
    return str(tree.this.sql(dialect="databricks"))


def _value(n: Any, names: Mapping[str, str]) -> str:
    if isinstance(n, exp.Paren):
        return _value(n.this, names)
    if isinstance(n, exp.Column):
        return names.get(n.name.lower()) or str(n.name)
    if isinstance(n, exp.Literal):
        return str(n.this)
    if isinstance(n, exp.Neg) and isinstance(n.this, exp.Literal):
        return f"-{n.this.this}"
    if isinstance(n, exp.Boolean):
        return "true" if n.this else "false"
    if isinstance(n, exp.Coalesce):  # an empty value counted as something: said by its column
        return _value(n.this, names)
    raise _NoWords


def _condition(n: Any, names: Mapping[str, str]) -> str:
    if isinstance(n, exp.Paren):
        return _condition(n.this, names)
    if isinstance(n, exp.And | exp.Or):
        # "a and b or c" can be read two ways, so a mix stays SQL
        for side in (n.this, n.expression):
            inner = side.unnest()
            if isinstance(inner, exp.And | exp.Or) and type(inner) is not type(n):
                raise _NoWords
        word = "and" if isinstance(n, exp.And) else "or"
        return f"{_condition(n.this, names)} {word} {_condition(n.expression, names)}"
    if isinstance(n, exp.Is) and isinstance(n.expression, exp.Null):
        return f"{_value(n.this, names)} is empty"
    if isinstance(n, exp.In) and n.args.get("expressions"):
        vals = [_value(x, names) for x in n.args["expressions"]]
        listed = vals[0] if len(vals) == 1 else f"{', '.join(vals[:-1])} or {vals[-1]}"
        return f"{_value(n.this, names)} is {listed}"
    if isinstance(n, exp.Between):
        low, high = _value(n.args["low"], names), _value(n.args["high"], names)
        return f"{_value(n.this, names)} is between {low} and {high}"
    if isinstance(n, exp.Not):
        inner = n.this.unnest()
        if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
            return f"{_value(inner.this, names)} is not empty"
        if isinstance(inner, exp.In) and inner.args.get("expressions"):
            vals = [_value(x, names) for x in inner.args["expressions"]]
            listed = vals[0] if len(vals) == 1 else f"{', '.join(vals[:-1])} or {vals[-1]}"
            return f"{_value(inner.this, names)} is not {listed}"
        raise _NoWords
    if (compared := _COMPARE.get(type(n))) is not None:
        return f"{_value(n.this, names)} {compared} {_value(n.expression, names)}"
    raise _NoWords


def _lower_first(s: str) -> str:
    return s[:1].lower() + s[1:]


def _signed(n: Any, minus: bool = False) -> tuple[list[Any], list[Any]]:
    """What a sum adds and what it takes off: ``a - (b + c)`` adds a, and takes off b and c."""
    n = n.unnest()
    if isinstance(n, exp.Add | exp.Sub):
        plus, less = _signed(n.this, minus)
        more, fewer = _signed(n.expression, minus != isinstance(n, exp.Sub))
        return plus + more, less + fewer
    return ([], [n]) if minus else ([n], [])


def _sum_words(plus: list[Any], less: list[Any], names: Mapping[str, str]) -> str:
    if not plus:
        raise _NoWords
    added, off = [_value(x, names) for x in plus], [_value(x, names) for x in less]
    out = " plus ".join(added)
    if off:
        out += " less " + (off[0] if len(off) == 1 else f"{', '.join(off[:-1])} and {off[-1]}")
    return out if off else f"Total {out}"


def _over(n: Any, names: Mapping[str, str]) -> str:
    """The first half of a division or a product: a comma ends a sum of several columns."""
    said = _one(n, names)
    return f"{said}," if re.search(r" (less|plus) ", said) else said


def _one(n: Any, names: Mapping[str, str]) -> str:
    """One side of a calculation. A calculation inside it would read two ways without its brackets: stays SQL."""
    if isinstance(n.unnest(), exp.Sub | exp.Add | exp.Div | exp.Mul):
        raise _NoWords
    return _formula(n, names)


def _formula(n: Any, names: Mapping[str, str]) -> str:
    if isinstance(n, exp.Paren):
        return _formula(n.this, names)
    if isinstance(n, exp.Filter):
        return f"{_formula(n.this, names)} where {_condition(n.expression.this, names)}"
    if isinstance(n, exp.Count):
        what = n.this
        if isinstance(what, exp.Distinct) and len(what.expressions) == 1:
            return f"Number of different {_value(what.expressions[0], names)}"
        if isinstance(what, exp.Star | exp.Literal):
            return "Number of rows"
        return f"Number of rows with {_value(what, names)}"
    if isinstance(n, exp.CountIf):
        return f"Number of rows where {_condition(n.this, names)}"
    if (how := _AGG.get(type(n))) is not None:
        inner = n.this.unnest()
        if isinstance(inner, exp.Sub | exp.Add) and isinstance(n, exp.Sum):
            return _sum_words(*_signed(inner), names)
        if isinstance(inner, exp.Mul):
            return f"{how} of {_value(inner.this, names)} times {_value(inner.expression, names)}"
        return f"{how} {_value(inner, names)}"
    if isinstance(n, exp.Sub):
        return f"{_formula(n.this, names)} less {_lower_first(_one(n.expression, names))}"
    if isinstance(n, exp.Mul | exp.Div) and isinstance(n.expression.unnest(), exp.Literal):
        by = "times" if isinstance(n, exp.Mul) else "divided by"
        return f"{_over(n.this, names)} {by} {n.expression.unnest().this}"
    if isinstance(n, exp.Div):
        below = n.expression.unnest()
        if isinstance(below, exp.Nullif):
            below = below.this
        return f"{_over(n.this, names)} divided by {_lower_first(_one(below, names))}"
    raise _NoWords


def formula_words(sql: str, names: Mapping[str, str]) -> str:
    tree = _parse(sql)
    try:
        return _formula(tree, names)
    except _NoWords:
        return with_names(sql, names)


def condition_words(sql: str, names: Mapping[str, str]) -> str:
    tree = _parse(sql)
    try:
        return _condition(tree, names)
    except _NoWords:
        return with_names(sql, names)


def version_words(v: Mapping[str, Any], names: Mapping[str, str]) -> str:
    """``names``: column in lower case -> its business name."""
    out = formula_words(str(v.get("expression") or ""), names)
    if t := v.get("time_column"):
        out += f", by {names.get(str(t).lower()) or t}"
    if filters := list(v.get("filters") or []):
        out += ", where " + " and ".join(condition_words(str(f), names) for f in filters)
    return out


def is_plain(v: Mapping[str, Any]) -> bool:
    """Whether the whole version is said in words, so its SQL adds something beside them."""
    try:
        _formula(_parse(str(v.get("expression") or "")), {})
        for f in v.get("filters") or []:
            _condition(_parse(str(f)), {})
    except _NoWords:
        return False
    return True
