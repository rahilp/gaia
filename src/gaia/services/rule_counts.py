"""How many rows a business rule matches today, counted before anyone approves it.

SQL that reads well can still match nothing: ``refund = 0`` is never true in a column that is blank wherever nothing
was refunded, because a blank isn't 0. Only counts leave the table, never a value."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.business_rules import expand
from gaia.domain.nested import parts_of
from gaia.domain.scrub import scrub_error
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

SAYS_WHICH_ROWS = ("classification", "filter", "validation")
_IS_ZERO = re.compile(r"(?<![(\w])\{(\w+)\}\s*=\s*0(?:\.0+)?(?![\w.])")
BLANK_AS_ZERO = (
    "{column} is blank in {blank:,} of {rows:,} rows and never 0, so the SQL counts a blank as 0. "
    "Without that the rule would match no row"
)


@dataclass
class Counted:
    rows: int = 0
    matching: int = 0
    never: list[str] = field(default_factory=list)  # why no row matches, a sentence each
    blank_not_zero: dict[str, tuple[str, int]] = field(
        default_factory=dict
    )  # input -> (its column, blank rows)
    table: str = ""
    problem: str = ""  # why Gaia couldn't count


def _condition(tree: exp.Expr) -> bool:
    node = tree.unnest()
    return isinstance(node, exp.Connector | exp.Predicate | exp.Not | exp.Boolean)


class CantCount(ValueError):
    """Why Gaia can't try the rule by itself, in words."""


@dataclass
class _Bound:
    table: str
    whole: exp.Expr
    parts: list[exp.Expr]
    refs: dict[str, list[str]]  # input -> the parts of its column's full name
    cols: dict[str, str]  # input -> its column, quoted

    def sql(self, node: exp.Expr) -> str:
        text = node.sql(dialect="databricks")
        for n in sorted(self.cols, key=len, reverse=True):
            text = re.sub(rf"\bgaia_in_{re.escape(n)}\b", self.cols[n].replace("\\", r"\\"), text)
        return sqlsafe.checked_expression(text)


def _bind(row: Row) -> _Bound | None:
    """The rule's condition with its columns filled in. None when the rule doesn't say which rows count (a formula, a
    list of codes, which system wins)."""
    sql = str(row.get("expression_sql") or "").strip()
    if not sql or row.get("rule_type") not in SAYS_WHICH_ROWS:
        return None
    inputs = {
        str(i["name"]): str(i.get("column") or "") for i in items.loads(row.get("inputs_json"), []) or []
    }
    refs = {n: list(parts_of(c)) for n, c in inputs.items() if "{" + n + "}" in sql}
    if any(len(p) < 4 for p in refs.values()):
        raise CantCount("Gaia can't count its rows yet, because an input has no column.")
    tables = {".".join(p[:3]) for p in refs.values()}
    if len(tables) != 1:
        if tables:
            raise CantCount("Gaia can't count its rows, because it reads more than one table.")
        return None
    # one name per input, so the parts of the condition can be told apart; the columns go in at the end
    tree = sqlglot.parse_one(expand(sql, {n: f"gaia_in_{n}" for n in refs}), read="databricks")
    if not _condition(tree):
        return None
    both = tree.unnest()
    parts = list(both.flatten()) if isinstance(both, exp.And) else [both]
    cols = {n: ".".join("`" + x.replace("`", "``") + "`" for x in p[3:]) for n, p in refs.items()}
    return _Bound(next(iter(tables)), both, parts, refs, cols)


COULDNT_RUN = "Gaia couldn't run this SQL on the table, so check it before you approve."


def left_out(g: Gaia, row: Row) -> tuple[str, str] | None:
    """(the table, the query for its rows that the rule doesn't count). A condition that is blank for a row doesn't
    count it either. None as for ``count``."""
    try:
        b = _bind(row)
        if b is None:
            return None
        cond = b.sql(b.whole)
    except CantCount:
        raise
    except Exception as e:
        raise CantCount(COULDNT_RUN) from e
    table = g.engine.table_name(AssetRef.parse(b.table))
    return b.table, f"SELECT * FROM {table} WHERE NOT COALESCE(({cond}), FALSE)"


def count(g: Gaia, row: Row) -> Counted | None:
    """None when the rule doesn't say which rows count (a formula, a list of codes, which system wins)."""
    table = ""
    try:
        b = _bind(row)
        if b is None:
            return None
        table, both, parts, refs, cols, bound = b.table, b.whole, b.parts, b.refs, b.cols, b.sql
        wanted = [
            "COUNT(*) AS n",
            f"SUM(CASE WHEN {bound(both)} THEN 1 ELSE 0 END) AS m",
            *(f"SUM(CASE WHEN {bound(p)} THEN 1 ELSE 0 END) AS p{i}" for i, p in enumerate(parts)),
            *(f"SUM(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END) AS b{i}" for i, c in enumerate(cols.values())),
        ]
        got = g.engine.sql(f"SELECT {', '.join(wanted)} FROM {g.engine.table_name(AssetRef.parse(table))}")[0]
    except CantCount as e:
        return Counted(problem=str(e))
    except Exception as e:
        log.info("rows of rule %s not counted: %s", row.get("rule_id"), scrub_error(e))
        return Counted(table=table, problem=COULDNT_RUN)
    out = Counted(rows=int(got["n"] or 0), matching=int(got["m"] or 0), table=table)
    if not out.rows or out.matching:
        return out
    blank = {n: int(got[f"b{i}"] or 0) for i, n in enumerate(cols)}
    for i, part in enumerate(parts):
        if int(got[f"p{i}"] or 0):
            continue
        said = re.sub(r"\((gaia_in_\w+)\)", r"\1", str(part.sql(dialect="databricks")))
        names = [n for n in cols if re.search(rf"\bgaia_in_{re.escape(n)}\b", said)]
        for n in names:
            said = re.sub(rf"\bgaia_in_{re.escape(n)}\b", ".".join(refs[n][3:]), said)
        node = part.unnest()
        zero = isinstance(node, exp.EQ) and any(
            isinstance(x.unnest(), exp.Literal) and not x.unnest().is_string and float(x.unnest().this) == 0
            for x in (node.left, node.right)
        )
        if zero and len(names) == 1 and blank[names[0]]:
            col = ".".join(refs[names[0]][3:])
            out.blank_not_zero[names[0]] = (col, blank[names[0]])
            out.never.append(
                f"{col} is never 0. It is blank in {blank[names[0]]:,} of {out.rows:,} rows, and a blank isn't 0."
            )
        else:
            out.never.append(f"{said} is true for none of the {out.rows:,} rows.")
    if not out.never:
        out.never.append("Each part of it is true for some rows, but never for the same row.")
    return out


def blanks_as_zero(g: Gaia, row: Row) -> tuple[str, list[str]] | None:
    """(the SQL with blanks counted as 0, why) for a condition that can never be true because a column is blank
    where the words say 0. None when that isn't what is wrong, or doesn't help."""
    got = count(g, row)
    if got is None or not got.blank_not_zero:
        return None
    sql = _IS_ZERO.sub(
        lambda m: f"COALESCE({{{m[1]}}}, 0) = 0" if m[1] in got.blank_not_zero else m[0],
        str(row["expression_sql"]),
    )
    if sql == row["expression_sql"]:
        return None
    again = count(g, {**row, "expression_sql": sql})
    if again is None or not again.matching:
        return None
    return sql, [
        BLANK_AS_ZERO.format(column=c, blank=n, rows=got.rows) for c, n in got.blank_not_zero.values()
    ]
