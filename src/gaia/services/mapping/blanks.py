"""A blank number inside a sum (D-229).

``a + b - c`` is blank in every row without a ``c``, because SQL makes the whole sum blank. Whether that blank means
0 depends on the data: a discount that isn't there is 0, a meter reading that isn't there is not. So Gaia never
decides it. It asks, and shows the SQL that counts the blanks as 0.
"""

from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp

from gaia.services.mapping.candidates import SourceColumn, family

ANCHOR = 0.05  # the amount the row is about may be blank in this share of the rows, not more
NUMBERS = ("integer", "number")


def _terms(n: Any) -> list[Any]:
    """The parts a sum adds and takes away."""
    if isinstance(n, exp.Add | exp.Sub):
        return [*_terms(n.this), *_terms(n.expression)]
    if isinstance(n, exp.Paren) and isinstance(n.this, exp.Add | exp.Sub):
        return _terms(n.this)
    return [n]


def _column(n: Any) -> Any:
    """The column a part copies, through brackets, a minus sign or a change of type."""
    while isinstance(n, exp.Paren | exp.Neg | exp.Cast):
        n = n.this
    return n if isinstance(n, exp.Column) else None


def _inside(n: Any) -> bool:
    p = n.parent
    while isinstance(p, exp.Paren):
        p = p.parent
    return isinstance(p, exp.Add | exp.Sub)


def fill(expr: str, sources: list[SourceColumn]) -> tuple[str, list[str]] | None:
    """``expr`` with the often blank amounts of its sums counted as 0, and their column names. None when no
    amount needs it, or when nothing says which amount the row is about."""
    share = {
        s.alias_ref.lower(): float(s.profile.null_pct)
        for s in sources
        if s.profile is not None and family(s.data_type) in NUMBERS
    }
    try:
        tree: Any = exp.Paren(this=sqlglot.parse_one(expr, read="spark"))
    except sqlglot.errors.SqlglotError:
        return None
    names: list[str] = []
    for top in [n for n in tree.find_all(exp.Add, exp.Sub) if not _inside(n)]:
        cols = [_column(t) for t in _terms(top)]
        if any(c is None and list(t.find_all(exp.Column)) for c, t in zip(cols, _terms(top), strict=True)):
            continue  # a part that is worked out: what a blank means there isn't Gaia's to say
        known = {id(c): share.get(".".join(p.name for p in c.parts).lower()) for c in cols if c is not None}
        if len(known) < 2 or None in known.values():
            continue
        least = min(float(v or 0) for v in known.values())
        if least > ANCHOR:
            continue
        for c in cols:
            if c is None or float(known[id(c)] or 0) <= least:
                continue
            names.append(c.name)
            c.replace(exp.Coalesce(this=c.copy(), expressions=[exp.Literal.number(0)]))
    return (tree.this.sql(dialect="spark"), list(dict.fromkeys(names))) if names else None


def asks(target: str, expr: str, names: list[str]) -> str:
    """The question for the owner, with the SQL to use when the answer is yes."""
    which = " or ".join(names)
    return (
        f"{target} is empty in every row where {which} is blank. Does a blank {which} mean 0? "
        f"If so, change the SQL to: {expr}"
    )
