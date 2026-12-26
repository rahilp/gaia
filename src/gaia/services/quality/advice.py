"""What Gaia recommends for a drafted rule that today's rows break: approve it, change it, or reject it, and why.

A rule that rows break leaves a person with one question: are the rows wrong or is the rule? Gaia has the counts,
so it answers first and the person agrees or not. No model call, and nothing here reads the table: a change that
was tried on the data (``fix.suggest``) is handed in.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from gaia.domain.rule_words import share
from gaia.services import items

APPROVE, CHANGE, REJECT = "approve", "change", "reject"
MAX_RATE = 0.2  # above this it is more likely the rule than the rows (``quality.max_dryrun_fail_rate``)
FEW = 0.05
WORDS = {APPROVE: "Gaia recommends approving it.", REJECT: "Gaia recommends rejecting it."}


def too_many(bad: int, seen: int, max_rate: float = MAX_RATE) -> bool:
    """Whether so many rows break a rule that the rule is more likely wrong than they are. The one yardstick, for a
    draft and for an approved rule: no page may say "approve it" where another says "too many to be mistakes"."""
    return bool(seen) and bad / seen > max_rate


@dataclass(frozen=True)
class Advice:
    verdict: str
    reason: str
    edits: dict[str, Any] | None = None  # what to approve instead, for ``change``

    @property
    def says(self) -> str:
        head = WORDS.get(self.verdict, "Gaia recommends changing it first.")
        return f"{head} {self.reason}"


def by_person(row: Mapping[str, Any]) -> bool:
    return row.get("origin") in ("manual", "import", "words")


def recommend(
    row: Mapping[str, Any], fix: Any = None, *, max_rate: float = MAX_RATE, against: str | None = None
) -> Advice | None:
    """None when no row breaks the rule, or when Gaia couldn't try it. ``fix``: a change that was tried. ``against``:
    why the rule makes no sense for this table, whatever its rows say."""
    bad, seen = int(row.get("dryrun_rows_failed") or 0), int(row.get("dryrun_rows_checked") or 0)
    tried = not any("could not run" in str(x) for x in items.loads(row.get("evidence_json"), []) or [])
    if not bad or not seen or not tried:
        return None
    kind = str(row.get("rule_type") or "")
    if against:
        return Advice(REJECT, f"{against[:1].upper()}{against[1:]}.")
    if kind == "freshness":
        if "past data" in str(row.get("rationale") or ""):
            return Advice(
                REJECT, "The newest rows are so old that nobody seems to add to this table any more."
            )
        return Advice(
            APPROVE, "The newest rows are older than they should be, which is what the rule is for."
        )
    if seen == 1 and (kind == "row_count_change" or "dataset_sql" in str(row.get("params_json") or "")):
        return Advice(APPROVE, "The table fails it today, so there is something to look at.")
    if fix is not None and fix.edits:
        return Advice(CHANGE, str(fix.summary), dict(fix.edits))
    rate = bad / seen
    if too_many(bad, seen, max_rate):
        return Advice(
            REJECT,
            f"{share(bad, seen)} of the rows break it. So many rows are rarely all wrong, so "
            + (
                "the rule probably doesn't say what was meant. You can also change it below."
                if by_person(row)
                else "this is more likely how the data normally is."
            ),
        )
    follow = f"{share(seen - bad, seen)} of the rows follow it, so "
    if rate > FEW:
        return Advice(APPROVE, follow + "the others look wrong. Look at some of them first.")
    rest = "the one that doesn't looks wrong." if bad == 1 else "the few that don't look wrong."
    return Advice(APPROVE, follow + rest)
