"""Column meaning inference (spec 8.7)."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef, ColumnProfile, ContextPacket, TableSchema
from gaia.domain.blanks import shown, surely_blank
from gaia.domain.enums import PII, ActorType, Role, Status
from gaia.domain.mapping import AUDIT_COLUMNS
from gaia.domain.meanings import ColumnMeaningProposal, ColumnMeaningsResponse
from gaia.domain.questions import (
    BLANK_QUESTION,
    HIDDEN_NOTE,
    HIDDEN_QUESTION,  # noqa: F401  (used by callers that read a draft's question)
    UNCLEAR_NOTE,
    UNCLEAR_QUESTION,
    VALUES_SAY,
    asks_what_values_mean,
    code_note,
    compose,
    only_numbers_otherwise,
    values_say,
)
from gaia.domain.review import route_proposal
from gaia.domain.sensitivity import Verdict
from gaia.domain.stated import (
    VAGUE_QUESTION,
    exact_limit,
    identity_against,
    part_against,
    period_guessed,
    vague_limit,
    without_today,
)
from gaia.domain.unfamiliar import misfit, nameless, readable, shares_a_word, unclear_name, words
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED, SchemaCache, build_packet, prompt_context
from gaia.services.history import profile_evidence
from gaia.services.masking import Sensitivity
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import profile_from_rows
from gaia.services.publish import comment_text

log = logging.getLogger(__name__)

PURPOSE = "column_meanings"
NOT_READ = "Gaia couldn't read this column, so it didn't draft a meaning."
UNUSED_NOTE = "The draft has no word in common with the comment or the queries for this column: compare them"
UNIT_NOTE = "The unit is a guess: {unit} isn't in the name, a comment or a query"
# The most a draft that rests on a guess may claim: below the line for "approve all" and a second opinion, and
# above the one that makes every such draft a question.
GUESS_CONFIDENCE = 0.6
INHERIT_CONFIDENCE = 0.95
INHERITED = "Copied unchanged from {column}, whose meaning people approved"
OTHER_ENVIRONMENT = "The same column of the same table in {catalog} has this approved meaning"
FROM_OWN_COMMENT = "Gaia adds this column to the tables it builds"
SCALE_NOTE = "The draft says {said}, but the values go {shown}. Check it before you approve"
# A current meaning in one of these states is left alone unless the column changed.
KEEP_STATUSES = {Status.PROPOSED, Status.NEEDS_OWNER, Status.APPROVED, Status.PUBLISHED}


@dataclass
class InferStats:
    tables: int = 0
    skipped_cached: int = 0
    columns_proposed: int = 0
    columns_inherited: int = 0
    needs_owner: int = 0
    ai_failed: int = 0
    not_read: int = 0  # columns left without a draft because their data couldn't be read (D-210)
    pending_ai: int = 0
    llm_calls: int = 0
    descriptions_drafted: int = 0
    description_calls: int = 0  # kept apart from llm_calls, which counts column meaning calls
    keys_proposed: int = 0
    relationships_proposed: int = 0
    links_followed: int = 0  # guesses replaced by what a link between tables shows
    second_opinions: int = 0  # drafts a second model checked (D-187)
    second_opinion_calls: int = 0
    second_disagreed: int = 0
    auto_approved: int = 0
    budget_exhausted: bool = False
    errors: list[str] = field(default_factory=list)


def _signature(asset_row: dict[str, Any], packet: ContextPacket) -> str:
    prof = packet.profile.signature() if packet.profile else "noprofile"
    return f"{packet.schema_.schema_hash()}:{prof}"


def not_read(packet: ContextPacket) -> list[str]:
    """Columns Gaia has no statistics for: their table was never read, or they couldn't be. A meaning drafted for
    one would be a guess from its name that looks like any other draft (D-210)."""
    p = packet.profile
    out = []
    for c in packet.schema_.columns:
        prof = p.column(c.name) if p else None
        if prof is None or prof.read_error:
            out.append(c.name)
    return out


def _leave_unread(
    g: Gaia,
    packet: ContextPacket,
    unread: list[str],
    dtypes: dict[str, str],
    current: dict[str, dict[str, Any]],
    stats: InferStats,
) -> None:
    """Say so on each column, also in place of a draft an older version guessed. What a person wrote or decided,
    and what was taken over from an approved meaning, stays."""
    from gaia.services.second_opinion import untouched

    asset_id = packet.asset.asset_id
    mark = []
    for col in unread:
        cur = current.get(col.lower())
        drafted = cur is not None and cur["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
        if cur is not None and cur["status"] in (Status.APPROVED.value, Status.PUBLISHED.value):
            continue
        if cur is not None and drafted and not (untouched(cur) and str(cur["proposed_by"]).startswith("ai:")):
            continue
        if cur is not None and cur.get("rationale") == NOT_READ:
            continue
        mark.append(col)
    failed = stats.ai_failed
    _mark(g, asset_id, mark, dtypes, current, Status.AI_FAILED, NOT_READ, stats)
    stats.ai_failed = failed  # the model wasn't asked
    stats.not_read += len(unread)
    n, total = len(unread), len(packet.schema_.columns)
    what = "this table" if n == total else f"{n} of its {total} columns"
    stats.errors.append(f"{asset_id}: Gaia couldn't read {what} and drafted no meanings there")


def _owner_for(g: Gaia, asset_row: dict[str, Any]) -> str:
    return reviewer_for(g, str(asset_row["asset_id"]))


def inherited_too_easily(row: Mapping[str, Any]) -> bool:
    """A draft from before Gaia checked that a column is a plain copy, which no person has touched: a month was
    called "Load Date" because it is worked out from one. It is drafted again, once."""
    from gaia.services.second_opinion import untouched

    return (
        row.get("proposed_by") == "rule:inherit"
        and row["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value)
        and "(1:1 lineage)" in str(row.get("evidence_json") or "")
        and untouched(dict(row))
    )


def _columns_to_infer(schema: TableSchema, current: dict[str, dict[str, Any]], force: bool) -> list[str]:
    out = []
    for col in schema.columns:
        cur = current.get(col.name.lower())
        if cur is None:
            out.append(col.name)
            continue
        status = Status(cur["status"])
        if status in (Status.APPROVED, Status.PUBLISHED):
            if (cur.get("data_type") or "").lower() != col.data_type.lower():
                out.append(col.name)  # retyped column: propose again, people re-approve
            continue
        if (
            force
            or inherited_too_easily(cur)
            or status not in KEEP_STATUSES
            or (cur.get("data_type") or "").lower() != col.data_type.lower()
        ):
            out.append(col.name)
    return out


def _base_row(asset_id: str, column: str, data_type: str, proposed_by: str) -> dict[str, Any]:
    return {
        "asset_id": asset_id,
        "column_name": column,
        "data_type": data_type,
        "proposed_by": proposed_by,
        "proposed_at": items.now(),
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }


def _plain(text: Any) -> str:
    return " ".join(str(text or "").lower().split()).rstrip(".")


def _number(text: str | None) -> float | None:
    try:
        return float(str(text))
    except ValueError:
        return None


def plain_copy(
    packet: ContextPacket,
    column: str,
    source: Mapping[str, Any],
    prof: ColumnProfile | None,
    comments: set[str],
) -> bool:
    """Whether a column that is read from one other column holds the same thing. Lineage says only that it was read:
    a month worked out from a date and a total of many charges look the same there. So the name and the type have to
    be equal, a comment of its own must not say something else, and the values have to fit in the source's.
    ``prof``: the source column's profile. ``comments``: the texts the source column goes by."""
    col = packet.schema_.column(column)
    if col is None or str(source["column_name"]).lower() != column.lower():
        return False
    if str(source.get("data_type") or "").lower() != col.data_type.lower():
        return False
    if col.comment and _plain(col.comment) not in {_plain(c) for c in comments}:
        return False
    mine = packet.profile.column(column) if packet.profile else None
    if mine is None or prof is None:
        # nothing to compare: a number may still be a total
        return source.get("semantic_type") not in ("amount", "quantity", "percentage")
    if mine.distinct_count > prof.distinct_count:
        return False
    lo, hi, low, high = (_number(v) for v in (mine.min_value, mine.max_value, prof.min_value, prof.max_value))
    if None not in (lo, hi, low, high) and (lo < low or hi > high):  # type: ignore[operator]
        return False
    # fewer rows with an amount: it may be the highest or the average one of a group
    return (
        source.get("semantic_type") not in ("amount", "quantity", "percentage")
        or mine.row_count >= prof.row_count
    )


def inherit_prepass(
    g: Gaia, packet: ContextPacket, columns: list[str], approved: list[dict[str, Any]]
) -> dict[str, tuple[dict[str, Any], str]]:
    """Deterministic matches, no model call: same table+column in another catalog (environment), or a plain copy
    of an approved upstream column. Name and text are taken over together."""
    asset = packet.asset
    by_ref = {f"{m['asset_id']}.{m['column_name']}".lower(): m for m in approved}
    out: dict[str, tuple[dict[str, Any], str]] = {}
    for col in columns:
        for m in approved:
            aid = str(m["asset_id"]).split(".")
            if (
                aid[1:] == [asset.schema_.lower(), asset.table.lower()]
                and aid[0].lower() != asset.catalog.lower()
                and str(m["column_name"]).lower() == col.lower()
            ):
                out[col] = (m, OTHER_ENVIRONMENT.format(catalog=aid[0]))
                break
        if col in out:
            continue
        edges = packet.lineage.upstream_of(asset.asset_id, col)
        if len(edges) == 1:
            e = edges[0]
            up = by_ref.get(f"{e.source_asset}.{e.source_column}".lower())
            if up and str(up["column_name"]).lower() == col.lower():
                src = str(up["asset_id"])
                rows = g.store.select("gaia_profiles", {"asset_id": src, "column_name": up["column_name"]})
                prof = profile_from_rows(AssetRef.parse(src), rows) if rows else None
                texts = {str(up["description"] or ""), comment_text(g.cfg.publish.comment_template, up)}
                if plain_copy(packet, col, up, prof.column(col) if prof else None, texts):
                    out[col] = (up, INHERITED.format(column=f"{e.source_asset}.{e.source_column}"))
    return out


# What a pipeline adds to the rows it sets aside and to its key check, without a comment.
PIPELINE_COLUMNS = {
    "_gaia_failed_rules": "The quality rules this row broke, which is why the pipeline set it aside.",
    "_gaia_quarantined_at": "When the pipeline set this row aside.",
    "_gaia_update_id": "The run of the pipeline that set this row aside.",
}


def _own_comments(packet: ContextPacket, columns: list[str]) -> dict[str, str]:
    """The columns Gaia adds to the tables it builds, with the comment it wrote on them: nothing to work out."""
    out = {}
    for name in columns:
        col = packet.schema_.column(name)
        if name.lower() in PIPELINE_COLUMNS:
            out[name] = PIPELINE_COLUMNS[name.lower()]
        elif packet.asset.table.lower().endswith("_key_check") and name.lower() == "rows_per_key":
            out[name] = "How many rows share this key."
        elif (
            name.lower() in AUDIT_COLUMNS and col is not None and col.comment and readable(col.comment, name)
        ):
            out[name] = " ".join(col.comment.split())
    return out


def infer_table(
    g: Gaia,
    gateway: Gateway,
    asset_row: dict[str, Any],
    *,
    force: bool = False,
    schemas: SchemaCache | None = None,
    stats: InferStats | None = None,
) -> InferStats:
    stats = stats or InferStats()
    budget_exhausted = stats.budget_exhausted
    store, cfg = g.store, g.cfg
    asset = AssetRef.parse(asset_row["asset_id"])
    packet = build_packet(g, asset, schemas)
    sig = _signature(asset_row, packet)
    current = {
        str(r["column_name"]).lower(): r
        for r in store.select("gaia_column_meanings", {"asset_id": asset.asset_id, "is_current": True})
    }
    dtypes = {c.name: c.data_type for c in packet.schema_.columns}
    unread = not_read(packet)
    readable = len(unread) < len(packet.schema_.columns)
    unnamed = (
        readable
        and store.table_exists("gaia_table_meanings")
        and (items.get_current(store, "table_meaning", asset.asset_id) is None)
    )
    if (
        not force
        and asset_row.get("meaning_signature") == sig
        and all(c.name.lower() in current for c in packet.schema_.columns)
        and not any(inherited_too_easily(r) for r in current.values())
    ):
        if unnamed and not stats.budget_exhausted:
            _name_only(g, gateway, packet, current, _owner_for(g, asset_row), stats)
        stats.skipped_cached += 1
        return stats
    todo = _columns_to_infer(packet.schema_, current, force)
    stats.tables += 1
    owner = _owner_for(g, asset_row)

    def write(rows: dict[str, dict[str, Any]], by: str, action: str, actor_type: ActorType) -> list[str]:
        """Save the drafts together (D-246). Returns the columns saved: one that someone changed meanwhile
        keeps what they wrote."""
        changes = [(current.get(col.lower()), row) for col, row in rows.items()]
        saved = items.add_versions(
            store, "column_meaning", changes, actor=by, actor_type=actor_type, action=action
        )
        return [col for col, ok in zip(rows, saved, strict=True) if ok]

    # 1) deterministic pre-pass
    approved = store.select("gaia_column_meanings", {"is_current": True, "status": APPROVED})
    inherited = inherit_prepass(g, packet, todo, approved)
    rows: dict[str, dict[str, Any]] = {}
    for col, (m, why) in inherited.items():
        row = _base_row(asset.asset_id, col, dtypes[col], "rule:inherit")
        row.update(
            business_name=m["business_name"],
            description=m["description"],
            semantic_type=m["semantic_type"],
            unit=m["unit"],
            pii=m["pii"],
            alternatives_json="[]",
            question_for_owner=None,
            status=Status.PROPOSED.value,
            confidence=INHERIT_CONFIDENCE,
            evidence_json=items.dumps([why]),
            rationale="Gaia took over a meaning that is already approved.",
            assigned_role=Role.ENGINEER.value,
            assigned_to=None,
        )
        rows[col] = row
    own = _own_comments(packet, [c for c in todo if c not in inherited])
    for col, said in own.items():
        kind = dtypes[col].lower()
        row = _base_row(asset.asset_id, col, dtypes[col], "rule:inherit")
        row.update(
            business_name=" ".join(col.replace("_", " ").split()).capitalize(),
            description=said,
            semantic_type="timestamp" if kind.startswith("timestamp") else "other",
            unit=None,
            pii=PII.NONE.value,
            alternatives_json="[]",
            question_for_owner=None,
            status=Status.PROPOSED.value,
            confidence=INHERIT_CONFIDENCE,
            evidence_json=items.dumps([FROM_OWN_COMMENT]),
            rationale=None,
            assigned_role=Role.ENGINEER.value,
            assigned_to=None,
        )
        rows[col] = row
    stats.columns_inherited += len(write(rows, "rule:inherit", "propose:inherit", ActorType.SERVICE))
    todo = [c for c in todo if c not in inherited and c not in own]
    if unread:
        _leave_unread(g, packet, [c for c in unread if c not in rows], dtypes, current, stats)
        todo = [c for c in todo if c not in unread]

    # 2) model, in batches of max_columns_per_call
    approved_types = {
        str(r["column_name"]).lower(): str(r["semantic_type"])
        for r in current.values()
        if r["status"] in APPROVED
    }
    verdicts = Sensitivity(g).for_schema(packet.schema_)
    size = max(1, cfg.llm.max_columns_per_call)
    table_named = False
    for i in range(0, len(todo), size):
        batch = todo[i : i + size]
        if budget_exhausted:
            _mark(g, asset.asset_id, batch, dtypes, current, Status.PENDING_AI, "token budget reached", stats)
            continue
        ctx = prompt_context(packet, cfg.privacy, batch, approved_types, verdicts)
        if in_use := names_like(g, asset.asset_id):
            ctx["table_names_in_use"] = in_use
        prompt = render(PURPOSE, ctx, manifest_extra=profile_evidence(g, [asset.asset_id]))
        try:
            resp = gateway.complete_json(PURPOSE, prompt, ColumnMeaningsResponse)
            stats.llm_calls += 1
        except BudgetExceeded as e:
            budget_exhausted = True
            _mark(g, asset.asset_id, batch, dtypes, current, Status.PENDING_AI, str(e), stats)
            continue
        except AIFailed as e:
            _mark(g, asset.asset_id, batch, dtypes, current, Status.AI_FAILED, str(e), stats)
            stats.errors.append(str(e))
            continue
        got = {p.column_name.lower(): p for p in resp.columns}
        missing = [c for c in batch if c.lower() not in got]
        if missing:
            _mark(
                g,
                asset.asset_id,
                missing,
                dtypes,
                current,
                Status.AI_FAILED,
                "model skipped the column",
                stats,
            )
        with ai_lineage.drafted_by(getattr(gateway, "last_call", None)):  # D-132
            rows = {
                col: _proposal_row(g, packet, col, dtypes[col], p, prompt.template, owner, verdicts)
                for col in batch
                if (p := got.get(col.lower())) is not None
            }
            by = f"ai:{g.llm_backend.name}:{prompt.template}"
            for col in write(rows, by, "propose:ai", ActorType.AI):
                stats.columns_proposed += 1
                stats.needs_owner += rows[col]["status"] == Status.NEEDS_OWNER.value
            if not table_named:
                table_named = _propose_table_name(g, asset.asset_id, resp, prompt.template, owner, force)
    if not table_named and unnamed and not budget_exhausted:
        _name_only(g, gateway, packet, current, owner, stats)
        budget_exhausted = stats.budget_exhausted
    if not budget_exhausted:
        store.update("gaia_assets", {"meaning_signature": sig}, {"asset_id": asset.asset_id})
    stats.budget_exhausted = budget_exhausted
    return stats


def _name_only(
    g: Gaia,
    gateway: Gateway,
    packet: ContextPacket,
    current: dict[str, dict[str, Any]],
    owner: str,
    stats: InferStats,
) -> None:
    """One model call to name a table whose columns already have meanings (upgrades, inherited columns).
    Column answers from this call are discarded."""
    approved_types = {
        str(r["column_name"]).lower(): str(r["semantic_type"])
        for r in current.values()
        if r["status"] in APPROVED
    }
    unread = set(not_read(packet))
    cols = [c.name for c in packet.schema_.columns if c.name not in unread][
        : max(1, g.cfg.llm.max_columns_per_call)
    ]
    ctx = prompt_context(
        packet, g.cfg.privacy, cols, approved_types, Sensitivity(g).for_schema(packet.schema_)
    )
    if in_use := names_like(g, packet.schema_.asset.asset_id):
        ctx["table_names_in_use"] = in_use
    prompt = render(
        PURPOSE,
        ctx,
        manifest_extra=profile_evidence(g, [packet.schema_.asset.asset_id]),
    )
    try:
        resp = gateway.complete_json(PURPOSE, prompt, ColumnMeaningsResponse)
        stats.llm_calls += 1
    except BudgetExceeded:
        stats.budget_exhausted = True
        return
    except AIFailed as e:
        stats.errors.append(f"{packet.schema_.asset.asset_id} table name: {e}")
        return
    with ai_lineage.drafted_by(getattr(gateway, "last_call", None)):
        _propose_table_name(g, packet.schema_.asset.asset_id, resp, prompt.template, owner, False)


def _names(g: Gaia, asset_id: str) -> dict[str, str]:
    """The names other tables have, drafts included."""
    if not g.store.table_exists("gaia_table_meanings"):
        return {}
    gone = (Status.REJECTED.value, Status.RETIRED.value, Status.SUPERSEDED.value, "paused", "paused_owner")
    return {
        str(r["asset_id"]): str(r["business_name"])
        for r in g.store.select("gaia_table_meanings", {"is_current": True})
        if r.get("business_name")
        and r["status"] not in gone
        and str(r["asset_id"]).lower() != asset_id.lower()
    }


def names_like(g: Gaia, asset_id: str) -> list[str]:
    """Names in use that a draft for this table could repeat."""
    table = AssetRef.parse(asset_id).table
    return sorted(
        {n for a, n in _names(g, asset_id).items() if shares_a_word(f"{n} {a.split('.')[-1]}", table)}
    )[:30]


def same_name(g: Gaia, asset_id: str, name: str) -> list[str]:
    """The other tables that have this name."""
    return sorted(a for a, n in _names(g, asset_id).items() if n.strip().lower() == name.strip().lower())


def _label(part: str) -> str:
    """``erp`` -> ERP, ``fleet_ops`` -> Fleet Ops."""
    return " ".join(w.upper() if len(w) <= 3 else w.capitalize() for w in re.split(r"[_\W]+", part) if w)


def distinct_name(asset_id: str, name: str, others: list[str]) -> str:
    """``name`` with what tells this table from ``others``: its schema, else the words of its own name, else its
    catalog. "Customers" becomes "Customers (ERP)" or "Customers (Test Addresses)"."""
    me, them = AssetRef.parse(asset_id), [AssetRef.parse(o) for o in others]
    if not them:
        return name
    if me.schema_.lower() not in {o.schema_.lower() for o in them}:
        return f"{name} ({_label(me.schema_)})"
    beside = [o for o in them if o.schema_.lower() == me.schema_.lower()]
    if any(o.catalog.lower() == me.catalog.lower() for o in beside):
        known = {w for o in beside for w in re.split(r"[_\W]+", o.table.lower())}
        own = [
            w
            for w in re.split(r"[_\W]+", me.table)
            if w and w.lower() not in known and not shares_a_word(w, name)
        ]
        return f"{name} ({_label(' '.join(own) or me.table)})"
    return f"{name} ({_label(me.catalog)})"


TABLE_KEEP = {Status.APPROVED.value, Status.PUBLISHED.value}


def _propose_table_name(
    g: Gaia, asset_id: str, resp: ColumnMeaningsResponse, template: str, owner: str, force: bool
) -> bool:
    """Draft the table's business name from the same model answer (D-101). Never replaces a name a person
    approved or edited; a forced run only replaces an AI draft still waiting for review."""
    name = (resp.table_business_name or "").strip()
    if not name or not g.store.table_exists("gaia_table_meanings"):
        return False
    cur = items.get_current(g.store, "table_meaning", asset_id)
    if cur is not None and (
        cur["status"] in TABLE_KEEP or not str(cur.get("proposed_by") or "").startswith("ai:") or not force
    ):
        return True
    confs = [p.confidence for p in resp.columns] or [0.5]
    conf = round(min(0.9, sum(confs) / len(confs)), 2)
    evidence = [
        f"Drafted with the meanings of {len(resp.columns)} column{'' if len(resp.columns) == 1 else 's'}"
    ]
    if others := same_name(g, asset_id, name):
        told_apart = distinct_name(asset_id, name, others)
        evidence.insert(
            0,
            f"{', '.join(o.split('.', 1)[-1] for o in others[:3])} "
            f"{'is' if len(others) == 1 else 'are'} called {name} too"
            + (f", so Gaia added what is different here: {told_apart}" if told_apart != name else ""),
        )
        name, conf = told_apart, min(conf, 0.8)  # a person looks at it: Gaia only knows where it stands
    rv = g.cfg.review
    routing = route_proposal(
        conf,
        [],
        None,
        high_confidence=rv.high_confidence,
        owner_threshold=rv.owner_threshold,
        close_alternative_gap=rv.close_alternative_gap,
        bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
    )
    by = f"ai:{g.llm_backend.name}:{template}"
    items.add_version(
        g.store,
        "table_meaning",
        cur,
        {
            "table_meaning_id": asset_id,
            "asset_id": asset_id,
            "business_name": name,
            "description": (resp.table_summary or "").strip() or None,
            "status": routing.status.value,
            "confidence": conf,
            "evidence_json": items.dumps(evidence),
            "rationale": "Named from what its columns mean.",
            "proposed_by": by,
            "proposed_at": items.now(),
            "assigned_role": routing.assigned_role.value,
            "assigned_to": owner if routing.assigned_role == Role.OWNER else None,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
        },
        actor=by,
        actor_type=ActorType.AI,
        action="propose:ai",
    )
    return True


MANY_VALUES = 30


def _descriptive(packet: ContextPacket, column: str) -> bool:
    """The column's values can be read, are words and are many (names, places), so they show what it holds. A few
    that repeat ("Good", "Fair") show the answers and not what was asked."""
    p = packet.profile.column(column) if packet.profile else None
    if p is None or p.sensitive or not p.data_type.lower().startswith(("string", "varchar", "char")):
        return False
    if p.distinct_count < MANY_VALUES:
        return False
    seen = [str(v.value) for v in p.top_values if v.value is not None]
    return bool(seen) and sum(any(len(w) >= 4 for w in words(v)) for v in seen) * 2 > len(seen)


def backed(packet: ContextPacket, column: str) -> bool:
    """Something other than the column's name and its numbers says what it holds: a comment, how queries name
    it, an approved meaning or glossary term, a table comment that explains it, or values made of words."""
    col = packet.schema_.column(column)
    if col is not None and col.comment and readable(col.comment, column):
        return True
    u = packet.usage.for_column(column)
    known = [
        k
        for k in packet.known_meanings.get(column, [])
        if k.relation != "same_column_name" or not nameless(column)
    ]
    if known or any(readable(a, column) for a in u.aliases):
        return True
    comment = str(packet.schema_.comment or "").lower()
    if re.search(rf"(?<!\w){re.escape(column.lower())}\s*(?:[:=\u2013-]|is\b|are\b)", comment):
        return True
    return _descriptive(packet, column)


def explained(packet: ContextPacket, column: str, draft: str) -> bool:
    """The draft has something in common with what backs it. A comment is only evidence for a draft that uses it: a
    model that didn't read it is guessing as much as one that had none."""
    col, u = packet.schema_.column(column), packet.usage.for_column(column)
    texts = [col.comment if col else "", *u.aliases, packet.schema_.comment]
    texts += [f"{k.business_name} {k.description}" for k in packet.known_meanings.get(column, [])]
    return any(shares_a_word(t or "", draft) for t in texts) or _descriptive(packet, column)


# Units that follow from the kind of number, not from this column.
_PLAIN = """
count counts number numbers unit units each currency percent percentage ratio fraction share index score points
day days month months year years date time text code category none na per person people capita of the in a
"""
_PLAIN_UNITS = frozenset(_PLAIN.split())
# One unit per line, every way of writing it.
_UNITS = """
usd us dollar dollars
eur euro euros
gbp sterling
min mins minute minutes
h hr hrs hour hours
s sec secs second seconds
ms msec millisecond milliseconds
g gram grams
kg kilo kilos kilogram kilograms
mg milligram milligrams
t ton tons tonne tonnes
m meter meters metre metres
km kilometer kilometers kilometre kilometres
cm centimeter centimeters centimetre centimetres
mm millimeter millimeters millimetre millimetres
mi mile miles
lb lbs pound pounds
oz ounce ounces
ft foot feet
in inch inches
l liter liters litre litres
ml milliliter milliliters
c celsius centigrade
f fahrenheit
kb kilobyte kilobytes
mb megabyte megabytes
gb gigabyte gigabytes
tb terabyte terabytes
kwh kilowatt
mwh megawatt
twh terawatt
kmh kph
mph
"""
_UNIT_FORMS: dict[str, set[str]] = {}
for _line in _UNITS.strip().splitlines():
    for _w in _line.split():
        _UNIT_FORMS.setdefault(_w, set()).update(_line.split())
# Words that name a unit wherever they stand. "m", "second" or "meter" can mean something else.
_UNIT_WORDS = {
    w
    for w in _UNIT_FORMS
    if (len(w) > 4 and w.endswith("s"))
    or w in ("usd", "eur", "gbp", "kwh", "mwh", "twh", "celsius", "fahrenheit")
}


def _unit_in(description: str) -> str:
    """The units a description names although the draft left ``unit`` empty."""
    return " ".join(dict.fromkeys(w for w in words(description.lower()) if w in _UNIT_WORDS))


def unit_shown(packet: ContextPacket, column: str, unit: str | None) -> bool:
    """Whether the evidence names the unit a draft states, or the unit says nothing specific."""
    low = (unit or "").lower()
    said = [w for w in words(low) if w not in _PLAIN_UNITS and w not in ("degree", "degrees")]
    if not said:
        return True
    col, u = packet.schema_.column(column), packet.usage.for_column(column)
    texts = [column, col.comment if col else "", packet.schema_.comment, *u.aliases, *u.expression_aliases]
    texts += [f"{k.business_name} {k.description}" for k in packet.known_meanings.get(column, [])]
    seen = {w for t in texts for w in (*words(t or ""), *words((t or "").lower()))}  # kWh is one word
    return "".join(said) in seen or any(
        w in seen or seen & _UNIT_FORMS.get(w, set()) for w in said
    )  # km/h, kmh


_TO_ONE = re.compile(
    r"(?<![\d.])0(?:\.0+)?\s*(?:-|\u2010|\u2011|\u2012|\u2013|to|and)\s*1(?:\.0+)?(?![\d.,]*\d)", re.I
)
_TO_HUNDRED = re.compile(r"(?<![\d.])0\s*(?:-|\u2010|\u2011|\u2012|\u2013|to|and)\s*100(?!\d)", re.I)


def scale_against(description: str, p: ColumnProfile) -> str | None:
    """A share described as 0 to 1 whose values go to 100, or the other way around."""
    top = _number(p.max_value)
    if top is None or p.data_type.lower().startswith(("string", "varchar", "char")):
        return None
    if _TO_ONE.search(description) and top > 1.5:
        return SCALE_NOTE.format(said="0 to 1", shown="above 1")
    if _TO_HUNDRED.search(description) and 0 < top <= 1 and p.distinct_count > 2:
        return SCALE_NOTE.format(said="0 to 100", shown="no higher than 1")
    return None


ASK_BLANKS = 0.001  # one "-" in a million rows is noted, not worth a question


def blank_note(p: ColumnProfile) -> tuple[str, str | None]:
    """(what to say, what to ask) about text that may stand for "no value" (D-214). Only spellings that can also
    be a real value are asked about, and not where every other value is a number (D-217)."""
    note = f"{p.blank_text_count:,} of {p.row_count:,} rows hold {shown(p.blank_texts[:5])}, not a real blank"
    maybe = [v for v in p.blank_texts if not surely_blank(v)]
    if not maybe or p.blank_text_count < ASK_BLANKS * p.row_count:
        return note, None
    if only_numbers_otherwise(p):
        return f"{note}. Every other value is a number, so it stands for no value", None
    return note, BLANK_QUESTION.format(values=shown(maybe[:3]), column=p.column_name)


def _speaks_against(
    packet: ContextPacket, column: str, p: ColumnMeaningProposal, prof: ColumnProfile | None
) -> list[str]:
    """What the draft states and the counts, or everything Gaia read about the column, speak against."""
    col, u = packet.schema_.column(column), packet.usage.for_column(column)
    known = [column, col.comment if col else "", *u.aliases, *u.expression_aliases, packet.schema_.comment]
    known += [f"{k.business_name} {k.description}" for k in packet.known_meanings.get(column, [])]
    said = [period_guessed(p.description, " ".join(x or "" for x in known))] if not _in_words(prof) else []
    if prof is not None:
        said.append(part_against(p.description, prof))
        said.append(identity_against(p.description, prof, packet.asset.asset_id, p.semantic_type.value))
    return [x for x in said if x]


def _in_words(p: ColumnProfile | None) -> bool:
    return p is None or not p.data_type.lower().startswith(
        ("tinyint", "smallint", "int", "bigint", "float", "double", "decimal")
    )


LIMIT_NOTE = "Gaia read the limit from the data: every row fits it"
LIMIT_ROWS = 20  # of each side, or the line could be chance


def limit_in_data(g: Gaia, packet: ContextPacket, column: str) -> str | None:
    """The exact limit behind a yes or no such as "on time", when two times of the same row explain it in every row:
    "It is true when a and b are at most 120 minutes apart." One query, only for a draft that leaves the limit out."""
    col = packet.schema_.column(column)
    times = [c.name for c in packet.schema_.columns if c.data_type.lower().startswith("timestamp")][:4]
    pairs = [(a, b) for i, a in enumerate(times) for b in times[i + 1 :]]
    if col is None or col.data_type.lower() != "boolean" or not pairs:
        return None

    def tick(name: str) -> str:
        return "`" + name.replace("`", "``") + "`"

    parts = []
    for i, (a, b) in enumerate(pairs):
        d = f"(unix_timestamp({tick(b)}) - unix_timestamp({tick(a)})) / 60.0"
        for name, v in ((f"d{i}", d), (f"a{i}", f"abs({d})")):
            parts += [f"MIN({v}) AS {name}_lo", f"MAX({v}) AS {name}_hi"]
        parts.append(f"COUNT({d}) AS n{i}")
    flag = tick(column)
    try:
        rows = g.engine.sql(
            f"SELECT {flag} AS f, {', '.join(parts)} FROM {g.engine.table_name(packet.asset)} "
            f"WHERE {flag} IS NOT NULL GROUP BY {flag}"
        )
    except Exception as e:  # the draft stands without it, and asks
        log.info("no limit read for %s.%s: %s", packet.asset.asset_id, column, type(e).__name__)
        return None
    by = {bool(r["f"]): r for r in rows}
    if len(by) < 2:
        return None
    for i, (a, b) in enumerate(pairs):
        if min(int(r[f"n{i}"] or 0) for r in by.values()) < LIMIT_ROWS:
            continue
        for yes in (True, False):
            near, far = by[yes], by[not yes]
            says = "true" if yes else "false"
            if n := exact_limit(float(near[f"a{i}_hi"]), float(far[f"a{i}_lo"])):
                return f"It is {says} when {a} and {b} are at most {n} minutes apart."
            if n := exact_limit(float(near[f"d{i}_hi"]), float(far[f"d{i}_lo"])):
                return f"It is {says} when {b} is at most {n} minutes after {a}."
            if n := exact_limit(-float(near[f"d{i}_lo"]), -float(far[f"d{i}_hi"])):
                return f"It is {says} when {a} is at most {n} minutes after {b}."
    return None


def _proposal_row(
    g: Gaia,
    packet: ContextPacket,
    col: str,
    dtype: str,
    p: ColumnMeaningProposal,
    template: str,
    owner: str,
    verdicts: Mapping[str, Verdict],
) -> dict[str, Any]:
    rv = g.cfg.review
    asset_id = packet.asset.asset_id
    evidence, confidence = list(p.evidence), p.confidence
    unclear = ask = None
    # A model sounds as sure of a guess as of a fact, and a second one agrees with it, so this isn't left to
    # them (D-212).
    if unclear_name(col) and not backed(packet, col):
        unclear = UNCLEAR_QUESTION.format(column=col)
        evidence.append(UNCLEAR_NOTE)
        confidence = min(confidence, GUESS_CONFIDENCE)
    elif unclear_name(col) and not explained(packet, col, f"{p.business_name} {p.description}"):
        evidence.append(UNUSED_NOTE)
        confidence = min(confidence, GUESS_CONFIDENCE, max(0.0, rv.bulk_approve_min_confidence - 0.01))
    prof = packet.profile.column(col) if packet.profile else None
    if prof is not None and prof.blank_text_count:
        note, ask = blank_note(prof)
        evidence.append(note)
    if prof is not None and (against := misfit(p.semantic_type.value, prof)):  # D-221
        evidence.append(against)
        confidence = min(confidence, GUESS_CONFIDENCE, max(0.0, rv.bulk_approve_min_confidence - 0.01))
    if prof is not None and (wrong := scale_against(p.description, prof)):
        evidence.append(wrong)
        confidence = min(confidence, GUESS_CONFIDENCE, max(0.0, rv.bulk_approve_min_confidence - 0.01))
    for wrong in _speaks_against(packet, col, p, prof):
        evidence.append(wrong)
        confidence = min(confidence, GUESS_CONFIDENCE, max(0.0, rv.bulk_approve_min_confidence - 0.01))
    unit = p.unit or _unit_in(p.description)
    if not unit_shown(packet, col, unit):
        evidence.append(UNIT_NOTE.format(unit=unit))
        # below "approve all" wherever an admin has set it
        confidence = min(confidence, GUESS_CONFIDENCE, max(0.0, rv.bulk_approve_min_confidence - 0.01))
    v = verdicts.get(col.lower())
    hidden = v is not None and v.unchecked and p.pii == PII.NONE and g.cfg.privacy.mask_pii
    if hidden:
        # Approving this shows the values, so a person has to be asked: never approved in bulk or by two models.
        evidence.append(HIDDEN_NOTE)
    elif p.pii == PII.NONE and (guessed := code_note([(x.value, x.meaning) for x in p.code_guesses])):
        evidence.append(guessed)
    own, description = p.question_for_owner, without_today(p.description, col)
    if limit := vague_limit(description):
        if fact := limit_in_data(g, packet, col):
            description = f"{description.rstrip().rstrip('.')}. {fact}"
            evidence.append(LIMIT_NOTE)
        else:
            own = own or VAGUE_QUESTION.format(limit=limit)
    if own and not hidden and asks_what_values_mean(own) and values_say(prof):
        own = None  # "What do Active and Inactive mean?": they say it
        evidence.append(VALUES_SAY)
    # Put together in one place, so the questions of a table can be read back and asked once (D-217).
    question = compose(own, unclear=unclear, blank=ask, hidden=hidden)
    routing = route_proposal(
        confidence,
        [a.confidence - (p.confidence - confidence) for a in p.alternatives],  # the gap the model saw
        question,
        high_confidence=rv.high_confidence,
        owner_threshold=rv.owner_threshold,
        close_alternative_gap=rv.close_alternative_gap,
        bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
    )
    row = _base_row(asset_id, col, dtype, f"ai:{g.llm_backend.name}:{template}")
    row.update(
        business_name=p.business_name,
        description=description,
        semantic_type=p.semantic_type.value,
        unit=p.unit,
        pii=p.pii.value,
        alternatives_json=items.dumps([a.model_dump() for a in p.alternatives]),
        question_for_owner=question,
        status=routing.status.value,
        confidence=confidence,
        evidence_json=items.dumps(evidence),
        rationale=None,
        assigned_role=routing.assigned_role.value,
        assigned_to=owner if routing.assigned_role == Role.OWNER else None,
    )
    return row


def _mark(
    g: Gaia,
    asset_id: str,
    cols: list[str],
    dtypes: dict[str, str],
    current: dict[str, dict[str, Any]],
    status: Status,
    reason: str,
    stats: InferStats,
) -> None:
    changes = []
    for col in cols:
        cur = current.get(col.lower())
        if cur is not None and cur["status"] == status.value:
            continue
        row = _base_row(asset_id, col, dtypes[col], "gaia:infer")
        row.update(
            business_name=None,
            description=None,
            semantic_type=None,
            unit=None,
            pii=None,
            alternatives_json="[]",
            question_for_owner=None,
            status=status.value,
            confidence=0.0,
            evidence_json="[]",
            rationale=reason,
            assigned_role=Role.ENGINEER.value,
            assigned_to=None,
        )
        changes.append((cur, row))
    saved = items.add_versions(
        g.store,
        "column_meaning",
        changes,
        actor="gaia:infer",
        actor_type=ActorType.SERVICE,
        action=f"mark:{status.value}",
    )
    if status == Status.PENDING_AI:
        stats.pending_ai += sum(saved)
    else:
        stats.ai_failed += sum(saved)


def infer_meanings(
    g: Gaia, asset_ids: list[str] | None = None, *, force: bool = False, run_id: str | None = None
) -> InferStats:
    gateway = g.gateway(run_id=run_id, module="core")
    stats = InferStats()
    schemas = SchemaCache(g)
    where: dict[str, Any] = {"in_scope": True}
    if asset_ids:
        where["asset_id"] = asset_ids
    done: list[str] = []
    for row in g.store.select("gaia_assets", where, order_by="asset_id"):
        try:
            infer_table(g, gateway, row, force=force, schemas=schemas, stats=stats)
            done.append(str(row["asset_id"]))
        except Exception as e:  # keep going: one bad table must not stop the run
            log.exception("inference failed for %s", row["asset_id"])
            stats.errors.append(f"{row['asset_id']}: {e}")
    if not stats.budget_exhausted:  # after the meanings: the description is written from them (D-140)
        from gaia.services.table_descriptions import draft_descriptions

        d = draft_descriptions(g, gateway, done, force=force)
        stats.descriptions_drafted, stats.description_calls = d.drafted, d.llm_calls
        stats.budget_exhausted = d.budget_exhausted
        stats.errors += d.errors
    from gaia.services.table_keys import (
        propose_keys,  # no model call, so a spent budget doesn't matter (D-166)
    )

    try:
        k = propose_keys(g, asset_ids=asset_ids, force=force)
        stats.keys_proposed, stats.relationships_proposed = k.primary, k.foreign
        stats.errors += k.errors
    except Exception as e:  # keys must not fail the meanings run
        log.exception("working out keys failed")
        stats.errors.append(f"keys: {e}")
    try:
        from gaia.services.link_meanings import follow_links, settle_questions

        stats.links_followed = follow_links(
            g.store, asset_ids
        )  # a guess the links contradict gives way (D-221)
        settle_questions(g.store, asset_ids)
    except Exception as e:
        log.exception("comparing the drafts with the links failed")
        stats.errors.append(f"links: {e}")
    _second_opinions(g, gateway, asset_ids, stats, run_id)
    return stats


def _second_opinions(
    g: Gaia, gateway: Gateway, asset_ids: list[str] | None, stats: InferStats, run_id: str | None
) -> None:
    """Last, so drafting gets the budget first: a second model checks what Gaia is sure about, and what both
    agree on is approved when an admin has turned that on (D-187). Never fails the meanings run."""
    from gaia.services import second_opinion

    try:
        if not stats.budget_exhausted:
            so = second_opinion.review(g, gateway, asset_ids, run_id=run_id)
            stats.second_opinions, stats.second_opinion_calls = so.checked, so.llm_calls
            stats.second_disagreed = so.disagreed
            stats.errors += [f"second opinion: {e}" for e in so.errors]
        stats.auto_approved = len(second_opinion.auto_approve(g, asset_ids))
    except Exception as e:
        log.exception("second opinions failed")
        stats.errors.append(f"second opinion: {e}")
