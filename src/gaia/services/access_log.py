"""Who saw customer data values, and every file that left GAIA (D-123, D-124).

``record_view`` writes one ``gaia_access_log`` row per person, item and purpose per session (the app's browser
session, else the CLI command's request). ``record_export`` writes one ``gaia_export_log`` row per file served,
with the sha256 of the exact bytes. Both carry the slice-2 audit context (channel, auth method, session,
request, run and correlation ids, roles). Both tables are append-only, row-hashed and sealed.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

from gaia.adapters.base import StateStore
from gaia.domain import audit_context, evidence
from gaia.domain.enums import ActorType
from gaia.domain.review import Actor
from gaia.services import access, items

ACCESS_LOG = "gaia_access_log"
EXPORT_LOG = "gaia_export_log"


class AccessLogUnavailable(RuntimeError):
    """The view couldn't be recorded, so its values are withheld (fail closed)."""


@dataclass(frozen=True)
class Shown:
    column: str
    masked: bool
    sensitive: bool


class SessionDedupe:
    """Keys already logged in this process. Each app browser session lives in one process and gets a new
    session id per browser session or restart, so this gives one row per person per item per session.
    An evicted key is logged again, which is safe."""

    def __init__(self, cap: int = 200_000) -> None:
        self.cap = cap
        self._keys: OrderedDict[Hashable, None] = OrderedDict()
        self._lock = threading.Lock()

    def seen(self, key: Hashable) -> bool:
        with self._lock:
            if key in self._keys:
                self._keys.move_to_end(key)
                return True
            return False

    def add(self, key: Hashable) -> None:
        with self._lock:
            self._keys[key] = None
            self._keys.move_to_end(key)
            while len(self._keys) > self.cap:
                self._keys.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._keys.clear()


DEDUPE = SessionDedupe()


def _name(actor: str | Actor) -> str:
    return actor.name if isinstance(actor, Actor) else str(actor)


def _session_key() -> str:
    c = audit_context.current()
    return str(c.session_id or c.request_id or "")


def _context(actor: str) -> dict[str, Any]:
    f = audit_context.audit_fields(actor)
    return {
        "actor_type": ActorType.USER.value,
        "channel": f["channel"],
        "auth_method": f["auth_method"],
        "session_id": f["session_id"],
        "request_id": f["request_id"],
        "run_id": f["run_id"],
        "correlation_id": f["correlation_id"],
        "roles_json": f["roles_json"],
    }


def record_view(
    store: StateStore,
    actor: str | Actor,
    *,
    dedupe: SessionDedupe = DEDUPE,
    **view: Any,
) -> str | None:
    """Log that ``actor`` was shown values (or, for ``audit_view``, opened the audit log); ``view`` is what
    ``_view`` takes. Returns the new row's id, or None if this session already logged it. Raises
    ``AccessLogUnavailable`` when the row can't be written: the caller withholds values."""
    return next(iter(record_views(store, actor, [view], dedupe=dedupe)), None)


def record_views(
    store: StateStore, actor: str | Actor, views: list[dict[str, Any]], *, dedupe: SessionDedupe = DEDUPE
) -> list[str]:
    """``record_view`` for everything one page shows, in one write: a page doesn't wait for each table's row."""
    new: dict[Hashable, dict[str, Any]] = {}
    for v in views:
        key, row = _view(_name(actor), **v)
        if not dedupe.seen(key):
            new.setdefault(key, row)
    if not new:
        return []
    try:
        if not store.table_exists(ACCESS_LOG):
            raise AccessLogUnavailable("the access log doesn't exist yet: finish setup (core migration 0011)")
        rows = [
            evidence.known_columns(store, ACCESS_LOG, {k: x for k, x in r.items() if x is not None})
            for r in new.values()
        ]
        store.insert(ACCESS_LOG, [evidence.stamp(store, ACCESS_LOG, r) for r in rows])
    except AccessLogUnavailable:
        raise
    except Exception as e:
        raise AccessLogUnavailable(f"couldn't record this view: {type(e).__name__}") from e
    for key in new:
        dedupe.add(key)
    return [str(r["access_id"]) for r in rows]


def _view(
    name: str,
    *,
    purpose: str,
    entity_type: str,
    entity_id: str,
    entity_version: int | None = None,
    asset_id: str | None = None,
    shown: list[Shown],
    row_count: int,
    masking_on: bool,
    masking_off_id: str | None = None,
    detail: dict[str, Any] | None = None,
    masked: bool | None = None,
    dedupe_extra: Hashable = None,
) -> tuple[Hashable, dict[str, Any]]:
    """One view as a row, and the key that says whether this session logged it already. ``masking_off_id``: the
    window masking was off under (D-150); ``detail``: what was asked for (audit views: source and filters);
    ``masked`` overrides the computed flag."""
    # a view under a different masking state is a new view (D-150)
    key = (
        _session_key(),
        name.lower(),
        entity_type,
        str(entity_id),
        purpose,
        dedupe_extra,
        bool(masking_on),
        masking_off_id,
    )
    return key, {
        "access_id": items.new_id(),
        "accessed_at": items.now(),
        "actor": name,
        **_context(name),
        "purpose": purpose,
        "entity_type": entity_type,
        "entity_id": str(entity_id),
        "entity_version": entity_version,
        "asset_id": asset_id,
        "columns_json": json.dumps(
            [{"column": s.column, "masked": s.masked, "sensitive": s.sensitive} for s in shown]
        ),
        "masked": (bool(shown) and all(s.masked for s in shown)) if masked is None else masked,
        "masking_on": masking_on,
        "row_count": int(row_count),
        "masking_off_id": masking_off_id,
        "detail_json": json.dumps(detail, sort_keys=True, default=str) if detail is not None else None,
    }


def record_denial(
    store: StateStore,
    actor: str | Actor,
    *,
    entity_type: str,
    entity_id: str,
    purpose: str,
    dedupe: SessionDedupe = DEDUPE,
) -> None:
    """One ``denied:view_values`` audit row per person, item and purpose per session (D-125)."""
    name = _name(actor)
    key = ("denied", _session_key(), name.lower(), entity_type, str(entity_id), purpose)
    if dedupe.seen(key):
        return
    access.record(
        store,
        actor,
        action="view_values",
        required=access.VALUES_REQUIRED,
        message=f"values withheld ({purpose}): needs {access.VALUES_REQUIRED}",
        entity_type=entity_type,
        entity_id=str(entity_id),
    )
    dedupe.add(key)


def fingerprint(content: bytes | str) -> tuple[bytes, str]:
    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    return data, hashlib.sha256(data).hexdigest()


def record_export(
    store: StateStore,
    actor: str | Actor,
    *,
    what: str,
    fmt: str,
    file_name: str,
    content: bytes | str,
    items_: list[dict[str, Any]] | None = None,
    includes_values: bool,
    destination: str = "download",
    strict: bool = True,
) -> str:
    """Log a file leaving GAIA. Returns the sha256 of the bytes (text is UTF-8 encoded first, as served).
    ``strict``: raise if the row can't be written, so nothing is served unlogged."""
    data, digest = fingerprint(content)
    name = _name(actor)
    row: dict[str, Any] = {
        "export_id": items.new_id(),
        "exported_at": items.now(),
        "actor": name,
        **_context(name),
        "what": what,
        "format": fmt,
        "file_name": file_name,
        "destination": destination,
        "items_json": json.dumps(items_ or [], default=str, sort_keys=True),
        "sha256": digest,
        "size_bytes": len(data),
        "includes_values": includes_values,
    }
    try:
        if not store.table_exists(EXPORT_LOG):
            raise AccessLogUnavailable("the export log doesn't exist yet: finish setup (core migration 0011)")
        store.insert(EXPORT_LOG, [evidence.stamp(store, EXPORT_LOG, row)])
    except Exception as e:
        if strict:
            if isinstance(e, AccessLogUnavailable):
                raise
            raise AccessLogUnavailable(f"couldn't record this export: {type(e).__name__}") from e
    return digest
