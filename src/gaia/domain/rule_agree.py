"""Whether a rule's words and its SQL say the same, and whether two rules can both be right.

Read from the text and the SQL alone, so it holds whatever a model wrote: a column or a value that the words name and
the SQL never looks at, and two rules that draw the line between a thing and its opposite in different places."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from gaia.domain.business_rules import _INPUT

_QUOTED = re.compile(r"(?<!\w)['\"‘“]([^'\"‘’“”]{1,40})['\"’”](?!\w)")
_NUMBER = re.compile(r"(?<![\w.,:/-])(\d+(?:,\d{3})*(?:\.\d+)?)(?![\w:/-])\s*(%|[^\W\d_]+)?")
_TIMES = (1.0, 24.0, 60.0, 100.0, 1440.0, 3600.0, 86400.0)  # "24 hours" is INTERVAL 1 DAY, "20%" is 0.2
_ALSO = {  # what else a number can be with this word after it: "2 weeks" is 14 days, "12 months" 1 year
    "week": (7.0, 168.0, 10080.0, 604800.0),
    "month": (1 / 12, 1 / 3, 30.0, 31.0),
    "quarter": (3.0, 1 / 4),
    "year": (12.0, 4.0, 52.0, 365.0, 366.0),
    "thousand": (1e3,),
    "million": (1e6,),
    "billion": (1e9,),
}
_YES_NO = {"yes", "no", "true", "false", "y", "n"}


def words(text: object) -> list[str]:
    """Words in lower case. A hyphen of any kind and an underscore separate two words."""
    return re.findall(r"[^\W_]+", str(text or "").lower())


def _within(some: list[str], text: list[str]) -> int:
    """Where ``some`` stands in ``text`` word by word, or -1."""
    n = len(some)
    return next((i for i in range(len(text) - n + 1) if text[i : i + n] == some), -1)


def _in_order(some: list[str], text: list[str]) -> bool:
    rest = iter(text)
    return all(w in rest for w in some)


def _numbers(text: str) -> set[float]:
    return {float(x.replace(",", "")) for x in re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", text)}


def unused_columns(name: str, statement: str, used: Iterable[str], columns: Mapping[str, str]) -> list[str]:
    """Columns the words name and the SQL doesn't read. ``columns``: column -> its business name. Only names of two
    words or more count: "amount" and "date" are also just words. In a rule's name other words may stand between."""
    mine = {u.lower() for u in used}
    names = {c: {tuple(w) for w in (words(c), words(b)) if len(w) >= 2} for c, b in columns.items()}
    text = words(statement)
    for some in sorted({n for c, x in names.items() if c.lower() in mine for n in x}, key=len, reverse=True):
        while (at := _within(list(some), text)) >= 0:  # these words are about a column the SQL does read
            text[at : at + len(some)] = ["|"]
    title = words(name)
    taken = [set(n) for c, x in names.items() if c.lower() in mine for n in x]
    return [
        c
        for c, x in names.items()
        if c.lower() not in mine
        and any(
            _within(list(n), text) >= 0 or (_in_order(list(n), title) and not any(set(n) <= t for t in taken))
            for n in x
        )
    ]


def _can_be(n: float, after: str) -> list[float]:
    """The ways SQL can write this number. ``after``: the word or sign that follows it."""
    word = after.lower()
    out = [n * t for t in _TIMES] + [n / t for t in _TIMES]
    out += [n * t for t in _ALSO.get(word.removesuffix("s"), ())]
    if word in ("%", "percent"):  # "within 10%" is between 0.9 and 1.1 times
        out += [1 - n / 100, 1 + n / 100]
    return out


def unused_values(statement: str, sql: str, names: Iterable[str] = ()) -> list[str]:
    """Quoted values and numbers the words give and the SQL doesn't. ``names``: what columns are called; a quoted one
    is no value, and neither is a quoted yes or no."""
    low, has = sql.lower(), _numbers(sql)
    known = {tuple(words(x)) for x in names} | {(x,) for x in _YES_NO}
    out = [
        v
        for v in _QUOTED.findall(statement)
        if (x := v.strip().lower())
        and tuple(words(x)) not in known
        and not re.search(rf"(?<!\w){re.escape(x)}(?!\w)", low)
    ]
    text = _QUOTED.sub(" ", statement)
    for x, after in _NUMBER.findall(text):
        can = _can_be(float(x.replace(",", "")), after)
        if not any(abs(c - h) < 1e-9 * max(1.0, h) for c in can for h in has):
            out.append(x)
    return list(dict.fromkeys(out))


# Where a condition draws its line -------------------------------------------------------------------------------
_SECONDS = {"SECOND": 1, "MINUTE": 60, "HOUR": 3600, "DAY": 86400, "WEEK": 604800}


@dataclass(frozen=True)
class Line:
    """``x - y`` (or ``x`` alone) is above or below ``at``."""

    columns: tuple[str, ...]
    above: bool
    at: float
    touching: bool  # the line itself counts
    time: bool = False  # ``at`` is in seconds


class Unclear(Exception):
    pass


def _unit(n: exp.Expr) -> int:
    name = str(getattr(n.args.get("unit"), "name", "") or "DAY").upper().rstrip("S")
    if name not in _SECONDS:
        raise Unclear
    return _SECONDS[name]


def linear(n: exp.Expr) -> tuple[dict[str, float], float, bool]:
    """A sum of columns and a number: (column -> how often, the number, whether it is about time)."""
    n = n.unnest()
    if isinstance(n, exp.Column):
        return {n.name.lower(): 1.0}, 0.0, False
    if isinstance(n, exp.Literal) and not n.is_string:
        return {}, float(n.this), False
    if isinstance(n, exp.Interval) and isinstance(n.this, exp.Literal):
        return {}, float(n.this.this) * _unit(n), True
    if isinstance(n, exp.Neg):
        c, k, t = linear(n.this)
        return {x: -v for x, v in c.items()}, -k, t
    if isinstance(n, exp.Add | exp.Sub):
        sign = 1 if isinstance(n, exp.Add) else -1
        (a, x, s), (b, y, t) = linear(n.this), linear(n.expression)
        return {c: a.get(c, 0) + sign * b.get(c, 0) for c in {**a, **b}}, x + sign * y, s or t
    if isinstance(n, exp.TimestampDiff | exp.DateDiff):
        (a, x, _), (b, y, _), u = linear(n.this), linear(n.expression), _unit(n)
        return {c: (a.get(c, 0) - b.get(c, 0)) / u for c in {**a, **b}}, (x - y) / u, True
    if isinstance(n, exp.TimestampAdd | exp.DateAdd):
        (a, x, _), (b, y, _) = linear(n.this), linear(n.expression)
        if b:
            raise Unclear
        return a, x + y * _unit(n), True
    raise Unclear


_FLIP = {exp.GT: exp.LT, exp.GTE: exp.LTE, exp.LT: exp.GT, exp.LTE: exp.GTE}


def line(sql: str, columns: Mapping[str, str]) -> Line | None:
    """Where a rule's SQL draws its one line. ``columns``: input name -> full column. None for anything else."""
    try:
        tree = sqlglot.parse_one(_INPUT.sub(r"in__\1", sql), read="databricks").unnest()
        if isinstance(tree, exp.EQ):  # "the flag says whether": the line is in the comparison
            inside = [x.unnest() for x in (tree.this, tree.expression)]
            told = [x for x in inside if type(x) in _FLIP]
            if len(told) != 1 or not any(isinstance(x, exp.Column) for x in inside):
                return None
            tree = told[0]
        op = type(tree)
        if op not in _FLIP:
            return None
        (a, x, s), (b, y, t) = linear(tree.this), linear(tree.expression)
    except (Unclear, sqlglot.errors.SqlglotError, ValueError):
        return None
    left = {c: a.get(c, 0) - b.get(c, 0) for c in {**a, **b}}
    left = {c: v for c, v in left.items() if v}
    full = {f"in__{k}".lower(): v.lower() for k, v in columns.items()}
    if not 1 <= len(left) <= 2 or not all(full.get(c) for c in left):
        return None
    order = sorted(left, key=lambda c: full[c])
    first = left[order[0]]
    if len(order) == 2 and abs(first + left[order[1]]) > 1e-12:
        return None
    if first < 0:
        op = _FLIP[op]
    at = (y - x) / first
    return Line(
        tuple(full[c] for c in order), op in (exp.GT, exp.GTE), at + 0.0, op in (exp.GTE, exp.LTE), s or t
    )


# Two rules about one thing --------------------------------------------------------------------------------------
_OPPOSITE = (  # only pairs with nothing in between: a sale can be neither large nor small
    ("late", "on time"),
    ("delayed", "on time"),
    ("overdue", "on time"),
    ("fail", "pass"),
    ("failed", "passed"),
)
_NOT = ("in", "un", "non", "im", "ir")
_FILLER = frozenset(
    [
        "a",
        "an",
        "the",
        "rule",
        "rules",
        "check",
        "checks",
        "filter",
        "flag",
        "definition",
        "consistency",
        "validation",
        "classification",
        "of",
        "for",
        "is",
        "are",
    ]
)


def only_opposite(a: str, b: str) -> bool:
    """Whether two names differ in nothing but the opposite: "Late invoice" and "On-time invoice". "Very late invoice"
    says more, so there can be something in between."""
    one, two = ([w for w in words(x) if w not in _FILLER] for x in (a, b))

    def without(phrase: str, text: list[str]) -> list[str] | None:
        some = phrase.split()
        at = _within(some, text)
        return None if at < 0 else text[:at] + text[at + len(some) :]

    pairs = [*_OPPOSITE, *((w, n + w) for w in {*one, *two} if len(w) >= 4 for n in _NOT)]
    return any(
        (rest := without(p, one)) is not None and rest == without(q, two)
        for x, y in pairs
        for p, q in ((x, y), (y, x))
    )


def subject(name: str) -> frozenset[str]:
    return frozenset(w for w in words(name) if w not in _FILLER)


def _amount(x: float, time: bool) -> str:
    if not time or not x:
        return f"{x:,g}"
    n, unit = next((x / s, u) for u, s in reversed(_SECONDS.items()) if x % s == 0 or s == 1)
    return f"{n:,g} {unit.lower()}{'' if n == 1 else 's'}"


def gap(one: Line, two: Line) -> bool:
    """Whether two opposite rules leave rows that count for neither, and none that count for both."""
    if one.above == two.above:
        return False
    up, down = (one, two) if one.above else (two, one)
    return up.at > down.at or (up.at == down.at and not (up.touching or down.touching))


def disagreement(one: Line, two: Line, opposite: bool, called: Mapping[str, str]) -> str:
    """What is wrong when both rules hold, as a sentence, or "". ``opposite``: one is about the other's opposite, so
    together they must cover every row once. ``called``: column -> its name for people."""
    if one.columns != two.columns:
        return ""
    names = [called.get(c) or c.rpartition(".")[2] for c in one.columns]
    time = one.time or two.time
    low, high = sorted((one.at, two.at))
    limits = sorted((abs(low), abs(high)))
    if len(names) == 2 and low * high >= 0:
        where = f"where {names[0]} and {names[1]} are {_amount(limits[0], time)} to {_amount(limits[1], time)} apart"
    elif len(names) == 1:
        where = f"where {names[0]} is between {_amount(low, time)} and {_amount(high, time)}"
    else:
        where = "between their two limits"
    if not opposite:
        if one.above == two.above and one.at != two.at:
            return (
                f"They draw the line in different places: rows {where} count for one and not for the other."
            )
        return "" if one.above == two.above else "They count opposite rows."
    if one.above == two.above:
        return "They are about opposite things, and count many of the same rows."
    if one.at == two.at:
        if one.touching != two.touching:
            return ""
        return f"Rows exactly on the line count for {'both' if one.touching else 'neither'}."
    up, down = (one, two) if one.above else (two, one)
    return f"Rows {where} count for {'neither' if up.at > down.at else 'both'}."
