"""The sets of matching rules, the pairs people decide, and what is counted for each (D-211)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.evidence import canonical_time
from gaia.domain.matching import MatchPlan
from gaia.domain.review import Actor
from gaia.services import access, items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.matching.check import Measured, NotMatchable, Pair, Unreadable, matcher, measure
from gaia.services.review import ReviewService

ITEM = "match_set"
TABLE = "gaia_match_sets"
PAIRS = "gaia_match_pairs"
THINGS = "gaia_match_things"
MATCHER = "gaia:matcher"
OPEN, SAME, DIFFERENT, JOINED = "open", "same", "different", "joined"
DECIDED = (SAME, DIFFERENT)
WAITING = {Status.PROPOSED.value, Status.NEEDS_OWNER.value}


def installed(g: Gaia) -> bool:
    return g.store.table_exists(TABLE)


def plan_of(row: Row) -> MatchPlan:
    return MatchPlan.model_validate(items.loads(row["plan_json"], {}))


def assets_of(row: Row) -> list[str]:
    return [s.asset for s in plan_of(row).sources]


def current(g: Gaia) -> list[Row]:
    return g.store.select(TABLE, {"is_current": True}, order_by="name") if installed(g) else []


def in_use(g: Gaia, row: Row) -> Row | None:
    """The version the table is built from: this one, or the approved one it was put on top of."""
    return row if row["status"] in APPROVED else items.standing_version(g.store, ITEM, row)


def still_in_use(g: Gaia, row: Row) -> bool:
    now = items.get_current(g.store, ITEM, str(row["set_id"]))
    use = in_use(g, now) if now else None
    return use is not None and int(use["version"]) == int(row["version"])


def output_tables(g: Gaia) -> set[str]:
    """Every table matching has written or will write, in lower case."""
    rows = g.store.select(TABLE) if installed(g) else []
    return {str(r["target_object"]).lower() for r in rows if r.get("target_object")}


# --- pairs ------------------------------------------------------------------------------------------------
def pair_id(set_id: str, a: str, b: str) -> str:
    return hashlib.sha256("|".join([set_id, *sorted((a, b))]).encode()).hexdigest()[:32]


def decided(g: Gaia, set_id: str) -> tuple[list[Pair], list[Pair]]:
    """(same, different): every answer people gave for this set."""
    rows = g.store.select(PAIRS, {"set_id": set_id, "status": list(DECIDED)}, order_by="pair_id")
    pairs = {
        s: [(str(r["left_rid"]), str(r["right_rid"])) for r in rows if r["status"] == s] for s in DECIDED
    }
    return pairs[SAME], pairs[DIFFERENT]


def keep_pairs(g: Gaia, set_id: str, found: list[dict[str, Any]]) -> None:
    """Replace the pairs nobody decided with the ones found now. Answers are never touched."""
    done = {str(r["pair_id"]) for r in g.store.select(PAIRS, {"set_id": set_id, "status": list(DECIDED)})}
    rows, seen = [], set(done)
    for p in found:
        pid = pair_id(set_id, p["left_rid"], p["right_rid"])
        if pid in seen:
            continue
        seen.add(pid)
        rows.append(
            {
                "pair_id": pid,
                "set_id": set_id,
                "kind": p["kind"],
                "status": OPEN if p["kind"] == "ask" else JOINED,
                "left_asset": p["left_asset"],
                "left_rid": p["left_rid"],
                "right_asset": p["right_asset"],
                "right_rid": p["right_rid"],
                "reason": p["reason"],
                "score": p["score"],
                "verdicts_json": json.dumps(p["verdicts"], ensure_ascii=False),
                "found_at": items.now(),
            }
        )
    with items.atomic(g.store):
        g.store.delete(PAIRS, {"set_id": set_id, "status": [OPEN, JOINED]})
        if rows:
            g.store.insert(PAIRS, rows)


def pairs(g: Gaia, set_id: str, status: str | list[str] = OPEN) -> list[Row]:
    rows = g.store.select(PAIRS, {"set_id": set_id, "status": status}) if installed(g) else []

    def order(r: Row) -> tuple[bool, float, str]:
        # the few that share a number and differ in all else come first, or nobody would reach them
        return not (r["status"] == OPEN and not r["score"]), -float(r["score"] or 0), str(r["pair_id"])

    return sorted(rows, key=order)


def unclear(row: Row, kept: list[Row]) -> int:
    """How many pairs nobody has settled, with the ones Gaia doesn't ask about yet. ``kept``: the pairs stored for this
    set. Only the likeliest are stored to be answered, so those with the status ``OPEN`` are "to answer", and this is
    what they were picked from."""
    checks = json.loads(row.get("checks_json") or "{}")
    since = canonical_time(checks.get("checked_at")) or ""
    answered = sum(
        r["status"] in DECIDED and r["kind"] == "ask" and (canonical_time(r.get("decided_at")) or "") > since
        for r in kept
    )
    # answered before that count, which left it out, and taken back after it
    again = sum(r["status"] == OPEN and taken_back(r, since) for r in kept)
    return max(int(checks.get("unclear") or 0) - answered + again, sum(r["status"] == OPEN for r in kept))


def taken_back(pair: Row, since: str) -> bool:
    """Whether an answer that was there at ``since`` was taken back after it. A count stores the pairs without an answer
    again, so one it knew as answered is older than the count."""
    return (
        pair["status"] not in DECIDED
        and (canonical_time(pair.get("decided_at")) or "") > since
        and (canonical_time(pair.get("found_at")) or since) < since
    )


def in_the_table(g: Gaia, pairs: list[Row], written: str) -> dict[str, str]:
    """Pair -> the answer it had when the table was written, for pairs taken back since. One that was given and taken
    back after that was never in the table. The audit log knows: the first change since says what was there."""
    ids = [str(r["pair_id"]) for r in pairs if taken_back(r, written)]
    if not ids:
        return {}
    log = g.store.select(
        "gaia_audit_log", {"entity_type": "match_pair", "entity_id": ids}, order_by="event_at"
    )
    first: dict[str, str] = {}
    for e in log:
        if (canonical_time(e.get("event_at")) or "") > written and str(e["action"]).startswith("match:"):
            had = json.loads(e.get("before_json") or "{}") or {}
            first.setdefault(str(e["entity_id"]), str(had.get("status") or ""))
    return {k: v for k, v in first.items() if v in DECIDED}


def may_decide(review: ReviewService, actor: Actor, assets: list[str]) -> bool:
    """Owners and engineers decide, and only for tables they have that role on."""
    return all(review.roles_for(actor, a) & {Role.ADMIN, Role.ENGINEER, Role.OWNER} for a in assets)


def decide(
    g: Gaia, review: ReviewService, actor: Actor, pid: str, answer: str, *, note: str | None = None
) -> Row:
    """Record that two records are the same thing or not, or take that back (``open``). The table follows the
    next time it is written."""
    if answer not in (*DECIDED, OPEN):
        raise ValueError(f"unknown answer {answer}")
    row = next(iter(g.store.select(PAIRS, {"pair_id": pid})), None)
    if row is None:
        raise KeyError("This pair isn't there any more. The data or the rules have changed.")
    if not may_decide(review, actor, [str(row["left_asset"]), str(row["right_asset"])]):
        raise access.deny(
            g.store,
            actor,
            action="decide_match",
            required="owner or engineer",
            message="Deciding on a match takes the owner or engineer role on both tables.",
            entity_type="match_pair",
            entity_id=pid,
        )
    if row["status"] == answer:
        return row
    done = answer in DECIDED
    back = OPEN if row["kind"] == "ask" else JOINED
    values: Row = {
        "status": answer if done else back,
        "decided_by": actor.name if done else None,
        "decided_at": items.now(),  # also when it is taken back: the table shows the old answer until then
        "note": (note or "").strip()[:500] or None,
    }
    before = {k: row.get(k) for k in values}
    items.logged_change(
        g.store,
        lambda: g.store.update(PAIRS, values, {"pair_id": pid}),
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="match_pair",
        entity_id=pid,
        action=f"match:{answer}",
        before=before,
        after={"set_id": row["set_id"], "left": row["left_asset"], "right": row["right_asset"], **values},
        undo=lambda: g.store.update(PAIRS, before, {"pair_id": pid}),
    )
    return {**row, **values}


def undelivered(g: Gaia, row: Row) -> int:
    """Answers given or taken back that the table doesn't show yet."""
    use = in_use(g, row)
    if use is None or not use.get("written_at"):
        return 0
    from gaia.domain.evidence import canonical_time

    since = canonical_time(use["written_at"]) or ""
    rows = g.store.select(PAIRS, {"set_id": row["set_id"]})
    return sum((canonical_time(r.get("decided_at")) or "") > since for r in rows)


# --- counting ---------------------------------------------------------------------------------------------
def check(g: Gaia, row: Row, answers: tuple[list[Pair], list[Pair]] | None = None) -> tuple[Row, Measured]:
    """Count what this version's rules do now, with the answers so far, and keep the pairs they leave open."""
    sid = str(row["set_id"])
    same, apart = answers or decided(g, sid)
    got = measure(g, sid, plan_of(row), same=same, apart=apart)
    keep_pairs(g, sid, got.unclear)
    row = items.set_fields(
        g.store, ITEM, row, {"checks_json": items.dumps(got.checks)}, actor=MATCHER, action="check"
    )
    return row, got


# --- changing the rules -----------------------------------------------------------------------------------
def save_plan(
    g: Gaia,
    review: ReviewService,
    actor: Actor,
    set_id: str,
    plan: MatchPlan,
    *,
    target: str | None = None,
    note: str | None = None,
) -> Row:
    """A person's change to the rules: a new version that is counted again and then approved. The table stays
    as it is until then."""
    row = review.get(ITEM, set_id)
    if not may_decide(review, actor, [*assets_of(row), *(s.asset for s in plan.sources)]):
        raise access.deny(
            g.store,
            actor,
            action="change_match_rules",
            required="owner or engineer",
            message="Changing these rules takes the owner or engineer role on every table in them.",
            entity_type=ITEM,
            entity_id=set_id,
        )
    if found := plan.problems():
        raise ValueError(found[0])
    try:
        matcher(g, set_id, plan)
    except Unreadable:  # only the app can't: the job that counts the rules checks every column again (D-226)
        pass
    except NotMatchable as e:
        raise ValueError(str(e)) from e
    to = (target or str(row.get("target_object") or "")).strip()
    if to.lower() != str(row.get("target_object") or "").lower():
        check_target(g, to, set_id)
    if plan.plan_hash() == plan_of(row).plan_hash() and to == str(row.get("target_object") or ""):
        raise ValueError("Nothing changed.")
    standing = in_use(g, row)
    new = {
        **row,
        "plan_json": plan.model_dump_json(),
        "asset_id": plan.sources[0].asset,
        "target_object": to or None,
        "checks_json": None,
        "question_for_owner": None,
        "status": Status.PROPOSED.value,
        "confidence": 1.0,
        "proposed_by": f"user:{actor.name}",
        "proposed_at": items.now(),
        "evidence_json": items.dumps(
            [f"rules changed by {actor.name}"]
            + (["the table keeps the approved rules until these are approved"] if standing else [])
        ),
        "assigned_role": Role.ENGINEER.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": note,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
        "written_at": None,
        "written_json": None,
    }
    if row.get("thing_id"):  # news about tables that could be added has been read
        g.store.update(THINGS, {"reason": ""}, {"thing_id": row["thing_id"], "set_id": set_id})
    return items.add_version(
        g.store, ITEM, row, new, actor=actor.name, actor_type=ActorType.USER, action="change_rules"
    )


def check_target(g: Gaia, target: str, set_id: str) -> None:
    """Matching only ever replaces a table it wrote itself."""
    try:
        ref = AssetRef.parse(target)
    except ValueError as e:
        raise ValueError("Name the table as catalog.schema.table.") from e
    others = {
        str(r["target_object"]).lower()
        for r in g.store.select(TABLE)
        if r.get("target_object") and str(r["set_id"]) != set_id
    }
    mine = any(
        str(r.get("target_object") or "").lower() == target.lower() and r.get("written_at")
        for r in items.history(g.store, ITEM, set_id)
    )
    # A run that stopped right after writing left the table and this record of it, but no date on the rules.
    mine = mine or _wrote(g, set_id, target)
    if target.lower() in others or (not mine and g.engine.table_exists(ref)):
        raise ValueError(f"{target} exists already. Choose a name that isn't used.")


def _wrote(g: Gaia, set_id: str, target: str) -> bool:
    """Whether the audit log says this set wrote the table: a write that is done, or one that has no outcome."""
    log = [
        (r, items.loads(r.get("after_json"), {}) or {})
        for r in g.store.select(
            "gaia_audit_log", {"entity_type": ITEM, "entity_id": set_id, "action": "platform:write_target"}
        )
    ]
    failed = {after.get("attempt") for r, after in log if r.get("outcome") == "failed"}
    return any(
        r.get("outcome") != "failed"
        and r.get("event_id") not in failed
        and str((after.get("target") or {}).get("object") or "").lower() == target.lower()
        for r, after in log
    )
