"""Saved goals (D-094): shared with every app user; only the creator or an admin changes one. Audited."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.domain import ActorType
from gaia.domain.intent import MAX_TEXT, Goal, GoalType, ObjRef
from gaia.services import items
from gaia.services.intent.catalog import Catalog

TABLE = "gaia_goals"
MAX_ACTIVE = 200
RESTORE_FOCUS = timedelta(hours=24)


class GoalsUnavailable(RuntimeError):
    """Core setup hasn't created gaia_goals yet (an install from before goals)."""


def available(store: Any) -> bool:
    return bool(store.table_exists(TABLE))


def _need(store: Any) -> None:
    if not available(store):
        raise GoalsUnavailable(
            "saving goals needs a Core update: an admin re-runs Core setup (Settings → Modules)"
        )


def save(store: Any, goal: Goal, actor: str, *, admin: bool = False) -> str:
    """Create or update a goal. Returns its id."""
    _need(store)
    now = items.now()
    row = {
        "owner": goal.owner or actor,
        "title": (goal.title or goal.text or goal.goal_type.value)[:80],
        "text": goal.text[:MAX_TEXT],
        "goal_type": goal.goal_type.value,
        "objects_json": json.dumps(
            [{"kind": o.kind, "id": o.id, "label": o.label} for o in goal.objects]
            + [{"kind": o.kind, "id": o.id, "label": o.label, "outside": True} for o in goal.out_of_scope]
        ),
        "interpretation_json": json.dumps(
            {
                "source": goal.source,
                "summary": goal.summary,
                "confidence": goal.confidence,
                "dropped": goal.dropped,
            }
        ),
        "status": "active",
        "updated_at": now,
    }
    if goal.ai_call_id:
        row["ai_call_id"] = goal.ai_call_id
    row = items.existing(store, TABLE, row)
    if goal.goal_id:
        before = _get(store, goal.goal_id)
        _check_owner(store, before, actor, admin=admin)
        if before.get("status") != "active":
            raise ValueError(
                "Someone archived this goal, so it can't be changed. Clear it and plan it again."
            )
        store.update(TABLE, row | {"owner": before["owner"]}, {"goal_id": goal.goal_id})
        items.audit(
            store, actor=actor, actor_type=ActorType.USER, entity_type="goal", entity_id=goal.goal_id,
            action="update", before=_public(before), after=row,
        )  # fmt: skip
        return goal.goal_id
    gid = items.new_id()
    store.insert(TABLE, [row | {"goal_id": gid, "created_at": now, "last_focused_at": None}])
    items.audit(
        store, actor=actor, actor_type=ActorType.USER, entity_type="goal", entity_id=gid, action="create", after=row
    )  # fmt: skip
    return gid


def archive(store: Any, goal_id: str, actor: str, *, admin: bool = False) -> None:
    _need(store)
    before = _get(store, goal_id)
    _check_owner(store, before, actor, admin=admin)
    store.update(TABLE, {"status": "archived", "updated_at": items.now()}, {"goal_id": goal_id})
    items.audit(
        store, actor=actor, actor_type=ActorType.USER, entity_type="goal", entity_id=goal_id, action="archive",
        before=_public(before),
    )  # fmt: skip


def restore(store: Any, goal_id: str, actor: str, *, admin: bool = False) -> None:
    """Take an archive back."""
    _need(store)
    before = _get(store, goal_id)
    _check_owner(store, before, actor, admin=admin)
    store.update(TABLE, {"status": "active", "updated_at": items.now()}, {"goal_id": goal_id})
    items.audit(
        store, actor=actor, actor_type=ActorType.USER, entity_type="goal", entity_id=goal_id, action="restore",
        before=_public(before),
    )  # fmt: skip


def list_goals(store: Any) -> list[dict[str, Any]]:
    """Active goals, newest first, for everyone (D-094 #2)."""
    if not available(store):
        return []
    rows = [r for r in store.select(TABLE, {"status": "active"}) if r.get("goal_id")]
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows[:MAX_ACTIVE]


def get(store: Any, goal_id: str) -> dict[str, Any] | None:
    if not available(store):
        return None
    rows = store.select(TABLE, {"goal_id": goal_id})
    return rows[0] if rows else None


def to_goal(row: dict[str, Any], cat: Catalog) -> tuple[Goal, list[str]]:
    """The saved goal with its objects looked up again; names of objects that no longer exist."""
    objs: list[ObjRef] = []
    outside: list[ObjRef] = []
    gone: list[str] = []
    for o in json.loads(row.get("objects_json") or "[]"):
        ref = cat.get(f"{o.get('kind')}:{o.get('id')}")
        if ref is not None:
            (objs if ref.in_scope else outside).append(ref)  # added to scope since: now a normal object
        elif o.get("outside"):
            outside.append(ObjRef(o["kind"], str(o["id"]), str(o.get("label") or o["id"]), in_scope=False))
        else:
            gone.append(str(o.get("label") or o.get("id")))
    interp = json.loads(row.get("interpretation_json") or "{}")
    goal = Goal(
        GoalType(str(row.get("goal_type") or "unclear")),
        objs,
        text=str(row.get("text") or ""),
        title=str(row.get("title") or ""),
        goal_id=str(row["goal_id"]),
        owner=str(row.get("owner") or ""),
        source=str(interp.get("source") or "manual"),
        summary=str(interp.get("summary") or ""),
        out_of_scope=outside,
    )
    return goal, gone


def touch_focus(store: Any, goal_id: str | None, actor: str) -> None:
    """Remember the person's focus so it comes back for a day (D-095). Focus is per person, kept in the audit
    log rather than on the shared goal row."""
    if not available(store):
        return
    items.audit(
        store, actor=actor, actor_type=ActorType.USER, entity_type="goal_focus", entity_id=goal_id or "",
        action="focus" if goal_id else "clear",
    )  # fmt: skip


def last_focus(store: Any, actor: str, now: datetime | None = None) -> str | None:
    """The goal this person focused on in the last 24 hours, if it is still active."""
    if not available(store) or not store.table_exists("gaia_audit_log"):
        return None
    rows = store.select("gaia_audit_log", {"entity_type": "goal_focus", "actor": actor})
    if not rows:
        return None
    last = max(rows, key=lambda r: str(r.get("event_at") or ""))
    if last.get("action") != "focus":
        return None
    when = _parse(last.get("event_at"))
    if when is None or (now or datetime.now(UTC)) - when > RESTORE_FOCUS:
        return None
    row = get(store, str(last.get("entity_id")))
    return str(row["goal_id"]) if row and row.get("status") == "active" else None


def _parse(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _get(store: Any, goal_id: str) -> dict[str, Any]:
    row = get(store, goal_id)
    if row is None:
        raise ValueError(f"no goal {goal_id}")
    return row


def _check_owner(store: Any, row: dict[str, Any], actor: str, *, admin: bool) -> None:
    from gaia.services import access

    if not admin and str(row.get("owner") or "").lower() != actor.lower():
        raise access.deny(
            store,
            actor,
            action="change_goal",
            required="the goal's owner or an admin",
            message=f"only {row.get('owner')} or an admin can change this goal",
            entity_type="goal",
            entity_id=str(row.get("goal_id") or ""),
        )


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row.get(k) for k in ("title", "text", "goal_type", "objects_json", "status")}
