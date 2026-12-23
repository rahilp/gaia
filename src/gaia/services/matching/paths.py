"""Columns inside columns: finding a value by path in any table, and the SQL that reads it.

A path is a column name, or a column and its nested fields joined by dots (``name.common``,
``lines.sku``). A list is read value by value. Column names may hold dots, spaces or any script.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

# What can hold an identifier, a name or a date. Maps, binary, intervals, VARIANT and JSON kept as text can't be
# matched on as they are.
_USABLE = re.compile(r"^(string|char|varchar|tinyint|smallint|int|integer|bigint|long|short|byte|float|double|"
                     r"real|decimal|numeric|date|timestamp|boolean)", re.I)  # fmt: skip
MAX_DEPTH = 5


class BadPath(ValueError):
    pass


def quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _inside(type_text: str) -> str:
    return type_text[type_text.index("<") + 1 : type_text.rindex(">")]


def is_array(type_text: str) -> bool:
    return type_text.strip().lower().startswith("array<")


def is_struct(type_text: str) -> bool:
    return type_text.strip().lower().startswith("struct<")


def struct_fields(type_text: str) -> list[tuple[str, str]]:
    """The fields of ``struct<a:int,b:struct<...>>``, in order. Names in backticks may hold anything."""
    out: list[tuple[str, str]] = []
    depth, quoted, start, colon = 0, False, 0, -1
    text = _inside(type_text) + ","
    for i, ch in enumerate(text):
        if ch == "`":
            quoted = not quoted
        elif quoted:
            continue
        elif ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
        elif ch == ":" and depth == 0 and colon < 0:
            colon = i
        elif ch == "," and depth == 0:
            if colon > 0:
                name = text[start:colon].strip()
                if name.startswith("`") and name.endswith("`"):
                    name = name[1:-1].replace("``", "`")
                kind = re.split(r"\s+(?:not null|comment)\b", text[colon + 1 : i].strip(), flags=re.I)[0]
                out.append((name, kind))
            start, colon = i + 1, -1
    return out


def leaves(columns: Mapping[str, str]) -> Iterator[tuple[str, str]]:
    """Every (path, type) that can be matched on; a list of values is ``array<type>``."""

    def walk(path: str, kind: str, depth: int, listed: bool) -> Iterator[tuple[str, str]]:
        if depth > MAX_DEPTH:
            return
        if is_array(kind):
            if not listed:  # a list inside a list isn't read
                yield from walk(path, _inside(kind), depth + 1, True)
        elif is_struct(kind):
            for name, inner in struct_fields(kind):
                yield from walk(f"{path}.{name}", inner, depth + 1, listed)
        elif _USABLE.match(kind.strip()):
            yield path, f"array<{kind}>" if listed else kind

    for name, kind in columns.items():
        yield from walk(name, kind, 0, False)


@dataclass(frozen=True)
class Step:
    """Where a value is: ``row`` parts from the table's row, then ``item`` parts inside each list element."""

    row: tuple[str, ...]
    item: tuple[str, ...]
    listed: bool
    kind: str  # the type of one value


def resolve(columns: Mapping[str, str], path: str) -> Step:
    """Find ``path`` in a table with these ``columns`` (name -> type). Names are matched without case."""
    by = {c.lower(): c for c in columns}
    parts = path.split(".")
    for n in range(len(parts), 0, -1):  # a column may be called "order.total"
        root = by.get(".".join(parts[:n]).replace("`", "").lower())
        if root is None:
            continue
        try:
            return _walk(path, columns[root], parts[n:], (root,), (), False)
        except BadPath:
            continue
    raise BadPath(f"there is no column {path}")


def _walk(
    path: str, kind: str, rest: list[str], row: tuple[str, ...], item: tuple[str, ...], listed: bool
) -> Step:
    kind = kind.strip()
    if is_array(kind):
        if listed:
            raise BadPath(f"{path} is a list inside a list")
        return _walk(path, _inside(kind), rest, row, item, True)
    if not rest:
        if is_struct(kind) or not _USABLE.match(kind):
            raise BadPath(f"{path} is a {kind.split('<')[0]}, which can't be matched on")
        return Step(row, item, listed, kind)
    if not is_struct(kind):
        raise BadPath(f"{path} isn't there")
    fields = {f.lower(): (f, k) for f, k in struct_fields(kind)}
    for n in range(len(rest), 0, -1):
        hit = fields.get(".".join(rest[:n]).replace("`", "").lower())
        if hit:
            nxt = ((*row, hit[0]), item) if not listed else (row, (*item, hit[0]))
            return _walk(path, hit[1], rest[n:], *nxt, listed)
    raise BadPath(f"{path} isn't there")


def dotted(alias: str, parts: tuple[str, ...]) -> str:
    return ".".join([alias, *(quote(p) for p in parts)])
