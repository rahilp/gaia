"""Second opinions and approving without a person (D-187).

* **Second opinion.** After the meanings of a table are drafted, another model call checks the drafts Gaia is
  sure about: one call per table, with the same masked evidence and none of the first model's reasoning. The
  verdict (agree, disagree, unsure) and one sentence of reason are kept per draft. A draft the checker
  disagrees with is left out of "approve all" and says why on its card.
* **Approving without a person.** Off unless an admin turns it on. A column meaning is approved by Gaia when
  Gaia is sure, the second model agrees and the column holds nothing personal. The approval is an audit row of
  its own, and anyone who may approve the item can undo it; an undone approval is never repeated.

Nothing here drafts: when the AI budget is tight, the calls stop and the drafts wait for a person as before.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain.assets import AssetRef
from gaia.domain.enums import PII, Role, Status
from gaia.domain.meanings import SecondOpinionResponse
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

PURPOSE = "second_opinion"
TABLE = "gaia_second_opinions"
ITEM_TYPE = "column_meaning"
AGREE, DISAGREE, UNSURE = "agree", "disagree", "unsure"
# The reviewer named on an approval nobody clicked. Not a principal: no person or group can hold this name.
AUTO_REVIEWER = "Gaia"
AUTO_ACTOR = "gaia:auto-approve"
AUTO_APPROVE = "auto_approve"
AUTO_NOTE = "Approved without a person"  # how the review note of such an approval starts
HASHED = ("business_name", "description", "semantic_type", "unit", "pii")
# Room for the answer: a verdict and one sentence per draft, plus the thinking a reasoning model does first
# (it counts against the limit, and a limit sized for the answer alone leaves nothing to answer with).
OUT_TOKENS, OUT_TOKENS_PER_DRAFT = 1200, 200


@dataclass
class Stats:
    tables: int = 0
    checked: int = 0
    agreed: int = 0
    disagreed: int = 0
    unsure: int = 0
    llm_calls: int = 0
    left_for_budget: int = 0  # drafts not checked because the budget is nearly used
    budget_exhausted: bool = False
    errors: list[str] = field(default_factory=list)


def draft_hash(row: Row) -> str:
    """The words a check is about. An edit changes it; an undo, a reassignment or a new version don't."""
    words = {k: (None if row.get(k) in (None, "") else str(row.get(k))) for k in HASHED}
    return hashlib.sha256(json.dumps(words, sort_keys=True).encode()).hexdigest()[:32]


def ready(store: StateStore) -> bool:
    return store.table_exists(TABLE)


def _sure(g: Gaia, row: Row) -> bool:
    """A draft that 'approve all' would take: waiting for an engineer, at or above the sure line."""
    return (
        row.get("status") == Status.PROPOSED.value
        and (row.get("assigned_role") or Role.ENGINEER.value) == Role.ENGINEER.value
        and float(row.get("confidence") or 0) >= g.cfg.review.bulk_approve_min_confidence
    )


def latest(store: StateStore, asset_ids: list[str] | None = None) -> dict[tuple[str, str], Row]:
    """(item id, draft hash) -> the newest check of those words."""
    if not ready(store):
        return {}
    where: dict[str, Any] = {"item_type": ITEM_TYPE}
    if asset_ids:
        where["asset_id"] = asset_ids
    out: dict[tuple[str, str], Row] = {}
    for r in store.select(TABLE, where, order_by="checked_at"):
        out[(str(r["item_id"]), str(r["draft_hash"]))] = r
    return out


def attach(store: StateStore, rows: list[Row]) -> list[Row]:
    """Put ``second_opinion`` ({verdict, reason, model}) on each column meaning row that was checked."""
    mine = [r for r in rows if (r.get("item_type") or ITEM_TYPE) == ITEM_TYPE and r.get("asset_id")]
    if not mine or not ready(store):
        return rows
    seen = latest(store, sorted({str(r["asset_id"]) for r in mine}))
    for r in mine:
        iid = str(r.get("meaning_id") or r.get("item_id") or "")
        full = r if all(k in r for k in HASHED) else items.get_current(store, ITEM_TYPE, iid)
        got = seen.get((iid, draft_hash(full))) if full else None
        if got:
            r["second_opinion"] = {k: got.get(k) for k in ("verdict", "reason", "model", "checked_at")}
    return rows


def approved_by_gaia(row: Row) -> bool:
    return str(row.get("reviewer") or "") == AUTO_REVIEWER and str(row.get("review_note") or "").startswith(
        AUTO_NOTE
    )


def verdict_for(store: StateStore, row: Row) -> Row | None:
    """The newest check of this column meaning as it reads now."""
    if not ready(store):
        return None
    iid = str(row["meaning_id"])
    rows = store.select(
        TABLE, {"item_type": ITEM_TYPE, "item_id": iid, "draft_hash": draft_hash(row)}, order_by="checked_at"
    )
    return rows[-1] if rows else None


def unchecked(g: Gaia, asset_ids: list[str] | None = None) -> dict[str, list[Row]]:
    """Table -> its drafts Gaia is sure about that no second model has looked at, or that an older version
    of the check doubted."""
    if not (g.cfg.review.second_opinion and ready(g.store)):
        return {}
    where: dict[str, Any] = {"is_current": True, "status": Status.PROPOSED.value}
    if asset_ids:
        where["asset_id"] = asset_ids
    seen = latest(g.store, asset_ids)
    now = versioned(PURPOSE)
    out: dict[str, list[Row]] = {}
    for r in g.store.select("gaia_column_meanings", where, order_by="asset_id, column_name"):
        if not _sure(g, r):
            continue
        got = seen.get((str(r["meaning_id"]), draft_hash(r)))
        # A better checker reads again only what an older one doubted: an agreement stands.
        doubted_by_older = bool(
            got and got.get("verdict") != "agree" and str(got.get("prompt_template") or now) != now
        )
        if got is None or doubted_by_older:
            out.setdefault(str(r["asset_id"]), []).append(r)
    return out


def review(
    g: Gaia, gateway: Gateway, asset_ids: list[str] | None = None, *, run_id: str | None = None
) -> Stats:
    """Check the unchecked drafts Gaia is sure about, one call per table (per ``max_columns_per_call``)."""
    from gaia.services.context import APPROVED, SchemaCache, build_packet, prompt_context
    from gaia.services.history import profile_evidence
    from gaia.services.masking import Sensitivity

    stats = Stats()
    todo = unchecked(g, asset_ids)
    if not todo:
        return stats
    in_scope = {str(a["asset_id"]) for a in g.store.select("gaia_assets", {"in_scope": True})}
    backend = g.second_backend()
    schemas, sens = SchemaCache(g), Sensitivity(g)
    size = max(1, g.cfg.llm.max_columns_per_call)
    for asset_id, drafts in todo.items():
        if asset_id not in in_scope:
            continue
        if stats.budget_exhausted or not gateway.room_for_extras():
            stats.left_for_budget += len(drafts)
            continue
        try:
            packet = build_packet(g, AssetRef.parse(asset_id), schemas)
            current = g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True})
            approved_types = {
                str(r["column_name"]).lower(): str(r["semantic_type"])
                for r in current
                if r["status"] in APPROVED
            }
            verdicts = sens.for_schema(packet.schema_)
        except Exception as e:  # one table that can't be read doesn't stop the others
            log.warning("no second opinion for %s: %s", asset_id, scrub_error(e, 200))
            stats.errors.append(f"{asset_id}: {scrub_error(e, 200)}")
            continue
        stats.tables += 1
        for i in range(0, len(drafts), size):
            batch = drafts[i : i + size]
            names = [str(r["column_name"]) for r in batch]
            ctx = prompt_context(packet, g.cfg.privacy, names, approved_types, verdicts)
            # The drafts as a reader would see them; not the first model's confidence or its reasons.
            ctx["drafts"] = [
                {"column_name": r["column_name"], **{k: r.get(k) for k in HASHED}} for r in batch
            ]
            prompt = render(PURPOSE, ctx, manifest_extra=profile_evidence(g, [asset_id]))
            try:
                resp = gateway.complete_json(
                    PURPOSE,
                    prompt,
                    SecondOpinionResponse,
                    max_tokens=OUT_TOKENS + OUT_TOKENS_PER_DRAFT * len(batch),
                    backend=backend,
                )
                stats.llm_calls += 1
            except BudgetExceeded:
                stats.budget_exhausted = True
                stats.left_for_budget += len(drafts) - i
                break
            except AIFailed as e:  # no opinion: the drafts wait for a person, as they did before
                stats.errors.append(f"{asset_id}: {scrub_error(e, 200)}")
                continue
            call = gateway.last_call
            got = {o.column_name.lower(): o for o in resp.columns}
            rows = []
            for r in batch:
                o = got.get(str(r["column_name"]).lower())
                if o is None:
                    continue
                rows.append(
                    {
                        "opinion_id": items.new_id(),
                        "item_type": ITEM_TYPE,
                        "item_id": str(r["meaning_id"]),
                        "item_version": int(r["version"]),
                        "draft_hash": draft_hash(r),
                        "asset_id": asset_id,
                        "verdict": o.verdict,
                        "reason": o.reason or None,
                        "model": getattr(call, "model", None),
                        "endpoint": getattr(call, "endpoint", None),
                        "prompt_template": versioned(PURPOSE),
                        "call_id": getattr(call, "call_id", None),
                        "run_id": run_id,
                        "checked_at": items.now(),
                    }
                )
                stats.checked += 1
                if o.verdict == AGREE:
                    stats.agreed += 1
                elif o.verdict == DISAGREE:
                    stats.disagreed += 1
                else:
                    stats.unsure += 1
            if rows:
                g.store.insert(TABLE, rows)
    return stats


def untouched(row: Row) -> bool:
    """No person has written, decided, undone or reopened this draft: it is as Gaia drafted it."""
    return (
        not str(row.get("proposed_by") or "").startswith("user:")
        and not row.get("reviewer")
        and not row.get("review_note")
    )


def can_auto_approve(g: Gaia, row: Row, opinion: Row | None) -> bool:
    """Gaia is sure, a second model agrees with these exact words, nothing personal is in the column, and no
    person has touched the draft (an approval that was undone or reopened stays with people)."""
    return (
        _sure(g, row)
        and str(row.get("pii") or PII.NONE.value) == PII.NONE.value
        and untouched(row)
        and opinion is not None
        and opinion.get("verdict") == AGREE
    )


def _approvable(g: Gaia, asset_ids: list[str] | None = None) -> list[tuple[Row, Row]]:
    rv = g.cfg.review
    if not (rv.auto_approve and rv.second_opinion and ready(g.store)):
        return []
    where: dict[str, Any] = {"is_current": True, "status": Status.PROPOSED.value}
    if asset_ids:
        where["asset_id"] = asset_ids
    rows = [r for r in g.store.select("gaia_column_meanings", where) if _sure(g, r)]
    if not rows:
        return []
    seen = latest(g.store, asset_ids)
    out = []
    for r in rows:
        opinion = seen.get((str(r["meaning_id"]), draft_hash(r)))
        if opinion is not None and can_auto_approve(g, r, opinion):
            out.append((r, opinion))
    return out


def waiting_to_approve(g: Gaia) -> bool:
    return bool(_approvable(g))


def auto_approve(g: Gaia, asset_ids: list[str] | None = None) -> list[str]:
    """Approve what both models agree on, when an admin has turned that on. Returns the ids approved."""
    pairs = _approvable(g, asset_ids)
    if not pairs:
        return []
    from gaia.services.review import ReviewService

    rv = g.cfg.review
    service = ReviewService(g.store, bulk_min_confidence=rv.bulk_approve_min_confidence)
    done: list[str] = []
    for r, opinion in pairs:
        iid = str(r["meaning_id"])
        try:
            service.auto_approve(ITEM_TYPE, iid, opinion=opinion)
            done.append(iid)
        except Exception as e:  # one item that can't be approved waits for a person
            log.warning("couldn't approve %s without a person: %s", iid, scrub_error(e, 200))
    return done
