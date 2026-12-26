"""What a table's KPIs come to on today's data, and whether exact copies of rows count twice in them.

A row loaded twice is added up twice, and nothing in the number shows it. So the numbers are worked out a second
time over one of each row when the table has copies. The table is read once for all of its KPIs together. Nothing
is stored."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.scrub import scrub_error
from gaia.services import sqlsafe
from gaia.services.container import Gaia
from gaia.services.mapping import copies
from gaia.services.quality.correct_sql import comparable
from gaia.services.semantics.sql import formula_error, read_from

log = logging.getLogger(__name__)
PERCENT = "%"
_SHARE = frozenset({"rate", "share", "percent", "percentage", "ratio"})


def _safe(sql: str) -> str:
    tree = sqlsafe.parse_one(sql)
    sqlsafe.check_expression(tree)
    return sqlsafe.render(tree)


def _values(g: Gaia, table: str, formulas: Mapping[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """(formula's key -> its value, key -> why there is none). One statement; one that breaks it is found alone."""
    if not formulas:
        return {}, {}
    ids = list(formulas)
    cols = ", ".join(f"{formulas[k]} AS v{i}" for i, k in enumerate(ids))
    try:
        got = g.engine.sql(f"SELECT {cols} FROM {table} AS source")[0]
        return {k: got[f"v{i}"] for i, k in enumerate(ids)}, {}
    except Exception as e:
        if len(ids) == 1:
            return {}, {ids[0]: scrub_error(formula_error(e), 200)}
    out: dict[str, Any] = {}
    why: dict[str, str] = {}
    for k in ids:
        one, failed = _values(g, table, {k: formulas[k]})
        out |= one
        why |= failed
    return out, why


def numbers(g: Gaia, asset: str, formulas: Mapping[str, str]) -> dict[str, Any]:
    """``values`` and ``without`` (over one of each row; empty when there are no copies) by the keys of
    ``formulas``, ``why`` for the ones that don't run, and ``rows`` and ``copies`` of the table the KPIs read."""
    why: dict[str, str] = {}
    safe: dict[str, str] = {}
    for k, sql in formulas.items():
        try:
            safe[k] = _safe(sql)
        except sqlsafe.UnsafeSQL as e:
            why[k] = str(e)
    ref = read_from(g, asset)
    table = g.engine.table_name(ref)
    values, failed = _values(g, table, safe)
    out: dict[str, Any] = {
        "asset": asset,
        "values": values,
        "why": {**why, **failed},
        "without": {},
        "rows": None,
        "copies": 0,
    }
    try:
        if values and comparable(g.collector.describe(AssetRef.parse(asset))):
            out["rows"], out["copies"] = copies.count(g, asset, table)
        if out["copies"]:
            each = copies.one_of_each(g, asset, table)
            out["without"], _ = _values(g, each, {k: safe[k] for k in values})
    except Exception as e:  # the numbers stand; only the look for copies failed
        log.info("no look for copies in %s: %s", asset, scrub_error(e, 200))
    return out


# --- in words ---------------------------------------------------------------------------------------------------
def bare(n: Any) -> Any:
    while isinstance(n, exp.Paren | exp.Cast | exp.TryCast | exp.Round | exp.Nullif | exp.Coalesce):
        n = n.this
    return n


def one_or_nothing(n: Any) -> bool:
    """CASE WHEN … THEN 1 ELSE 0 END, the same with IF, or just 1 for each row."""
    n = bare(n)
    if isinstance(n, exp.Literal):
        return n.name in ("1", "1.0")
    if isinstance(n, exp.If):
        ends = [n.args.get("true"), n.args.get("false")]
    elif isinstance(n, exp.Case):
        ends = [*(x.args.get("true") for x in n.args.get("ifs") or []), n.args.get("default")]
    else:
        return False
    said = [bare(x) for x in ends if x is not None]
    return all(
        isinstance(x, exp.Null) or (isinstance(x, exp.Literal) and x.name in ("0", "1", "0.0", "1.0"))
        for x in said
    )


def _counts(n: Any) -> str:
    """ "rows" or "things" for a count of rows or of different values, else nothing."""
    n = bare(n)
    if isinstance(n, exp.Mul):  # 1.0 * COUNT(…), written to get a fraction
        ones = [x for x in (n.this, n.expression) if bare(x).name in ("1", "1.0")]
        n = bare(n.expression if ones and ones[0] is n.this else n.this) if ones else n
    if isinstance(n, exp.Filter):
        n = n.this
    if isinstance(n, exp.CountIf) or (isinstance(n, exp.Sum) and one_or_nothing(n.this)):
        return "rows"
    if isinstance(n, exp.Count):
        return "things" if isinstance(n.this, exp.Distinct) else "rows"
    return ""


def is_share(sql: str) -> bool:
    """Whether a formula divides a part of the rows by all of them, so its number is a percentage."""
    try:
        tree = bare(sqlglot.parse_one(sql, dialect="databricks"))
    except Exception:
        return False
    if isinstance(tree, exp.Avg):
        return one_or_nothing(tree.this)
    if not isinstance(tree, exp.Div):
        return False
    top, under = _counts(tree.this), _counts(tree.expression)
    if top == under == "things":  # members by shop isn't a share, active members of all members is
        a, b = ({c.name.lower() for c in bare(x).find_all(exp.Column)} for x in (tree.this, tree.expression))
        return bool(b) and b <= a
    return bool(top) and under == "rows"


def _number(x: Any) -> float | None:
    """A number written in a formula, however it is written: 100, 100.0, 100.00 or 1e2."""
    if not isinstance(x, exp.Literal) or x.is_string:
        return None
    try:
        return float(x.name)
    except ValueError:
        return None


def _in_percent(n: Any) -> bool:
    """Whether every value this CASE or IF gives is 0 or 100, like ``one_or_nothing`` in percent."""
    if isinstance(n, exp.Case):
        ends = [*(x.args.get("true") for x in n.args.get("ifs") or []), n.args.get("default")]
    else:
        ends = [n.args.get("true"), n.args.get("false")]
    said = [bare(x) for x in ends if x is not None]
    return all(isinstance(x, exp.Null) or _number(x) in (0, 100) for x in said)


def _scale(x: Any) -> int:
    """1 when this number multiplies the result of its formula by 100, -1 when it divides it by 100, else 0. The
    100 of "weight > 100" is only what rows are compared with."""
    much = _number(x)
    if much not in (100, 0.01):
        return 0
    n, up = x, x.parent
    while isinstance(up, exp.Paren | exp.Cast | exp.TryCast):
        n, up = up, up.parent
    by = 0
    if isinstance(up, exp.Mul) or (isinstance(up, exp.Div) and up.expression is n):
        by = 1 if isinstance(up, exp.Mul) == (much == 100) else -1
        n, up = up, up.parent
    elif isinstance(up, exp.If | exp.Case) and much == 100 and n is not up.this:
        case = up.parent if isinstance(up, exp.If) and isinstance(up.parent, exp.Case) else up
        by, n, up = int(_in_percent(case)), case, case.parent
    while up is not None:
        if isinstance(up, exp.Predicate | exp.Where):
            return 0
        if isinstance(up, exp.Div | exp.SafeDivide) and up.expression is n:
            by = -by
        n, up = up, up.parent
    return by


def _times_hundred(tree: Any) -> bool:
    return sum(_scale(x) for x in tree.find_all(exp.Literal)) > 0


def in_percent(sql: str) -> bool:
    """Whether a formula multiplies by 100 itself, so that its 0.4 is 0.4%."""
    try:
        return _times_hundred(sqlglot.parse_one(sql, dialect="databricks"))
    except Exception:
        return False


def is_fraction(sql: str) -> bool:
    """Whether a formula divides a part by its whole and doesn't multiply by 100 itself, so that 0.12 is 12%. An
    average of percentages (a sum over a count, or weighted by what it is divided by) is in percent already."""
    try:
        tree = bare(sqlglot.parse_one(sql, dialect="databricks"))
    except Exception:
        return False
    hundred = _times_hundred(tree)
    if is_share(sql):
        return True
    if isinstance(tree, exp.Add | exp.Sub):  # 1 - cost / sales
        ends = [bare(tree.this), bare(tree.expression)]
        tree = next((x for x in ends if isinstance(x, exp.Div)), tree)
        if not any(isinstance(x, exp.Literal) and x.name in ("1", "1.0") for x in ends):
            return False
    if not isinstance(tree, exp.Div) or hundred:
        return False
    if _counts(tree.expression) == "rows" and not _counts(tree.this):
        return False
    under = {c.name.lower() for c in tree.expression.find_all(exp.Column)}
    return not any(
        under & {c.name.lower() for c in one.find_all(exp.Column)}
        for x in tree.this.find_all(exp.Sum)
        for one in x.find_all(exp.Mul)
    )


def say(value: Any, name: str = "", sql: str = "", unit: str = "") -> str:
    """A KPI's number for people: a share as a percentage, others with the digits that matter and what they are
    counted in."""
    v = float(value)
    part = 0 <= v <= 1 and bool(_SHARE & set(re.findall(r"[a-z]+", name.lower())))
    if unit.startswith(f"{PERCENT} "):  # "% of sales"
        return f"{say(value, name, sql, PERCENT)}{unit[1:]}"
    part = part and not in_percent(sql)
    if unit in ("", PERCENT) and (
        part or (0 <= v <= 1 and sql and is_share(sql)) or (unit and is_fraction(sql))
    ):
        return f"{v:.1%}"
    said = f"{v:,.4g}" if abs(v) < 1 and v else f"{v:,.2f}".rstrip("0").rstrip(".")
    if unit in ("$", "€", "£"):
        return f"-{unit}{said[1:]}" if said.startswith("-") else f"{unit}{said}"
    return f"{said}{unit}" if unit == PERCENT else f"{said} {unit}".rstrip()


COPIES_NEXT = {
    "use": (
        "The correction that drops them is approved. This table's KPIs now need to use the corrected data"
    ),
    "approve": (
        "The correction that drops them is ready. Approve it so this table's KPIs can use the corrected data"
    ),
    "again": "The correction that drops them was rejected. Open it to bring it back",
    "rule": (
        "First approve the rule that says this table's ID is unique. The correction that drops "
        "the copies is drafted next"
    ),
    "run": "The correction that drops them is drafted at the next check of this table",
    "draft": (
        "The table first needs a rule that says its ID is unique. The correction that drops the "
        "copies is drafted next"
    ),
}


def copies_next(g: Gaia, asset: str) -> tuple[str, str]:
    """What is next so that the copies no longer count, one of ``COPIES_NEXT``, and the correction or rule it is
    about."""

    def rows(table: str, **where: Any) -> list[Row]:
        if not g.store.table_exists(table):
            return []
        return g.store.select(table, {"asset_id": asset, "is_current": True, **where})

    found = {
        str(r["status"]): str(r["correction_id"]) for r in rows("gaia_dq_corrections", kind="drop_copies")
    }
    rules = {
        str(r["status"]): str(r["rule_id"])
        for r in rows("gaia_dq_rules", rule_type=["unique", "unique_combination"])
    }
    for step, states, of in (
        ("use", ("approved", "published"), found),
        ("approve", ("proposed", "needs_owner"), found),
        ("again", ("rejected", "retired"), found),
        ("run", ("approved", "published"), rules),
        ("rule", ("proposed", "needs_owner"), rules),
    ):
        if hit := next((of[x] for x in states if x in of), None):
            return step, hit
    return "draft", ""


def copies_said(
    g: Gaia, asset: str, seen: Mapping[str, Any], key: str, name: str = "", sql: str = "", unit: str = ""
) -> str:
    """What exact copies do to this KPI's number and what to do about them. Empty when they change nothing."""
    n, before, after = int(seen.get("copies") or 0), seen["values"].get(key), seen["without"].get(key)
    if (
        not n
        or before is None
        or after is None
        or say(before, name, sql, unit) == say(after, name, sql, unit)
    ):
        return ""
    table = AssetRef.parse(asset).table
    are = "row is an exact copy" if n == 1 else "rows are exact copies"
    return (
        f"{n:,} of the {int(seen['rows'] or 0):,} {are} of another row in {table}, so {'it counts' if n == 1 else 'they count'} "
        f"twice. Without {'it' if n == 1 else 'them'} this KPI is {say(after, name, sql, unit)}, not {say(before, name, sql, unit)}. "
        f"Gaia recommends leaving the extra copies out. {COPIES_NEXT[copies_next(g, asset)[0]]}."
    )


KIND_TOTAL, KIND_SHARE, KIND_AVERAGE = "total", "share", "average"
_FILLER = frozenset(
    {"total", "sum", "average", "avg", "mean", "rate", "share", "percent", "percentage", "ratio", "number", "count"}
    | {"flag", "is", "of", "the", "per", "by", "all", "a", "an", "and", "in", "for"}
)  # fmt: skip


def kind_of(name: str, sql: str = "") -> str:
    said = set(re.findall(r"[a-z]+", name.lower()))
    if said & _SHARE or (sql and is_share(sql)):
        return KIND_SHARE
    if said & {"average", "avg", "mean", "per"}:
        return KIND_AVERAGE
    try:
        tree = bare(sqlglot.parse_one(sql, dialect="databricks")) if sql else None
    except Exception:
        tree = None
    return KIND_AVERAGE if isinstance(tree, exp.Avg | exp.Div) else KIND_TOTAL


def same_words(a: str, b: str) -> int:
    """How two KPI names compare without the words that say how it is counted: 2 the same words, 1 ``a`` has all of
    ``b`` and more, else 0."""
    from gaia.domain.unfamiliar import words

    mine, theirs = ({w.lower() for w in words(x)} - _FILLER for x in (a, b))
    return 0 if not theirs else 2 if mine == theirs else int(mine > theirs)


def same_as_official(name: str, asset: str, kpis: Sequence[Row], sql: str = "") -> Row | None:
    """The KPI of this table that already says what ``name`` would: the same kind of number about the same words.
    Two of them would show two numbers for one thing."""
    from gaia.domain.unfamiliar import words

    about = {w.lower() for w in words(name)} - _FILLER
    kind = kind_of(name, sql)
    for k in kpis:
        if str(k["source_asset"]).lower() != asset.lower():
            continue
        other = {w.lower() for w in words(str(k["name"]))} - _FILLER
        near = bool(about and other) and (about <= other or other <= about)
        if near and kind_of(str(k["name"]), str(k["expression_sql"])) == kind:
            return k
    return None


def outside_words(text: Any) -> str:
    """A measure as a drift event keeps it, in words: its formula and its meaning, without Gaia's date stamp."""
    from gaia.services.semantics.metricview import _CERT

    try:
        m = json.loads(str(text or ""))
    except ValueError:
        return str(text or "")
    if not isinstance(m, dict) or not m.get("expr"):
        return str(text or "")
    meaning = _CERT.sub("", str(m.get("comment") or "")).strip()
    return f"Formula: {m['expr']}" + (f"\nMeaning: {meaning}" if meaning else "")
