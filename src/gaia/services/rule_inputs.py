"""The columns a typed rule reads, worked out from its SQL, so nobody has to declare them.

A person writes a column the way they know it (``AMT``, ``txn_hdr.AMT``, ``pos.txn_hdr.AMT``) or as a name in braces
(``{amount}``). Each becomes a named input with its full column. What Gaia can't settle gets its best guess and the
other columns it may be; ``sure`` says which of the two it is.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlglot import exp

from gaia.domain.nested import parts_of
from gaia.domain.unfamiliar import shares_a_word
from gaia.services.sqlsafe import UnsafeSQL, parse_one

_TEXT = re.compile(r"('(?:[^'\\]|\\.|'')*')")
_BRACED = re.compile(r"\{\s*([A-Za-z_][\w .`-]*?)\s*\}")
MAX_OPTIONS = 500  # a person can search them


@dataclass
class Input:
    name: str
    column: str | None = None  # catalog.schema.table.column
    term: str | None = None
    sure: bool = False
    options: list[str] = field(default_factory=list)  # best first, when it isn't sure


@dataclass
class Worked:
    sql: str
    inputs: list[Input] = field(default_factory=list)
    problem: str = ""


def _same(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _table(ref: str) -> str:
    return ".".join(parts_of(ref)[:3])


def matches(said: str, columns: Mapping[str, str | None]) -> list[str]:
    """The columns ``said`` can mean: its name with as much of the table as was written, else its business name.
    ``columns``: full name -> business name."""
    want = [p.lower() for p in parts_of(said.replace("`", "") if "." in said else said)]
    named = [c for c in columns if [p.lower() for p in parts_of(c)][-len(want) :] == want]
    if named or len(want) > 1:
        return named
    return [c for c, name in columns.items() if _same(said) in {_same(parts_of(c)[-1]), _same(name or "")}]


def _near(said: str, columns: Mapping[str, str | None]) -> list[str]:
    last = parts_of(said)[-1]
    return [c for c, name in columns.items() if shares_a_word(last, f"{parts_of(c)[-1]} {name or ''}")]


def _name(said: str) -> str:
    """What the input is called: the name in braces, or the column's own."""
    plain = said.removeprefix("{")
    if said.startswith("{") and re.fullmatch(r"[A-Za-z_]\w*", plain):
        return plain
    base = _same(plain.split(".")[-1]) or "input"
    return f"c_{base}" if base[0].isdigit() else base


def work_out(
    sql: str,
    columns: Mapping[str, str | None],
    *,
    table: str = "",
    known: Mapping[str, str | None] | None = None,
) -> Worked:
    """``table``: the one the person says the rule is about. ``known``: inputs that have their column already."""
    known = {k: v for k, v in (known or {}).items() if v}
    braced: list[str] = []

    def hold(m: re.Match[str]) -> str:
        if m[1] not in braced:
            braced.append(m[1])
        return f"gaia_in_{braced.index(m[1])}_"

    # a text can hold braces too, like the {5} or {code} of a pattern
    parts = _TEXT.split(sql.strip())
    held = "".join(p if i % 2 else _BRACED.sub(hold, p) for i, p in enumerate(parts))
    try:
        found = [c for c in parse_one(held).find_all(exp.Column) if not isinstance(c.this, exp.Star)]
    except UnsafeSQL as e:
        return Worked(sql, problem=f"Gaia can't read this SQL: it {e}.")
    spots: list[tuple[int, int, str]] = []
    for c in found:
        at = [p.meta for p in c.parts]
        if not all("start" in m and "end" in m for m in at):
            return Worked(
                sql, problem="Gaia can't tell the columns in this SQL apart. Put each one in braces."
            )
        said = ".".join(str(p.name) for p in c.parts)
        if m := re.fullmatch(r"gaia_in_(\d+)_", said):
            said = "{" + braced[int(m[1])]
        spots.append((min(x["start"] for x in at), max(x["end"] for x in at), said))
    asked = list(dict.fromkeys(said for _, _, said in sorted(spots)))

    fits = {}
    for said in asked:
        plain = said.removeprefix("{")
        if said.startswith("{") and known.get(plain):
            fits[said] = [str(known[plain])]
        else:
            fits[said] = matches(plain, columns)
            if len(fits[said]) != 1 and known.get(_name(said)):
                fits[said] = [str(known[_name(said)])]
    # one rule reads one table: the one that was picked, else the only one that has all of its columns
    home = table
    if not home:
        common = [{_table(c) for c in v} for v in fits.values() if v]
        shared = set.intersection(*common) if common else set()
        home = next(iter(shared)) if len(shared) == 1 else ""

    out = Worked(sql)
    names: dict[str, str] = {}
    of_column: dict[str, str] = {}
    for said in asked:
        plain = said.removeprefix("{")
        fit = [c for c in fits[said] if _table(c) == home] or fits[said]
        sure = len(fit) == 1 and (not table or _table(fit[0]) == table or "." in plain)
        if not sure:
            wide = [*fit, *_near(plain, columns)]
            fit = sorted(dict.fromkeys(wide), key=lambda c: (c not in fits[said], _table(c) != home))
        column = fit[0] if fit else None
        if not sure:  # any other column can be picked too
            fit = list(dict.fromkeys([*fit, *sorted(columns, key=lambda c: _table(c) != home)]))
        if sure and column in of_column:  # the same column, written in two ways
            names[said] = of_column[str(column)]
            continue
        name, n = _name(said), 1
        base = name
        while name.lower() in {x.lower() for x in names.values()}:
            n += 1
            name = f"{base}_{n}"
        names[said] = name
        if sure and column:
            of_column[column] = name
        out.inputs.append(
            Input(name, column, columns.get(column or ""), sure, [] if sure else fit[:MAX_OPTIONS])
        )
    text = held
    for start, end, said in sorted(spots, reverse=True):
        text = f"{text[:start]}{{{names[said]}}}{text[end + 1 :]}"
    out.sql = text
    return out
