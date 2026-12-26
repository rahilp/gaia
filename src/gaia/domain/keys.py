"""Primary keys and relationships (D-166): naming rules and when one can be approved."""

from __future__ import annotations

import json
import re
from typing import Any

# Key-like column names, and the ones that group rows rather than identify them.
KEY_NAME = re.compile(r"(^|_)(ID|NO|NUM|NBR|KEY|CODE|CD)$", re.I)
GROUPING_NAME = re.compile(r"(COMPANY|CO|ORG|TENANT|REGION|COUNTRY|SITE|BRANCH)_?(CODE|CD|ID|NO)$", re.I)

# In the rationale of the card about a table's rows, when Gaia recommends adding a column to the target's key
PART_MISSING = "doesn't identify one row by itself"
PARTS_MISSING = "don't identify one row by themselves"


def missing_part(row: Any) -> str:
    """What a card about the rows recommends adding to the key ("COMPANY_CODE"), or ""."""
    why = str(row.get("rationale") or "")
    if PART_MISSING not in why and PARTS_MISSING not in why:
        return ""
    m = re.search(r"recommends adding (.+?) to what identifies a row", why)
    return m[1] if m else ""


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|\s+|(?<=[A-Z])(?=[A-Z][a-z])", "_", str(name or "").strip())


def key_name(name: str) -> bool:
    """Named like a key, however the words are joined: ``MBR_ID``, ``artistId``, ``Order No``."""
    return bool(KEY_NAME.search(_snake(name)))


def generic_key(name: str) -> bool:
    """``id`` or ``key`` alone: every table can have one, so two tables having it links nothing (D-213)."""
    return bool(re.fullmatch(r"_*(ID|NO|NUM|NBR|KEY|CODE|CD|UUID|GUID|ROW_?ID)_*\d*", str(name or ""), re.I))


def _loads(v: Any, default: Any) -> Any:
    return json.loads(v) if isinstance(v, str) and v else (v or default)


def columns_of(row: dict[str, Any]) -> list[str]:
    return [str(c) for c in _loads(row.get("columns_json"), [])]


def checks_of(row: dict[str, Any]) -> dict[str, Any]:
    return dict(_loads(row.get("checks_json"), {}))


def broken_key(cols: list[str], profile: Any) -> bool:
    """The profile shows that these columns can't identify a row: one has blanks, or a single one repeats.
    Together, columns may each repeat."""
    seen = [p for c in cols if (p := profile.column(c) if profile else None)]
    return any(p.null_count for p in seen) or (
        len(cols) == 1 and any(p.distinct_count < p.row_count - p.null_count for p in seen)
    )


def data_problem(row: dict[str, Any]) -> bool:
    """A key that can't be approved because of the rows, not because of how it is written: it can wait."""
    c = checks_of(row)
    return bool(c.get("columns")) and approval_problem(row) is not None


UNTIL_FIXED = "Set aside until the data is fixed"  # a key turned down only because of today's rows


def approval_problem(row: dict[str, Any]) -> str | None:
    """Why this key can't be approved, or None. Counts taken for other columns say nothing about these."""
    try:
        raw = _loads(row.get("columns_json"), [])
    except ValueError:
        raw = None
    if not isinstance(raw, list) or not raw or not all(isinstance(c, str) and c.strip() for c in raw):
        return 'List the key columns, like ["MBR_ID"].'
    cols = columns_of(row)
    if len({c.lower() for c in cols}) != len(cols):
        return "A column is listed twice."
    if row.get("kind") == "foreign":
        n = len(_loads(row.get("ref_columns_json"), []))
        if n != len(cols):
            return f"The other table's key has {n} columns; list the same number."
        c = checks_of(row)
        same = [x.lower() for x in c.get("columns") or []] == [x.lower() for x in cols]
        return str(c["problem"]) if same and c.get("problem") else None
    c = checks_of(row)
    if [x.lower() for x in c.get("columns") or []] != [x.lower() for x in cols]:
        return None
    blank, repeated = int(c.get("blank_rows") or 0), int(c.get("repeated_rows") or 0)
    if not blank and not repeated:
        return None if c.get("rows") else "The table is empty, so there's nothing to check the key against."
    found = [
        *([f"{blank:,} rows have no value"] if blank else []),
        *([f"{repeated:,} rows repeat a value that's already used"] if repeated else []),
    ]
    return f"{', '.join(cols)} can't be the primary key yet: {' and '.join(found)}. Fix the data first."
