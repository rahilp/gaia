"""Table descriptions (D-140): the AI drafts what a table is, people approve it, Gaia writes the table comment.

The model sees names, approved or draft meanings and profile stats only: never a data value, but for the name of a
kind of row it left out ("the table also has pickups"), where samples may be sent. Text that came
from elsewhere (meaning descriptions, the existing comment) goes through the same value masking as samples.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef, TableProfile, TableSchema
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.keys import broken_key
from gaia.domain.meanings import TableDescriptionResponse
from gaia.domain.review import Actor, route_proposal
from gaia.domain.stated import without_today
from gaia.domain.unfamiliar import shares_a_word, words
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.history import profile_evidence
from gaia.services.masking import Sensitivity, column_is_sensitive, prompt_value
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


def _known_key(g: Gaia, asset_id: str, schema: TableSchema) -> list[str]:
    """The key Gaia found that the data bears out, before it is in the catalog. A table nobody looked for a key in
    is counted now: keys are drafted after descriptions, and the text says what one row is."""
    from gaia.domain.keys import approval_problem, columns_of
    from gaia.services.table_keys import find_primary, pk_id

    row = (
        items.get_current(g.store, "table_key", pk_id(asset_id))
        if g.store.table_exists("gaia_table_keys")
        else None
    )
    if row is None:
        found = find_primary(g, asset_id, schema)
        if found is None or found[0].get("by_value"):
            return []
        c = found[0]
        clean = c["rows"] and not c["blank_rows"] and not c["repeated_rows"]
        return [str(x) for x in c["columns"]] if clean else []
    if row["status"] in (Status.REJECTED.value, Status.RETIRED.value) or approval_problem(row):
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
        keys = list(g.collector.primary_key(asset)) or _known_key(g, asset_id, schema)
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
    if broken_key(keys, profile):  # Unity Catalog doesn't check a declared key against the rows
        keys = []
    if not keys and profile:
        # no declared key: an identifier with a value of its own in every row
        keys = [
            c["name"]
            for c in sorted(cols, key=lambda c: -float(c.get("unique_ratio") or 0))
            if c.get("semantic_type") in ("identifier", None) and not broken_key([str(c["name"])], profile)
        ][:1]
    notes = _quality_notes(g, asset_id, keys, cols, profile)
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


_ID_WORDS = re.compile(r"[\s_]+(id|identifier|no|num|nbr|number|key|code|cd)$", re.I)
# where the words after the thing itself begin: "customer | in the ERP"
_ABOUT_IT = re.compile(r"[,(]| (?:in|from|of|with|by|on|at|who|that|which|per|and|for|as) ", re.I)


def grain_doubt(
    text: str, keys: list[str], several_systems: bool, repeats: dict[str, str] | None = None
) -> str | None:
    """Why "one row per customer" can't be right, going by the table's key, the systems it is made from and
    ``repeats``: what an identifier is called, and how often its values come back."""
    said = _ONE_ROW.search(text)
    if said is None:
        return None
    if several_systems and not re.search(r"\b(record|row|system|source)", said[1].split(",")[0], re.I):
        return "The table has the rows of several systems, so one thing can have a row for each system"
    named = [k for k in keys if shares_a_word(k, said[1])]
    if named and len(named) < len(keys) and not _TOGETHER.search(said[1]):
        return f"The rows are told apart by {', '.join(keys)} together, not by one of them"
    thing = _ABOUT_IT.split(said[1].strip(), maxsplit=1)[0].split()
    for label, why in (repeats or {}).items():
        if thing and _ID_WORDS.sub("", label).replace("_", " ").lower() == thing[-1].lower():
            return f"{why}, so one {thing[-1].lower()} can have several rows"
    return None


def kinds_left_out(text: str, kinds: dict[str, list[str]]) -> str | None:
    """ "One row per delivery" for a table that also has pickups. ``kinds``: the values of each column with a few."""
    said = _ONE_ROW.search(text)
    if said is None:
        return None
    thing = {w.rstrip("s") for w in words(_ABOUT_IT.split(said[1].strip(), maxsplit=1)[0])}
    whole = {w.rstrip("s") for w in words(text)}
    for column, values in kinds.items():
        names = {v: {w.rstrip("s") for w in words(v)} for v in values}
        hit = next((v for v, w in names.items() if w and w <= thing), None)
        others = [v for v, w in names.items() if w and not w <= whole]
        if hit and others:
            return f"{column} is also {', '.join(others[:3])}, so not every row is one {hit.lower()}"
    return None


def _kinds(
    g: Gaia, asset_id: str, cols: list[dict[str, Any]], profile: TableProfile | None
) -> dict[str, list[str]]:
    """The values of the columns that hold two to six words, such as a kind of event: the only values that may reach
    a description, and only where samples are sent and the column isn't personal."""
    out: dict[str, list[str]] = {}
    if not g.cfg.privacy.send_samples or profile is None:
        return out
    sens = Sensitivity(g, describe=False)
    for c in cols:
        p = profile.column(str(c["name"]))
        if p is None or c["sensitive"] or p.sensitive or p.values_masked or not 2 <= p.distinct_count <= 6:
            continue
        values = [str(v.value) for v in p.top_values if v.value is not None]
        if len(values) < 2 or not all(re.fullmatch(r"[^\W\d_][\w \-]{2,30}", v) for v in values):
            continue
        if not sens.verdict(asset_id, str(c["name"]), stored=p.sensitive).sensitive:
            out[str(c["name"])] = values
    return out


def _repeats(cols: list[dict[str, Any]], profile: TableProfile | None) -> dict[str, str]:
    """The identifiers whose values come back in many rows, by name and by business name."""
    out: dict[str, str] = {}
    for c in cols:
        p = profile.column(str(c["name"])) if profile else None
        if (
            p is None or not p.distinct_count or p.unique_ratio >= 0.95
        ):  # below that it's a fault, not the grain
            continue
        if c.get("semantic_type") not in ("identifier", "foreign_key", None):
            continue
        if not _ID_WORDS.search(str(c["name"])) and c.get("semantic_type") is None:
            continue
        label = str(c.get("business_name") or c["name"])
        why = f"{label} has {p.distinct_count:,} different values in {p.row_count - p.null_count:,} rows"
        out |= {str(c["name"]): why, label: why}
    return out


_BY_KEY = re.compile(
    r",?\s+(?:and\s+)?(?:(?:is|are|uniquely)\s+)*(?:identified|keyed)\s+(?:uniquely\s+)?by\s+(.+?)"
    r"(?=,\s+(?:with|which|that|where|from|and (?:holds|has)|[a-z]{3,}ing)\b|\s+from\b|[.;]?\s*$)",
    re.I,
)
_TODAY_ONLY = re.compile(r"\d\s?(?:%|percent)", re.I)


def lasting(
    text: str, cols: list[dict[str, Any]], profile: TableProfile | None, keys: list[str] | None = None
) -> str:
    """The description without what the profile contradicts or what is only true today: "identified by" a column with
    blanks or repeats or by others than the known ``keys``, a share of the rows, a second "one row per", the date of
    the last load, or that the meanings are drafts. It goes in the catalog, and stays."""

    def named(words: str) -> list[str]:
        low = words.lower()
        return [
            str(c["name"])
            for c in cols
            if any(
                x and re.search(rf"(?<!\w){re.escape(str(x).lower())}(?!\w)", low)
                for x in (c["name"], c.get("business_name"))
            )
        ]

    def not_the_key(said: list[str]) -> bool:
        if broken_key(said, profile):
            return True
        if not (said and keys) or {x.lower() for x in keys} <= {x.lower() for x in said}:
            return False
        alone = profile.column(said[0]) if profile and len(said) == 1 else None
        return (
            alone is None or alone.distinct_count < alone.row_count
        )  # another column that is also unique is fine

    about = " ".join(f"{c['name']} {c.get('business_name') or ''} {c.get('meaning') or ''}" for c in cols)
    out: list[str] = []
    grain: set[str] = set()
    for sentence in re.split(r"(?<=[.!?])\s+", without_today(text, about)):
        if _TODAY_ONLY.search(sentence):
            continue
        if one := _ONE_ROW.search(sentence):
            stems = {w[:5] for w in words(one[1]) if len(w) > 2}
            if grain and one.start() < 3 and (stems <= grain or not stems):
                continue  # says a second time what one row is
            grain |= stems
        m = _BY_KEY.search(sentence)
        if m and not_the_key(named(m[1])):
            sentence = sentence[: m.start()] + sentence[m.end() :]
            if len(sentence.split()) < 4:  # "Each row." is left of "Each row is identified by ..."
                continue
        out.append(sentence)
    return " ".join(out).strip() or text


def _quality_notes(
    g: Gaia, asset_id: str, keys: list[str], cols: list[dict[str, Any]], profile: TableProfile | None
) -> list[str]:
    """Known caveats a reader should see: what looks like the key and isn't, and open quality incidents. No numbers:
    the text stays in the catalog when the next load changes them."""
    notes: list[str] = []
    by = {str(c["name"]).lower(): c for c in cols}
    if len(keys) > 1:
        notes.append(f"one row is one combination of {', '.join(keys)}, not one of each")
    looks = [str(c["name"]) for c in cols if c.get("semantic_type") == "identifier"] if not keys else []
    for k in sorted(looks, key=lambda k: -float(by[k.lower()].get("unique_ratio") or 0))[:2]:
        p = profile.column(k) if profile else None
        label = by[k.lower()].get("business_name") or k
        if p and p.null_count:
            notes.append(f"some rows have no {label}, so it doesn't identify every row")
        elif p and p.distinct_count < p.row_count:
            notes.append(f"{label} repeats in some rows, so it doesn't identify a row")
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


def _first_look(g: Gaia, asset_id: str) -> None:
    """A table built since the last run has no profile yet. A person asked for its description, so Gaia looks at it
    now instead of saying that it can't."""
    from gaia.services.discovery import profile_assets

    got = profile_assets(g, [asset_id], force=True)
    if not got.profiled:
        why = (
            got.errors[0].split(": ", 1)[-1].rstrip(".")
            if got.errors
            else "it isn't one of the chosen tables"
        )
        raise ValueError(
            f"Gaia hasn't looked at the data of this table yet, and couldn't just now: {why}. "
            "Try again, or write the description yourself."
        )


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
        if not regenerate:
            stats.skipped += 1
            return None
        _first_look(g, asset_id)
    context = description_context(g, asset_id)
    profile = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    repeats = _repeats(context["columns"], profile)
    kinds = _kinds(g, asset_id, context["columns"], profile)

    def doubt_of(r: TableDescriptionResponse) -> str | None:
        said = (grain_doubt(t, context["keys"], stacked(profile), repeats) for t in (r.grain, r.description))
        return next((d for d in said if d), None) or kinds_left_out(r.description, kinds)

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
    if doubt := doubt_of(resp):  # the counts say what one row isn't: asked once more, with that
        again = render(
            PURPOSE,
            {**context, "wrong_in_last_answer": doubt},
            manifest_extra=profile_evidence(g, [asset_id]),
        )
        try:
            better = gateway.complete_json(PURPOSE, again, TableDescriptionResponse)
            stats.llm_calls += 1
            if doubt_of(better) is None:
                resp, prompt, doubt = better, again, None
        except (BudgetExceeded, AIFailed) as e:
            log.info("no second answer for %s: %s", asset_id, e)
    resp = resp.model_copy(
        update={
            "description": lasting(_clean(resp.description), context["columns"], profile, context["keys"])
        }
    )
    known = {c.name.lower(): c.name for c in g.collector.describe(AssetRef.parse(asset_id)).columns}
    keys = [known[k.lower()] for k in resp.key_columns if k.lower() in known]  # never invent columns
    if context["keys"] and {k.lower() for k in keys} != {str(k).lower() for k in context["keys"]}:
        keys = list(context["keys"])  # what the data bears out, not what the model made of the names
    elif broken_key(keys, profile):
        keys = []
    conf = round(float(resp.confidence), 2)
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
