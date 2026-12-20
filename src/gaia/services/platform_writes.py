"""Every write GAIA makes to the customer's platform has an attempt row and an outcome row (D-128).

``platform_write`` writes ``platform:<op>`` with outcome ``attempt`` before the write (no row, no write: it fails
closed), then ``done`` or ``failed`` (with a scrubbed error) after. The outcome names the attempt in
``after.attempt``, so verify's ``unresolved_attempts`` reports an attempt that never got one as
``platform_write_unconfirmed``. A platform write is never inside ``items.atomic``: a rollback would erase its
attempt row while the platform change stayed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gaia.adapters.base import StateStore
from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import items

if TYPE_CHECKING:
    from gaia.services.container import Gaia

log = logging.getLogger(__name__)

PREFIX = "platform:"


class PlatformWriteInTransaction(RuntimeError):
    """A platform write was started inside ``items.atomic``."""


@dataclass
class Write:
    attempt_id: str
    op: str
    result: dict[str, Any] = field(default_factory=dict)

    def note(self, **kv: Any) -> None:
        """Facts for the outcome row (row counts, versions, ids): kept on done and on failed."""
        self.result.update(kv)


@contextmanager
def platform_write(
    store: StateStore,
    *,
    actor: str,
    actor_type: ActorType | str = ActorType.SERVICE,
    entity_type: str,
    entity_id: str,
    op: str,
    target: dict[str, Any],
    before: Any = None,
    intended: Any = None,
    approval_ref: str | None = None,
    critical: Callable[[BaseException, Write], None] | None = None,
) -> Iterator[Write]:
    if items.in_transaction():
        raise PlatformWriteInTransaction(
            f"platform write {op} on {entity_type} {entity_id} inside a transaction"
        )
    kw: dict[str, Any] = dict(
        actor=actor,
        actor_type=actor_type,
        entity_type=entity_type,
        entity_id=str(entity_id),
        action=PREFIX + op,
    )
    after: dict[str, Any] = {"target": target}
    if intended is not None:
        after["intended"] = intended
    if approval_ref:
        after["approval"] = approval_ref
    attempt = items.audit(store, outcome="attempt", before=before, after=after, **kw)  # fail closed
    w = Write(attempt, op)
    try:
        yield w
    except BaseException as e:
        try:
            items.audit(
                store,
                outcome="failed",
                before=before,
                after={"attempt": attempt, "target": target, "error": scrub_error(e, 500), **w.result},
                **kw,
            )
        except Exception as le:
            log.warning("couldn't record the failed %s on %s %s: %s", op, entity_type, entity_id, le)
        if critical is not None and isinstance(e, Exception):
            try:
                critical(e, w)
            except Exception as ce:
                log.error("critical handler for %s on %s failed: %s", op, entity_id, scrub_error(ce))
        raise
    try:
        items.audit(
            store,
            outcome="done",
            before=before,
            after={"attempt": attempt, "target": target, **w.result},
            **kw,
        )
    except Exception as le:  # the write landed; verify reports the attempt as unconfirmed
        log.warning("couldn't record the done %s on %s %s: %s", op, entity_type, entity_id, le)


def gaia_principals(g: Gaia) -> set[str]:
    """Identities GAIA writes to the platform as: the trusted list, plus the publisher's own principal."""
    from gaia.services.platform_audit import known_principals

    out = set(known_principals(g))
    p = getattr(g.publisher, "principal", None)
    if p:
        out.add(str(p).lower())
    return out
