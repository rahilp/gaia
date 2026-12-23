"""Answering the questions Gaia asks about columns, several at once (D-217).

Every answer is given for the columns a person chose, and is written column by column through the review service:
an approval, an answer or a note of its own in the audit log for each. Nothing here writes to the store itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import questions
from gaia.domain.enums import Role, Status
from gaia.domain.nested import parts_of
from gaia.domain.review import Actor
from gaia.services import items
from gaia.services.access import PermissionDenied
from gaia.services.review import ReviewService

ITEM = "column_meaning"
DONT_KNOW = "Doesn't know the answer to Gaia's question."
GROUP_NOTE = "answered together with the other columns Gaia asked the same about"
WAITING = (Status.PROPOSED.value, Status.NEEDS_OWNER.value)


@dataclass
class Outcome:
    """What one answer did, column by column."""

    done: list[tuple[str, int]] = field(default_factory=list)  # (meaning id, the version that was answered)
    kept: dict[str, str] = field(default_factory=dict)  # column -> why it stays open
    unread: int = 0  # lines of a pasted list that named none of the columns

    def say(self, did: str) -> str:
        n = len(self.done)
        text = f"{did} {n:,} column{'' if n == 1 else 's'}."
        if self.kept:
            first = next(iter(self.kept.items()))
            text += f" {len(self.kept):,} stayed open: {first[0]}: {first[1]}"
        return text


def needed(store: StateStore) -> dict[tuple[str, str], str]:
    """(table, column) in lower case -> what already rests on the column: it identifies rows, links two tables,
    or a mapping reads it. Those questions come first."""
    out: dict[tuple[str, str], str] = {}
    if store.table_exists("gaia_mappings"):
        for m in store.select("gaia_mappings", {"is_current": True}):
            if m.get("status") in (Status.REJECTED.value, Status.RETIRED.value):
                continue
            for ref in items.loads(m.get("source_refs_json"), []) or []:
                bits = parts_of(str(ref))  # a field inside a column still rests on the column
                if len(bits) >= 4:
                    out[".".join(bits[:3]).lower(), bits[3].lower()] = "a mapping"
    if store.table_exists("gaia_table_keys"):
        for k in store.select("gaia_table_keys", {"is_current": True}):
            if k.get("status") in (Status.REJECTED.value, Status.RETIRED.value):
                continue
            link = k.get("kind") == "foreign"
            for c in items.loads(k.get("columns_json"), []) or []:
                out[str(k["asset_id"]).lower(), str(c).lower()] = "a link" if link else "a key"
            for c in items.loads(k.get("ref_columns_json"), []) or [] if link else []:
                out.setdefault((str(k.get("ref_asset") or "").lower(), str(c).lower()), "a link")
    return out


def points_to(store: StateStore) -> dict[tuple[str, str], str]:
    """(table, column) in lower case -> the other table whose key holds the same values, for one-column links.
    It is read from the data, so it can contradict a guess: a "flight number" whose values are airlines."""
    if not store.table_exists("gaia_table_keys"):
        return {}
    out: dict[tuple[str, str], str] = {}
    for k in store.select("gaia_table_keys", {"is_current": True, "kind": "foreign"}):
        cols = items.loads(k.get("columns_json"), []) or []
        checks = items.loads(k.get("checks_json"), {}) or {}
        if k.get("status") in (Status.REJECTED.value, Status.RETIRED.value) or len(cols) != 1:
            continue
        if checks.get("problem") and not checks.get("joinable") and not checks.get("by_value"):
            continue  # shown to people as a link that can't be used, and the values weren't found there
        out[str(k["asset_id"]).lower(), str(cols[0]).lower()] = str(k.get("ref_asset") or "")
    return out


def progress(rows: Iterable[Mapping[str, Any]]) -> tuple[int, int]:
    """(answered, asked) over current column meanings, counted in columns so the figure holds still while
    questions are answered together. A column was asked about if its draft carries a question or an answer."""
    answered = asked = 0
    for r in rows:
        if not (str(r.get("question_for_owner") or "").strip() or questions.answered(r)):
            continue
        asked += 1
        answered += not (r.get("status") in WAITING and questions.parts(r))
    return answered, asked


def _each(ids: Iterable[str], review: ReviewService, do: Any) -> Outcome:
    out = Outcome()
    for iid in ids:
        row = items.get_current(review.store, ITEM, iid)
        name = str((row or {}).get("column_name") or iid)
        try:
            if row is None or row["status"] not in WAITING:
                raise ValueError("someone decided it meanwhile")
            do(row)
            out.done.append((str(iid), int(row["version"])))
        except PermissionDenied:
            out.kept[name] = "it isn't yours to decide"
        except (ValueError, KeyError) as e:
            out.kept[name] = str(e.args[0] if e.args else e)
    return out


def _shown(row: Row) -> None:
    """Approving a draft shows its values (D-210). While Gaia still asks whether the column is personal, that
    is answered first, by its own question: saying a guess is right is not an answer to it."""
    if any(p.cause == questions.HIDDEN for p in questions.parts(row)):
        raise ValueError(questions.FIRST)


def confirm(review: ReviewService, actor: Actor, ids: Iterable[str]) -> Outcome:
    """The drafts a person marked as right: each one approved as it reads."""

    def do(row: Row) -> None:
        _shown(row)
        review.approve(ITEM, str(row["meaning_id"]), actor, note=GROUP_NOTE)

    return _each(ids, review, do)


def use_dictionary(review: ReviewService, actor: Actor, ids: Iterable[str], text: str) -> Outcome:
    """A pasted list of what the names mean: each column it names is approved with the person's words. The
    others stay open."""
    rows = {str(i): items.get_current(review.store, ITEM, str(i)) for i in ids}
    by_column = {str(r["column_name"]): i for i, r in rows.items() if r}
    meanings, unread = questions.read_dictionary(text, by_column)

    def do(row: Row) -> None:
        _shown(row)
        said = meanings[str(row["column_name"])]
        # nothing of the guess stays: it was made without knowing this
        edits = {"business_name": questions.short_name(said), "description": said, "unit": None}
        edits["semantic_type"] = "other"
        review.approve(ITEM, str(row["meaning_id"]), actor, note="from a pasted list", edits=edits)

    out = _each([by_column[c] for c in meanings], review, do)
    out.unread = unread
    return out


def answer(
    review: ReviewService,
    actor: Actor,
    ids: Iterable[str],
    cause: str,
    choice: str,
    thresholds: dict[str, float] | None = None,
) -> Outcome:
    def do(row: Row) -> None:
        review.answer(str(row["meaning_id"]), actor, cause=cause, choice=choice, thresholds=thresholds)

    return _each(ids, review, do)


def dont_know(review: ReviewService, actor: Actor, ids: Iterable[str]) -> Outcome:
    """Nothing is decided: each column gets a note, so the next person sees who was asked already."""

    def do(row: Row) -> None:
        if not review.may(actor, row, ITEM, "approve"):
            raise PermissionDenied("not theirs to answer")
        review.add_note(ITEM, str(row["meaning_id"]), actor, note=DONT_KNOW)

    return _each(ids, review, do)


def pass_on(review: ReviewService, actor: Actor, ids: Iterable[str], to: str) -> Outcome:
    if not to.strip():
        raise ValueError("Pick who should answer.")

    def do(row: Row) -> None:
        review.reassign(ITEM, str(row["meaning_id"]), actor, assigned_to=to.strip(), role=Role.OWNER)

    return _each(ids, review, do)


def didnt_know(row: Mapping[str, Any], who: str) -> bool:
    """Whether ``who`` said they don't know this column's answer."""
    lines = str(row.get("review_note") or "").splitlines()
    return any(line.endswith(DONT_KNOW) and f" {who}] " in line for line in lines)
