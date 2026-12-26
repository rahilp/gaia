"""Drift detector (spec 8.9): catch changes made outside GAIA and route them back through review."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.ownership import reviewer_for
from gaia.services.publish import comment_text, put_back_texts, replaced_by_gaia, text_hash

DRIFT = "gaia:drift"
DRIFT_QUESTION = "Someone changed this outside GAIA. Keep their change or restore the approved one?"


@dataclass
class DriftStats:
    checked: int = 0
    drifted: int = 0
    events: list[str] = field(default_factory=list)


def _split_comment(template: str, text: str | None, fallback_name: str) -> tuple[str, str]:
    """Best effort: read business name and description back out of a comment."""
    if text is None:
        return fallback_name, ""
    if template.startswith("{business_name}") and ": " in text:
        name, desc = text.split(": ", 1)
        return name.strip(), desc.strip()
    return fallback_name, text


TAG_KEYS = ("gaia_semantic_type", "gaia_pii")


def attribute(
    g: Gaia, asset: AssetRef, column: str | None = None, kind: str | None = None, since: Any = None
) -> dict[str, Any]:
    """Who changed the object and when, from the platform's history (D-137): ``changed_by``, ``changed_at`` and
    where that came from (``changed_by_source``). The latest change of ``kind`` after ``since`` (the last publish)
    by someone other than GAIA's own principals wins; unknown when none."""
    from gaia.domain.evidence import canonical_time
    from gaia.services.platform_writes import gaia_principals

    hist = getattr(g.publisher, "change_history", None)
    changes: list[Any] = []
    if callable(hist):
        try:
            changes = list(hist(asset, column) or [])
        except Exception:
            changes = []
    try:
        ours = gaia_principals(g)
    except Exception:
        ours = set()
    after = canonical_time(since) if since is not None else None
    for c in changes:
        if kind is not None and c.kind != kind:
            continue
        if c.actor and c.actor.lower() in ours:
            continue
        at = canonical_time(c.at) if c.at else None
        if after and at and at < after:
            break  # newest first: the rest are older than the last publish
        return {"changed_by": c.actor, "changed_at": c.at, "changed_by_source": c.source}
    if changes:
        return {"changed_by": None, "changed_at": None, "changed_by_source": "unknown"}
    try:
        who = g.publisher.last_changed_by(asset, column)
    except Exception:
        who = None
    if who and who.lower() in ours:
        who = None
    return {
        "changed_by": who,
        "changed_at": None,
        "changed_by_source": "last_changed_by" if who else "unknown",
    }


def _event(g: Gaia, row: Row, **values: Any) -> None:
    g.store.insert(
        "gaia_drift_events",
        [items.existing(g.store, "gaia_drift_events", {"drift_id": items.new_id(), **values})],
    )


def live_tags(g: Gaia, row: Row) -> dict[str, str]:
    try:
        tags = g.publisher.get_column_tags(AssetRef.parse(row["asset_id"]), row["column_name"]) or {}
    except Exception:
        return {}
    return {k: v for k, v in tags.items() if k in TAG_KEYS}


def published_tags(row: Row) -> dict[str, str] | None:
    """The tags GAIA last wrote for this meaning; None when it never recorded them (before migration core/0012)."""
    raw = row.get("published_tags_json")
    if not raw:
        return None
    tags = items.loads(raw, {}) or {}
    return {k: str(v) for k, v in tags.items() if k in TAG_KEYS}


def detect_item_drift(
    g: Gaia,
    item_type: str,
    row: Row,
    live_value: str | None,
    *,
    kind: str = "comment",
    tags: dict[str, str] | None = None,
) -> Row:
    """Record a drift event (who changed it, when, from which history) and propose the platform's version."""
    asset = AssetRef.parse(row["asset_id"])
    att = attribute(
        g, asset, row["column_name"], "tag" if kind == "tags" else "comment", row.get("published_at")
    )
    who = att["changed_by"]
    approved_text = comment_text(g.cfg.publish.comment_template, row)
    _event(
        g,
        row,
        entity_type=item_type,
        entity_id=row["meaning_id"],
        platform_value=items.dumps(tags) if kind == "tags" else live_value,
        gaia_value=row.get("published_tags_json") if kind == "tags" else approved_text,
        detected_at=items.now(),
        status="open",
        drift_kind=kind,
        **att,
    )
    items.set_status(
        g.store,
        item_type,
        row,
        Status.DRIFTED,
        actor=DRIFT,
        actor_type=ActorType.SERVICE,
        check=row["status"] == Status.PUBLISHED.value,
    )
    if kind == "tags":
        name, desc = row["business_name"], row.get("description") or ""
    else:
        name, desc = _split_comment(g.cfg.publish.comment_template, live_value, row["business_name"])
    owner = reviewer_for(g, row["asset_id"])
    proposal = dict(row)
    if kind == "tags":
        t = tags or {}
        proposal.update(
            semantic_type=t.get("gaia_semantic_type") or row.get("semantic_type"),
            pii=t.get("gaia_pii") or row.get("pii"),
        )
    changed = (
        f"platform tags: {tags!r}"
        if kind == "tags"
        else (f"platform value: {live_value!r}" if live_value is not None else "the comment was removed")
    )
    proposal.update(
        business_name=name,
        description=desc,
        status=Status.PROPOSED.value,
        confidence=1.0,
        evidence_json=items.dumps(
            [
                DRIFT_QUESTION,
                changed,
                f"approved value: {approved_text!r}"
                if kind != "tags"
                else f"approved tags: {published_tags(row)!r}",
                f"changed by: {who or 'unknown'}",
                *([f"changed at: {att['changed_at']}"] if att.get("changed_at") else []),
            ]
        ),
        rationale=DRIFT_QUESTION,
        proposed_by=f"drift:{who or 'unknown'}",
        proposed_at=items.now(),
        assigned_role=Role.OWNER.value,
        assigned_to=owner,
        reviewer=None,
        reviewed_at=None,
        review_note=None,
        published_at=None,
        published_hash=None,
        publish_error=None,
    )
    current = items.get_current(g.store, item_type, row["meaning_id"])
    return items.add_version(
        g.store,
        item_type,
        current,
        proposal,
        actor=DRIFT,
        actor_type=ActorType.SERVICE,
        action="drift_proposal",
    )


def detect_drift(g: Gaia) -> DriftStats:
    stats = DriftStats()
    rows = g.store.select("gaia_column_meanings", {"is_current": True, "status": Status.PUBLISHED.value})
    for row in rows:
        stats.checked += 1
        asset = AssetRef.parse(row["asset_id"])
        live = g.publisher.get_column_comment(asset, row["column_name"])
        if text_hash(live) != row["published_hash"]:
            if replaced_by_gaia(g, row, live):
                put_back_texts(g, str(row["asset_id"]))
                continue
            detect_item_drift(g, "column_meaning", row, live)
        else:
            want = published_tags(row)
            if want is None or not g.cfg.publish.write_tags:
                continue
            got = live_tags(g, row)
            if {k: got.get(k) for k in want} == want:
                continue
            detect_item_drift(g, "column_meaning", row, live, kind="tags", tags=got)
        stats.drifted += 1
        stats.events.append(f"{row['asset_id']}.{row['column_name']}")
    from gaia.services.table_keys import detect_key_drift

    keys_checked, keys_gone = detect_key_drift(g)
    stats.checked += keys_checked
    stats.drifted += len(keys_gone)
    stats.events.extend(keys_gone)
    if g.store.table_exists("gaia_kpis") and g.cfg.semantics.metric_view_schema:
        from gaia.services.semantics.metricview import detect_drift as detect_kpi_drift
        from gaia.services.semantics.metricview import published_kpis

        stats.checked += len(published_kpis(g))
        kpi_events = detect_kpi_drift(g)
        stats.drifted += len(kpi_events)
        stats.events.extend(kpi_events)
    return stats
