"""Whose words a draft or an approved text holds. Gaia's percentage and its reasons are about what Gaia wrote: once a
person writes other words, neither says anything about them."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

WROTE = "{who} wrote these words"
TYPED = "typed by a person"
# The fields a reader reads as the text. A change to anything else leaves Gaia's reasons standing.
TEXT_OF: dict[str, tuple[str, ...]] = {
    "column_meaning": ("business_name", "description"),
    "table_meaning": ("business_name", "description"),
    "table_description": ("description", "grain"),
    "business_rule": ("statement",),
}


def rewritten(item_type: str, row: Mapping[str, Any], edits: Mapping[str, Any]) -> bool:
    return any(
        k in edits and str(edits[k] or "").strip() != str(row.get(k) or "").strip()
        for k in TEXT_OF.get(item_type, ())
    )


def by_a_person(item_type: str, row: Mapping[str, Any]) -> bool:
    if item_type not in TEXT_OF:
        return False
    if row.get("own_words"):  # said by the page's own copy of the row, which has no evidence
        return True
    raw = row.get("evidence_json") or row.get("evidence") or []
    try:
        lines = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return False
    end = WROTE.format(who="")
    return isinstance(lines, list) and any(str(x).endswith(end) or str(x) == TYPED for x in lines)
