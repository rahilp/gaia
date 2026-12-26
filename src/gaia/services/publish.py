"""Publisher (spec 8.8): writes approved items to the platform catalog."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.platform_writes import ManyWrites, platform_write, platform_writes_many

log = logging.getLogger(__name__)

PUBLISHER = "gaia:publisher"


def text_hash(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def comment_text(template: str, row: Row) -> str:
    fields = {k: ("" if v is None else v) for k, v in row.items()}
    return template.format(**fields).strip()


def resolve_drift(g: Gaia, entity_id: str, actor: str, *, resolution: str = "republished") -> int:
    """Mark an item's open drift events resolved, each with its before and after (D-102, D-136).

    ``resolution``: ``republished`` (GAIA's value written again), ``kept`` (the platform value was approved)
    or ``restored`` (the approved value is being put back)."""
    return resolve_drift_events(g.store, entity_id, actor, resolution=resolution)


def resolve_drift_events(store: StateStore, entity_id: str, actor: str, *, resolution: str) -> int:
    open_ = store.select("gaia_drift_events", {"entity_id": entity_id, "status": "open"})
    if not open_:
        return 0
    for ev in open_:
        at = items.now()
        values = items.existing(
            store,
            "gaia_drift_events",
            {"status": "resolved", "resolved_by": actor, "resolved_at": at, "resolution": resolution},
        )
        items.logged_change(
            store,
            partial(
                store.update, "gaia_drift_events", values, {"drift_id": ev["drift_id"], "status": "open"}
            ),
            actor=actor,
            actor_type=ActorType.SERVICE if ":" in actor and "@" not in actor else ActorType.USER,
            entity_type="drift_event",
            entity_id=str(ev["drift_id"]),
            action="resolved",
            before=ev,
            after={"status": "resolved", "resolved_by": actor, "resolution": resolution},
        )
    return len(open_)


def drift_resolution(row: Row) -> str:
    """How publishing this version settles open drift: keeping the platform's value, restoring GAIA's, or a
    plain republish."""
    if str(row.get("proposed_by") or "").startswith("drift:"):
        return "kept"
    if "restored the approved value" in str(row.get("review_note") or ""):
        return "restored"
    return "republished"


@dataclass
class PublishStats:
    published: int = 0
    failed: int = 0
    blocked_by_drift: int = 0
    withdrawn: int = 0
    kept_existing: int = 0  # comments someone else wrote, left alone (D-140, D-142)
    fixes_found: int = 0  # failed KPIs with a fix waiting for the owner (D-164)
    errors: list[str] = field(default_factory=list)


def _last_published_hash(g: Gaia, item_type: str, item_id: str) -> str | None:
    hist = items.history(g.store, item_type, item_id)
    for h in reversed(hist):
        if h.get("published_hash"):
            return str(h["published_hash"])
    return None


def _is_last(live: str | None, last: str | None) -> bool:
    """The live text is what Gaia left there: what it last published, or nothing after it took that away."""
    return text_hash(live) == last or (not live and last == text_hash(""))


def _copied(g: Gaia, asset: AssetRef, column: str, live: str) -> bool:
    """A table Gaia built starts with the comments of the columns it reads: nobody wrote this one here (D-229)."""
    if "mapping" not in items.installed_modules(g.store):
        return False
    from gaia.domain.mapping import AUDIT_COLUMNS
    from gaia.domain.nested import table_and_column
    from gaia.services.mapping.project import load_project

    for a in g.store.select("gaia_map_artifacts", {"is_current": True}):
        if str(a["target_object"]).lower() != asset.asset_id.lower() or a["status"] not in (
            Status.APPROVED.value,  # being written now
            Status.PUBLISHED.value,
        ):
            continue
        pid = str(a["project_id"])
        model = load_project(g, pid).model
        if model.existing_table:
            return False
        if column.lower() in AUDIT_COLUMNS or any(
            c.name.lower() == column.lower() and (c.description or "").strip() == live for c in model.columns
        ):
            return True  # Gaia's own words, written with the table
        for m in g.store.select("gaia_mappings", {"project_id": pid, "is_current": True}):
            if str(m["target_column"]).lower() != column.lower():
                continue
            for ref in items.loads(m["source_refs_json"], []) or []:
                table, col = table_and_column(str(ref))
                if (g.publisher.get_column_comment(AssetRef.parse(table), col) or "").strip() == live:
                    return True
    return False


def _pipeline_datasets(g: Gaia, asset_id: str) -> list[dict[str, Any]]:
    """What Gaia's pipelines say about a table of this name. Every version: an older one may have written it."""
    if not g.store.table_exists("gaia_pipelines"):
        return []
    table = AssetRef.parse(asset_id).table.lower()
    return [
        d
        for r in g.store.select("gaia_pipelines")
        for d in (items.loads(r.get("spec_json"), {}) or {}).get("datasets") or []
        if str(d.get("name") or "").lower() == table
    ]


# what makes a table or view of Gaia's anew: a mapping, a match list, the view with corrected data
REBUILDS = (
    ("write_target", "map_artifact"),
    ("write_target", "match_set"),
    ("write_corrected_view", "asset"),
)


def _rebuilt_at(g: Gaia, asset_id: str) -> str:
    """When Gaia last made this table anew, "" when it never did. A load that merges or appends rows leaves the
    comments and keys as they are, so what is gone after one was taken off by somebody."""
    from gaia.domain.evidence import canonical_time
    from gaia.services.platform_writes import earlier_writes

    return max(
        (
            canonical_time(w["at"]) or ""
            for op, made_by in REBUILDS
            for w in earlier_writes(g.store, op, made_by, asset_id)
            if w["outcome"] != "failed"
            and (w["target"].get("mode") or w["target"].get("kind")) in ("table", "view")
        ),
        default="",
    )


def _written_at(g: Gaia, entity_type: str, op: str, entity_id: str, published_at: Any) -> str:
    """When Gaia last wrote this text or key: when it was published, or put back after that."""
    from gaia.domain.evidence import canonical_time
    from gaia.services.platform_writes import PREFIX

    log = g.store.select(
        "gaia_audit_log",
        {"entity_type": entity_type, "entity_id": entity_id, "action": PREFIX + op, "outcome": "done"},
    )
    return max([canonical_time(published_at) or "", *(canonical_time(r["event_at"]) or "" for r in log)])


def replaced_by_gaia(g: Gaia, row: Row, live: str | None, rebuilt: str | None = None) -> bool:
    """The approved text is gone because Gaia built the table again, not because somebody changed it: the text that
    is there came with the table, or there is none since. ``rebuilt``: ``_rebuilt_at``, when it is known."""
    asset, column = AssetRef.parse(row["asset_id"]), str(row["column_name"])
    text = (live or "").strip()
    if text and any(
        str(c.get("name") or "").lower() == column.lower() and str(c.get("comment") or "").strip() == text
        for d in _pipeline_datasets(g, asset.asset_id)
        for c in d.get("columns") or []
    ):
        return True
    rebuilt = _rebuilt_at(g, asset.asset_id) if rebuilt is None else rebuilt
    if not rebuilt or rebuilt < _written_at(
        g, "column_meaning", "set_column_comment", str(row["meaning_id"]), row.get("published_at")
    ):
        return False
    return not text or _copied(g, asset, column, text)


def _build_took(g: Gaia, row: Row, there: str, rebuilt: str) -> bool:
    """The comment on a table is what a build of Gaia's left there, and not somebody's own."""
    if there:
        return built_with_comment(g, str(row["asset_id"]), there)
    return bool(rebuilt) and rebuilt >= _written_at(
        g, "table_description", "set_table_comment", str(row["description_id"]), row.get("published_at")
    )


def put_back_texts(g: Gaia, asset_id: str) -> int:
    """A table Gaia built again has the texts of the build: write the approved ones back, and declare its keys again.
    What somebody changed or took off outside Gaia stays, for the check for outside changes to ask about.
    Returns how many column texts were put back."""
    from gaia.domain.evidence import canonical_time
    from gaia.services import table_keys

    asset = AssetRef.parse(asset_id)
    rebuilt = _rebuilt_at(g, asset_id)
    live = g.publisher.get_column_comments(asset)
    lost = [
        (r, comment_text(g.cfg.publish.comment_template, r))
        for r in g.store.select(
            "gaia_column_meanings",
            {"asset_id": asset_id, "is_current": True, "status": Status.PUBLISHED.value},
        )
    ]
    lost = [(r, t) for r, t in lost if live.get(str(r["column_name"]).lower(), "").strip() != t]
    done = 0
    for r, text in lost:
        column = str(r["column_name"])
        if not replaced_by_gaia(g, r, live.get(column.lower()), rebuilt):
            continue
        if not items.unchanged(
            g.store, "column_meaning", r
        ):  # retired or decided on since it was read (D-283)
            continue
        done += 1
        with platform_write(
            g.store,
            actor=PUBLISHER,
            entity_type="column_meaning",
            entity_id=str(r["meaning_id"]),
            op="set_column_comment",
            target={"object": f"{asset_id}.{column}", "kind": "column_comment", "version": r["version"]},
            before={"comment": live.get(column.lower())},
            intended={"comment_sha256": text_hash(text)},
        ) as w:
            g.publisher.set_column_comment(asset, column, text)
            tags = items.loads(r.get("published_tags_json"), {}) if g.cfg.publish.write_tags else {}
            if tags:
                g.publisher.set_column_tags(asset, column, tags)
            w.note(comment_sha256=text_hash(text), written=True)
        if r.get("published_hash") != text_hash(text):
            items.set_fields(
                g.store,
                "column_meaning",
                r,
                {"published_hash": text_hash(text)},
                actor=PUBLISHER,
                action="put_back",
            )
    if g.store.table_exists("gaia_table_descriptions") and g.cfg.descriptions.write_to_catalog:
        d = items.get_current(g.store, "table_description", asset_id)
        there = (g.publisher.get_table_comment(asset) or "").strip()
        text = str((d or {}).get("description") or "").strip()
        if (
            d
            and d["status"] == Status.PUBLISHED.value
            and text
            and there != text
            and _build_took(g, d, there, rebuilt)
            and items.unchanged(g.store, "table_description", d)
        ):
            with platform_write(
                g.store,
                actor=PUBLISHER,
                entity_type="table_description",
                entity_id=str(d["description_id"]),
                op="set_table_comment",
                target={"object": asset_id, "kind": "table_comment", "version": d["version"]},
                before={"comment": there},
                intended={"comment_sha256": text_hash(text)},
            ):
                g.publisher.set_table_comment(asset, text)
    if table_keys.installed(g) and g.cfg.keys.write_to_catalog:
        keys = g.store.select(
            table_keys.TABLE, {"asset_id": asset_id, "is_current": True, "status": Status.PUBLISHED.value}
        )
        for k in sorted(keys, key=lambda k: k["kind"] != table_keys.PRIMARY):
            if rebuilt < (canonical_time(k.get("published_at")) or "") or not rebuilt:
                continue  # it was there after the last build: somebody took it off
            if table_keys.live_columns(g, k) is None:
                k = items.set_status(
                    g.store,
                    table_keys.ITEM,
                    k,
                    Status.APPROVED,
                    actor=PUBLISHER,
                    actor_type=ActorType.SERVICE,
                    extra={"published_at": None, "published_hash": None},
                    check=False,
                )
                table_keys.publish_key(g, k)
    return done


def publish_column_meaning(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    stats = stats or PublishStats()
    asset = AssetRef.parse(row["asset_id"])
    text = comment_text(g.cfg.publish.comment_template, row)
    # Never overwrite a platform value someone changed outside GAIA: that goes through drift first.
    last_hash = _last_published_hash(g, "column_meaning", row["meaning_id"])
    if not last_hash and not g.cfg.publish.overwrite_existing_column_comments:
        # First publish: keep a comment someone else wrote (D-142).
        live = (g.publisher.get_column_comment(asset, row["column_name"]) or "").strip() or None
        if live is not None and live != text and not _copied(g, asset, str(row["column_name"]), live):
            stats.kept_existing += 1
            if row.get("publish_error") != KEPT_COLUMN_COMMENT:
                items.set_fields(
                    g.store,
                    "column_meaning",
                    row,
                    {"publish_error": KEPT_COLUMN_COMMENT},
                    actor=PUBLISHER,
                    action="publish_error",
                )
                items.audit(
                    g.store,
                    actor=PUBLISHER,
                    actor_type=ActorType.SERVICE,
                    entity_type="column_meaning",
                    entity_id=row["meaning_id"],
                    action="publish:kept_existing_comment",
                    before={"comment": live},
                    after={"comment": live, "not_written": text},
                )
                return {**row, "publish_error": KEPT_COLUMN_COMMENT}
            return row
    if last_hash:
        live = g.publisher.get_column_comment(asset, row["column_name"])
        if not _is_last(live, last_hash) and text_hash(live) != text_hash(text):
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
            # resolved below, once the write has succeeded
    if not items.unchanged(g.store, "column_meaning", row):
        return row  # decided or replaced since this run read it: nothing is written (D-283)
    obj = f"{row['asset_id']}.{row['column_name']}"
    tags = {"gaia_semantic_type": row.get("semantic_type") or "", "gaia_pii": row.get("pii") or ""}
    tags = {k: v for k, v in tags.items() if v}
    written_tags: dict[str, str] | None = None
    try:
        with platform_write(
            g.store,
            actor=PUBLISHER,
            entity_type="column_meaning",
            entity_id=str(row["meaning_id"]),
            op="set_column_comment",
            target={"object": obj, "kind": "column_comment", "version": row["version"]},
            before={"comment": g.publisher.get_column_comment(asset, row["column_name"])},
            intended={"comment_sha256": text_hash(text)},
        ) as w:
            g.publisher.set_column_comment(asset, row["column_name"], text)
            w.note(comment_sha256=text_hash(text), written=True)
        if g.cfg.publish.write_tags and tags:
            live_tags = g.publisher.get_column_tags(asset, row["column_name"]) or {}
            with platform_write(
                g.store,
                actor=PUBLISHER,
                entity_type="column_meaning",
                entity_id=str(row["meaning_id"]),
                op="set_column_tags",
                target={"object": obj, "kind": "column_tags", "version": row["version"]},
                before={"tags": {k: live_tags.get(k) for k in tags}},
                intended={"tags": tags},
            ) as w:
                g.publisher.set_column_tags(asset, row["column_name"], tags)
                w.note(tags=tags)
            written_tags = tags
        if g.cfg.publish.write_tags and _take_back_tags(g, row, tags):  # one that this version leaves empty
            written_tags = tags
    except Exception as e:
        items.set_fields(
            g.store,
            "column_meaning",
            row,
            {"publish_error": scrub_error(e, 1000)},
            actor=PUBLISHER,
            action="publish_error",
        )
        stats.failed += 1
        stats.errors.append(f"{row['asset_id']}.{row['column_name']}: {scrub_error(e)}")
        return row
    resolve_drift(g, str(row["meaning_id"]), PUBLISHER, resolution=drift_resolution(row))
    # The previously published version (if any) is now superseded.
    for h in items.history(g.store, "column_meaning", row["meaning_id"]):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(row["version"]):
            items.set_status(
                g.store, "column_meaning", h, Status.SUPERSEDED, actor=PUBLISHER, actor_type=ActorType.SERVICE
            )
    stats.published += 1
    extra: Row = {"published_at": items.now(), "published_hash": text_hash(text), "publish_error": None}
    if written_tags is not None:
        extra.update(
            items.existing(
                g.store, "gaia_column_meanings", {"published_tags_json": items.dumps(written_tags)}
            )
        )
    return items.set_published(g.store, "column_meaning", row, actor=PUBLISHER, extra=extra)


KEPT_COLUMN_COMMENT = (
    "The column already has a comment Gaia didn't write, so Gaia kept it. "
    "An admin can allow replacing it in Settings → Review and publishing."
)
KEPT_COMMENT = (
    "The table already has a comment Gaia didn't write, so Gaia kept it. "
    "An admin can allow replacing it in Settings → Review and publishing."
)


def built_with_comment(g: Gaia, asset_id: str, live: str) -> bool:
    """The table's comment came with the table, from Gaia's own mapping, matching or pipeline: nobody wrote it, so an
    approved description replaces it."""
    from gaia.services.platform_writes import earlier_writes

    for kind in ("map_artifact", "match_set"):
        for w in earlier_writes(g.store, "set_table_comment", kind, asset_id):
            meant = w["intended"]
            if w["outcome"] != "failed" and (
                meant.get("comment_sha256") == text_hash(live)
                or str(meant.get("comment") or "").strip() == live
            ):
                return True
    return any(str(d.get("comment") or "").strip() == live for d in _pipeline_datasets(g, asset_id))


def table_comment_plan(g: Gaia, row: Row) -> dict[str, Any]:
    """What publishing this description would do: the comment now, the comment after, and why.

    ``action``: ``write`` (empty, Gaia's own, or overwrite allowed), ``keep`` (someone else's comment and
    overwrite is off), ``same`` (already there) or ``off`` (write-back turned off)."""
    asset = AssetRef.parse(row["asset_id"])
    text = str(row.get("description") or "").strip()
    try:
        live = g.publisher.get_table_comment(asset)
    except Exception as e:  # the screen still shows the plan; the publish job reports the error
        log.warning("could not read the comment of %s: %s", row["asset_id"], e)
        live = None
    live = (live or "").strip() or None
    last = _last_published_hash(g, "table_description", row["description_id"])
    ours = live is not None and text_hash(live) == last
    if not g.cfg.descriptions.write_to_catalog:
        action = "off"
    elif live is not None and live == text:
        action = "same"
    elif (
        live is None
        or ours
        or g.cfg.descriptions.overwrite_existing
        or built_with_comment(g, str(row["asset_id"]), live)
    ):
        action = "write"
    else:
        action = "keep"
    return {"current": live, "proposed": text, "action": action, "ours": ours}


def _comment_before(g: Gaia, row: Row, plan: dict[str, Any]) -> str | None:
    """The comment there before Gaia first wrote one, kept so retiring the description can put it back."""
    if not plan["ours"]:
        return plan["current"]
    for h in reversed(items.history(g.store, "table_description", row["description_id"])):
        if h.get("published_hash"):
            return h.get("comment_before")
    return None


def publish_table_description(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    """Write an approved table description as the table comment (``COMMENT ON TABLE``), audited before and after."""
    stats = stats or PublishStats()
    if not str(row.get("description") or "").strip():
        return row
    plan = table_comment_plan(g, row)
    if plan["action"] == "off":
        return row  # kept in Gaia only
    rid, ver = row["description_id"], row["version"]
    if plan["action"] == "keep":
        stats.kept_existing += 1
        if row.get("publish_error") != KEPT_COMMENT:
            items.set_fields(
                g.store,
                "table_description",
                row,
                {"publish_error": KEPT_COMMENT},
                actor=PUBLISHER,
                action="publish_error",
            )
            items.audit(
                g.store,
                actor=PUBLISHER,
                actor_type=ActorType.SERVICE,
                entity_type="table_description",
                entity_id=rid,
                action="publish:kept_existing_comment",
                before={"comment": plan["current"]},
                after={"comment": plan["current"], "not_written": plan["proposed"]},
            )
            return {**row, "publish_error": KEPT_COMMENT}
        return row
    before = _comment_before(g, row, plan)
    if not items.unchanged(g.store, "table_description", row):
        return row  # decided or replaced since this run read it: nothing is written (D-283)
    if plan["action"] == "write":
        try:
            with platform_write(
                g.store,
                actor=PUBLISHER,
                entity_type="table_description",
                entity_id=str(rid),
                op="set_table_comment",
                target={"object": row["asset_id"], "kind": "table_comment", "version": ver},
                before={"comment": plan["current"]},
                intended={"comment_sha256": text_hash(plan["proposed"])},
            ) as w:
                g.publisher.set_table_comment(AssetRef.parse(row["asset_id"]), plan["proposed"])
                w.note(comment_sha256=text_hash(plan["proposed"]))
        except Exception as e:
            items.set_fields(
                g.store,
                "table_description",
                row,
                {"publish_error": scrub_error(e, 1000)},
                actor=PUBLISHER,
                action="publish_error",
            )
            stats.failed += 1
            stats.errors.append(f"{row['asset_id']} table comment: {scrub_error(e)}")
            return row
        items.audit(
            g.store,
            actor=PUBLISHER,
            actor_type=ActorType.SERVICE,
            entity_type="table_description",
            entity_id=rid,
            action="publish:table_comment",
            before={"comment": plan["current"]},
            after={"comment": plan["proposed"]},
        )
    for h in items.history(g.store, "table_description", rid):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(ver):
            items.set_status(
                g.store,
                "table_description",
                h,
                Status.SUPERSEDED,
                actor=PUBLISHER,
                actor_type=ActorType.SERVICE,
            )
    stats.published += 1
    return items.set_published(
        g.store,
        "table_description",
        row,
        actor=PUBLISHER,
        extra={
            "published_at": items.now(),
            "published_hash": text_hash(plan["proposed"]),
            "publish_error": None,
            "comment_before": before,
        },
    )


def publish_map_artifact(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    from gaia.services.mapping.writer import publish_artifact

    return publish_artifact(g, row, stats)


def publish_kpi(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    from gaia.services.semantics.metricview import publish_kpi as publish

    return publish(g, row, stats)


def publish_table_key(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    from gaia.services.table_keys import publish_key

    return publish_key(g, row, stats)


def publish_dq_correction(g: Gaia, row: Row, stats: PublishStats | None = None) -> Row:
    from gaia.services.quality.correct import publish_correction

    return publish_correction(g, row, stats)


PUBLISHERS = {
    "column_meaning": publish_column_meaning,
    "table_description": publish_table_description,
    "table_key": publish_table_key,
    "map_artifact": publish_map_artifact,
    "kpi": publish_kpi,
    "dq_correction": publish_dq_correction,
}


def publish_item(g: Gaia, item_type: str, row: Row) -> Row:
    fn = PUBLISHERS.get(item_type)
    if fn is None:
        return row  # this item type has nothing to write to the platform (yet)
    return fn(g, row)


def publish_pending(g: Gaia, item_types: list[str] | None = None) -> PublishStats:
    """The sweep: every current ``approved`` item that isn't published yet (spec 8.10, every 15 minutes)."""
    stats = PublishStats()
    # First: what someone took back must not stay in use while hundreds of comments are written
    if not item_types or "dq_correction" in item_types:
        publish_corrections(g, stats, sweep=True)
    for item_type, fn in PUBLISHERS.items():
        if item_type == "dq_correction" or (item_types and item_type not in item_types):
            continue
        t = items.ITEM_TYPES[item_type]
        if not g.store.table_exists(t.table):
            continue  # that module isn't installed
        rows = g.store.select(t.table, {"is_current": True, "status": Status.APPROVED.value})
        if item_type == "column_meaning":
            rows = _publish_columns_together(g, rows, stats)
        batch = g.cfg.publish.batch_size
        for i in range(0, len(rows), batch):
            for r in rows[i : i + batch]:
                _publish_one(g, item_type, fn, r, stats)
    withdraw_retired(g, stats)
    return stats


CORRECT_JOB = "gaia-dq-corrections"


def publish_corrections(g: Gaia, stats: PublishStats | None = None, *, sweep: bool = False) -> PublishStats:
    """Corrections someone approved or took back, and nothing else: the job of their own runs this, so they never
    wait for a long publish run. ``sweep``: the publish job, which leaves new ones to that job while it is on."""
    from gaia.services.quality.correct import installed, sync_changed

    stats = stats or PublishStats()
    if not installed(g):
        return stats
    t = items.ITEM_TYPES["dq_correction"]
    rows = g.store.select(t.table, {"is_current": True, "status": Status.APPROVED.value})
    if rows and not (sweep and _on_its_way(g)):
        for r in rows:
            _publish_one(g, "dq_correction", publish_dq_correction, r, stats)
    sync_changed(g, stats)
    return stats


def _on_its_way(g: Gaia) -> bool:
    """The corrections' own job is waiting or running. Two runs that make a table's first corrected copy at the same
    moment would make two."""
    look = getattr(g.runtime, "active_runs", None)
    runs = look() if callable(look) else None
    return any(str(r.get("name") or "").endswith(CORRECT_JOB) for r in runs or [])


COLUMNS_AT_ONCE = 25


def _publish_columns_together(g: Gaia, rows: list[Row], stats: PublishStats) -> list[Row]:
    """First comments, a table's columns at a time, on a store where each statement takes a second or more: one
    by one took some 14 seconds a column (D-236). Returns the rows that need ``publish_column_meaning``: written
    before, changed outside Gaia, on a column somebody else described, or the only one of its table."""
    if items.transactional(g.store) or g.cfg.publish.write_tags:
        return rows
    rest: list[Row] = []
    tables: dict[str, list[Row]] = {}
    for r in rows:
        tables.setdefault(str(r["asset_id"]), []).append(r)
    for asset_id, mine in tables.items():
        for i in range(0, len(mine), COLUMNS_AT_ONCE):
            some = mine[i : i + COLUMNS_AT_ONCE]
            try:
                rest += _first_comments(g, AssetRef.parse(asset_id), some, stats)
            except Exception as e:  # nothing is lost: each goes on its own, and says what is wrong with it
                log.warning("columns of %s go one at a time: %s", asset_id, scrub_error(e, 300))
                rest += some
    return rest


def _first_comments(g: Gaia, asset: AssetRef, rows: list[Row], stats: PublishStats) -> list[Row]:
    if len(rows) < 2:
        return rows
    ids = [r["meaning_id"] for r in rows]
    known = {
        str(h["meaning_id"])
        for h in g.store.select("gaia_column_meanings", {"meaning_id": ids})
        if h.get("published_hash") or h["status"] == Status.PUBLISHED.value
    } | {str(e["entity_id"]) for e in g.store.select("gaia_drift_events", {"entity_id": ids})}
    live = g.publisher.get_column_comments(asset)
    replace = g.cfg.publish.overwrite_existing_column_comments
    rest: list[tuple[Row, str]] = []
    ready: list[tuple[Row, str]] = []
    for r in rows:
        text = comment_text(g.cfg.publish.comment_template, r)
        there = live.get(str(r["column_name"]).lower(), "").strip()
        plain = str(r["meaning_id"]) not in known and (replace or not there or there == text)
        (ready if plain else rest).append((r, text))
    left = [r for r, _ in rest]
    # decided or replaced since this run read them: nothing is written for those (D-283)
    still = {
        str(r["meaning_id"]) for r in items.unchanged_many(g.store, "column_meaning", [r for r, _ in ready])
    }
    ready = [x for x in ready if str(x[0]["meaning_id"]) in still]
    if len(ready) < 2:
        return left + [r for r, _ in ready]
    writes = [
        ManyWrites(
            entity_id=str(r["meaning_id"]),
            target={
                "object": f"{r['asset_id']}.{r['column_name']}",
                "kind": "column_comment",
                "version": r["version"],
            },
            before={"comment": live.get(str(r["column_name"]).lower())},
            intended={"comment_sha256": text_hash(text)},
        )
        for r, text in ready
    ]

    def write() -> dict[int, BaseException]:
        failed = g.publisher.set_column_comments(asset, {str(r["column_name"]): text for r, text in ready})
        return {i: failed[c] for i, (r, _) in enumerate(ready) if (c := str(r["column_name"])) in failed}

    failed = platform_writes_many(
        g.store,
        writes,
        write,
        actor=PUBLISHER,
        entity_type="column_meaning",
        op="set_column_comment",
        done=lambda w: {**(w.intended or {}), "written": True},
    )
    for i, err in failed.items():
        r = ready[i][0]
        stats.failed += 1
        stats.errors.append(f"{r['asset_id']}.{r['column_name']}: {scrub_error(err)}")
        items.set_fields(
            g.store,
            "column_meaning",
            r,
            {"publish_error": scrub_error(err, 1000)},
            actor=PUBLISHER,
            action="publish_error",
        )
    landed = [x for i, x in enumerate(ready) if i not in failed]
    if landed:
        try:
            stats.published += len(
                items.set_published_many(
                    g.store,
                    "column_meaning",
                    [r for r, _ in landed],
                    actor=PUBLISHER,
                    extra={"published_at": items.now(), "publish_error": None},
                    each={str(r["meaning_id"]): {"published_hash": text_hash(text)} for r, text in landed},
                )
            )
        except Exception as e:  # the comments are there; the next run finds them and records it
            log.exception("couldn't record what was published on %s", asset)
            stats.failed += len(landed)
            stats.errors.append(f"{asset}: {scrub_error(e)}")
    return left


def _publish_one(g: Gaia, item_type: str, fn: Any, row: Row, stats: PublishStats) -> None:
    """One item of the sweep. Publishers record the platform writes that fail; anything else they raise (a
    table that was dropped, an item its writer refuses) is recorded on the item and counted here, so one
    item never stops the ones after it or the withdrawals."""
    try:
        fn(g, row, stats)
    except Exception as e:
        t = items.ITEM_TYPES[item_type]
        log.exception("publishing %s %s failed", item_type, row.get(t.id_col))
        stats.failed += 1
        stats.errors.append(f"{item_type} {row.get(t.id_col)}: {scrub_error(e)}")
        try:  # unchanged text isn't logged again, so a lasting failure is recorded once
            items.set_fields(
                g.store,
                item_type,
                row,
                items.existing(g.store, t.table, {"publish_error": scrub_error(e, 1000)}),
                actor=PUBLISHER,
                action="publish_error",
            )
        except Exception:
            log.exception("couldn't record the publish error on %s %s", item_type, row.get(t.id_col))


def withdraw_retired(g: Gaia, stats: PublishStats | None = None) -> PublishStats:
    """Take retired items off the platform (D-075), and what an undone approval had put there (D-177).
    Idempotent: safe to run on every sweep."""
    stats = stats or PublishStats()
    if g.store.table_exists("gaia_column_meanings"):
        for r in _to_withdraw(g, "column_meaning"):
            _withdraw_column_tags(g, r, stats)
            _withdraw_column_comment(g, r, stats)
    if g.store.table_exists("gaia_table_descriptions"):
        for r in _to_withdraw(g, "table_description"):
            _withdraw_table_comment(g, r, stats)
    from gaia.services.table_keys import withdraw_keys

    withdraw_keys(g, stats)
    if g.store.table_exists("gaia_kpis"):
        from gaia.services.semantics.metricview import withdraw_kpis

        withdraw_kpis(g, stats)
    from gaia.services.quality.correct import sync_changed

    sync_changed(g, stats)
    return stats


def _to_withdraw(g: Gaia, item_type: str) -> list[Row]:
    table = items.ITEM_TYPES[item_type].table
    waiting = [Status.PROPOSED.value, Status.NEEDS_OWNER.value]
    return [
        *g.store.select(table, {"is_current": True, "status": Status.RETIRED.value}),
        *g.store.select(table, {"is_current": True, "status": waiting, "review_note": items.UNDONE}),
    ]


def _undone(g: Gaia, item_type: str, item_id: str) -> set[int]:
    """The versions whose approval was undone. Nothing they wrote is ever put back. The next version starts right
    after one that was undone, and the audit log is what says so: approving it writes over its own note."""
    log = g.store.select("gaia_audit_log", {"entity_type": item_type, "entity_id": item_id, "action": "undo"})
    return {
        int(v) - 1
        for r in log
        if r.get("outcome") != "failed" and (v := (items.loads(r.get("after_json"), {}) or {}).get("version"))
    }


def _taken_back(g: Gaia, item_type: str, r: Row) -> bool:
    """The undone approval has nothing on the platform: what it wrote was taken off by an earlier run (``r`` then
    says what is there instead), or it never wrote anything. What is there is the version before it, and stays."""
    if r["status"] == Status.RETIRED.value:
        return False
    hist = items.history(g.store, item_type, r[items.ITEM_TYPES[item_type].id_col])
    undone = next((h for h in reversed(hist) if int(h["version"]) < int(r["version"])), None)
    return bool(r.get("published_hash")) or not (undone and undone.get("published_hash"))


def _before_undone(g: Gaia, item_type: str, r: Row, last: str | None) -> Row | None:
    """The version published before the one whose approval was undone: its text is the one to put back."""
    if r["status"] == Status.RETIRED.value:
        return None
    item_id = r[items.ITEM_TYPES[item_type].id_col]
    hist, undone = items.history(g.store, item_type, item_id), _undone(g, item_type, item_id)
    return next(
        (
            h
            for h in reversed(hist)
            if h.get("published_hash")
            and int(h["version"]) not in undone
            and str(h["published_hash"]) not in (last, text_hash(""))
        ),
        None,
    )


def _withdraw_column_comment(g: Gaia, r: Row, stats: PublishStats) -> None:
    """Clear a comment that is still exactly what Gaia wrote, or put back Gaia's previous one."""
    if _taken_back(g, "column_meaning", r):
        return
    last = _last_published_hash(g, "column_meaning", r["meaning_id"])
    asset = AssetRef.parse(r["asset_id"])
    live = g.publisher.get_column_comment(asset, r["column_name"])
    if not live or not last or text_hash(live) != last:
        return
    earlier = _before_undone(g, "column_meaning", r, last)
    text = comment_text(g.cfg.publish.comment_template, earlier) if earlier else ""
    if text == live or not items.unchanged(g.store, "column_meaning", r):
        return
    try:
        with platform_write(
            g.store,
            actor=PUBLISHER,
            entity_type="column_meaning",
            entity_id=str(r["meaning_id"]),
            op="restore_column_comment" if text else "clear_column_comment",
            target={"object": f"{r['asset_id']}.{r['column_name']}", "kind": "column_comment"},
            before={"comment": live},
        ) as w:
            g.publisher.set_column_comment(asset, r["column_name"], text)
            w.note(written=text)
    except Exception as e:
        stats.errors.append(f"{r['asset_id']}.{r['column_name']}: {scrub_error(e)}")
        return
    # what Gaia left there, so approving it again isn't taken for a change made outside Gaia
    items.set_fields(
        g.store, "column_meaning", r, {"published_hash": text_hash(text)}, actor=PUBLISHER, action="withdrawn"
    )
    stats.withdrawn += 1


def _tags_left(g: Gaia, meaning_id: str) -> tuple[dict[str, str], dict[str, str]]:
    """(the tags on this column that Gaia wrote last, what somebody else had in the same tags before that). From the
    log of its writes, so a tag that only somebody else ever set is in neither."""
    from gaia.services.platform_writes import earlier_writes

    log = [
        w
        for op in ("set_column_tags", TAKE_TAGS)
        for w in earlier_writes(g.store, op, "column_meaning", entity_id=meaning_id)
        if w["outcome"] != "failed"
    ]
    mine: dict[str, str] = {}
    theirs: dict[str, str] = {}
    for w in sorted(log, key=lambda w: str(w["at"])):
        had = w["before"].get("tags") or {}
        for k, v in (w["intended"].get("tags") or {}).items():
            if had.get(k) is not None and had[k] != mine.get(k):
                theirs[k] = str(had[k])
            elif had.get(k) is None:
                theirs.pop(k, None)
            if v is None or k in (w["intended"].get("not_ours") or []):
                mine.pop(k, None)
            else:
                mine[k] = str(v)
    return mine, theirs


TAKE_TAGS = "take_back_column_tags"


def _take_back_tags(g: Gaia, r: Row, want: dict[str, str]) -> bool:
    """Take off the tags Gaia itself set on a column and that ``want`` doesn't have, or put back what was there before
    Gaia's. A tag that says something else by now, or that somebody else had set, stays."""
    hist = items.history(g.store, "column_meaning", r["meaning_id"])
    if not any(items.loads(h.get("published_tags_json"), {}) for h in hist):
        return False
    mine, theirs = _tags_left(g, str(r["meaning_id"]))
    asset, column = AssetRef.parse(r["asset_id"]), str(r["column_name"])
    if not (old := {k: v for k, v in mine.items() if want.get(k) != v}):
        return False
    live = g.publisher.get_column_tags(asset, column) or {}
    to = {k: want.get(k, theirs.get(k)) for k, v in old.items() if live.get(k) == v}
    if not to or not items.unchanged(g.store, "column_meaning", r):
        return False
    with platform_write(
        g.store,
        actor=PUBLISHER,
        entity_type="column_meaning",
        entity_id=str(r["meaning_id"]),
        op=TAKE_TAGS,
        target={"object": f"{asset.asset_id}.{column}", "kind": "column_tags", "version": r["version"]},
        before={"tags": {k: live[k] for k in to}},
        intended={"tags": to, "not_ours": [k for k in to if k not in want]},
    ):
        g.publisher.set_column_tags(asset, column, {k: v for k, v in to.items() if v is not None})
        g.publisher.unset_column_tags(asset, column, [k for k, v in to.items() if v is None])
    return True


def _withdraw_column_tags(g: Gaia, r: Row, stats: PublishStats) -> None:
    """The tags of a retired meaning, or of an approval that was undone: then the version before it has its own."""
    want: dict[str, str] = {}
    if r["status"] != Status.RETIRED.value:
        older = [
            h
            for h in items.history(g.store, "column_meaning", r["meaning_id"])
            if int(h["version"]) < int(r["version"])
        ]
        if not older or not older[-1].get("published_hash"):
            return  # what was undone never got there
        undone = _undone(g, "column_meaning", r["meaning_id"])
        before = next(
            (h for h in reversed(older[:-1]) if h.get("published_hash") and int(h["version"]) not in undone),
            None,
        )
        want = items.loads((before or {}).get("published_tags_json"), {}) or {}
    try:
        if not _take_back_tags(g, r, want):
            return
    except Exception as e:
        stats.errors.append(f"{r['asset_id']}.{r['column_name']} tags: {scrub_error(e)}")
        return
    items.set_fields(
        g.store,
        "column_meaning",
        r,
        items.existing(g.store, "gaia_column_meanings", {"published_tags_json": items.dumps(want)}),
        actor=PUBLISHER,
        action="withdrawn",
    )
    stats.withdrawn += 1


def _withdraw_table_comment(g: Gaia, r: Row, stats: PublishStats) -> None:
    """A retired description: put back the comment that was there before, if Gaia's text is still there."""
    if _taken_back(g, "table_description", r):
        return
    last = _last_published_hash(g, "table_description", r["description_id"])
    asset = AssetRef.parse(r["asset_id"])
    try:
        live = g.publisher.get_table_comment(asset)
    except Exception as e:
        stats.errors.append(f"{r['asset_id']} table comment: {e}")
        return
    if not last or text_hash((live or "").strip() or None) != last:
        return
    before = next(
        (
            h.get("comment_before")
            for h in reversed(items.history(g.store, "table_description", r["description_id"]))
            if h.get("published_hash")
        ),
        None,
    )
    if earlier := _before_undone(g, "table_description", r, last):
        before = str(earlier.get("description") or "").strip()
    if not items.unchanged(g.store, "table_description", r):
        return
    try:
        with platform_write(
            g.store,
            actor=PUBLISHER,
            entity_type="table_description",
            entity_id=str(r["description_id"]),
            op="restore_table_comment",
            target={"object": r["asset_id"], "kind": "table_comment"},
            before={"comment": live},
            intended={"comment": before or ""},
        ) as w:
            g.publisher.set_table_comment(asset, before or "")
            w.note(restored=before or "")
    except Exception as e:
        stats.errors.append(f"{r['asset_id']} table comment: {scrub_error(e)}")
        return
    items.audit(
        g.store,
        actor=PUBLISHER,
        actor_type=ActorType.SERVICE,
        entity_type="table_description",
        entity_id=r["description_id"],
        action="withdraw:table_comment",
        before={"comment": live},
        after={"comment": before or ""},
    )
    if earlier:  # Gaia's own words are there again: approving the item later writes over them
        items.set_fields(
            g.store,
            "table_description",
            r,
            {"published_hash": text_hash(before), "comment_before": earlier.get("comment_before")},
            actor=PUBLISHER,
            action="withdrawn",
        )
    stats.withdrawn += 1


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
        if item_type == "match_set":
            return  # matching reads every record, so the publish job does it, not the person's click
        if g.cfg.publish.mode == "auto_on_approve":
            publish_item(g, item_type, row)

    return hook
