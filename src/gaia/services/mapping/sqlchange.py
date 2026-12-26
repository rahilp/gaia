"""What differs between two versions of the SQL that fills a table, in words: which columns are filled in another
way, which rows are kept, which tables are read. A person approves a change to the data, so the change is said and
not only shown as code. Quoted values never get into the words: everyone may read them (D-125)."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from gaia.domain.scrub import redact_code_literals

INNER = "_gaia_"  # columns Gaia adds for itself
LONG = 160
_PLACE = re.compile(r"\{\{\s*(?:\w+:)?([^}]+?)\s*\}\}")
_VALUE = "'<value>'"
_LIST = re.compile(rf"\b(NOT )?(\S+) IN \(({_VALUE}(?:, {_VALUE})*)\)")
HIDDEN = "(a value the code shows)"
OTHERWISE = "the code that loads it changed in another way"


def _said(node: exp.Expr) -> str:
    text = " ".join(redact_code_literals(node.sql(dialect="databricks", comments=False)).split())
    text = _LIST.sub(_one_of, text.replace("`", "")).replace(_VALUE, HIDDEN)
    text = text.replace(f" = {HIDDEN}", f" is {HIDDEN}").replace(f" <> {HIDDEN}", f" isn't {HIDDEN}")
    return text if len(text) <= LONG else text[: LONG - 1].rstrip() + "…"


def _one_of(m: re.Match[str]) -> str:
    n = m[3].count(_VALUE)
    how = "none of" if m[1] else "one of"
    return (
        f"{m[2]} is {how} {n} values the code shows"
        if n > 1
        else f"{m[2]} is {'not ' if m[1] else ''}{HIDDEN}"
    )


def _from(node: exp.Expr) -> str:
    return f"a copy of {_said(node)}" if isinstance(node, exp.Column) else _said(node)


class _Parts:
    """One SELECT that fills a table: the expression of each column, the conditions, the tables, the grouping."""

    def __init__(self, sql: str) -> None:
        tree = sqlglot.parse_one(
            _PLACE.sub(lambda m: "`" + m[1].replace("`", "") + "`", sql), read="databricks"
        )
        self.whole = tree.sql(dialect="databricks", comments=False)
        self.columns: dict[tuple[int, str], exp.Expr] = {}
        self.where: dict[str, str] = {}
        self.tables: dict[str, str] = {}
        self.group: list[str] = []
        ctes = [c for c in tree.find_all(exp.CTE) if c.alias == "src"]
        root = ctes[0].this if ctes else tree
        # a union fills the table from several places, each with its own columns
        for i, s in enumerate(x for x in root.find_all(exp.Select) if _filling(x, root)):
            for p in s.expressions:
                if p.alias_or_name and not p.alias_or_name.startswith(INNER) and not p.is_star:
                    self.columns[(i, p.alias_or_name)] = p.this if isinstance(p, exp.Alias) else p
            if w := s.args.get("where"):
                for c in w.this.flatten() if isinstance(w.this, exp.And) else [w.this]:
                    self.where[c.sql(dialect="databricks", comments=False)] = _said(c)
            source = s.args.get("from_") or s.args.get("from")
            for t in [*([source] if source else []), *(s.args.get("joins") or [])]:
                self.tables[_table(t.this)] = t.sql(dialect="databricks", comments=False)
            if g := s.args.get("group"):
                self.group.append(g.sql(dialect="databricks", comments=False))


def _filling(s: exp.Expr, root: exp.Expr) -> bool:
    """The SELECT itself or a side of its union, not one inside an expression or a joined table."""
    at: exp.Expr | None = s
    while at is not None and at is not root:
        at = at.parent
        if at is not root and not isinstance(at, exp.SetOperation | exp.Paren | exp.Subquery):
            return False
        if isinstance(at, exp.Select):
            return False
    return at is root


def _table(node: exp.Expr) -> str:
    if isinstance(node, exp.Table):
        return ".".join(p.name for p in node.parts[-2:])
    return node.alias_or_name or "a query"


def in_words(old: str | None, new: str | None) -> list[str]:
    """What changed between the two, each a sentence part. Empty when they do the same."""
    if (old or "") == (new or ""):
        return []
    try:
        a, b = _Parts(old or ""), _Parts(new or "")
    except (SqlglotError, AttributeError):  # SQL the reader doesn't know
        return [OTHERWISE]
    if a.whole == b.whole:
        return []
    out = []
    for key in b.columns:
        if key not in a.columns:
            continue  # a new column is said where the columns are compared
        was, now = a.columns[key], b.columns[key]
        if was.sql(comments=False) == now.sql(comments=False):
            continue
        x, y = _from(was), _from(now)
        out.append(
            f"{key[1]} is filled in another way: it was {x}, and is now {y}"
            if x != y
            else f"a value in the formula of {key[1]} changed"
        )
    gone = [t for k, t in a.where.items() if k not in b.where]
    more = [t for k, t in b.where.items() if k not in a.where]
    if gone and gone == more:
        out.append("a value in what decides which rows are kept changed")
    else:
        out += [f"it now only keeps rows where {t}" for t in more]
        out += [f"it no longer only keeps rows where {t}" for t in gone]
    out += [f"it now also reads {t}" for t in b.tables if t not in a.tables]
    out += [f"it no longer reads {t}" for t in a.tables if t not in b.tables]
    out += [f"{t} is joined in another way" for t in b.tables if t in a.tables and a.tables[t] != b.tables[t]]
    if a.group != b.group:
        out.append("source rows are put together into one row in another way")
    names = {k[1] for k in a.columns} ^ {k[1] for k in b.columns}
    return out or ([] if names else [OTHERWISE])


def refilled(old: str | None, new: str | None) -> list[str]:
    """The columns that are filled in another way than before."""
    try:
        a, b = _Parts(old or "").columns, _Parts(new or "").columns
    except (SqlglotError, AttributeError):
        return []
    return list(
        dict.fromkeys(k[1] for k in b if k in a and a[k].sql(comments=False) != b[k].sql(comments=False))
    )


def columns(old: str | None, new: str | None) -> list[str]:
    """The columns that came and went."""
    try:
        a, b = ({k[1]: None for k in _Parts(x or "").columns} for x in (old, new))
    except (SqlglotError, AttributeError):
        return []
    return [*(f"new column {c}" for c in b if c not in a), *(f"column {c} is gone" for c in a if c not in b)]
