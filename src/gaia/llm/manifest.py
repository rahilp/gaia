"""What a prompt sends to the model, as names and counts only (D-133): never values.

``manifest_of`` walks a prompt's context: the tables and columns in it, how many sample values it carries, and
which columns had their values masked or their statistics withheld. The gateway stores the result with the call.
"""

from __future__ import annotations

import re
from typing import Any

_TABLE_KEYS = ("table", "asset_id", "asset", "source_asset")
_REF_KEYS = (
    "upstream_tables",
    "downstream_tables",
    "sources",
    "left_asset",
    "right_asset",
    "base_asset",
    "driving_source",
    "target",
)
_COLUMN_LISTS = ("columns",)
_NAME_KEYS = ("name", "column", "column_name")
_SAMPLE_KEYS = frozenset(
    {
        "top_values",
        "samples",
        "sample_values",
        "examples",
        "values",
        "codes",
        "failing_rows",
        "observed_codes",
    }
)
_THREE_PART = re.compile(r"^[A-Za-z_][\w$-]*\.[A-Za-z_][\w$-]*\.[A-Za-z_][\w$-]*$")


def _table_of(d: dict[str, Any]) -> str | None:
    for k in _TABLE_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def _refs(v: Any, out: set[str]) -> None:
    if isinstance(v, str) and _THREE_PART.match(v.strip()):
        out.add(v.strip())
    elif isinstance(v, list | tuple):
        for x in v:
            _refs(x, out)
    elif isinstance(v, dict):
        t = _table_of(v)
        if t and _THREE_PART.match(t):
            out.add(t)


def _count_samples(v: Any) -> int:
    n = 0
    if isinstance(v, dict):
        for k, x in v.items():
            if str(k).lower() in _SAMPLE_KEYS and isinstance(x, list | tuple):
                n += len(x)
            else:
                n += _count_samples(x)
    elif isinstance(v, list | tuple):
        n += sum(_count_samples(x) for x in v)
    return n


def manifest_of(context: dict[str, Any]) -> dict[str, Any]:
    tables: list[str] = []
    referenced: set[str] = set()
    columns: list[str] = []
    masked: list[str] = []
    withheld: list[str] = []

    def walk(v: Any, table: str | None) -> None:
        if isinstance(v, dict):
            t = _table_of(v) or table
            for k in _REF_KEYS:
                if k in v:
                    _refs(v[k], referenced)
            for key in _COLUMN_LISTS:
                cols = v.get(key)
                if isinstance(cols, list) and cols and any(isinstance(c, dict) for c in cols):
                    if t and t not in tables:
                        tables.append(t)
                    for c in cols:
                        if not isinstance(c, dict):
                            continue
                        name = next((str(c[k]) for k in _NAME_KEYS if c.get(k)), None)
                        if not name:
                            continue
                        full = f"{t}.{name}" if t else name
                        if full not in columns:
                            columns.append(full)
                        if c.get("values_masked") is True and full not in masked:
                            masked.append(full)
                        stats = c.get("stats")
                        if isinstance(stats, dict) and "min" not in stats and full not in withheld:
                            withheld.append(full)
            for k, x in v.items():
                if k in _COLUMN_LISTS:
                    continue
                walk(x, t)
        elif isinstance(v, list | tuple):
            for x in v:
                walk(x, table)

    walk(context, None)
    return {
        "tables": tables,
        "referenced_tables": sorted(referenced - set(tables)),
        "columns": columns,
        "sample_values_sent": _count_samples(context),
        "masked_columns": masked,
        "withheld_columns": withheld,
    }


_LISTS = ("tables", "columns", "masked_columns", "withheld_columns")


def merge(base: dict[str, Any], extra: dict[str, Any] | None) -> dict[str, Any]:
    """``base`` (from ``manifest_of``) plus what the call site states it sent: lists are unioned, the sample
    count is the larger of the two, other keys from ``extra`` win."""
    if not extra:
        return base
    out = {**base, **{k: v for k, v in extra.items() if k not in _LISTS and k != "sample_values_sent"}}
    for k in _LISTS:
        if k in extra:
            out[k] = list(dict.fromkeys([*(base.get(k) or []), *(extra.get(k) or [])]))
    if "sample_values_sent" in extra:
        out["sample_values_sent"] = max(
            int(base.get("sample_values_sent") or 0), int(extra["sample_values_sent"])
        )
    if "tables" in extra:
        out["referenced_tables"] = sorted(set(out.get("referenced_tables") or []) - set(out["tables"]))
    return out
