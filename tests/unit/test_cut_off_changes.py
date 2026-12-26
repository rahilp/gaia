"""A change that was cut off before its outcome was recorded is settled from the item itself (D-292).

Found on the test workspace on Dec 26: a publish run reached the workspace's daily limit right after it had marked
a column meaning published. The ``done`` row of that change was never written. The meaning was published, the next
job found it so, and the nightly check failed with "no outcome was recorded: check whether the change landed" until
an admin would accept it. On a store without transactions a job that is cut off leaves such an attempt two times
out of three, and the item itself shows what became of it."""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import gaia, proposed_meaning

from gaia.domain import audit_context
from gaia.domain.enums import Status
from gaia.jobs.core import job_audit_verify, job_setup
from gaia.services import audit_chain, audit_view, items
from gaia.services.platform_writes import platform_write

LAG = timedelta(hours=6)
PUBLISHER = "gaia:publisher"
T = "gaia_column_meanings"
OBJ = "gaia_demo.crm.mbr_mstr.ZIP"


class Limit(RuntimeError):
    """What the platform answers once a workspace has used up its day."""


class CutOff:
    """A store without transactions, as Delta is, that stops answering after ``writes`` more statements that
    write. From then on every statement fails, reads too, as when a workspace reaches its daily limit: the undo
    and the ``failed`` row of the change that was under way fail as well."""

    WRITES = ("insert", "insert_if_absent", "insert_absent", "update", "delete")

    def __init__(self, inner: Any, writes: int) -> None:
        self._inner, self.left = inner, writes

    def __getattr__(self, name: str) -> Any:
        if name == "transaction":
            raise AttributeError(name)
        got = getattr(self._inner, name)
        if name not in (*self.WRITES, "select"):
            return got

        def call(*a: Any, **kw: Any) -> Any:
            if self.left <= 0:
                raise Limit("RESOURCE_EXHAUSTED: you have hit your free daily limit")
            if name in self.WRITES:
                self.left -= 1
            return got(*a, **kw)

        return call


class NoTx(CutOff):
    """The same store while it answers."""

    def __init__(self, inner: Any) -> None:
        super().__init__(inner, 10**9)


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


@contextmanager
def _then(mp: Any, hours: float = 3) -> Iterator[None]:
    """Inside the block it is ``hours`` ago, and every look at the clock is a second later."""
    start, ticks = items.now() - timedelta(hours=hours), itertools.count()
    with mp.context() as m:
        m.setattr(items, "now", lambda: start + timedelta(seconds=next(ticks)))
        yield


def _later(**more: Any) -> Any:
    return items.now() + timedelta(hours=3, **more)  # past the hour in which a change may still be landing


def _check(g: Any, **kw: Any) -> tuple[list[str], list[str]]:
    """The attempts that are still open and the settled ones, as the check words them."""
    still_open, settled = audit_chain.attempts_without_outcome(g.store, now=_later(), **kw)
    assert {f.kind for f in still_open} <= {"change_unconfirmed", "platform_write_unconfirmed"}
    assert {f.kind for f in settled} <= {"change_settled", "platform_write_settled"}
    # the same answer from everything of the type (the nightly check) as from the items read by id (the page)
    logs = audit_chain.item_logs(g.store)
    whole = audit_chain.attempts_without_outcome(g.store, now=_later(), logs=logs, **kw)
    assert [[f.detail for f in fs] for fs in whole] == [
        [f.detail for f in fs] for fs in (still_open, settled)
    ]
    return [f.detail for f in still_open], [f.detail for f in settled]


def _missing(g: Any) -> list[str]:
    """Versions the log records that aren't in their table, and the other way round."""
    return [f.kind for f in audit_chain.reconcile_items(g.store, now=_later())]


def _draft(col: str, **more: Any) -> dict[str, Any]:
    return {
        "asset_id": "gaia_demo.crm.mbr_mstr", "column_name": col, "business_name": "Postal code",
        "description": "Where the member lives", "semantic_type": "other", "unit": None, "pii": "none",
        "status": "proposed", "confidence": 0.95, "evidence_json": "[]", "alternatives_json": "[]",
        "rationale": "r", "proposed_by": "ai:test", "proposed_at": items.now(), "assigned_role": "engineer",
        "assigned_to": None, **more,
    }  # fmt: skip


def _approved(g: Any, col: str = "ZIP") -> dict[str, Any]:
    item = proposed_meaning(NoTx(g.store), col=col)
    return _approve(NoTx(g.store), item)


def _approve(store: Any, item: dict[str, Any]) -> dict[str, Any]:
    return items.set_status(
        store, "column_meaning", item, Status.APPROVED, actor="eng@x",
        extra={"reviewer": "eng@x", "reviewed_at": items.now()},
    )  # fmt: skip


def _publish(store: Any, row: dict[str, Any], text: str = "abc") -> dict[str, Any]:
    """The last step of a publish run: the version is marked published, with what was written."""
    return items.set_status(
        store, "column_meaning", row, Status.PUBLISHED, actor=PUBLISHER, actor_type="service",
        extra={"published_at": items.now(), "published_hash": text, "publish_error": None},
    )  # fmt: skip


def _change(store: Any, row: dict[str, Any], **edits: Any) -> dict[str, Any]:
    """What a person's edit does: the next version of the item."""
    return items.add_version(
        store, "column_meaning", dict(row), {**row, "status": "proposed", **edits}, actor="eng@x",
        actor_type="user", action="change",
    )  # fmt: skip


def _die() -> None:
    raise SystemExit("killed")  # not an Exception: no failed row, like a killed process


def _rows(g: Any, mid: str) -> list[tuple[int, str, bool]]:
    rows = g.store.select(T, {"meaning_id": mid}, order_by="version")
    return [(int(r["version"]), str(r["status"]), bool(r["is_current"])) for r in rows]


# --- a change to one version -------------------------------------------------------------------------------
def test_the_change_of_dec_26_is_settled_and_the_check_passes(g) -> None:
    row = _approved(g)
    _publish(CutOff(g.store, 2), row)  # the attempt row and the change: the done row is never written
    assert _rows(g, row["meaning_id"]) == [(1, "published", True)]
    log = g.store.select("gaia_audit_log", {"entity_id": row["meaning_id"]}, order_by="event_at")
    assert [(r["action"], r["outcome"]) for r in log][-1] == ("status:published", "attempt")

    still_open, (said,) = _check(g)
    assert not still_open
    assert said.startswith(f"{PUBLISHER} started status:published on column_meaning {row['meaning_id']} at ")
    assert said.endswith(", and no outcome was recorded. It landed: version 1 holds what it wrote.")
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert res.ok and not res.findings and [n.kind for n in res.notices] == ["change_settled"]
    assert res.checks["reconcile"] == "ok"


def test_the_nightly_job_passes_and_says_what_became_of_it(g, monkeypatch) -> None:
    with _then(monkeypatch):
        _publish(CutOff(g.store, 2), _approved(g))
    out = job_audit_verify(g)  # it raised AuditVerifyFailed, every night, until an admin accepted the finding
    (notice,) = out["notices"]
    assert notice["kind"] == "change_settled" and "It landed" in notice["detail"]
    (last,) = g.store.select("gaia_audit_log", {"entity_type": "audit_chain", "action": "verify_passed"})
    assert json.loads(last["after_json"])["notices"][0]["kind"] == "change_settled"  # and it is on record


def test_a_change_cut_off_before_it_was_made_is_settled_too(g) -> None:
    row = _approved(g)
    with pytest.raises(Limit):
        _publish(CutOff(g.store, 1), row)  # the attempt row only
    assert _rows(g, row["meaning_id"]) == [(1, "approved", True)]
    still_open, (said,) = _check(g)
    assert not still_open
    assert said.endswith(
        "no outcome was recorded. It didn't land: version 1 still holds what it held before."
    )
    assert audit_chain.verify(g.store, lag=LAG, now=_later()).ok


def test_nothing_is_said_while_the_change_may_still_be_landing(g) -> None:
    _publish(CutOff(g.store, 2), _approved(g))
    assert audit_chain.attempts_without_outcome(g.store, now=items.now()) == ([], [])


def test_the_next_run_did_it_again(g) -> None:
    """Cut off before the change, and the next run made it and recorded it: every column was written again, so
    the version can't show which of the two it was. The second started from "approved", so the first never
    landed."""
    row = _approved(g)
    with pytest.raises(Limit):
        _publish(CutOff(g.store, 1), row)
    _publish(NoTx(g.store), row)
    still_open, (said,) = _check(g)
    assert not still_open
    assert (
        "It didn't land: the next recorded change of version 1 (status:published by gaia:publisher at "
        in said
    )
    assert said.endswith(") started from what was there before.")


def test_a_later_change_wrote_over_what_it_wrote(g) -> None:
    """It landed, and the one column it changed was changed again by a recorded change, which found it."""
    item = proposed_meaning(NoTx(g.store))
    asked = items.set_status(CutOff(g.store, 2), "column_meaning", item, Status.NEEDS_OWNER, actor="eng@x")
    _approve(NoTx(g.store), asked)
    still_open, (said,) = _check(g)
    assert not still_open
    assert "It landed: the next recorded change of version 1 (status:approved by eng@x at " in said
    assert said.endswith(") started from what it wrote.")


def test_what_the_version_holds_and_what_the_next_change_found_agree(g) -> None:
    """Dec 26 as it went on: the drift job marked the published version drifted half an hour later."""
    row = _approved(g)
    done = _publish(CutOff(g.store, 2), row)
    items.set_status(NoTx(g.store), "column_meaning", done, Status.DRIFTED, actor="gaia:drift")
    assert _rows(g, row["meaning_id"]) == [(1, "drifted", True)]
    still_open, (said,) = _check(g)
    assert not still_open and said.endswith("It landed: version 1 holds what it wrote.")  # its hash is there


def test_a_version_that_holds_neither_stays_open(g) -> None:
    row = _approved(g)
    _publish(CutOff(g.store, 2), row)
    g.store.update(T, {"published_hash": "something else"}, {"meaning_id": row["meaning_id"]})
    (still_open,), settled = _check(g)
    assert not settled and still_open.endswith(
        "but no outcome was recorded: check whether the change landed."
    )
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert not res.ok and [f.kind for f in res.failures] == ["change_unconfirmed"]


def test_a_version_that_holds_some_of_each_stays_open(g) -> None:
    """One statement writes all of its columns or none, so this isn't what the change left."""
    row = _approved(g)
    _publish(CutOff(g.store, 2), row)
    g.store.update(T, {"status": "approved"}, {"meaning_id": row["meaning_id"]})  # the hash stays
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


def test_two_open_attempts_on_one_version_both_stay_open(g) -> None:
    item = proposed_meaning(NoTx(g.store))
    with pytest.raises(Limit):
        _approve(CutOff(g.store, 1), item)
    items.set_status(CutOff(g.store, 2), "column_meaning", item, Status.REJECTED, actor="bo@x")
    still_open, settled = _check(g)
    assert len(still_open) == 2 and not settled


def test_an_attempt_that_may_still_be_landing_keeps_an_older_one_open(g, monkeypatch) -> None:
    item = proposed_meaning(NoTx(g.store))
    with _then(monkeypatch), pytest.raises(Limit):
        _approve(CutOff(g.store, 1), item)
    items.set_status(CutOff(g.store, 2), "column_meaning", item, Status.REJECTED, actor="bo@x")  # just now
    still_open, settled = audit_chain.attempts_without_outcome(g.store, now=items.now())
    assert [f.kind for f in still_open] == ["change_unconfirmed"] and not settled


def test_a_version_that_is_gone_stays_open(g) -> None:
    row = _approved(g)
    _publish(CutOff(g.store, 2), row)
    g.store.delete(T, {"meaning_id": row["meaning_id"]})
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


def test_a_change_of_fields_is_settled_the_same_way(g) -> None:
    row = _approved(g)
    items.set_fields(
        CutOff(g.store, 2), "column_meaning", row, {"publish_error": "kept the comment that was there"},
        actor=PUBLISHER, action="publish_error",
    )  # fmt: skip
    other = _approved(g, col="CITY")
    with pytest.raises(Limit):
        items.set_fields(
            CutOff(g.store, 1), "column_meaning", other, {"publish_error": "x"}, actor=PUBLISHER,
            action="publish_error",
        )  # fmt: skip
    still_open, said = _check(g)
    assert not still_open
    assert sorted(s.split("recorded. ")[1] for s in said) == [
        "It didn't land: version 1 still holds what it held before.",
        "It landed: version 1 holds what it wrote.",
    ]


def test_a_hand_over_is_settled_the_same_way(g) -> None:
    """It names no version: it changes the one that was current."""
    a, b = proposed_meaning(NoTx(g.store), col="A"), proposed_meaning(NoTx(g.store), col="B")
    items.reassign_many(CutOff(g.store, 2), "column_meaning", [(a, "bo@x")], role="owner", actor="eng@x")
    with pytest.raises(Limit):
        items.reassign_many(CutOff(g.store, 1), "column_meaning", [(b, "bo@x")], role="owner", actor="eng@x")
    got = {str(r["column_name"]): r["assigned_to"] for r in g.store.select(T)}
    assert got == {"A": "bo@x", "B": None}
    still_open, said = _check(g)
    assert not still_open
    by_item = {s.split("column_meaning ")[1].split(" at ")[0]: s.split("recorded. ")[1] for s in said}
    assert by_item == {
        a["meaning_id"]: "It landed: version 1 holds what it wrote.",
        b["meaning_id"]: "It didn't land: version 1 still holds what it held before.",
    }


def test_many_at_once_are_said_in_one_notice(g) -> None:
    """Approving many items is one statement for all of them, so a cut leaves an attempt for each."""
    rows = [proposed_meaning(NoTx(g.store), col=c) for c in ("A", "B", "C", "D")]
    with audit_context.bind(correlation_id="one click"):
        items.set_status_many(
            CutOff(g.store, 2), "column_meaning", [(r, None) for r in rows], Status.APPROVED, actor="eng@x",
            extra={"reviewer": "eng@x", "reviewed_at": items.now()},
        )  # fmt: skip
    assert {r["status"] for r in g.store.select(T)} == {"approved"}
    still_open, (said,) = _check(g)
    assert not still_open
    assert said.startswith("eng@x started status:approved on 4 column_meaning items between ")
    assert "no outcome was recorded. They landed: each item holds what was written. They are " in said
    assert said.endswith(" and 1 more.") and sum(r["meaning_id"] in said for r in rows) == 3


def test_a_row_that_changes_no_version_stays_open(g) -> None:
    """A note, a check, a change to another table: nothing in the item shows what became of it."""
    item = proposed_meaning(NoTx(g.store))
    with pytest.raises(SystemExit):
        items.logged_change(
            NoTx(g.store), _die, actor="eng@x", actor_type="user", entity_type="column_meaning",
            entity_id=item["meaning_id"], action="note", after={"note": "is this right?"},
        )  # fmt: skip
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


# --- a new version -----------------------------------------------------------------------------------------
def test_a_new_version_that_was_saved_is_settled(g) -> None:
    row = _approved(g)
    _change(
        CutOff(g.store, 3), row, description="Where the member gets mail"
    )  # attempt, old one ended, saved
    mid = row["meaning_id"]
    assert _rows(g, mid) == [(1, "approved", False), (2, "proposed", True)]
    still_open, (said,) = _check(g)
    assert not still_open
    assert said.startswith(f"eng@x started change on column_meaning {mid} at ")
    assert said.endswith(f"It landed: version 2 is in {T} and holds what was saved.")
    assert not _missing(g) and audit_chain.verify(g.store, lag=LAG, now=_later()).ok


def test_a_new_version_that_was_never_saved_is_settled(g) -> None:
    """It was reported twice: as an attempt with no outcome, and as a version the log records that isn't in
    its table. The log never said it was saved."""
    row = _approved(g)
    with pytest.raises(Limit):
        _change(CutOff(g.store, 1), row, description="Where the member gets mail")  # the attempt row only
    assert _rows(g, row["meaning_id"]) == [(1, "approved", True)]
    still_open, (said,) = _check(g)
    assert not still_open
    assert said.endswith(f"It didn't land: version 2 isn't in {T}, and version 1 is still the current one.")
    assert not _missing(g) and audit_chain.verify(g.store, lag=LAG, now=_later()).ok


def test_a_first_version_that_was_never_saved_is_settled(g) -> None:
    with pytest.raises(Limit):
        proposed_meaning(CutOff(g.store, 1))
    assert not g.store.select(T)
    still_open, (said,) = _check(g)
    assert not still_open and said.endswith(f"It didn't land: the item isn't in {T}.")
    assert not _missing(g) and audit_chain.verify(g.store, lag=LAG, now=_later()).ok


def test_half_a_save_stays_open(g) -> None:
    """The version before it was ended and the new one never went in: the item has no current version, and
    somebody has to look."""
    row = _approved(g)
    with pytest.raises(Limit):
        _change(CutOff(g.store, 2), row, description="Where the member gets mail")  # attempt, old one ended
    assert _rows(g, row["meaning_id"]) == [(1, "approved", False)]
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled
    assert _missing(g) == ["audit_without_item"]
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert sorted(f.kind for f in res.failures) == ["audit_without_item", "change_unconfirmed"]

    # what the runbook tells an admin to do: the earlier version is the current one again
    g.store.update(T, {"is_current": True}, {"meaning_id": row["meaning_id"], "version": 1})
    still_open, (said,) = _check(g)
    assert not still_open and "It didn't land: version 2 isn't in" in said and not _missing(g)
    res = audit_chain.verify(g.store, lag=LAG, now=_later())  # and no item is said to have changed
    assert res.ok and [n.kind for n in res.notices] == ["change_settled"]


def test_a_version_saved_again_is_settled(g) -> None:
    """Cut off before anything was written, and the same change was made again and recorded. The store lets one
    of two saves of a version in, and the second says it went in."""
    row = _approved(g)
    with pytest.raises(Limit):
        _change(CutOff(g.store, 1), row, description="Where the member gets mail")
    _change(NoTx(g.store), row, description="Where the member gets mail")
    assert _rows(g, row["meaning_id"]) == [(1, "approved", False), (2, "proposed", True)]
    still_open, (said,) = _check(g)
    assert not still_open
    assert "It didn't land: version 2 was saved again (change by eng@x at " in said
    assert said.endswith("), and that save is recorded.") and not _missing(g)


def test_many_first_drafts_at_once_are_said_in_one_notice(g) -> None:
    """A drafting job saves up to a hundred first versions in one statement."""
    saved = [(None, _draft(c)) for c in ("A", "B", "C")]
    lost = [(None, _draft(c)) for c in ("D", "E")]
    kw: dict[str, Any] = dict(actor="gaia-job", actor_type="service", action="propose")
    with audit_context.bind(run_id="one run"):
        items.add_versions(CutOff(g.store, 2), "column_meaning", saved, **kw)
        with pytest.raises(Limit):
            items.add_versions(CutOff(g.store, 1), "column_meaning", lost, **kw)
    assert sorted(str(r["column_name"]) for r in g.store.select(T)) == ["A", "B", "C"]
    still_open, said = _check(g)
    assert not still_open and not _missing(g)
    assert sorted(s.split("recorded. ")[1].split(" They are ")[0] for s in said) == [
        f"They didn't land: the items aren't in {T}.",
        f"They landed: each version is in {T} and holds what was saved.",
    ]
    assert all(
        s.startswith("gaia-job started propose on ") and " column_meaning items between " in s for s in said
    )
    assert audit_chain.verify(g.store, lag=LAG, now=_later()).ok


def test_a_saved_version_that_was_changed_since_stays_open(g) -> None:
    row = _approved(g)
    _change(CutOff(g.store, 3), row, description="Where the member gets mail")
    g.store.update(T, {"pii": "direct"}, {"meaning_id": row["meaning_id"], "version": 2})
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


def test_a_saved_version_beside_a_current_one_stays_open(g) -> None:
    row = _approved(g)
    _change(CutOff(g.store, 3), row, description="Where the member gets mail")
    g.store.update(T, {"is_current": True}, {"meaning_id": row["meaning_id"], "version": 1})
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


# --- a comment in the catalog ------------------------------------------------------------------------------
def _comment(store: Any, mid: str, text: str, *, obj: str = OBJ, kind: str = "column_comment") -> None:
    """A publish run writes a comment: the attempt row, the write, the done row."""
    with platform_write(
        store, actor=PUBLISHER, entity_type="column_meaning", entity_id=mid, op="set_column_comment",
        target={"object": obj, "kind": kind, "version": 1}, before={"comment": None},
        intended={"comment_sha256": text},
    ) as w:  # fmt: skip
        w.note(comment_sha256=text, written=True)


def test_a_comment_written_again_is_settled(g) -> None:
    """Cut off around the write, the meaning stays approved, and the next run writes the same text and records
    it. Whichever of the two writes went in last, the column says that text."""
    row = _approved(g)
    _comment(CutOff(g.store, 1), row["meaning_id"], "h1")  # the attempt row: the done row is never written
    (still_open,), settled = _check(g)
    assert not settled and still_open.endswith(f"but no outcome was recorded: check {OBJ} on the platform.")
    _comment(NoTx(g.store), row["meaning_id"], "h1")
    still_open_, (said,) = _check(g)
    assert not still_open_
    assert said.startswith(f"{PUBLISHER} started platform:set_column_comment on column_meaning ")
    assert f"no outcome was recorded. The same text was written to {OBJ} again afterwards (" in said
    assert said.endswith("), and that write is recorded.")
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert res.ok and [n.kind for n in res.notices] == ["platform_write_settled"]


def test_another_text_written_later_leaves_it_open(g) -> None:
    """If the write that was cut off went in after the recorded one, the column says a text no record holds."""
    row = _approved(g)
    _comment(CutOff(g.store, 1), row["meaning_id"], "h1")
    _comment(NoTx(g.store), row["meaning_id"], "h2")
    _comment(NoTx(g.store), row["meaning_id"], "h1", obj=OBJ + "_2")  # the same text on another column
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


def test_a_recorded_write_that_began_earlier_leaves_it_open(g) -> None:
    row = _approved(g)
    mid = row["meaning_id"]
    kw: dict[str, Any] = dict(
        actor=PUBLISHER, actor_type="service", entity_type="column_meaning", entity_id=mid,
        action="platform:set_column_comment",
    )  # fmt: skip
    target = {"object": OBJ, "kind": "column_comment", "version": 1}
    intended = {"target": target, "intended": {"comment_sha256": "h1"}}
    first = items.audit(g.store, outcome="attempt", after=intended, **kw)
    items.audit(g.store, outcome="attempt", after=intended, **kw)  # cut off
    items.audit(
        g.store, outcome="done", after={"attempt": first, "target": target, "comment_sha256": "h1"}, **kw
    )
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


def test_any_other_write_to_the_platform_stays_open(g) -> None:
    """Rows loaded into a table twice aren't one load: only the platform shows whether the first went in."""
    row = _approved(g)
    _comment(CutOff(g.store, 1), row["meaning_id"], "h1", kind="table")
    _comment(NoTx(g.store), row["meaning_id"], "h1", kind="table")
    still_open, settled = _check(g)
    assert len(still_open) == 1 and not settled


# --- the check ---------------------------------------------------------------------------------------------
def test_a_settled_attempt_is_in_the_notices_for_a_week(g) -> None:
    _publish(CutOff(g.store, 2), _approved(g))
    for days, notices in ((0, 1), (6, 1), (8, 0)):
        still_open, settled = audit_chain.attempts_without_outcome(g.store, now=_later(days=days))
        assert (len(still_open), len(settled)) == (0, notices)


def test_the_page_lists_no_unconfirmed_change_for_it(g, monkeypatch) -> None:
    with _then(monkeypatch):
        row = _approved(g)
        _publish(CutOff(g.store, 2), row)
        with pytest.raises(SystemExit):
            items.logged_change(
                NoTx(g.store), _die, actor="eng@x", actor_type="user", entity_type="column_meaning",
                entity_id=row["meaning_id"], action="note", after={"note": "is this right?"},
            )  # fmt: skip
    assert [f.kind for f in audit_chain.unresolved_attempts(g.store, now=items.now())] == [
        "change_unconfirmed"
    ]
    (loose,) = audit_view.integrity(g.store, g)["unconfirmed"]
    assert "started note on column_meaning" in loose["detail"]


def test_the_rows_of_dec_26(g) -> None:
    """The audit rows of the column meaning as the workspace had them at the nightly check, and its version."""
    mid = "378d91ed-9a05-42fb-8605-7fda8c6837bb"
    h = "4c7429a87efd861eb883c929503fcee394416966a11f5f6246c23902b0e8f09b"

    def row(
        n: int, at: str, actor: str, action: str, outcome: str, before: Any, after: Any
    ) -> dict[str, Any]:
        return {
            "event_id": f"e{n}", "event_at": f"2026-12-26T{at}Z", "actor": actor, "actor_type": "service",
            "entity_type": "column_meaning", "entity_id": mid, "action": action, "outcome": outcome,
            "before_json": json.dumps(before) if before is not None else None, "after_json": json.dumps(after),
        }  # fmt: skip

    made = {"meaning_id": mid, "version": 1, "is_current": True, "status": "approved", "description": "Code"}
    was = {
        "status": "approved",
        "version": 1,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    now_ = {"status": "published", "version": 1, "published_at": "2026-12-26 03:28:06.247030+00:00",
            "published_hash": h, "publish_error": None}  # fmt: skip
    rows = [
        row(1, "03:26:09.381", "gaia:map-writer", "propose:mapping", "attempt", None, made),
        row(2, "03:26:12.402", "gaia:map-writer", "propose:mapping", "done", None, {"attempt": "e1"}),
        row(3, "03:28:06.247", PUBLISHER, "status:published", "attempt", was, now_),
        # 03:28:14: RESOURCE_EXHAUSTED, and the run stopped
        row(4, "04:03:38.539", "gaia:drift", "status:drifted", "attempt",
            {"status": "published", "version": 1}, {"status": "drifted", "version": 1}),
        row(5, "04:03:41.855", "gaia:drift", "status:drifted", "done",
            {"status": "published", "version": 1}, {"attempt": "e4"}),
    ]  # fmt: skip
    # as a warehouse hands the version back: text, and the time to the millisecond
    version = {"meaning_id": mid, "version": "1", "is_current": "false", "status": "drifted", "description": "Code",
               "published_at": "2026-12-26T03:28:06.247Z", "published_hash": h, "publish_error": None}  # fmt: skip
    t = items.ITEM_TYPES["column_meaning"]
    got = audit_chain._settled(t, [version], rows, "2026-12-26T04:30:00.000000Z")
    assert {k: (s.landed, s.one) for k, s in got.items()} == {
        "e3": (True, "It landed: version 1 holds what it wrote.")
    }
    # had the drift job found it approved, the version and the log would disagree: left for a person
    rows[3]["before_json"] = rows[4]["before_json"] = json.dumps({"status": "approved", "version": 1})
    assert not audit_chain._settled(t, [version], rows, "2026-12-26T04:30:00.000000Z")


# --- on the platform's own kind of table -------------------------------------------------------------------
@pytest.mark.spark
def test_the_same_answers_on_delta_tables() -> None:
    """On Delta a time is a timestamp, a flag a boolean and a confidence a double, and every statement stands
    by itself. The check compares each of them with what the log says was written, and says the same."""
    import uuid

    from gaia.adapters.databricks import DeltaStateStore, SparkRunner
    from gaia.adapters.local.engine import delta_jars, get_spark
    from gaia.migrations import apply_migrations

    if not delta_jars():
        pytest.skip("Delta jars not downloaded (make jars)")
    store = DeltaStateStore(SparkRunner(get_spark()), "spark_catalog", f"gaia_cut_{uuid.uuid4().hex[:8]}")
    store.ensure_schema()
    apply_migrations(store, "core")
    assert not hasattr(store, "transaction")

    landed = _approve(store, proposed_meaning(store, col="ZIP"))
    _publish(CutOff(store, 2), landed)  # the attempt row and the change, as on Dec 26
    never = _approve(store, proposed_meaning(store, col="CITY"))
    with pytest.raises(Limit):
        _publish(CutOff(store, 1), never)  # the attempt row only
    saved = proposed_meaning(store, col="STATE")
    _change(CutOff(store, 3), saved, business_name="State")  # the attempt row and both steps of the save
    half = proposed_meaning(store, col="PHONE")
    with pytest.raises(Limit):
        _change(CutOff(store, 2), half, business_name="Phone")  # the earlier version ended, and no more

    g = gaia(store)
    (still_open,), settled = _check(g)
    assert f"column_meaning {half['meaning_id']} " in still_open
    said = {r["meaning_id"]: s.split("recorded. ")[1] for r in (landed, never, saved) for s in settled
            if f" {r['meaning_id']} " in s}  # fmt: skip
    assert said == {
        landed["meaning_id"]: "It landed: version 1 holds what it wrote.",
        never["meaning_id"]: "It didn't land: version 1 still holds what it held before.",
        saved["meaning_id"]: f"It landed: version 2 is in {T} and holds what was saved.",
    }
    assert len(settled) == 3 and _missing(g) == ["audit_without_item"]
