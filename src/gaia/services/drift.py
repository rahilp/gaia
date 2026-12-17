"""Drift detector (spec 8.9): catch changes made outside GAIA and route them back through review."""

from __future__ import annotations

from dataclasses import dataclass, field

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.publish import comment_text, text_hash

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


def detect_item_drift(g: Gaia, item_type: str, row: Row, live_value: str | None) -> Row:
    asset = AssetRef.parse(row["asset_id"])
    who = g.publisher.last_changed_by(asset, row["column_name"])
    approved_text = comment_text(g.cfg.publish.comment_template, row)
    g.store.insert(
        "gaia_drift_events",
        [
            {
                "drift_id": items.new_id(),
                "entity_type": item_type,
                "entity_id": row["meaning_id"],
                "platform_value": live_value,
                "gaia_value": approved_text,
                "changed_by": who,
                "detected_at": items.now(),
                "status": "open",
            }
        ],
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
    name, desc = _split_comment(g.cfg.publish.comment_template, live_value, row["business_name"])
    asset_rows = g.store.select("gaia_assets", {"asset_id": row["asset_id"]})
    owner = (asset_rows[0].get("owner") if asset_rows else None) or g.admin_principal()
    proposal = dict(row)
    proposal.update(
        business_name=name,
        description=desc,
        status=Status.PROPOSED.value,
        confidence=1.0,
        evidence_json=items.dumps(
            [
                DRIFT_QUESTION,
                f"platform value: {live_value!r}" if live_value is not None else "the comment was removed",
                f"approved value: {approved_text!r}",
                f"changed by: {who or 'unknown'}",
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
        if text_hash(live) == row["published_hash"]:
            continue
        detect_item_drift(g, "column_meaning", row, live)
        stats.drifted += 1
        stats.events.append(f"{row['asset_id']}.{row['column_name']}")
    if g.store.table_exists("gaia_kpis") and g.cfg.semantics.metric_view_schema:
        from gaia.services.semantics.metricview import detect_drift as detect_kpi_drift

        stats.checked += len(
            g.store.select("gaia_kpis", {"is_current": True, "status": Status.PUBLISHED.value})
        )
        kpi_events = detect_kpi_drift(g)
        stats.drifted += len(kpi_events)
        stats.events.extend(kpi_events)
    return stats
