"""Writes the table that says which records are the same thing: only for approved rules, and only a table
that matching made itself (D-211)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.matching import approval_problem, one_of
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.mapping.project import source_meanings
from gaia.services.mapping.writer import register_asset
from gaia.services.masking import Sensitivity
from gaia.services.matching import sets
from gaia.services.matching.check import matcher
from gaia.services.platform_writes import platform_write

log = logging.getLogger(__name__)

COLUMNS = {
    "match_id": ("Match ID", "identifier", "The same for every record of the same {thing}."),
    "source_system": ("Source System", "category", "The system the record comes from."),
    "source_table": ("Source Table", "category", "The table the record is in."),
    "source_key": ("Source Key", "foreign_key", "The record's own key in its table. Join on it."),
    "records_matched": ("Records Matched", "quantity", "How many records have this match ID. 1 means no match."),
    "matched_by": ("Matched By", "category", "The approved rules that joined the record to others."),
    "record_id": ("Record ID", "identifier", "Gaia's own ID for the record: a hash of its table and key."),
    "updated_at": ("Updated At", "timestamp", "When Gaia last worked out the matches."),
}  # fmt: skip


class NotApproved(RuntimeError):
    pass


def write(g: Gaia, row: Row) -> Row:
    """Count again on today's data, then replace the table. Raises with the reason when the data no longer
    fits the approved rules; the table then stays as it was."""
    if row["status"] not in APPROVED:
        raise NotApproved(f"the rules for {row['name']} are {row['status']}, not approved")
    if not row.get("target_object"):
        raise NotApproved("no table is named for the matches")
    sid, target = str(row["set_id"]), AssetRef.parse(str(row["target_object"]))
    sets.check_target(g, target.asset_id, sid)
    # Taken before the answers are read, and they are read once: what is counted is what is written, and an
    # answer given meanwhile counts as not in the table yet.
    started = items.now()
    same, apart = answers = sets.decided(g, sid)
    row, got = sets.check(g, row, answers)
    if problem := approval_problem(row):
        raise ValueError(problem)
    if not sets.still_in_use(g, row):
        raise NotApproved("the rules were changed or retired while Gaia was counting")
    plan = sets.plan_of(row)
    m = matcher(g, sid, plan, same, apart)
    exists = g.engine.table_exists(target)
    batch = str(uuid.uuid4())
    sql = m.result(got.rounds, got.overrides, batch, g.engine.table_name(target) if exists else None)
    with platform_write(
        g.store,
        actor=sets.MATCHER,
        entity_type=sets.ITEM,
        entity_id=sid,
        op="write_target",
        target={"object": target.asset_id, "kind": "table", "mode": "table", "version": row["version"]},
        before={"exists": exists},
        intended={"mode": "table", "batch_id": batch, "plan_hash": plan.plan_hash()},
    ) as w:
        res = g.engine.write_target(target, sql, "table", ["record_id"], columns=list(COLUMNS))
        done = res.as_dict() if res is not None else {}
        w.note(**{k: v for k, v in done.items() if k != "mode"})
    facts = {**(got.checks.get("groups") or {}), "answers": len(same) + len(apart), "batch": batch}
    row = items.set_fields(
        g.store,
        sets.ITEM,
        row,
        {"written_at": started, "written_json": items.dumps(facts), "publish_error": None},
        actor=sets.MATCHER,
        action="write",
    )
    if not g.store.select("gaia_column_meanings", {"asset_id": target.asset_id}, limit=1):
        _describe(g, row, target)  # the first time, and again when that failed
    from gaia.services.publish import put_back_texts

    try:
        put_back_texts(g, target.asset_id)  # replacing the table took its approved texts and keys off
    except Exception as e:  # the table is written; the check for outside changes puts back what is missing
        log.warning("texts of %s not put back: %s", target.asset_id, scrub_error(e))
    return row


def _describe(g: Gaia, row: Row, target: AssetRef) -> None:
    """The table's place in Gaia: an owner, a comment and approved meanings, so nothing is guessed about it."""
    text = f"Which records are the same {row['name']} across systems. One row per record; a shared match_id means the same one."
    with platform_write(
        g.store,
        actor=sets.MATCHER,
        entity_type=sets.ITEM,
        entity_id=str(row["set_id"]),
        op="set_table_comment",
        target={"object": target.asset_id, "kind": "table_comment"},
        before={"comment": None},
        intended={"comment": text},
    ):
        g.publisher.set_table_comment(target, text)
    owner = next(
        (str(a["owner"]) for a in g.store.select("gaia_assets", {"asset_id": row["asset_id"]}) if a.get("owner")),
        g.admin_principal(),
    )  # fmt: skip
    register_asset(g, target, owner)
    from gaia.services.publish import publish_item

    pii = _key_pii(g, row)
    types = {c.name.lower(): c.data_type for c in g.collector.describe(target).columns}
    known = source_meanings(g, target.asset_id)
    for name, (label, kind, says) in COLUMNS.items():
        if name in known:
            continue
        m = items.add_version(
            g.store,
            "column_meaning",
            None,
            {
                "asset_id": target.asset_id,
                "column_name": name,
                "data_type": types.get(name),
                "business_name": label,
                "description": says.format(thing=one_of(str(row["name"]))),
                "semantic_type": kind,
                "unit": None,
                "pii": pii if name in ("source_key", "record_id") else "none",
                "alternatives_json": "[]",
                "question_for_owner": None,
                "status": Status.APPROVED.value,
                "confidence": 1.0,
                "evidence_json": items.dumps([f"written by Gaia from the matching rules for {row['name']}"]),
                "rationale": "Gaia writes this table.",
                "proposed_by": sets.MATCHER,
                "proposed_at": items.now(),
                "assigned_role": Role.ENGINEER.value,
                "assigned_to": None,
                "reviewer": sets.MATCHER,
                "reviewed_at": items.now(),
                "review_note": f"follows the matching rules approved by {row.get('reviewer')}",
                "published_at": None,
                "published_hash": None,
                "publish_error": None,
            },
            actor=sets.MATCHER,
            actor_type=ActorType.SERVICE,
            action="propose:matching",
            lineage=ai_lineage.Lineage(None, ai_lineage.ref(sets.ITEM, str(row["set_id"]), row["version"])),
        )
        publish_item(g, "column_meaning", m)


def _key_pii(g: Gaia, row: Row) -> str:
    """The keys are copied into the table, so it is as sensitive as the most sensitive of them."""
    sens = Sensitivity(g)
    for s in sets.plan_of(row).sources:
        if any(key_sensitive(sens, s.asset, k) for k in s.key):
            return "likely"
    return "none"


def key_sensitive(sens: Sensitivity, asset: str, path: str) -> bool:
    """Whether a column, or a field inside one, is sensitive: by the whole column or by the field's name."""
    return any(sens.verdict(asset, p).sensitive for p in {path, path.split(".")[0], path.split(".")[-1]})


def publish_match_set(g: Gaia, row: Row, stats: Any = None) -> Row:
    """Approved rules become a table. A failure is recorded on the item and tried again by the next run. Only
    ``gaia-map-match`` calls this, one run at a time, so two runs never write the same table."""
    if not sets.still_in_use(g, row):  # changed or retired since this run read its list
        return row
    try:
        row = write(g, row)
    except Exception as e:
        row = items.set_fields(
            g.store,
            sets.ITEM,
            row,
            {"publish_error": scrub_error(e, 1000)},
            actor=sets.MATCHER,
            action="publish_error",
        )
        if stats is not None:
            stats.failed += 1
            stats.errors.append(f"{row['name']}: {scrub_error(e, 500)}")
        return row
    for h in items.history(g.store, sets.ITEM, str(row["set_id"])):
        if h["status"] == Status.PUBLISHED.value and int(h["version"]) != int(row["version"]):
            items.set_status(
                g.store, sets.ITEM, h, Status.SUPERSEDED, actor=sets.MATCHER, actor_type=ActorType.SERVICE
            )
    if row["status"] == Status.APPROVED.value:
        row = items.set_published(
            g.store,
            sets.ITEM,
            row,
            actor=sets.MATCHER,
            extra={"published_at": items.now(), "published_hash": sets.plan_of(row).plan_hash()},
        )
    if stats is not None:
        stats.published += 1
    return row
