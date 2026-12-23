"""Table descriptions (D-140): the AI drafts what a table is, people approve it, Gaia writes the table comment.

The model sees names, approved or draft meanings and profile stats only: never a data value. Text that came
from elsewhere (meaning descriptions, the existing comment) goes through the same value masking as samples.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.meanings import TableDescriptionResponse
from gaia.domain.review import Actor, route_proposal
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.history import profile_evidence
from gaia.services.masking import column_is_sensitive, prompt_value
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import profile_from_rows

log = logging.getLogger(__name__)

PURPOSE = "table_description"
ITEM = "table_description"
TABLE = "gaia_table_descriptions"
# A person's decision is never replaced by a job; a forced job run only replaces an AI draft still waiting.
KEEP = {Status.APPROVED.value, Status.PUBLISHED.value}
WAITING = {Status.PROPOSED.value, Status.NEEDS_OWNER.value}


@dataclass
class DescribeStats:
    drafted: int = 0
    skipped: int = 0
    llm_calls: int = 0
    budget_exhausted: bool = False
    errors: list[str] = field(default_factory=list)


def installed(g: Gaia) -> bool:
    return g.store.table_exists(TABLE)


def current(g: Gaia, asset_id: str) -> Row | None:
    return items.get_current(g.store, ITEM, asset_id) if installed(g) else None


def _mask(g: Gaia, text: Any) -> str | None:
    if text in (None, ""):
        return None
    return prompt_value(str(text), sensitive_column=False, privacy=g.cfg.privacy)


def description_context(g: Gaia, asset_id: str) -> dict[str, Any]:
    """What the model sees for one table. Names, meanings and stats only; no samples, min/max or top values."""
    asset = AssetRef.parse(asset_id)
    schema = g.collector.describe(asset)
    profile = profile_from_rows(asset, g.store.select("gaia_profiles", {"asset_id": asset_id}))
    meanings = {
        str(r["column_name"]).lower(): r
        for r in g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True})
    }
    table = (
        items.get_current(g.store, "table_meaning", asset_id)
        if g.store.table_exists("gaia_table_meanings")
        else None
    )
    try:
        keys = list(g.collector.primary_key(asset))
    except Exception:  # keys are a hint; a catalog without constraints still gets a description
        keys = []
    try:
        lineage = g.collector.lineage(asset, g.cfg.context.lineage_hops)
        upstream, downstream = lineage.upstream_tables, lineage.downstream_tables
    except Exception:
        upstream, downstream = [], []
    cols: list[dict[str, Any]] = []
    for col in schema.columns[: max(1, g.cfg.llm.max_columns_per_call)]:
        m = meanings.get(col.name.lower()) or {}
        status = str(m.get("status") or "")
        approved_type = str(m.get("semantic_type")) if status in APPROVED else None
        prof = profile.column(col.name) if profile else None
        entry: dict[str, Any] = {
            "name": col.name,
            "data_type": col.data_type,
            "business_name": m.get("business_name") or None,
            "meaning": _mask(g, m.get("description")),
            "semantic_type": m.get("semantic_type") or None,
            "meaning_status": "approved" if status in APPROVED else ("draft" if m else "none"),
            "sensitive": column_is_sensitive(col, g.cfg.privacy, approved_type),
        }
        if prof:
            entry["null_pct"] = prof.null_pct
            entry["unique_ratio"] = round(prof.unique_ratio, 4)
        cols.append(entry)
    if not keys and profile:
        # no declared key: identifiers that are (nearly) unique; gaps and repeats become caveats below
        keys = [
            c["name"]
            for c in sorted(cols, key=lambda c: -float(c.get("unique_ratio") or 0))
            if float(c.get("unique_ratio") or 0) >= 0.95
            and (
                c.get("semantic_type") == "identifier"
                or (c.get("semantic_type") is None and not c.get("null_pct"))
            )
        ][:1]
    notes = _quality_notes(g, asset_id, keys, cols)
    tname = None
    if table and table.get("status") not in (Status.REJECTED.value, Status.RETIRED.value):
        tname = {
            "business_name": table.get("business_name"),
            "status": "approved" if table["status"] in APPROVED else "draft",
            "summary": _mask(g, table.get("description")),
        }
    return {
        "table": asset_id,
        "schema": asset.schema_,
        "table_name": tname,
        "existing_comment": _mask(g, schema.comment),
        "row_count": profile.row_count if profile else None,
        "keys": keys,
        "upstream_tables": upstream,
        "downstream_tables": downstream,
        "quality_notes": notes,
        "columns": cols,
    }


def _quality_notes(g: Gaia, asset_id: str, keys: list[str], cols: list[dict[str, Any]]) -> list[str]:
    """Known caveats a reader should see: gaps or repeats in the keys, and open quality incidents."""
    notes: list[str] = []
    by = {str(c["name"]).lower(): c for c in cols}
    for k in keys:
        c = by.get(k.lower()) or {}
        label = c.get("business_name") or k
        if float(c.get("null_pct") or 0) > 0:
            notes.append(f"{float(c['null_pct']):.1%} of rows have no {label}")
        if c.get("unique_ratio") is not None and float(c["unique_ratio"]) < 0.999:
            notes.append(f"{label} repeats in some rows")
    if g.store.table_exists("gaia_dq_incidents"):
        for i in g.store.select("gaia_dq_incidents", {"asset_id": asset_id, "status": "open"})[:3]:
            if i.get("summary"):
                notes.append(f"open quality incident: {_mask(g, i['summary'])}")
    return notes[:4]


def _routing(g: Gaia, confidence: float) -> Any:
    rv = g.cfg.review
    return route_proposal(
        confidence,
        [],
        None,
        high_confidence=rv.high_confidence,
        owner_threshold=rv.owner_threshold,
        close_alternative_gap=rv.close_alternative_gap,
        bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
    )


def _clean(text: str) -> str:
    return " ".join(text.split()).strip()


def should_draft(row: Row | None, *, force: bool) -> bool:
    """Jobs draft a table with no description; forced, they also replace an AI draft still waiting.
    A rejected draft waits for a person to regenerate or write one."""
    if row is None:
        return True
    if row["status"] not in WAITING or not str(row.get("proposed_by") or "").startswith("ai:"):
        return False
    return force


def draft_description(
    g: Gaia,
    gateway: Gateway,
    asset_id: str,
    *,
    force: bool = False,
    regenerate: bool = False,
    actor: str | None = None,
    stats: DescribeStats | None = None,
) -> Row | None:
    """Draft one table's description. ``regenerate`` (a person asked) always makes a new draft to review."""
    stats = stats or DescribeStats()
    if not installed(g):
        return None
    cur = current(g, asset_id)
    if not regenerate and not should_draft(cur, force=force):
        stats.skipped += 1
        return None
    if not g.store.select("gaia_profiles", {"asset_id": asset_id}, limit=1):  # a guess from names (D-210)
        if regenerate:
            raise ValueError(
                "Gaia couldn't read this table, so it can't describe it. You can write one yourself."
            )
        stats.skipped += 1
        return None
    prompt = render(PURPOSE, description_context(g, asset_id), manifest_extra=profile_evidence(g, [asset_id]))
    try:
        resp = gateway.complete_json(PURPOSE, prompt, TableDescriptionResponse)
        stats.llm_calls += 1
    except BudgetExceeded:
        stats.budget_exhausted = True
        if regenerate:
            raise
        return None
    except AIFailed as e:
        stats.errors.append(f"{asset_id} description: {e}")
        if regenerate:
            raise
        return None
    known = {c.name.lower(): c.name for c in g.collector.describe(AssetRef.parse(asset_id)).columns}
    keys = [known[k.lower()] for k in resp.key_columns if k.lower() in known]  # never invent columns
    conf = round(float(resp.confidence), 2)
    routing = _routing(g, conf)
    by = f"ai:{g.llm_backend.name}:{prompt.template}"
    evidence = list(resp.evidence) or ["drafted from the table's column meanings"]
    if regenerate and actor:
        evidence.append(f"regenerated by {actor}")
    with ai_lineage.drafted_by(getattr(gateway, "last_call", None)):
        row = _write(g, cur, asset_id, resp, keys, conf, routing, by, evidence, actor, regenerate)
    stats.drafted += 1
    return row


def _write(
    g: Gaia,
    cur: Row | None,
    asset_id: str,
    resp: TableDescriptionResponse,
    keys: list[str],
    conf: float,
    routing: Any,
    by: str,
    evidence: list[str],
    actor: str | None,
    regenerate: bool,
) -> Row:
    return items.add_version(
        g.store,
        ITEM,
        cur,
        {
            "description_id": asset_id,
            "asset_id": asset_id,
            "description": _clean(resp.description),
            "grain": _clean(resp.grain) or None,
            "key_columns_json": items.dumps(keys),
            "source_system": _clean(resp.source_system) or None,
            "status": routing.status.value,
            "confidence": conf,
            "evidence_json": items.dumps(evidence[:6]),
            "rationale": None,
            "proposed_by": by,
            "proposed_at": items.now(),
            "assigned_role": routing.assigned_role.value,
            "assigned_to": reviewer_for(g, asset_id) if routing.assigned_role == Role.OWNER else None,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
            "comment_before": cur.get("comment_before") if cur else None,
        },
        actor=actor or by,
        actor_type=ActorType.USER if actor else ActorType.AI,
        action="regenerate:ai" if regenerate else "propose:ai",
    )


def draft_descriptions(
    g: Gaia,
    gateway: Gateway,
    asset_ids: list[str],
    *,
    force: bool = False,
    stats: DescribeStats | None = None,
) -> DescribeStats:
    """The job step: one call per table that has no description yet (or an AI draft, when forced)."""
    stats = stats or DescribeStats()
    if not g.cfg.descriptions.draft or not installed(g):
        return stats
    for aid in asset_ids:
        if stats.budget_exhausted:
            break
        try:
            draft_description(g, gateway, aid, force=force, stats=stats)
        except Exception as e:  # one table must not stop the run
            log.exception("description failed for %s", aid)
            stats.errors.append(f"{aid} description: {e}")
    return stats


def write_by_hand(g: Gaia, roles: set[Role], actor: Actor, asset_id: str, text: str) -> Row:
    """A description a person wrote: approved as written. Callers use the review flow when one is waiting."""
    text = _clean(text)
    if not text:
        raise ValueError("Write the description first.")
    if len(text) > 1000:
        raise ValueError("Keep the description under 1,000 characters.")
    if not roles & {Role.ADMIN, Role.ENGINEER, Role.OWNER}:
        raise PermissionError(f"{actor.name} can't describe {asset_id}: needs a role on it")
    cur = current(g, asset_id)
    return items.add_version(
        g.store,
        ITEM,
        cur,
        {
            "description_id": asset_id,
            "asset_id": asset_id,
            "description": text,
            "grain": None,
            "key_columns_json": "[]",
            "source_system": None,
            "status": Status.APPROVED.value,
            "confidence": 1.0,
            "evidence_json": items.dumps([f"written by {actor.name}"]),
            "rationale": None,
            "proposed_by": f"user:{actor.name}",
            "proposed_at": items.now(),
            "assigned_role": Role.ENGINEER.value,
            "assigned_to": None,
            "reviewer": actor.name,
            "reviewed_at": items.now(),
            "review_note": None,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
            "comment_before": cur.get("comment_before") if cur else None,
        },
        actor=actor.name,
        actor_type=ActorType.USER,
        action="write",
    )
