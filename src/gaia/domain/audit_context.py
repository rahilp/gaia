"""Who is acting, through what, and as part of which request (D-110, D-111).

One context per app rerun, CLI command or job run, held in a ``ContextVar``. ``items.audit`` and
``items.run_event`` read it, so call sites don't pass session, request, run or correlation ids themselves.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

CHANNELS = ("app", "cli", "job", "system")
AUTH_HEADERS = "databricks_headers"  # app on Databricks: X-Forwarded-Email
AUTH_TOKEN = "databricks_token"  # CLI / job authenticated to Databricks as a user
AUTH_SP = "service_principal"  # CLI / job whose identity is a service principal
AUTH_LOCAL = "local_unverified"  # local adapter: --as, the app's act-as picker, LocalRuntime
AUTH_NONE = "missing_headers"  # app refusal: no signed-in user was forwarded
AUTH_DEMO_PREP = "demo_prep"  # dev-only scripted demo prep: a named stand-in, never verified (D-153)
VERIFIED = frozenset({AUTH_HEADERS, AUTH_TOKEN, AUTH_SP})


@dataclass(frozen=True)
class AuditContext:
    channel: str = "system"
    auth_method: str | None = None
    principal: str | None = None  # who this context authenticated (app user, CLI identity, job principal)
    session_id: str | None = None  # app browser session
    request_id: str | None = None  # one per app rerun / CLI invocation
    run_id: str | None = None  # gaia_runs.run_id while inside run_job
    platform_run_id: str | None = None  # Databricks job run id
    correlation_id: str | None = None  # app click -> job run -> rows the job writes
    requested_by: str | None = None  # job: who asked (a claim; the caller's own row is the record)
    roles: tuple[str, ...] | None = None
    reason: str | None = None

    @property
    def verified(self) -> bool:
        return self.auth_method in VERIFIED


_CTX: ContextVar[AuditContext] = ContextVar("gaia_audit_context", default=AuditContext())  # noqa: B039 (frozen)


def current() -> AuditContext:
    return _CTX.get()


@contextmanager
def bind(ctx: AuditContext | None = None, **changes: Any) -> Iterator[AuditContext]:
    """Set the context (``ctx``, else the current one) with ``changes`` for the block, then restore it."""
    base = ctx if ctx is not None else _CTX.get()
    if "roles" in changes and changes["roles"] is not None:
        changes["roles"] = tuple(changes["roles"])
    new = replace(base, **changes) if changes else base
    token = _CTX.set(new)
    try:
        yield new
    finally:
        _CTX.reset(token)


def update(**changes: Any) -> None:
    """Change the current context in place; only inside a ``bind()`` scope (job entry points)."""
    if "roles" in changes and changes["roles"] is not None:
        changes["roles"] = tuple(changes["roles"])
    _CTX.set(replace(_CTX.get(), **changes))


def new_id() -> str:
    return str(uuid.uuid4())


def _s(v: Any) -> str | None:
    return None if v in (None, "") else str(v)


def audit_fields(actor: str) -> dict[str, str | None]:
    """Columns for gaia_audit_log. Roles only when the row's actor is the context's principal."""
    c = _CTX.get()
    mine = bool(c.principal) and str(actor or "").lower() == str(c.principal).lower()
    return {
        "channel": c.channel,
        "auth_method": _s(c.auth_method),
        "session_id": _s(c.session_id),
        "request_id": _s(c.request_id),
        "run_id": _s(c.run_id),
        "correlation_id": _s(c.correlation_id),
        "roles_json": json.dumps(sorted(c.roles)) if mine and c.roles is not None else None,
    }


def run_event_fields() -> dict[str, str | None]:
    c = _CTX.get()
    return {
        "channel": c.channel,
        "auth_method": _s(c.auth_method),
        "request_id": _s(c.request_id),
        "correlation_id": _s(c.correlation_id),
        "requested_by": _s(c.requested_by),
        "platform_run_id": _s(c.platform_run_id),
    }


def job_parameters() -> dict[str, str]:
    """Lineage job parameters for a job this context starts: who asked and the correlation id.

    Who asked is the person the starting run names, or the person at the app or the CLI. A job that starts a
    job with nobody behind it (autopilot, a scheduled precheck) names nobody: its own identity is the job
    principal, not someone who asked, and on a workspace whose jobs run as a person it would put that person's
    name on work they never asked for (D-200). The same rule as ``run_job`` uses for its own record."""
    c = _CTX.get()
    who = c.requested_by or (c.principal if c.channel in ("app", "cli") else None)
    out = {"requested_by": who, "correlation_id": c.correlation_id}
    return {k: str(v) for k, v in out.items() if v}
