"""Publisher (spec 8.8): writes approved items to the platform catalog."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

PUBLISHER = "gaia:publisher"


def text_hash(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def comment_text(template: str, row: Row) -> str:
    fields = {k: ("" if v is None else v) for k, v in row.items()}
    return template.format(**fields).strip()


def resolve_drift(g: Gaia, entity_id: str, actor: str) -> int:
    """Mark an item's open drift events resolved; each one gets an audit row (D-102)."""
    open_ = g.store.select("gaia_drift_events", {"entity_id": entity_id, "status": "open"})
    if not open_:
        return 0
    g.store.update("gaia_drift_events", {"status": "resolved"}, {"entity_id": entity_id, "status": "open"})
    for ev in open_:
        items.audit(
            g.store,
            actor=actor,
            actor_type=ActorType.SERVICE,
            entity_type="drift_event",
            entity_id=str(ev["drift_id"]),
            action="resolved",
            before=ev,
        )
    return len(open_)


@dataclass
class PublishStats:
    published: int = 0
    failed: int = 0
    blocked_by_drift: int = 0
    withdrawn: int = 0
    errors: list[str] = field(default_factory=list)


def _last_published_hash(g: Gaia, item_type: str, item_id: str) -> str | None:
    hist = items.history(g.store, item_type, item_id)
    for h in reversed(hist):
        if h.get("published_hash"):
            return str(h["published_hash"])
    return None


def publish_column_meaning(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    stats = stats or PublishStats()
    asset = AssetRef.parse(row["asset_id"])
    text = comment_text(g.cfg.publish.comment_template, row)
    # Never overwrite a platform value someone changed outside GAIA: that goes through drift first.
    last_hash = _last_published_hash(g, "column_meaning", row["meaning_id"])
    if last_hash:
        live = g.publisher.get_column_comment(asset, row["column_name"])
        if text_hash(live) != last_hash and text_hash(live) != text_hash(text):
            # Allowed only when a person already reviewed this exact platform value as a drift proposal
            # (kept it or restored the approved one).
            known = [
                e
                for e in g.store.select("gaia_drift_events", {"entity_id": row["meaning_id"]})
                if e["platform_value"] == live and e["status"] in ("open", "resolved")
            ]
            if not known:
                from gaia.services.drift import detect_item_drift

                stats.blocked_by_drift += 1
                detect_item_drift(g, "column_meaning", row, live)
                return row
            resolve_drift(g, str(row["meaning_id"]), PUBLISHER)
    try:
        g.publisher.set_column_comment(asset, row["column_name"], text)
        if g.cfg.publish.write_tags:
            tags = {"gaia_semantic_type": row.get("semantic_type") or "", "gaia_pii": row.get("pii") or ""}
            g.publisher.set_column_tags(asset, row["column_name"], {k: v for k, v in tags.items() if v})
    except Exception as e:
        g.store.update(
            "gaia_column_meanings",
            {"publish_error": scrub_error(e, 1000)},
            {"meaning_id": row["meaning_id"], "version": row["version"]},
        )
        stats.failed += 1
        stats.errors.append(f"{row['asset_id']}.{row['column_name']}: {scrub_error(e)}")
        return row
    resolve_drift(g, str(row["meaning_id"]), PUBLISHER)
    # The previously published version (if any) is now superseded.
    for h in items.history(g.store, "column_meaning", row["meaning_id"]):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(row["version"]):
            items.set_status(
                g.store, "column_meaning", h, Status.SUPERSEDED, actor=PUBLISHER, actor_type=ActorType.SERVICE
            )
    stats.published += 1
    return items.set_status(
        g.store,
        "column_meaning",
        row,
        Status.PUBLISHED,
        actor=PUBLISHER,
        actor_type=ActorType.SERVICE,
        extra={"published_at": items.now(), "published_hash": text_hash(text), "publish_error": None},
    )


def publish_map_artifact(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    from gaia.services.mapping.writer import publish_artifact

    return publish_artifact(g, row, stats)


def publish_kpi(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    from gaia.services.semantics.metricview import publish_kpi as publish

    return publish(g, row, stats)


PUBLISHERS = {
    "column_meaning": publish_column_meaning,
    "map_artifact": publish_map_artifact,
    "kpi": publish_kpi,
}


def publish_item(g: Gaia, item_type: str, row: Row) -> Row:
    fn = PUBLISHERS.get(item_type)
    if fn is None:
        return row  # this item type has nothing to write to the platform (yet)
    return fn(g, row)


def publish_pending(g: Gaia, item_types: list[str] | None = None) -> PublishStats:
    """The sweep: every current ``approved`` item that isn't published yet (spec 8.10, every 15 minutes)."""
    stats = PublishStats()
    for item_type, fn in PUBLISHERS.items():
        if item_types and item_type not in item_types:
            continue
        t = items.ITEM_TYPES[item_type]
        if not g.store.table_exists(t.table):
            continue  # that module isn't installed
        rows = g.store.select(t.table, {"is_current": True, "status": Status.APPROVED.value})
        batch = g.cfg.publish.batch_size
        for i in range(0, len(rows), batch):
            for r in rows[i : i + batch]:
                fn(g, r, stats)
    withdraw_retired(g, stats)
    return stats


def withdraw_retired(g: Gaia, stats: PublishStats | None = None) -> PublishStats:
    """Take retired items off the platform (D-075). Idempotent: safe to run on every sweep."""
    stats = stats or PublishStats()
    if g.store.table_exists("gaia_column_meanings"):
        for r in g.store.select("gaia_column_meanings", {"is_current": True, "status": Status.RETIRED.value}):
            last = _last_published_hash(g, "column_meaning", r["meaning_id"])
            asset = AssetRef.parse(r["asset_id"])
            # only clear a comment that is still exactly what Gaia wrote
            if last and text_hash(g.publisher.get_column_comment(asset, r["column_name"])) == last:
                try:
                    g.publisher.set_column_comment(asset, r["column_name"], "")
                    stats.withdrawn += 1
                except Exception as e:
                    stats.errors.append(f"{r['asset_id']}.{r['column_name']}: {e}")
    if g.store.table_exists("gaia_kpis"):
        from gaia.services.semantics.metricview import withdraw_kpis

        withdraw_kpis(g, stats)
    return stats


def auto_publish_hook(g: Gaia) -> Any:
    """``on_approved`` callback for ReviewService when ``publish.mode = auto_on_approve``."""

    def hook(item_type: str, row: Row) -> None:
        if item_type == "column_meaning":  # a meaning that makes the column sensitive re-masks its profile
            from gaia.services.masking import remask_profile_column

            try:
                remask_profile_column(g, str(row["asset_id"]), str(row["column_name"]))
            except Exception as e:
                log.warning(
                    "couldn't re-mask the profile of %s.%s: %s", row["asset_id"], row["column_name"], e
                )
        if g.cfg.publish.mode == "auto_on_approve":
            publish_item(g, item_type, row)

    return hook
