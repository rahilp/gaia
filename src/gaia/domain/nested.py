"""Columns inside columns (D-215): the fields of a struct at any depth, and how a path is written in SQL."""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_DEPTH = 6
_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

Path = tuple[str, ...]


def split_type(text: str, sep: str = ",") -> list[str]:
    """``a:int,b:struct<c:int,d:int>`` cut at the separators that aren't inside brackets or backticks."""
    out, depth, quoted, start = [], 0, False, 0
    for i, ch in enumerate(text):
        if ch == "`":
            quoted = not quoted
        elif quoted:
            continue
        elif ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
        elif ch == sep and depth == 0:
            out.append(text[start:i])
            start = i + 1
    return [*out, text[start:]]


def _inside(data_type: str, kind: str) -> str | None:
    t = data_type.strip()
    if not t.lower().startswith(f"{kind}<") or ">" not in t:
        return None
    return t[len(kind) + 1 : t.rindex(">")]


def item_type(data_type: str) -> str | None:
    """The type of one item of a list; None when the column isn't a list."""
    return _inside(data_type, "array")


def fields(data_type: str) -> list[tuple[str, str]]:
    """``struct<a:int,`b c`:string>`` -> [("a", "int"), ("b c", "string")]; empty when it isn't a struct."""
    out = []
    for part in split_type(_inside(data_type, "struct") or ""):
        name, *rest = split_type(part, ":")
        if rest and (name := name.strip()):
            if name.startswith("`") and name.endswith("`"):
                name = name[1:-1].replace("``", "`")
            kind = re.split(r"\s+(?:NOT NULL|COMMENT)\b", ":".join(rest).strip(), flags=re.IGNORECASE)[0]
            out.append((name, kind))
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


def table_and_column(ref: str) -> tuple[str, str]:
    """``cat.schema.table.name.common`` -> its table and the column itself, ``name``: what is known about a column
    holds for the fields and items in it. ("", "") when it isn't a full reference."""
    parts = str(ref).split(".")
    return (".".join(parts[:3]), parts[3]) if len(parts) >= 4 else ("", "")


def inside_a_column(ref: str) -> bool:
    """The reference goes further than a column: a field, or an item of a list."""
    return str(ref).count(".") > 3
