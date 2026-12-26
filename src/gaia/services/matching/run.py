"""One run of ``gaia-map-match``: draft what is new, count what waits, bring the tables up to date (D-211)."""

from __future__ import annotations

import logging

from gaia.domain.enums import Status
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.matching import draft, sets
from gaia.services.matching.draft import MatchStats
from gaia.services.matching.writer import publish_match_set

log = logging.getLogger(__name__)


def run(g: Gaia, *, target: str = "", force: bool = False, run_id: str | None = None) -> MatchStats:
    """``target`` is one set (count it and, when approved, write its table) or one thing (draft it again).
    Without it: look for new things, then go over every set. ``force`` looks at all tables again."""
    stats = MatchStats()
    if not sets.installed(g):
        return stats
    gateway = g.gateway(run_id=run_id, module="mapping")
    todo = sets.current(g)
    if target:
        if g.store.select(sets.THINGS, {"thing_id": target}):
            draft.draft_again(g, gateway, target, stats)
            return stats
        todo = [r for r in todo if r["set_id"] == target]
        if not todo:
            raise KeyError(f"no such matching rules: {target}")
    else:
        draft.discover(g, gateway, stats, force=force)
        _lined_up(g, stats)
        todo = sets.current(g)
    for row in todo:
        try:
            _one(g, row, stats, asked=bool(target))
        except Exception as e:  # one set never stops the others
            log.exception("matching %s failed", row["name"])
            stats.failed += 1
            stats.errors.append(f"{row['name']}: {scrub_error(e, 500)}")
    stats.written = stats.published
    return stats


def _lined_up(g: Gaia, stats: MatchStats) -> None:
    things = {str(t["set_id"]): t for t in g.store.select(sets.THINGS) if t.get("set_id")}
    for row in sets.current(g):
        if thing := things.get(str(row["set_id"])):
            try:
                stats.nothing_to_match += draft.give_way(g, row, thing)
            except Exception:  # a table that can't be read says nothing about its IDs
                log.exception("couldn't look at the IDs of %s", row["name"])


def _one(g: Gaia, row: dict[str, object], stats: MatchStats, *, asked: bool) -> None:
    use = sets.in_use(g, row)
    if use is not None:
        publish_match_set(g, use, stats)
    if row["status"] not in sets.WAITING:
        return
    checks = items.loads(row.get("checks_json"), {}) or {}
    if asked or checks.get("plan_hash") != sets.plan_of(row).plan_hash() or use is not None:
        # After the table in use, whose count replaced the pairs: people see the pairs of the rules they look at.
        sets.check(g, row)
        stats.checked += 1


def waiting(g: Gaia) -> int:
    """Pairs that wait for a person, over the sets that aren't rejected or retired."""
    if not sets.installed(g):
        return 0
    live = {r["set_id"] for r in sets.current(g) if r["status"] not in (Status.REJECTED.value, Status.RETIRED.value)}  # fmt: skip
    return sum(r["set_id"] in live for r in g.store.select(sets.PAIRS, {"status": sets.OPEN}))
