"""Masking off, for a time-limited window with a reason (D-150).

Masking (``privacy.mask_pii``) is on unless an admin turns it off: a required reason and an expiry (default
24 hours, at most ``privacy.masking_off_max_hours``). ``gaia_masking_windows`` (append-only, sealed) holds an
``off`` row per window and the ``on`` row that ends it, by hand (``manual``) or at expiry (``expired``, written
when the state is next read or by the daily archive job). ``mask_pii: false`` in gaia.yaml or in saved settings
is ignored: the effective value is always "no window open".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import audit_context, evidence
from gaia.domain.config import GaiaConfig
from gaia.domain.enums import ActorType
from gaia.domain.review import MASKING_OFF, Actor, Approval
from gaia.services import items

log = logging.getLogger(__name__)

TABLE = "gaia_masking_windows"
SERVICE = "gaia:masking"
CACHE_S = 30.0


@dataclass(frozen=True)
class MaskingState:
    on: bool = True
    masking_off_id: str | None = None
    reason: str | None = None
    actor: str | None = None
    starts_at: str | None = None
    expires_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "on": self.on,
            "masking_off_id": self.masking_off_id,
            "reason": self.reason,
            "actor": self.actor,
            "starts_at": self.starts_at,
            "expires_at": self.expires_at,
        }


def _has(store: StateStore) -> bool:
    try:
        return bool(store.table_exists(TABLE))
    except Exception:
        return False


def windows(store: StateStore, limit: int | None = None) -> list[Row]:
    """Every row, newest first."""
    if not _has(store):
        return []
    rows = store.select(TABLE)
    rows.sort(key=lambda r: evidence.canonical_time(r.get("recorded_at")) or "", reverse=True)
    return rows[:limit] if limit else rows


def _open_window(store: StateStore) -> Row | None:
    """The latest ``off`` row with no ``on`` row for it."""
    rows = windows(store)
    ended = {str(r.get("masking_off_id")) for r in rows if r.get("state") == "on"}
    for r in rows:
        if r.get("state") == "off" and str(r.get("masking_off_id")) not in ended:
            return r
    return None


def was_off(store: StateStore, when: Any) -> bool:
    """Whether masking was off at ``when``, so that what Gaia kept then holds real values. Unknown: it may."""
    at = evidence.canonical_time(when)
    if not at:
        return True
    rows = windows(store)
    ended = {
        str(r.get("masking_off_id")): evidence.canonical_time(r.get("recorded_at")) or ""
        for r in rows
        if r.get("state") == "on"
    }
    for r in rows:
        if r.get("state") == "off":
            until = evidence.canonical_time(r.get("expires_at")) or at
            until = min(until, ended.get(str(r.get("masking_off_id")), until))
            if (evidence.canonical_time(r.get("starts_at")) or "") <= at <= until:
                return True
    return False


def current(g: Any, now: datetime | None = None) -> MaskingState:
    """Masking now: off only inside an open window that hasn't expired. Never expires anything itself."""
    now = now or items.now()
    try:
        w = _open_window(g.store if hasattr(g, "store") else g)
    except Exception as e:  # unreadable: masking stays on (fail closed)
        log.warning("couldn't read masking windows: %s", type(e).__name__)
        return MaskingState()
    if w is None or (evidence.canonical_time(w.get("expires_at")) or "") <= (
        evidence.canonical_time(now) or ""
    ):
        return MaskingState()
    return MaskingState(
        on=False,
        masking_off_id=str(w["masking_off_id"]),
        reason=w.get("reason"),
        actor=w.get("actor"),
        starts_at=evidence.canonical_time(w.get("starts_at")),
        expires_at=evidence.canonical_time(w.get("expires_at")),
    )


def _row(state: str, masking_off_id: str, actor: str, **extra: Any) -> Row:
    ctx = audit_context.current()
    row: Row = {
        "window_id": items.new_id(),
        "recorded_at": items.now(),
        "masking_off_id": masking_off_id,
        "state": state,
        "actor": actor,
        "channel": ctx.channel,
        "auth_method": ctx.auth_method,
        "session_id": ctx.session_id,
        "request_id": ctx.request_id,
        "correlation_id": ctx.correlation_id,
        **extra,
    }
    return {k: v for k, v in row.items() if v is not None}


def _name(actor: str | Actor) -> str:
    return actor.name if isinstance(actor, Actor) else str(actor)


def _file_cfg(g: Any) -> GaiaConfig:
    return g.extras.get("file_cfg") or g.cfg


def turn_off(
    g: Any, actor: str | Actor, *, reason: str, hours: float | None = None, approved_by: str = ""
) -> MaskingState:
    """Open a window. The caller checks the admin role. Needs a reason; refused if one is open already.
    ``approved_by``: who agreed, as the admin names them. It is listed as an exception for the auditor, because
    one person's word is all Gaia has for it (D-227)."""
    store: StateStore = g.store
    if not _file_cfg(g).privacy.allow_masking_off or not g.cfg.privacy.allow_masking_off:
        raise ValueError(
            "Masking can't be turned off in this installation (privacy.allow_masking_off is false)."
        )
    if not (reason or "").strip():
        raise ValueError("Enter why masking is being turned off. It is saved in the audit log.")
    if not _has(store):
        raise ValueError("Finish setup first (core migration 0013). Masking windows can't be recorded yet.")
    top = int(g.cfg.privacy.masking_off_max_hours)
    h = float(hours) if hours is not None else float(min(24, top))
    if not 0 < h <= top:
        raise ValueError(f"Masking can be off for at most {top} hour(s) (privacy.masking_off_max_hours).")
    expire_due(g)
    if not current(g).on:
        raise ValueError("Masking is already off. Turn it back on first to open a new window.")
    now = items.now()
    mid = items.new_id()
    name = _name(actor)
    expires = now + timedelta(hours=h)
    said = reason.strip()
    if approved_by.strip():
        said = f"{said.rstrip('.')}. Approved by {approved_by.strip()}, as {name} says."
    row = _row("off", mid, name, reason=said, starts_at=now, expires_at=expires)

    def apply() -> None:
        store.insert(TABLE, [evidence.stamp(store, TABLE, items.existing(store, TABLE, row))])

    items.logged_change(
        store,
        apply,
        actor=name,
        actor_type=ActorType.USER,
        entity_type="settings",
        entity_id="privacy.mask_pii",
        action="masking_off",
        before={"mask_pii": True},
        after={"masking_off_id": mid, "expires_at": evidence.canonical_time(expires), "hours": h},
        reason=said,
        approval=Approval(kind="masking_off", exceptions=(MASKING_OFF,)),
    )
    invalidate(g)
    return current(g)


def turn_on(g: Any, actor: str | Actor, *, reason: str = "", ended: str = "manual") -> MaskingState:
    """End the open window (a no-op when masking is on)."""
    store: StateStore = g.store
    w = _open_window(store) if _has(store) else None
    if w is None:
        return MaskingState()
    name = _name(actor)
    mid = str(w["masking_off_id"])
    row = _row("on", mid, name, reason=(reason or "").strip() or None, ended_reason=ended)

    def apply() -> None:
        store.insert(TABLE, [evidence.stamp(store, TABLE, items.existing(store, TABLE, row))])

    items.logged_change(
        store,
        apply,
        actor=name,
        actor_type=ActorType.SERVICE if name == SERVICE else ActorType.USER,
        entity_type="settings",
        entity_id="privacy.mask_pii",
        action="masking_on",
        before={"masking_off_id": mid, "expires_at": evidence.canonical_time(w.get("expires_at"))},
        after={"mask_pii": True, "masking_off_id": mid, "ended": ended},
        reason=(reason or "").strip() or None,
    )
    invalidate(g)
    return MaskingState()


def expire_due(g: Any, now: datetime | None = None) -> dict[str, Any]:
    """Turn masking back on if the open window has expired. Idempotent (checks before writing)."""
    store: StateStore = g.store if hasattr(g, "store") else g
    now = now or items.now()
    try:
        w = _open_window(store) if _has(store) else None
    except Exception:
        return {"expired": None}
    if w is None:
        return {"expired": None}
    if (evidence.canonical_time(w.get("expires_at")) or "") > (evidence.canonical_time(now) or ""):
        return {"expired": None, "open": str(w["masking_off_id"])}
    holder = g if hasattr(g, "store") else _Bare(store)
    turn_on(holder, SERVICE, reason="the masking-off window expired", ended="expired")
    return {"expired": str(w["masking_off_id"])}


@dataclass
class _Bare:
    store: StateStore
    extras: dict[str, Any] | None = None


def apply(cfg: GaiaConfig, store: StateStore, now: datetime | None = None) -> GaiaConfig:
    """``cfg`` with ``mask_pii`` set from the windows: on unless one is open (file and saved values ignored)."""
    expire_due(_Bare(store), now)
    st = current(_Bare(store), now)
    if cfg.privacy.mask_pii == st.on:
        return cfg
    out = cfg.model_copy(deep=True)
    out.privacy.mask_pii = st.on
    return out


def invalidate(g: Any) -> None:
    extras = getattr(g, "extras", None)
    if isinstance(extras, dict):
        extras.pop("_masking", None)


def _expired(st: MaskingState, now: datetime | None = None) -> bool:
    return not st.on and (st.expires_at or "") <= (evidence.canonical_time(now or items.now()) or "")


def _arm(g: Any, st: MaskingState) -> None:
    """Turn ``mask_pii`` back on in memory at the window's expiry, so a long job or an idle app doesn't keep
    showing unmasked values past it; the ``expired`` row is written by the next read or the daily job."""
    import threading

    extras = getattr(g, "extras", None)
    if not isinstance(extras, dict) or st.on or not st.expires_at:
        return
    prior = extras.get("_masking_timer")
    if prior and prior[0] == st.masking_off_id:
        return
    if prior:
        prior[1].cancel()
    try:
        left = (datetime.fromisoformat(st.expires_at) - items.now()).total_seconds()
    except (TypeError, ValueError):
        left = 0.0

    def fire() -> None:
        extras.pop("_masking", None)
        g.cfg.privacy.mask_pii = True  # in place: code holding this cfg sees it too

    t = threading.Timer(max(left, 0.0), fire)
    t.daemon = True
    extras["_masking_timer"] = (st.masking_off_id, t)
    t.start()


def refresh(g: Any, *, force: bool = False) -> MaskingState:
    """Set ``g.cfg.privacy.mask_pii`` from the windows (expiring a due one); cached for 30 seconds, never past
    the open window's expiry."""
    import time

    cached = g.extras.get("_masking") if isinstance(getattr(g, "extras", None), dict) else None
    if cached and not force and time.monotonic() - cached[0] < CACHE_S and not _expired(cached[1]):
        st: MaskingState = cached[1]
    else:
        try:
            expire_due(g)
        except Exception as e:  # a read must not fail on it; masking stays as read below
            log.warning("couldn't expire the masking window: %s", type(e).__name__)
        st = current(g)
        if isinstance(getattr(g, "extras", None), dict):
            g.extras["_masking"] = (time.monotonic(), st)
    if g.cfg.privacy.mask_pii != st.on:
        g.cfg = g.cfg.model_copy(deep=True)
        g.cfg.privacy.mask_pii = st.on
    _arm(g, st)
    return st


def ignored_overrides(g: Any) -> dict[str, Any]:
    """Core setup: ``mask_pii: false`` in gaia.yaml or in a saved privacy setting is no longer applied; one
    ``masking_override_ignored`` audit row says so (once per value found)."""
    from gaia.services import settings as settings_svc

    found: dict[str, Any] = {}
    if not _file_cfg(g).privacy.mask_pii:
        found["gaia.yaml"] = False
    try:
        saved = settings_svc.saved(g.store).get("privacy", {})
    except Exception:
        saved = {}
    if "mask_pii" in saved and not saved["mask_pii"]:
        found["saved_settings"] = False
    if not found:
        return {}
    prior = [
        r
        for r in g.store.select(
            "gaia_audit_log", {"entity_id": "privacy.mask_pii", "action": "masking_override_ignored"}
        )
    ]
    if any(items.loads(r.get("before_json"), {}) == found for r in prior):
        return found
    log.warning("privacy.mask_pii: false is ignored: masking goes off only through a time-limited window")
    items.audit(
        g.store,
        actor=SERVICE,
        actor_type=ActorType.SERVICE,
        entity_type="settings",
        entity_id="privacy.mask_pii",
        action="masking_override_ignored",
        before=found,
        after={"mask_pii": True},
        reason="masking goes off only through a time-limited window with a reason (D-150)",
    )
    return found
