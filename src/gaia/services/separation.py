"""Separation of duties (D-134).

Two-person controls (a business rule's statement and SQL; a breaking pipeline change's impact and code; a full
refresh's owner and engineer) refuse the same person for both halves: a ``denied:*`` row with
``separation_of_duties``. An admin may give both, flagged, unless ``review.two_people`` is on (D-255). Other self-approvals and admin overrides are allowed but flagged on their audit row
(``sod_exception``) and listed by ``exceptions``.
"""

from __future__ import annotations

from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain.enums import Role
from gaia.domain.review import (
    ADMIN_OVERRIDE,
    ON_BEHALF,
    SELF_APPROVAL,
    SELF_CERTIFIED,
    SELF_GRANT,
    SELF_PROMOTION,
    Actor,
    Approval,
    OnBehalf,
)
from gaia.services import access, items

__all__ = [
    "ADMIN_OVERRIDE",
    "EXCEPTIONS_VIEW",
    "ON_BEHALF",
    "SELF_APPROVAL",
    "SELF_CERTIFIED",
    "SELF_GRANT",
    "SELF_PROMOTION",
    "exceptions",
    "override_for",
    "refresh_exceptions_view",
    "second_person",
]

EXCEPTIONS_VIEW = "gaia_v_approval_exceptions"
_VIEW_COLS = (
    "event_id",
    "event_at",
    "actor",
    "entity_type",
    "entity_id",
    "action",
    "sod_exception",
    "approval_kind",
    "acting_for",
    "on_behalf_method",
    "evidence_ref",
    "override_of",
    "reason",
)


def second_person(
    store: StateStore,
    actor: Actor,
    first_by: set[str | None],
    *,
    action: str,
    entity_type: str,
    entity_id: str,
    what: str,
    alone: bool = False,
) -> tuple[str, ...]:
    """Refuse ``actor`` if they gave (or were named as agreeing to) the first half. ``alone``: they may give both
    (an admin, D-255). Returns what to flag on the approval."""
    names = {str(n).lower() for n in first_by if n}
    if actor.name.lower() not in names:
        return ()
    if alone:
        return (SELF_APPROVAL,)
    raise access.deny(
        store,
        actor,
        action=action,
        required="a second person",
        message=f"You gave the first approval of {what}, so someone else has to give the second.",
        entity_type=entity_type,
        entity_id=entity_id,
        extra={"separation_of_duties": True, "first_half_by": sorted(names)},
    )


def override_for(
    kind: str,
    roles: set[Role],
    need: str | Role,
    row: Row | None,
    on_behalf: OnBehalf | None = None,
    exceptions: tuple[str, ...] = (),
) -> Approval:
    """The decision's approval fields: an admin deciding where the owner role is needed is an override of the
    owner (allowed, flagged)."""
    need_role = Role(need) if not isinstance(need, Role) else need
    override = need_role == Role.OWNER and Role.OWNER not in roles and Role.ADMIN in roles
    of = (str((row or {}).get("assigned_to") or "") or "owner role") if override else None
    return Approval(kind=kind, on_behalf=on_behalf, override=override, override_of=of, exceptions=exceptions)


def refresh_exceptions_view(store: StateStore) -> None:
    cols = store.column_types("gaia_audit_log") if hasattr(store, "column_types") else {}
    if cols and "sod_exception" not in cols:
        return  # before migration core/0012
    sql = f"SELECT {', '.join(_VIEW_COLS)} FROM {store.qualified('gaia_audit_log')} WHERE sod_exception IS NOT NULL"
    store.create_or_replace_view(EXCEPTIONS_VIEW, sql)


def _one(r: Row) -> dict[str, Any]:
    return {k: r.get(k) for k in _VIEW_COLS}


def exceptions(
    store: StateStore, since: Any = None, limit: int = 500, *, until: Any = None
) -> list[dict[str, Any]]:
    """Flagged approvals (admin overrides, on-behalf, self-certification, self-promotion, self-grant) and
    refused same-person second halves, newest first. ``since``/``until`` read only that window of the log."""
    from gaia.domain import evidence

    if not store.table_exists("gaia_audit_log"):
        return []
    if since is not None or until is not None:
        rows = evidence.select_window(
            store, "gaia_audit_log", None, column="event_at", since=since, until=until
        )
        flagged = [r for r in rows if r.get("sod_exception")]
    else:
        try:
            flagged = store.select(EXCEPTIONS_VIEW) if store.table_exists(EXCEPTIONS_VIEW) else []
        except Exception:
            flagged = []
        rows = store.select("gaia_audit_log")
        if not flagged:
            flagged = [r for r in rows if r.get("sod_exception")]
    out = [_one(r) for r in flagged]
    for r in rows:
        if not str(r.get("action") or "").startswith("denied:"):
            continue
        after = items.loads(r.get("after_json"), {}) or {}
        if isinstance(after, dict) and after.get("separation_of_duties"):
            out.append({**_one(r), "sod_exception": "blocked_same_person"})
    out.sort(key=lambda r: str(r.get("event_at") or ""), reverse=True)
    return out[:limit]
