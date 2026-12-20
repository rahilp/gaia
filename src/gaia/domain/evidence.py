"""Audit evidence (D-102, D-103): which tables are evidence, and the canonical form their rows are hashed in.

A row's hash is taken over its normalized storage form, so a hash computed when the row is written equals one
computed after reading it back from SQLite or Delta. NULL fields are left out, so columns added later don't
change old hashes, and the table name is part of the hash, so a row can't be moved between tables. New columns
are hashed only when non-null; values for them must be strings so the stored form equals the hashed form (D-111).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

# Sealed tables -> the column that orders their rows in time.
SEALED_TABLES: dict[str, str] = {
    "gaia_audit_log": "event_at",
    "gaia_llm_calls": "called_at",
    "gaia_settings": "updated_at",
    "gaia_run_events": "event_at",
    "gaia_role_history": "recorded_at",  # insert time, so a baseline row never lands in a sealed window
    "gaia_access_log": "accessed_at",  # who saw customer values (D-123)
    "gaia_export_log": "exported_at",  # every file that left GAIA (D-124)
    "gaia_app_logs": "logged_at",  # gaia.* log records (D-148)
    "gaia_archive_log": "archived_at",  # daily archive batches (D-151)
    "gaia_masking_windows": "recorded_at",  # masking turned off and back on (D-150)
}
# Refuse UPDATE and DELETE; also the tables that live in audit.audit_schema when it is set (D-105).
APPEND_ONLY_TABLES: tuple[str, ...] = (*SEALED_TABLES, "gaia_audit_seals")
# Status boards GAIA updates: retention only, history in gaia_run_events and audit rows.
MUTABLE_EVIDENCE_TABLES: tuple[str, ...] = ("gaia_runs", "gaia_drift_events")
RETAINED_TABLES: tuple[str, ...] = (*APPEND_ONLY_TABLES, *MUTABLE_EVIDENCE_TABLES)
TIME_COLUMNS = frozenset(
    {
        "event_at",
        "called_at",
        "updated_at",
        "sealed_at",
        "from_at",
        "to_at",
        "started_at",
        "ended_at",
        "detected_at",
        "recorded_at",
        "valid_from",
        "valid_to",
        "accessed_at",
        "exported_at",
        "logged_at",
        "archived_at",
        "starts_at",
        "expires_at",
    }
)
RETENTION_DAYS = 2190  # 6 years (HIPAA 164.316(b)(2)(i)); also in migration core/0008
GENESIS = hashlib.sha256(b"gaia-audit-genesis").hexdigest()
ARCHIVE_INFIX = "__archived_"
_HASH_FIELDS = ("row_hash", "seal_hash")


def sha256(text: str | bytes) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def canonical_time(v: Any) -> str | None:
    """UTC with microseconds, fixed width, so string order is time order. Naive times are taken as UTC."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        dt = datetime(v.year, v.month, v.day)
    else:
        try:
            dt = datetime.fromisoformat(str(v).strip())
        except ValueError:
            return str(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _value(col: str, v: Any) -> Any:
    if isinstance(v, Enum):
        v = v.value
    if col in TIME_COLUMNS or isinstance(v, datetime | date):
        return canonical_time(v)
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)  # SQLite REAL and Delta DOUBLE give 0.0 for an int 0
    if isinstance(v, dict | list):
        return json.dumps(v, default=str)  # as both stores write it
    return v


def canonical(table: str | None, row: Mapping[str, Any]) -> bytes:
    fields = {
        k.lower(): _value(k.lower(), v)
        for k, v in row.items()
        if k.lower() not in _HASH_FIELDS and v is not None
    }
    if table:
        fields["_table"] = table
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def row_hash(table: str, row: Mapping[str, Any]) -> str:
    return sha256(canonical(table, row))


def _is_text(sql_type: str) -> bool:
    t = sql_type.strip().lower()
    return t in ("string", "text") or t.startswith(("varchar", "char"))


def known_columns(store: Any, table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Drop keys the table lacks: an app or job running before a migration still writes its rows."""
    types_of = getattr(store, "column_types", None)
    if not callable(types_of):
        return row
    cols = types_of(table)
    if not cols:
        return row
    return {k: v for k, v in row.items() if k.lower() in cols}


def stamp(store: Any, table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Set ``row_hash`` if the table has the column (it may not, before migration core/0008 runs).

    A number or bool bound for a text column is turned into the string the store would keep, first, so the hash
    taken now equals the one taken after reading the row back."""
    types_of = getattr(store, "column_types", None)
    types: dict[str, str] = types_of(table) if callable(types_of) else {}
    for k, v in row.items():
        if isinstance(v, bool | int | float | Decimal) and _is_text(types.get(k.lower(), "")):
            row[k] = str(v)
    if types_of is None or "row_hash" in types:
        row["row_hash"] = row_hash(table, row)
    return row


def storage_form(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row as it is hashed, NULLs kept (archive and evidence-pack lines): ``row_hash(table, line)`` gives
    the stored hash back."""
    return {k.lower(): (_value(k.lower(), v) if v is not None else None) for k, v in row.items()}


def content_fingerprint(rows: Iterable[Mapping[str, Any]]) -> tuple[int, str]:
    """(row count, order-free hash of the rows' content): compares a table with its archive copy."""
    hashes = sorted(sha256(canonical(None, r)) for r in rows)
    return len(hashes), sha256("\n".join(hashes))


def select_window(
    store: Any,
    table: str,
    where: dict[str, Any] | None = None,
    *,
    column: str,
    since: Any = None,
    until: Any = None,
) -> list[dict[str, Any]]:
    """``since <= column < until`` through the store's range read, or a full read filtered here (test fakes)."""
    fn = getattr(store, "select_window", None)
    if callable(fn):
        return list(fn(table, where, column=column, since=since, until=until))
    lo, hi = canonical_time(since), canonical_time(until)
    out = []
    for r in store.select(table, where):
        t = canonical_time(r.get(column))
        if (lo or hi) and t is None:
            continue
        if (lo and t < lo) or (hi and t >= hi):  # type: ignore[operator]
            continue
        out.append(r)
    return out
