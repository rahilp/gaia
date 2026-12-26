"""What a correction does, as SQL (D-209). No reads or writes here.

A corrected table is one SELECT over the loaded table: a layer per approved correction, in the order they were
approved, each able to change one column (a swap: two). The last column, ``_gaia_original``, maps each corrected column of a
row to the value it was loaded with, so nothing a correction replaced is lost.

Any table must survive this, today and after its next load, so each expression is total: it can't raise on a
value nobody has seen yet, and a value it can't make right stays as it was loaded.

Kinds, with their ``params``:

- ``replace``: ``{"map": [["ca", "CA"], ["N/A", null]]}``, exact values written another way or left blank
- ``tidy``: ``{"steps": ["trim", "upper"], "guard": <rule>}``, the same steps for every value that breaks the
  rule, kept only where the result obeys it. Holds no values, so it also works for personal data
- ``fill``: ``{"from": "zip", "blank_text": false}``, a blank takes the one value that column always goes with
- ``blank``: ``{"guard": <rule>}``, values that break the rule are left blank
- ``swap``: ``{"with": "ORD_DT", "op": ">=", "near": [0, 30]}``, two dates that were entered the wrong way round
  change places, only in rows that break the rule, obey it the other way round, and are then a usual time apart
- ``drop_copies``: ``{"key": ["order_id"]}``, one row is kept of rows that are the same in every column
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.services.profiling import _lit, _q
from gaia.services.quality.compiler import compile_rule

KINDS = ("replace", "tidy", "fill", "blank", "swap", "drop_copies")
ORIGINAL = "_gaia_original"
RESERVED = "_gaia_"
NEW = "_gaia_n"
# Rules a value can be held against on its own, so a correction can be checked row by row inside the view
GUARDS = ("accepted_values", "pattern", "max_length", "range", "not_future")
TEXT = ("string", "char", "varchar")
SCALAR = (
    *TEXT,
    *("tinyint", "smallint", "int", "bigint", "long", "float", "double", "decimal", "numeric"),
    *("date", "timestamp", "boolean"),
)
STEP_WORDS = {
    "trim": "remove spaces at the start and end",
    "single_spaces": "turn repeated spaces into one",
    "upper": "write in capitals",
    "lower": "write in small letters",
    "strip_separators": "remove spaces, dashes, dots, slashes and brackets",
}
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
LONG_MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]


class NotCorrectable(ValueError):
    """This correction doesn't fit the table as it is now, said in words a person can act on."""


@dataclass
class Correction:
    kind: str
    column: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    data_type: str | None = None  # the column's type when this was drafted


def is_text(data_type: str) -> bool:
    return data_type.lower().startswith(TEXT)


def is_scalar(data_type: str) -> bool:
    return data_type.lower().startswith(SCALAR)


def column_of(schema: TableSchema, name: str | None) -> ColumnSchema:
    c = schema.column(str(name or ""))
    if c is None:
        raise NotCorrectable(f"The column {name} isn't in the table any more.")
    return c


def problem_with(schema: TableSchema) -> str | None:
    """Why no correction can be made for this table at all."""
    if any(c.name.lower().startswith(RESERVED) for c in schema.columns):
        return f"The table has a column whose name starts with {RESERVED}, which Gaia uses for the original values."
    return None


# Steps ------------------------------------------------------------------------------------------------------
_PAD = re.compile(r"pad_zeros:(\d{1,2})")
_DATE = re.compile(r"date:(ymd|mdy|dmy):(iso|compact)")
_NUMBER = (
    r"^[+-]?\d+([.,]\d+)?-?$|^[+-]?\d{1,3}([, ]\d{3})+(\.\d+)?$|^[+-]?\d{1,3}([. ]\d{3})+,\d+$|^\([\d.,]+\)$"
)
_DATE_LIKE = r"^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.](\d{4}|\d{2}))([ T].*)?$"
_ENDS = r"^[\s\u00a0]+|[\s\u00a0]+$"
_SPACES = r"[\s\u00a0]+"
_SEPARATORS = r"[\s\u00a0\-./()_]+"
_MIDNIGHT = r"(?:[ T]0{1,2}:00(?::00(?:\.0+)?)?)?$"


def step_words(step: str) -> str:
    if m := _PAD.fullmatch(step):
        return f"add zeros in front up to {int(m.group(1))} digits"
    if m := _DATE.fullmatch(step):
        order = {"ymd": "year first", "mdy": "month first", "dmy": "day first"}[m.group(1)]
        shape = "2026-03-25" if m.group(2) == "iso" else "20260325"
        return f"write dates like {shape} (reading them {order})"
    return STEP_WORDS[step]


def check_steps(steps: Any) -> list[str]:
    if not isinstance(steps, list) or not steps:
        raise NotCorrectable("Pick at least one thing to do to the values.")
    for s in steps:
        if not (s in STEP_WORDS or _PAD.fullmatch(str(s)) or _DATE.fullmatch(str(s))):
            raise NotCorrectable(f"Gaia doesn't know the step {str(s)[:40]!r}.")
    return [str(s) for s in steps]


def _date_sql(x: str, order: str, shape: str) -> str:
    """``x`` as a date written one way. NULL when it isn't a whole date with a four-digit year, or has a time."""

    def part(rx: str, i: int) -> str:
        return f"regexp_extract({x}, {_lit(rx + _MIDNIGHT)}, {i})"

    def ymd(y: str, m: str, d: str) -> str:
        return f"try_cast(concat({y}, '-', lpad({m}, 2, '0'), '-', lpad({d}, 2, '0')) AS DATE)"

    def month(name: str) -> str:
        whens = " ".join(
            f"WHEN '{a}' THEN '{i:02d}'" + (f" WHEN '{b}' THEN '{i:02d}'" if a != b else "")
            for i, (a, b) in enumerate(zip(MONTHS, LONG_MONTHS, strict=True), 1)
        )
        return f"(CASE lower({name}) {whens} END)"

    iso = r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"
    solid = r"^(\d{4})(\d{2})(\d{2})"
    day_name = r"^(\d{1,2})[- ]([A-Za-z]{3,9})[-, ]+(\d{4})"
    name_day = r"^([A-Za-z]{3,9})[. ]+(\d{1,2}),? +(\d{4})"
    forms = [ymd(*(part(rx, i) for i in (1, 2, 3))) for rx in (iso, solid)]
    if order != "ymd":
        two = r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})"
        m, d = (1, 2) if order == "mdy" else (2, 1)
        forms.append(ymd(part(two, 3), part(two, m), part(two, d)))
    forms.append(ymd(part(day_name, 3), month(part(day_name, 2)), part(day_name, 1)))
    forms.append(ymd(part(name_day, 3), month(part(name_day, 1)), part(name_day, 2)))
    return f"date_format(coalesce({', '.join(forms)}), '{'yyyy-MM-dd' if shape == 'iso' else 'yyyyMMdd'}')"


def tidy_sql(x: str, steps: Sequence[str]) -> str:
    """The steps applied to ``x`` (text). NULL when a step doesn't fit the value."""
    for i, s in enumerate(steps):
        v = f"v{i}"
        if s == "trim":  # every kind of space, also the ones a web page or a spreadsheet leaves
            x = f"regexp_replace({x}, {_lit(_ENDS)}, '')"
        elif s == "single_spaces":
            x = f"regexp_replace({x}, {_lit(_SPACES)}, ' ')"
        elif s == "upper":
            x = f"upper({x})"
        elif s == "lower":
            x = f"lower({x})"
        elif s == "strip_separators":  # never in a number or a date, where a dot or a dash means something
            means = f"{v} RLIKE {_lit(_NUMBER)} OR {v} RLIKE {_lit(_DATE_LIKE)}"
            x = _once(
                x, v, f"CASE WHEN {means} THEN NULL ELSE regexp_replace({v}, {_lit(_SEPARATORS)}, '') END"
            )
        elif m := _PAD.fullmatch(s):
            n = int(m.group(1))
            digits = _lit(r"^\d{1," + str(n) + "}$")
            x = _once(x, v, f"CASE WHEN {v} RLIKE {digits} THEN lpad({v}, {n}, '0') END")
        elif m := _DATE.fullmatch(s):
            x = _once(x, v, _date_sql(v, m.group(1), m.group(2)))
        else:
            raise NotCorrectable(f"Gaia doesn't know the step {s!r}.")
    return x


def _once(x: str, name: str, body: str) -> str:
    """``body`` with ``x`` as ``name``: worked out once per row, however often ``body`` uses it. Written out in
    place, a date's many forms made a query too long for Spark to compile."""
    return f"transform(array({x}), {name} -> {body})[0]"


# Layers -----------------------------------------------------------------------------------------------------
def fails(spec: RuleSpec, schema: TableSchema, column: str) -> str:
    """The rule's fail expression with ``column`` in place of the column it was written for."""
    if spec.type not in (*GUARDS, "not_null") or spec.column is None:
        raise NotCorrectable("This rule can't be checked one value at a time.")
    c = column_of(schema, spec.column)
    held = schema.model_copy(update={"columns": [ColumnSchema(name=column, data_type=c.data_type)]})
    out = compile_rule(spec.model_copy(update={"column": column}), held, "x").fail_expr
    assert out is not None
    return out


def _cast(x: str, data_type: str) -> str:
    return x if is_text(data_type) else f"try_cast({x} AS {data_type})"


def guard_of(params: dict[str, Any]) -> RuleSpec:
    return RuleSpec.model_validate(params.get("guard") or {})


def layer(schema: TableSchema, source: str, c: Correction) -> tuple[str, str]:
    """(FROM, expression) that gives ``c.column`` its corrected value, reading from ``source``."""
    col = column_of(schema, c.column)
    if c.data_type and is_text(c.data_type) != is_text(col.data_type):
        raise NotCorrectable(
            f"{col.name} was {c.data_type} when this correction was made and is {col.data_type} now."
        )
    q, text = _q(col.name), f"CAST({_q(col.name)} AS STRING)"
    p = c.params
    if c.kind == "replace":
        pairs = [(str(a), None if b is None else str(b)) for a, b in p.get("map") or []]
        if not pairs:
            raise NotCorrectable("Say what at least one value should be.")
        whens = " ".join(f"WHEN {_lit(a)} THEN {'NULL' if b is None else _lit(b)}" for a, b in pairs)
        olds = ", ".join(_lit(a) for a, _ in pairs)
        new = _cast(f"(CASE {text} {whens} END)", col.data_type)
        return source, f"CASE WHEN {text} IN ({olds}) THEN {new} ELSE {q} END"
    if c.kind == "tidy":
        spec = guard_of(p)
        inner = f"(SELECT *, {_cast(tidy_sql(text, check_steps(p.get('steps'))), col.data_type)} AS {_q(NEW)} FROM {source})"
        ok = f"{fails(spec, schema, col.name)} AND {_q(NEW)} IS NOT NULL AND NOT {fails(spec, schema, NEW)}"
        return inner, f"CASE WHEN {ok} THEN {_q(NEW)} ELSE {q} END"
    if c.kind == "blank":
        return source, f"CASE WHEN {fails(guard_of(p), schema, col.name)} THEN NULL ELSE {q} END"
    if c.kind == "fill":
        other = column_of(schema, p.get("from"))
        if not is_scalar(col.data_type) or not is_scalar(other.data_type):
            raise NotCorrectable("Only a plain value can be filled in from another column.")
        v = f"(CASE WHEN trim({text}) = '' THEN NULL ELSE {q} END)" if p.get("blank_text") else q
        over = f"OVER (PARTITION BY {_q(other.name)})"
        one = f"COUNT({v}) {over} >= 2 AND MIN({v}) {over} = MAX({v}) {over}"
        filled = f"CASE WHEN {_q(other.name)} IS NOT NULL AND {one} THEN MIN({v}) {over} END"
        return source, f"CASE WHEN {v} IS NULL THEN coalesce({filled}, {q}) ELSE {q} END"
    raise NotCorrectable(f"Gaia doesn't know the correction {c.kind!r}.")


OPS = {">=", ">", "<=", "<"}


def day_or_time(c: ColumnSchema) -> str | None:
    """A date in days or a time in seconds, as a number. None for anything else."""
    kind = c.data_type.lower()
    if kind.startswith("date"):
        return f"CAST(datediff({_q(c.name)}, DATE'1970-01-01') AS DOUBLE)"
    if kind.startswith("timestamp"):
        return f"CAST(unix_timestamp({_q(c.name)}) AS DOUBLE)"
    return None


def changes(schema: TableSchema, source: str, c: Correction) -> tuple[str, dict[str, str]]:
    """``layer`` for every kind: (FROM, column -> expression). A swap changes two columns, the others one."""
    if c.kind != "swap":
        inner, expr = layer(schema, source, c)
        return inner, {column_of(schema, c.column).name: expr}
    a, b = column_of(schema, c.column), column_of(schema, c.params.get("with"))
    x, y, op = day_or_time(a), day_or_time(b), str(c.params.get("op"))
    if x is None or y is None or a.data_type.lower() != b.data_type.lower():
        raise NotCorrectable(f"{a.name} and {b.name} aren't two dates of the same kind any more.")
    near = [float(n) for n in c.params.get("near") or []]
    if op not in OPS or len(near) != 2 or a.name == b.name:
        raise NotCorrectable("Gaia can't tell from this correction which dates to swap.")
    p, q = _q(a.name), _q(b.name)
    when = f"NOT ({p} {op} {q}) AND {q} {op} {p} AND ({y} - {x}) BETWEEN {near[0]!r} AND {near[1]!r}"
    return source, {
        a.name: f"CASE WHEN {when} THEN {q} ELSE {p} END",
        b.name: f"CASE WHEN {when} THEN {p} ELSE {q} END",
    }


def comparable(schema: TableSchema) -> bool:
    """Whether two rows can be compared in every column (maps and variants can't be)."""
    bad = ("map<", "variant", "geography", "geometry", "object", "interval")
    return not any(b in c.data_type.lower() for c in schema.columns for b in bad)


def select_sql(schema: TableSchema, table: str, corrections: Sequence[Correction]) -> str:
    """The corrected table: every column in its place, then ``_gaia_original``."""
    if why := problem_with(schema):
        raise NotCorrectable(why)
    names = [c.name for c in schema.columns]
    both = [x for c in corrections for x in (c.column, c.params.get("with") if c.kind == "swap" else None)]
    touched = list(dict.fromkeys(column_of(schema, x).name for x in both if x))
    kept = {n: f"{RESERVED}o{i}" for i, n in enumerate(touched)}
    cols = [_q(n) for n in names]
    held = [_q(k) for k in kept.values()]
    sql = f"SELECT {', '.join([*cols, *(f'{_q(n)} AS {_q(k)}' for n, k in kept.items())])} FROM {table}"
    for c in corrections:
        if c.kind == "drop_copies":
            if not comparable(schema):
                raise NotCorrectable("The table has a column whose values can't be compared.")
            keys = [_q(column_of(schema, k).name) for k in c.params.get("key") or []]
            if not keys:
                raise NotCorrectable("Dropping copies needs the columns that identify a row.")
            same = f"PARTITION BY {', '.join([*cols, *held])} ORDER BY {keys[0]}"
            blank = " OR ".join(f"{k} IS NULL" for k in keys)
            sql = (
                f"SELECT {', '.join([*cols, *held])} FROM (SELECT *, ROW_NUMBER() OVER ({same}) AS {_q(NEW)} "
                f"FROM ({sql})) WHERE {_q(NEW)} = 1 OR {blank}"
            )
            continue
        source, new = changes(schema, f"({sql})", c)
        now = [f"{new[n]} AS {_q(n)}" if n in new else _q(n) for n in names]
        sql = f"SELECT {', '.join([*now, *held])} FROM {source}"
    was = ", ".join(
        f"CASE WHEN NOT ({_q(k)} <=> {_q(n)}) THEN struct({_lit(n)} AS key, CAST({_q(k)} AS STRING) AS value) END"
        for n, k in kept.items()
    )
    original = (
        f"map_from_entries(filter(array({was}), x -> x IS NOT NULL))"
        if was
        else "CAST(map() AS MAP<STRING, STRING>)"
    )
    return f"SELECT {', '.join([*cols, f'{original} AS {_q(ORIGINAL)}'])} FROM ({sql})"


def preview_sql(schema: TableSchema, source: str, c: Correction, limit: int) -> str:
    """The values ``c`` changes, most common first: ``was``, ``now``, ``n`` rows, ``total`` rows changed."""
    inner, new = changes(schema, source, c)
    name = column_of(schema, c.column).name
    q, expr = _q(name), new[name]
    return (
        f"SELECT was, now, COUNT(*) AS n, SUM(COUNT(*)) OVER () AS total FROM (SELECT CAST({q} AS STRING) AS was, "
        f"CAST({expr} AS STRING) AS now FROM {inner}) WHERE NOT (was <=> now) "
        f"GROUP BY was, now ORDER BY n DESC, was LIMIT {limit}"
    )
