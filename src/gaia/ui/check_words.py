"""What a pipeline's check asks of a row, in words: "open_date is empty or not after today". The SQL that runs is
wrapped so that a comparison with an empty value never fails a row, and that wrapper says nothing to a person.
Only what is shown changes here. SQL these words don't cover is shown as it is, without the wrapper."""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

ONE_ROW = "rows_per_key = 1"  # what a key check table asks (services/pipelines/draft.py)
MOST = 6  # allowed values named before "and 12 more"
Said = tuple[str, str]  # what it is about, and what is true of it


class _NoWords(Exception):
    pass


def said(sql: str) -> str:
    """The condition a row passes, in words, or its SQL without the wrapper."""
    if sql.strip() == ONE_ROW:
        return "each key is there once"
    try:
        tree = sqlglot.parse_one(sql, read="databricks")
    except SqlglotError:
        return sql
    try:
        return _line(*_flat(tree, True))
    except _NoWords:
        return _inner(tree, sql)


def _inner(tree: exp.Expr, sql: str) -> str:
    node, holds = _bare(tree, True)
    text = node.sql(dialect="databricks")
    return sql if node is tree else text if holds else f"not ({text})"


def _bare(node: exp.Expr, holds: bool) -> tuple[exp.Expr, bool]:
    """Without brackets, NOT and ``COALESCE(…, FALSE)`` around it, and whether it has to hold or not to."""
    while True:
        if isinstance(node, exp.Paren):
            node = node.this
        elif isinstance(node, exp.Not):
            node, holds = node.this, not holds
        elif isinstance(node, exp.Coalesce) and [x.sql().upper() for x in node.expressions] == ["FALSE"]:
            node = node.this
        else:
            return node, holds


def _flat(tree: exp.Expr, holds: bool) -> tuple[str, list[Said | str]]:
    """The word between the parts, and the parts. "Not (a and b)" is "not a, or not b"."""
    node, holds = _bare(tree, holds)
    if not isinstance(node, exp.And | exp.Or):
        return "", [_one(node, holds)]
    word = "and" if isinstance(node, exp.And) is holds else "or"
    parts: list[Said | str] = []
    for side in (node.left, node.right):
        inner, more = _flat(side, holds)
        parts += more if inner in ("", word) else [f"({_line(inner, more)})"]
    return word, parts


def _line(word: str, parts: list[Said | str]) -> str:
    out, last, was = [], "", ""
    for p in dict.fromkeys(parts):
        if isinstance(p, str):
            out.append(p)
            last = ""
            continue
        about, what = p
        if about != last:
            out.append(f"{about} {what}")
        else:  # "x is empty or not after today"
            out.append(what.removeprefix("is ") if was.startswith("is ") else what)
        last, was = about, what
    return f" {word} ".join(out)


COMPARED: dict[type[exp.Expr], str] = {
    exp.GT: ">",
    exp.GTE: ">=",
    exp.LT: "<",
    exp.LTE: "<=",
    exp.EQ: "=",
    exp.NEQ: "<>",
}
NUMBER = {">": "more than", ">=": "at least", "<": "less than", "<=": "at most", "=": "", "<>": "not"}
DAY = {">": "after", ">=": "on or after", "<": "before", "<=": "on or before", "=": "", "<>": "not"}


def _one(node: exp.Expr, holds: bool) -> Said:
    no = "" if holds else "not "
    if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        return _name(node.this), "is empty" if holds else "is filled in"
    if isinstance(node, exp.In) and node.expressions and not node.args.get("query"):
        values = [_value(x)[0] for x in node.expressions]
        more = f" and {len(values) - MOST} more" if len(values) > MOST else ""
        return _name(node.this), f"is {no}one of {', '.join(values[:MOST])}{more}"
    if isinstance(node, exp.RegexpLike):
        return _name(
            node.this
        ), f"{'matches' if holds else 'does not match'} the pattern {_text(node.expression)}"
    if (op := COMPARED.get(type(node))) is None:
        raise _NoWords
    if op == "<>" and not holds:
        op, no, holds = "=", "", True
    left, right = node.this, node.expression
    if op == "=" and isinstance(left, exp.Trim) and right.is_string and not right.name:
        return _name(left.this), f"is {no}blank"
    if isinstance(left, exp.Length) and right.is_number:
        return _name(left.this), f"is {no}{NUMBER[op]} {right.name} characters long".replace("  ", " ")
    if isinstance(_plain(right), exp.Column):
        return _name(left), f"{op} {_name(right)}" if holds else f"is not {op} {_name(right)}"
    value, day = _value(right)
    return _name(left), " ".join(f"is {no}{(DAY if day else NUMBER)[op]} {value}".split())


def _plain(node: exp.Expr) -> exp.Expr:
    while isinstance(node, exp.Paren | exp.Cast | exp.TryCast):
        node = node.this
    return node


def _name(node: exp.Expr) -> str:
    node = _plain(node)
    if not isinstance(node, exp.Column):
        raise _NoWords
    return ".".join(p.name for p in node.parts)


def _text(node: exp.Expr) -> str:
    if not (isinstance(node, exp.Literal) and node.is_string):
        raise _NoWords
    return str(node.this)


def _value(node: exp.Expr) -> tuple[str, bool]:
    """A value as it reads, and whether it is a day or a time."""
    if isinstance(node, exp.CurrentDate):
        return "today", True
    if isinstance(node, exp.CurrentTimestamp):
        return "now", True
    of = _plain(node)
    if isinstance(of, exp.Neg) and isinstance(of.this, exp.Literal):
        return f"-{of.this.this}", False
    if isinstance(of, exp.Literal):
        return str(of.this) or "(blank)", isinstance(node, exp.Cast) and node.to.is_type(
            *exp.DataType.TEMPORAL_TYPES
        )
    raise _NoWords
