"""Refusals are evidence (D-114): every role check that says no writes one ``denied:<action>`` audit row.

Raise sites call ``deny`` (writes the row, marks the exception audited). Safety nets at the edges (the app
model, the CLI, ``run_job``) call ``note_unaudited`` so a refusal raised without ``deny`` is still logged once.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from gaia.adapters.base import StateStore
from gaia.domain.enums import ActorType
from gaia.domain.review import Actor

log = logging.getLogger(__name__)


class PermissionDenied(PermissionError):
    def __init__(self, *args: Any, required: str = "", audited: bool = False) -> None:
        super().__init__(*args)
        self.required = required
        self.audited = audited


def _who(actor: str | Actor | None) -> tuple[str, list[str]]:
    if isinstance(actor, Actor):
        return actor.name, list(actor.groups)
    return str(actor or "(none)"), []


def record(
    store: StateStore,
    actor: str | Actor | None,
    *,
    action: str,
    required: str,
    message: str,
    entity_type: str = "access",
    entity_id: str = "",
    extra: dict[str, Any] | None = None,
) -> None:
    """One ``denied:<action>`` row. Never raises: a refusal must not turn into a different error. ``extra``
    adds facts to the row (a separation-of-duties refusal names the first half's approver, D-134)."""
    from gaia.services import items

    name, groups = _who(actor)
    try:
        items.audit(
            store,
            actor=name,
            actor_type=ActorType.USER,
            entity_type=entity_type,
            entity_id=str(entity_id or ""),
            action=f"denied:{action}",
            after={"required": required, "message": str(message)[:300], "groups": groups, **(extra or {})},
        )
    except Exception as e:
        log.warning("couldn't record the refusal of %s for %s: %s", action, name, e)


def deny(
    store: StateStore,
    actor: str | Actor | None,
    *,
    action: str,
    required: str,
    message: str,
    entity_type: str = "access",
    entity_id: str = "",
    exc: type[PermissionDenied] = PermissionDenied,
    extra: dict[str, Any] | None = None,
) -> PermissionDenied:
    """Record the refusal and return the exception to raise."""
    record(
        store,
        actor,
        action=action,
        required=required,
        message=message,
        entity_type=entity_type,
        entity_id=entity_id,
        extra=extra,
    )
    return exc(message, required=required, audited=True)


def is_refusal(e: BaseException) -> bool:
    """A role refusal: PermissionDenied, or a PermissionError raised without an OS errno."""
    return isinstance(e, PermissionDenied) or (
        isinstance(e, PermissionError) and getattr(e, "errno", None) is None
    )


def note_unaudited(store: StateStore, actor: str | Actor | None, e: BaseException, *, action: str) -> None:
    """Safety net: log a refusal that its raise site didn't, once. An OS permission error (a file or folder
    the process can't write: errno set) is not a role refusal and isn't logged as one."""
    if not is_refusal(e) or getattr(e, "audited", False):
        return
    record(store, actor, action=action, required=getattr(e, "required", "") or "", message=str(e))
    with contextlib.suppress(AttributeError):
        e.audited = True  # type: ignore[attr-defined]


# Who may see customer data values (D-125). The auditor role (slice 5) is deliberately not here.
VALUE_ROLES = frozenset({"admin", "engineer", "owner", "data_viewer"})
VALUES_REQUIRED = "data_viewer, engineer, owner or admin"  # for the log
WHO_SEES = "an engineer, an admin, the table's owner, or someone an admin made a Data viewer"  # for people


def can_view_values(roles: Any) -> bool:
    return any(str(getattr(r, "value", r)) in VALUE_ROLES for r in roles or ())
