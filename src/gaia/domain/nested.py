"""Columns inside columns (D-215): the fields of a struct at any depth, and how a path is written in SQL."""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_DEPTH = 6
_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

Path = tuple[str, ...]


def split_type(text: str, sep: str = ",") -> list[str] | None:
    """``a:int,b:struct<c:int,d:int>`` cut at the separators that aren't inside brackets, backticks or a comment.
    None when the brackets don't close: a type cut short, or written in a way Gaia doesn't know."""
    out, depth, quote, start, i = [], 0, "", 0, 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote != "`":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "`'\"":
            quote = ch
        elif ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
            if depth < 0:
                return None
        elif ch == sep and depth == 0:
            out.append(text[start:i])
            start = i + 1
        i += 1
    return None if depth or quote else [*out, text[start:]]


def _inside(data_type: str, kind: str) -> str | None:
    t = data_type.strip()
    if not t.lower().startswith(f"{kind}<") or ">" not in t:
        return None
    return t[len(kind) + 1 : t.rindex(">")]


def item_type(data_type: str) -> str | None:
    """The type of one item of a list; None when the column isn't a list."""
    return _inside(data_type, "array")


# What may follow a field's type, after its last bracket.
_AFTER = re.compile(r"\s+(?:NOT\s+NULL|COMMENT|DEFAULT|COLLATE)\b.*$", re.IGNORECASE | re.DOTALL)


def _bare(kind: str) -> str:
    """A field's type without NOT NULL and its comment. What is inside its brackets stays as it is."""
    kind = kind.strip()
    head = re.match(r"(?:struct|array|map|decimal|numeric|char|varchar)\s*(?=[<(])", kind, re.IGNORECASE)
    if head is None:
        return _AFTER.sub("", kind)
    depth, quote = 0, ""
    for i, ch in enumerate(kind):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "`'\"":
            quote = ch
        elif ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
            if depth == 0:
                return kind[: i + 1]
    return kind


def fields(data_type: str) -> list[tuple[str, str]]:
    """``struct<a:int,`b c`:string>`` -> [("a", "int"), ("b c", "string")]. Empty when it isn't a struct, and when
    any part of it can't be read: a wrong field is worse than none."""
    out = []
    for part in split_type(_inside(data_type, "struct") or "") or []:
        pair = split_type(part, ":")
        if pair is None or len(pair) < 2 or not (name := pair[0].strip()):
            return []
        if name.startswith("`") and name.endswith("`") and len(name) > 2:
            name = name[1:-1].replace("``", "`")
        elif not re.fullmatch(r"[^\s`'\"<>(),;{}]+", name):
            return []
        out.append((name, _bare(":".join(pair[1:]))))
    return out


def leaves(data_type: str, path: Path = ()) -> Iterator[tuple[Path, str]]:
    """Every field inside a struct, at any depth, that isn't a struct itself."""
    for name, kind in fields(data_type) if len(path) < MAX_DEPTH else []:
        at = (*path, name)
        if fields(kind):
            yield from leaves(kind, at)
        else:
            yield at, kind


def quoted(name: str) -> str:
    return name if _PLAIN.fullmatch(name) else "`" + name.replace("`", "``") + "`"


def written(path: Path) -> str:
    return ".".join(map(quoted, path))


def ref_of(*parts: str) -> str:
    """A reference as text. A part with a dot in its own name is put in backticks, so it can be told from a field."""
    return ".".join("`" + p.replace("`", "``") + "`" if "." in p or "`" in p else p for p in parts)


def parts_of(ref: str) -> list[str]:
    """``cat.schema.table.`acct.ref`.code`` -> its parts, backticks taken off."""
    found = re.findall(r"`((?:[^`]|``)*)`|([^.`]+)", str(ref))
    return [q.replace("``", "`") if q else plain for q, plain in found]


def table_and_column(ref: str) -> tuple[str, str]:
    """``cat.schema.table.name.common`` -> its table and the column itself, ``name``: what is known about a column
    holds for the fields and items in it. ("", "") when it isn't a full reference."""
    parts = parts_of(ref)
    return (".".join(parts[:3]), parts[3]) if len(parts) >= 4 else ("", "")


def inside_a_column(ref: str) -> bool:
    """The reference goes further than a column: a field, or an item of a list."""
    return len(parts_of(ref)) > 4


def is_position(ref: str, data_type: str | None) -> bool:
    """The place of an item in its list (``orders.lines.position``): a count Gaia makes, not something in the
    data. ``data_type``: of the whole column."""
    path = parts_of(ref)[4:]
    if not data_type or not path or path[-1] != "position":
        return False
    for name in path[:-1]:
        data_type = dict(fields(data_type)).get(name, "")
    item = item_type(data_type)
    # a field of the items that is called position (a job title) is data, and the two can't be told apart
    return item is not None and "position" not in {name.lower() for name, _ in fields(item)}
