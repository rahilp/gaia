"""Role grants and their history (D-115): who held which role when.

``gaia_roles`` holds the roles in force; ``gaia_role_history`` (append-only, sealed) records every change with
when the role was held from and to, who granted it, who changed it and why.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import audit_context, evidence
from gaia.domain.config import RoleGrant
from gaia.domain.enums import ActorType, Role
from gaia.domain.review import SELF_GRANT, Actor, Approval
from gaia.services import items

HISTORY = "gaia_role_history"
START = ("grant", "config_add", "baseline")
END = ("revoke", "config_remove")
CONFIG_REASON = "gaia.yaml roles"


def everywhere(scope: Any) -> bool:
    """Whether a role's ``scope_pattern`` names every table: ``*``, ``*.*`` or ``*.*.*`` (blank means ``*``)."""
    parts = (str(scope or "*").strip() or "*").split(".")
    return len(parts) <= 3 and all(p and set(p) == {"*"} for p in parts)


def _key(principal: Any, role: Any, scope: Any) -> tuple[str, str, str]:
    return (str(principal or "").strip().lower(), str(role or "").lower(), str(scope or "*").strip().lower())


def _row_key(r: Row) -> tuple[str, str, str]:
    return _key(r.get("principal"), r.get("role"), r.get("scope_pattern"))


def _plain(r: Row) -> dict[str, Any]:
    return {k: (evidence.canonical_time(v) if k == "created_at" else v) for k, v in r.items()}


def _history_rows(
    store: StateStore,
    rows: Iterable[Row],
    kind: str,
    *,
    changed_by: str,
    reason: str,
    source: str,
    ended: datetime | None = None,
) -> None:
    if not store.table_exists(HISTORY):  # before migration core/0009
        return
    ctx = audit_context.current()
    now = items.now()
    out = []
    for r in rows:
        h: Row = {
            "event_id": items.new_id(),
            "recorded_at": now,
            "change_kind": kind,
            "principal": r.get("principal"),
            "principal_type": r.get("principal_type"),
            "role": r.get("role"),
            "scope_pattern": r.get("scope_pattern") or "*",
            "valid_from": r.get("created_at") or now,
            "valid_to": ended,
            "granted_by": r.get("created_by"),
            "changed_by": changed_by,
            "reason": reason or None,
            "source": source,
            "channel": ctx.channel,
            "request_id": ctx.request_id,
            "correlation_id": ctx.correlation_id,
        }
        h = {k: v for k, v in h.items() if v is not None}
        out.append(evidence.stamp(store, HISTORY, items.existing(store, HISTORY, h)))
    for h in out:
        store.insert(HISTORY, [h])


def grant(
    store: StateStore,
    principal: str,
    role: str,
    scope: str = "*",
    *,
    actor: str | Actor,
    reason: str,
    source: str = "app",
    alone: bool = False,
) -> Row:
    """Add a role. Needs a reason; a role already held is refused, and so is a grant to the granting admin
    or a group they belong to: another admin (or the install file) has to give it (D-135). ``alone``: an admin
    may give themselves one, and it's flagged (D-255)."""
    who = actor if isinstance(actor, Actor) else Actor(name=str(actor))
    actor = who.name
    principal, scope = principal.strip(), (scope or "*").strip() or "*"
    Role(role)
    if not principal:
        raise ValueError("Name the user or group.")
    if not (reason or "").strip():
        raise ValueError("Say why this role is being given. It goes in the audit log.")
    _auditor_rules(store, principal, role, scope)
    k = _key(principal, role, scope)
    if any(_row_key(r) == k for r in store.select("gaia_roles")):
        raise ValueError(f"{principal} already has the {role} role on {scope}.")
    own = principal.lower() in {p.lower() for p in who.principals}
    if own and not alone:
        from gaia.services import access

        raise access.deny(
            store,
            who,
            action="grant_role_same_person",
            required="a second admin",
            message="You can't give a role to yourself or to a group you're in. Ask another admin.",
            entity_type="role",
            entity_id=f"{principal}:{role}:{scope}",
            extra={"separation_of_duties": True, "first_half_by": [actor]},
        )
    row: Row = {
        "principal": principal,
        "principal_type": "unknown",
        "role": role,
        "scope_pattern": scope,
        "created_by": actor,
        "created_at": items.now(),
    }

    def apply() -> None:
        store.insert("gaia_roles", [row])
        _history_rows(store, [row], "grant", changed_by=actor, reason=reason, source=source)

    items.logged_change(
        store,
        apply,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="role",
        entity_id=f"{principal}:{role}:{scope}",
        action="grant",
        after=_plain(row),
        approval=Approval(kind="role", exceptions=(SELF_GRANT,)) if own else None,
        reason=reason.strip(),
        undo=lambda: store.delete(
            "gaia_roles", {"principal": principal, "role": role, "scope_pattern": scope, "created_by": actor}
        ),
    )
    return row


def _auditor_rules(store: StateStore, principal: str, role: str, scope: str) -> None:
    """The auditor role covers every table and isn't held with another role by the same principal (D-144)."""
    held = {
        str(r.get("role") or "").lower()
        for r in store.select("gaia_roles")
        if str(r.get("principal") or "").strip().lower() == principal.lower()
    }
    if role == Role.AUDITOR.value:
        if scope != "*":
            raise ValueError("The auditor role covers every table: give it with scope *.")
        if held - {Role.AUDITOR.value}:
            raise ValueError(
                f"This person holds other roles ({', '.join(sorted(held))}): remove their other roles first. "
                "An auditor is read-only, and the auditor role overrides the others."
            )
    elif Role.AUDITOR.value in held:
        raise ValueError(
            "This person is an auditor: remove their auditor role first. An auditor holds no other role."
        )


def _is_admin(r: Row) -> bool:
    return str(r.get("role")) == Role.ADMIN.value and everywhere(r.get("scope_pattern"))


class LastAdmin(ValueError):
    """Nobody else could give the admin role back in the app. The names in it are ones an admin typed."""

    as_written = True


def keep_an_admin(
    store: StateStore,
    principal: str,
    *,
    me: Iterable[str] = (),
    there: Callable[[str], bool | None] | None = None,
) -> None:
    """Refuse to take the admin role from the only one who can use it: nobody could give it back in the app.

    ``there``: whether this person can sign in or this group exists, None when that can't be asked now. A name
    nobody has is no admin, and one Gaia can't check doesn't count either. ``me``: whoever asks, and their groups:
    they are here, so they need no check."""
    gone = principal.strip().lower()
    others = {str(r["principal"]).strip() for r in store.select("gaia_roles") if _is_admin(r)}
    others = {x for x in others if x.lower() != gone}
    if not others:
        raise LastAdmin("This is the only admin. Make someone else an admin first.")
    here = {x.strip().lower() for x in me}
    if there is None or {x.lower() for x in others} & here:
        return
    found = {x: there(x) for x in sorted(others, key=str.lower)}
    if True in found.values():
        return
    if gone not in here and there(principal) is False:  # who can't sign in takes nothing along
        return
    if unsure := [x for x, ok in found.items() if ok is None]:
        raise LastAdmin(
            f"Gaia couldn't ask Databricks whether {' or '.join(unsure)} can sign in, so {principal} stays an admin "
            "for now. Try again later."
        )
    raise LastAdmin(
        f"This is the only admin who can sign in: nobody in Databricks can sign in as {' or '.join(found)}. Make "
        "someone else an admin first."
    )


def _taken_away(store: StateStore) -> set[tuple[str, str, str]]:
    """Roles of the install file that an admin took away in the app: the next install doesn't bring them back."""
    last: dict[tuple[str, str, str], Row] = {}
    for r in history(store):
        last[_row_key(r)] = r
    return {k for k, r in last.items() if r.get("change_kind") == "revoke" and r.get("source") == "app"}


def revoke(
    store: StateStore,
    principal: str,
    role: str,
    scope: str = "*",
    *,
    actor: str,
    reason: str,
    source: str = "app",
    keep: Callable[[StateStore, str], None] = keep_an_admin,
) -> int:
    """Remove a role. A revoke that matches nothing is recorded as ``revoke_noop``. Returns rows removed.
    ``keep``: refuses to take away the last admin."""
    scope = (scope or "*").strip() or "*"
    if not (reason or "").strip():
        raise ValueError("Say why this role is being removed. It goes in the audit log.")
    k = _key(principal, role, scope)
    found = [r for r in store.select("gaia_roles") if _row_key(r) == k]
    entity = f"{principal}:{role}:{scope}"
    if not found:
        items.audit(
            store,
            actor=actor,
            actor_type=ActorType.USER,
            entity_type="role",
            entity_id=entity,
            action="revoke_noop",
            after={"principal": principal, "role": role, "scope": scope},
            reason=reason.strip(),
        )
        return 0
    if _is_admin(found[0]):
        keep(store, principal)
    ended = items.now()

    def apply() -> None:
        for r in found:
            store.delete(
                "gaia_roles",
                {"principal": r["principal"], "role": r["role"], "scope_pattern": r["scope_pattern"]},
            )
        _history_rows(store, found, "revoke", changed_by=actor, reason=reason, source=source, ended=ended)

    from_config = any(r.get("created_by") == "config" for r in found)
    items.logged_change(
        store,
        apply,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="role",
        entity_id=entity,
        action="revoke",
        before=[_plain(r) for r in found],
        after={"from_config": True} if from_config else None,
        reason=reason.strip(),
        undo=lambda: store.insert("gaia_roles", found),
    )
    return len(found)


def ensure_baseline(store: StateStore, *, actor: str = "gaia-setup") -> int:
    """First run after the upgrade: one ``baseline`` history row per role held, from its created_at."""
    if not store.table_exists(HISTORY) or store.select(HISTORY, limit=1):
        return 0
    held = store.select("gaia_roles")
    for r in held:
        src = "config" if r.get("created_by") == "config" else "app"
        _history_rows(store, [r], "baseline", changed_by=actor, reason="roles held at upgrade", source=src)
    return len(held)


def reload_config_roles(
    store: StateStore, grants: list[RoleGrant], *, actor: str = "gaia-setup"
) -> dict[str, list[dict[str, Any]]]:
    """gaia.yaml roles, applied as a diff: only added and removed rows change, and the diff is audited once."""
    ensure_baseline(store, actor=actor)
    current: dict[tuple[str, str, str], Row] = {}
    for r in store.select("gaia_roles", {"created_by": "config"}):
        current.setdefault(_row_key(r), r)
    wanted: dict[tuple[str, str, str], RoleGrant] = {}
    for gr in grants:
        wanted.setdefault(_key(gr.principal, gr.role, gr.scope), gr)
    now = items.now()
    # a role taken away in the app stays away, unless that would leave Gaia without an admin (D-255)
    away = _taken_away(store) if any(_is_admin(r) for r in store.select("gaia_roles")) else set()
    added = [
        {
            "principal": gr.principal,
            "principal_type": "unknown",  # user vs group is resolved by the platform at check time
            "role": gr.role,
            "scope_pattern": gr.scope,
            "created_by": "config",
            "created_at": now,
        }
        for k, gr in wanted.items()
        if k not in current and k not in away
    ]
    removed = [r for k, r in current.items() if k not in wanted]
    if not added and not removed:
        return {"added": [], "removed": []}

    def _match(r: Row) -> dict[str, Any]:
        return {
            "principal": r["principal"],
            "role": r["role"],
            "scope_pattern": r["scope_pattern"],
            "created_by": "config",
        }

    def apply() -> None:
        if added:
            store.insert("gaia_roles", added)
            _history_rows(store, added, "config_add", changed_by=actor, reason=CONFIG_REASON, source="config")
        for r in removed:
            store.delete("gaia_roles", _match(r))
        if removed:
            _history_rows(
                store,
                removed,
                "config_remove",
                changed_by=actor,
                reason=CONFIG_REASON,
                source="config",
                ended=now,
            )

    def undo() -> None:  # Delta only (best effort): put gaia_roles back as it was
        for r in added:
            store.delete("gaia_roles", _match(r))
        if removed:
            store.insert("gaia_roles", removed)

    def brief(r: Row) -> dict[str, Any]:
        return {"principal": r["principal"], "role": r["role"], "scope": r["scope_pattern"]}

    diff = {"added": [brief(r) for r in added], "removed": [brief(r) for r in removed]}
    items.logged_change(  # the diff and its audit row together (D-115, D-116)
        store,
        apply,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="role",
        entity_id="config",
        action="roles_config_reload",
        after=diff,
        reason=CONFIG_REASON,
        undo=undo,
    )
    return diff


def history(store: StateStore, principal: str | None = None) -> list[Row]:
    if not store.table_exists(HISTORY):
        return []
    rows = store.select(HISTORY)
    if principal:
        rows = [r for r in rows if str(r.get("principal") or "").lower() == principal.lower()]
    return sorted(rows, key=lambda r: evidence.canonical_time(r.get("recorded_at")) or "")


def held_at(store: StateStore, principal: str, at: datetime) -> set[tuple[str, str]]:
    """(role, scope) pairs ``principal`` held at ``at``, from the history."""
    t = evidence.canonical_time(at) or ""
    by_key: dict[tuple[str, str], list[Row]] = {}
    for r in history(store, principal):
        by_key.setdefault((str(r["role"]), str(r.get("scope_pattern") or "*")), []).append(r)
    out: set[tuple[str, str]] = set()
    for key, rows in by_key.items():
        ends = [r for r in rows if r.get("change_kind") in END]
        for r in rows:
            start = evidence.canonical_time(r.get("valid_from")) or ""
            if start > t:
                continue
            if r.get("change_kind") in END:
                if t < (evidence.canonical_time(r.get("valid_to")) or ""):
                    out.add(key)
                continue
            closed = [
                evidence.canonical_time(e.get("valid_to")) or ""
                for e in ends
                if (evidence.canonical_time(e.get("valid_from")) or "") == start
            ]
            if not closed or t < min(closed):
                out.add(key)
    return out
