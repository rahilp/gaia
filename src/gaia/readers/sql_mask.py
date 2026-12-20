"""Literal values out of query-history SQL (D-120).

Analyst SQL quotes the values people filter on (``WHERE MBR_ID = 'M000123'``). Before a statement is stored,
shown or sent to a model, literals compared with a sensitive column, literals that look identifying (emails,
SSNs, phone numbers, IPs, URLs) and long numbers become placeholders. Code and date literals on other columns
stay: they are the business logic a KPI or rule is drafted from. Statements with nothing to mask are kept as
written.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.domain.sensitivity import is_sensitive_value, name_category

MASKED = "'<masked>'"
DATE = "'<date>'"
_DML = (exp.Insert, exp.Merge, exp.Update)
_STOP = (exp.Select, exp.Subquery, exp.Values, *_DML)
_DATE_SHAPE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_FALLBACK_STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'")
_FALLBACK_NUMBER = re.compile(r"(?<![\w.])\d{6,}(?![\w.])")
_SHORT_CODE = 3


def _regex_mask(sql: str) -> str:
    def s(m: re.Match[str]) -> str:
        return m.group(0) if len(m.group(0)) - 2 <= _SHORT_CODE else MASKED

    return _FALLBACK_NUMBER.sub(MASKED, _FALLBACK_STRING.sub(s, sql))


def _context_columns(node: exp.Expression) -> list[str] | None:
    """Columns of the nearest enclosing expression that has any: the comparison, function (CONTAINS,
    RLIKE, ARRAY_CONTAINS ...) or SET item the literal belongs to. None when there is none."""
    p = node.parent
    while p is not None and not isinstance(p, _STOP):
        cols = [c.name for c in p.find_all(exp.Column)]
        if cols:
            return cols
        p = p.parent
    return None


def _aliases(tree: Any) -> dict[str, set[str]]:
    """alias (CTE/subquery projection) -> source column names, so ``WHERE f = 'John'`` over
    ``SELECT fst_nm AS f`` is judged on fst_nm."""
    out: dict[str, set[str]] = {}
    for a in tree.find_all(exp.Alias):
        cols = {c.name for c in a.this.find_all(exp.Column)}
        if cols and a.alias:
            out.setdefault(a.alias.lower(), set()).update(cols)
    return out


def _in_dml(node: exp.Expression) -> bool:
    return any(isinstance(p, _DML) for p in _ancestors(node))


def _ancestors(node: Any) -> list[Any]:
    out = []
    p = node.parent
    while p is not None:
        out.append(p)
        p = p.parent
    return out


def mask_sql_literals(sql: str, sensitive: Callable[[str], bool] | None = None) -> str:
    """``sensitive``: column name -> sensitive (tags, meanings); the name patterns always apply.

    Fails closed: a literal with no column to judge it by is masked unless it is a short code, a date or a
    small number; every value an INSERT/MERGE/UPDATE writes without a column beside it is masked."""

    def is_sensitive(name: str) -> bool:
        if name_category(name):
            return True
        try:
            return bool(sensitive and sensitive(name))
        except Exception:
            return True

    if not sql or not sql.strip():
        return sql
    try:
        trees = sqlglot.parse(sql, dialect="databricks")
    except Exception:
        return _regex_mask(sql)
    if not trees or any(t is None or isinstance(t, exp.Command) for t in trees):
        return _regex_mask(sql)
    changed = False
    for tree in trees:
        assert tree is not None
        aliases = _aliases(tree)

        def sens(
            name: str, aliases: dict[str, set[str]] = aliases, seen: frozenset[str] = frozenset()
        ) -> bool:
            if is_sensitive(name):
                return True
            k = name.lower()
            if k in seen:
                return False
            return any(sens(c, aliases, seen | {k}) for c in aliases.get(k, ()) if c.lower() != k)

        for lit in list(tree.find_all(exp.Literal)):
            text = str(lit.this)
            is_date = lit.is_string and bool(_DATE_SHAPE.match(text))
            cols = _context_columns(lit)
            if cols is not None and any(sens(c) for c in cols):
                new = DATE if is_date else MASKED
            elif is_sensitive_value(text) or (not lit.is_string and sum(ch.isdigit() for ch in text) >= 9):
                new = MASKED
            elif cols is None and _in_dml(lit):
                new = DATE if is_date else MASKED
            elif cols is None and lit.is_string and not is_date and len(text) > _SHORT_CODE:
                new = MASKED
            else:
                continue
            lit.replace(exp.Literal.string(new.strip("'")))
            changed = True
    if not changed:
        return sql
    try:
        return ";\n".join(t.sql(dialect="databricks") for t in trees if t is not None)
    except Exception:
        return _regex_mask(sql)
