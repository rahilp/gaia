"""Table descriptions (D-140): the AI drafts what a table is, people approve it, Gaia writes the table comment.

The model sees names, approved or draft meanings and profile stats only: never a data value. Text that came
from elsewhere (meaning descriptions, the existing comment) goes through the same value masking as samples.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef, TableProfile
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.meanings import TableDescriptionResponse
from gaia.domain.review import Actor, route_proposal
from gaia.domain.unfamiliar import shares_a_word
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


def _known_key(g: Gaia, asset_id: str) -> list[str]:
    """The key Gaia found that the data bears out, before it is in the catalog."""
    from gaia.domain.keys import approval_problem, columns_of
    from gaia.services.table_keys import pk_id

    row = (
        items.get_current(g.store, "table_key", pk_id(asset_id))
        if g.store.table_exists("gaia_table_keys")
        else None
    )
    if row is None or row["status"] in (Status.REJECTED.value, Status.RETIRED.value) or approval_problem(row):
        return []
    return columns_of(row)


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
        keys = list(g.collector.primary_key(asset)) or _known_key(g, asset_id)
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
    if stacked(profile):
        notes.insert(
            0,
            "the rows of several systems are stacked, not matched: something that is in two systems has two rows, so "
            "say one row per record",
        )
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


def stacked(profile: TableProfile | None) -> bool:
    """The rows of several systems under each other, not matched: ``_source_system`` names one system a row."""
    p = profile.column("_source_system") if profile else None
    return bool(p and p.distinct_count > 1 and not any("," in str(v.value or "") for v in p.top_values))


_ONE_ROW = re.compile(r"\b(?:one|a|each) row (?:per|for each|is one) ([^.;(]+)", re.I)


_TOGETHER = re.compile(r",| and | per |\b(combination|pair)", re.I)


def grain_doubt(text: str, keys: list[str], several_systems: bool) -> str | None:
    """Why "one row per customer" can't be right, going by the table's key and the systems it is made from."""
    said = _ONE_ROW.search(text)
    if said is None:
        return None
    if several_systems and not re.search(r"\b(record|row|system|source)", said[1].split(",")[0], re.I):
        return "The table has the rows of several systems, so one thing can have a row for each system"
    named = [k for k in keys if shares_a_word(k, said[1])]
    if named and len(named) < len(keys) and not _TOGETHER.search(said[1]):
        return f"The rows are told apart by {', '.join(keys)} together, not by one of them"
    return None


def _quality_notes(g: Gaia, asset_id: str, keys: list[str], cols: list[dict[str, Any]]) -> list[str]:
    """Known caveats a reader should see: gaps or repeats in the keys, and open quality incidents."""
    notes: list[str] = []
    by = {str(c["name"]).lower(): c for c in cols}
    if len(keys) > 1:
        notes.append(f"one row is one combination of {', '.join(keys)}, not one of each")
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
    context = description_context(g, asset_id)
    prompt = render(PURPOSE, context, manifest_extra=profile_evidence(g, [asset_id]))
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
    prof = profile_from_rows(
        AssetRef.parse(asset_id),
        g.store.select("gaia_profiles", {"asset_id": asset_id, "column_name": "_source_system"}),
    )
    doubt = next(
        (d for t in (resp.grain, resp.description) if (d := grain_doubt(t, context["keys"], stacked(prof)))),
        None,
    )
    if doubt:  # below "approve all", wherever an admin has set it
        conf = min(conf, 0.6, round(max(0.0, g.cfg.review.bulk_approve_min_confidence - 0.01), 2))
    routing = _routing(g, conf)
    by = f"ai:{g.llm_backend.name}:{prompt.template}"
    evidence = list(resp.evidence) or ["drafted from the table's column meanings"]
    if doubt:
        evidence.insert(0, doubt)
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
