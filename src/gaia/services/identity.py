"""Who the CLI or a job acts as (D-110): on Databricks the authenticated identity, locally the unverified ``--as``."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

from gaia.domain import audit_context as ac
from gaia.domain.review import Actor
from gaia.services import access


@dataclass(frozen=True)
class Identity:
    actor: Actor
    auth_method: str
    verified: bool


def on_databricks(g: Any) -> bool:
    return str(getattr(g.cfg, "adapter", "")) == "databricks"


def _principal(g: Any) -> str:
    try:
        return str(g.runtime.current_principal())
    except Exception:  # tests and local runs may have no runtime
        return "gaia-job"


def _norm(name: str) -> str:
    """An email-style principal in lower case, so one person has one id (D-149)."""
    name = (name or "").strip()
    return name.lower() if "@" in name else name


def runtime_identity(g: Any) -> Identity:
    """The identity the process authenticated as: the job principal or the CLI user."""
    name = _norm(_principal(g))
    if not on_databricks(g):
        return Identity(Actor(name=name), ac.AUTH_LOCAL, False)
    groups_of = getattr(g.runtime, "current_groups", None)
    try:
        groups = list(groups_of()) if callable(groups_of) else []
    except Exception:
        groups = []
    kind_of = getattr(g.runtime, "principal_kind", None)
    kind = kind_of() if callable(kind_of) else "user"
    method = ac.AUTH_SP if kind == "service_principal" else ac.AUTH_TOKEN
    return Identity(Actor(name=name, groups=groups), method, True)


def cli_identity(g: Any, as_name: str, groups: str, *, needs_person: bool) -> Identity:
    """Databricks: the signed-in identity; ``--as`` naming anyone else is refused, ``--groups`` ignored.
    Local: ``--as`` (required for decisions), recorded as unverified."""
    as_name = (as_name or "").strip()
    if on_databricks(g):
        me = runtime_identity(g)
        if as_name and as_name.lower() != me.actor.name.lower():
            with ac.bind(auth_method=me.auth_method, principal=me.actor.name):
                raise access.deny(
                    g.store,
                    me.actor,
                    action="act_as",
                    required="the signed-in identity",
                    entity_type="cli",
                    entity_id=as_name,
                    message=f"--as works only with the local adapter. On Databricks Gaia acts as {me.actor.name}.",
                )
        if (groups or "").strip():
            print(
                f"note: --groups is ignored on Databricks; groups come from {me.actor.name}'s membership.",
                file=sys.stderr,
            )
        return me
    if as_name:
        return Identity(
            Actor(name=_norm(as_name), groups=[x for x in (groups or "").split(",") if x]),
            ac.AUTH_LOCAL,
            False,
        )
    if needs_person:
        raise SystemExit("--as is required with the local adapter: say who is deciding.")
    return Identity(Actor(name=_principal(g)), ac.AUTH_LOCAL, False)
