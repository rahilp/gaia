"""Putting a draft on hold, and letting it wait again, is a recorded change (D-298).

Found in the code that went live on Dec 26. When a table left what Gaia reads, ``items.follow_scope`` set its
drafts to ``paused`` with a statement on the item table and no audit row. The nightly check then listed every
one of them as changed behind the log, and its list stops at fifty: with more drafts on hold than that, an
approval somebody really made behind the log was no longer on it. The status rules didn't know the two new
statuses either, so any checked change of a draft on hold ended in a ``KeyError``."""

from __future__ import annotations

import contextlib
import json
from typing import Any

import pytest
from slice2_fakes import gaia, proposed_meaning
from test_cut_off_changes import LAG, CutOff, Limit, NoTx, T, _approve, _change, _check, _later, _rows

from gaia.domain.enums import Status
from gaia.domain.review import TRANSITIONS, InvalidTransition, check_transition
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, audit_view, items
from gaia.services.audit_view import AuditFilters
from gaia.ui import audit_page

TABLE = "gaia_demo.crm.mbr_mstr"  # the table ``proposed_meaning`` drafts for
DISCOVER = "gaia:discover"
NOWHERE: set[str] = set()  # Gaia reads no table


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _log(g: Any, mid: str) -> list[tuple[str, str, str]]:
    """What the audit log says happened to one item: (action, who, outcome), oldest first."""
    rows = g.store.select("gaia_audit_log", {"entity_id": mid}, order_by="event_at")
    return [(str(r["action"]), str(r["actor"]), str(r["outcome"])) for r in rows]


def _behind_the_log(g: Any) -> list[str]:
    """The item versions the nightly check says no longer hold what the log recorded."""
    found = audit_chain.item_changes(g.store, now=_later())
    assert all(f.kind == "item_changed" and " recorded for status. " in f.detail for f in found)
    return [f.subject for f in found]


def _clean(g: Any) -> None:
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert res.ok and not res.findings and not res.notices


def _ask_owner(store: Any, row: dict[str, Any]) -> dict[str, Any]:
    return items.set_status(store, "column_meaning", row, Status.NEEDS_OWNER, actor="eng@x")


def test_a_draft_put_on_hold_has_its_audit_row(g) -> None:
    row = proposed_meaning(g.store)
    items.follow_scope(g.store, NOWHERE)
    assert _rows(g, row["meaning_id"]) == [(1, "paused", True)]

    last = g.store.select("gaia_audit_log", {"entity_id": row["meaning_id"]}, order_by="event_at")[-1]
    assert (last["action"], last["actor"], last["actor_type"]) == ("status:paused", DISCOVER, "service")
    assert json.loads(last["before_json"]) == {"status": "proposed", "version": 1}
    assert json.loads(last["after_json"]) == {"status": "paused", "version": 1}
    assert not _behind_the_log(g)
    _clean(g)


def test_it_waits_again_where_it_waited_when_the_table_is_back(g) -> None:
    engineer = proposed_meaning(g.store, col="ZIP")
    owner = _ask_owner(g.store, proposed_meaning(g.store, col="CITY"))
    items.follow_scope(g.store, NOWHERE)
    assert _rows(g, engineer["meaning_id"]) == [(1, "paused", True)]
    assert _rows(g, owner["meaning_id"]) == [(1, "paused_owner", True)]

    items.follow_scope(g.store, {TABLE})
    assert _rows(g, engineer["meaning_id"]) == [(1, "proposed", True)]
    assert _rows(g, owner["meaning_id"]) == [(1, "needs_owner", True)]
    assert [a for a, who, _ in _log(g, engineer["meaning_id"]) if who == DISCOVER] == [
        "status:paused",
        "status:proposed",
    ]
    assert [a for a, who, _ in _log(g, owner["meaning_id"]) if who == DISCOVER] == [
        "status:paused_owner",
        "status:needs_owner",
    ]
    assert not _behind_the_log(g)
    _clean(g)

    before = len(g.store.select("gaia_audit_log"))
    items.follow_scope(g.store, {TABLE})  # nothing to move: nothing is written
    assert len(g.store.select("gaia_audit_log")) == before


@pytest.mark.parametrize("store_kind", ["with transactions", "without"])
def test_the_audit_page_says_it_in_words(g, store_kind) -> None:
    """ "Paused owner: a meaning" and "Asked the business owner about a meaning" would say the wrong thing."""
    _ask_owner(g.store, proposed_meaning(g.store, col="CITY"))
    proposed_meaning(g.store, col="ZIP")
    store = g.store if store_kind == "with transactions" else NoTx(g.store)
    items.follow_scope(store, NOWHERE)
    items.follow_scope(store, {TABLE})

    rows = audit_view.rows_all(g.store, "changes", AuditFilters(actor=DISCOVER))
    said = sorted({audit_page.said(r) for r in rows})
    if store_kind == "with transactions":
        assert said == ["Put on hold: a meaning", "Took off hold: a meaning"]
    else:
        assert said == [
            "Put on hold: a meaning",
            "Put on hold: a meaning (started)",
            "Took off hold: a meaning",
            "Took off hold: a meaning (started)",
        ]


def test_a_draft_put_on_hold_before_this_change_is_listed_until_its_table_is_back(g) -> None:
    """What the code before did: a statement on the item table, and no audit row. Nothing is written after
    the fact to make it look recorded. The recorded move back brings the row and the log together."""
    row = proposed_meaning(g.store)
    g.store.update(T, {"status": "paused"}, {"meaning_id": row["meaning_id"], "version": 1})
    assert _behind_the_log(g) == [f"column_meaning:{row['meaning_id']}:v1"]

    before = len(g.store.select("gaia_audit_log"))
    items.follow_scope(g.store, NOWHERE)  # its table is still outside: nothing to move
    assert len(g.store.select("gaia_audit_log")) == before
    assert _behind_the_log(g) == [f"column_meaning:{row['meaning_id']}:v1"]

    items.follow_scope(g.store, {TABLE})
    assert _rows(g, row["meaning_id"]) == [(1, "proposed", True)]
    assert _log(g, row["meaning_id"])[-1][:2] == ("status:proposed", DISCOVER)
    assert not _behind_the_log(g)
    _clean(g)


def test_more_drafts_on_hold_than_the_list_is_long_hide_nothing(g) -> None:
    """The list of versions changed behind the log stops at ``MAX_ITEM_CHANGES``. Drafts on hold used to fill it."""
    drafts = [proposed_meaning(g.store, col=f"C{i}") for i in range(audit_chain.MAX_ITEM_CHANGES + 5)]
    items.follow_scope(g.store, NOWHERE)
    assert {r["status"] for r in g.store.select(T)} == {"paused"}
    assert not _behind_the_log(g)

    # an approval with no audit row: a statement on the table
    one = drafts[-1]["meaning_id"]
    g.store.update(T, {"status": "approved"}, {"meaning_id": one, "version": 1})
    assert _behind_the_log(g) == [f"column_meaning:{one}:v1"]


def test_when_the_list_is_cut_what_is_in_force_is_on_it_first(g, monkeypatch) -> None:
    """Whoever can write an item table could fill the list with small differences on drafts. An approval made
    behind the log comes first, then a version in force that was rewritten, then the drafts."""

    def subject(row: dict[str, Any]) -> str:
        return f"column_meaning:{row['meaning_id']}:v1"

    small = [proposed_meaning(g.store, col=f"C{i}") for i in range(4)]
    for row in small:
        g.store.update(T, {"business_name": "Something else"}, {"meaning_id": row["meaning_id"]})
    rewritten = _approve(g.store, proposed_meaning(g.store, col="CITY"))  # approved in the app
    g.store.update(T, {"business_name": "Something else"}, {"meaning_id": rewritten["meaning_id"]})
    approved = proposed_meaning(g.store, col="ZIP")  # approved by a statement on the table
    g.store.update(T, {"status": "approved"}, {"meaning_id": approved["meaning_id"]})

    found = audit_chain.item_changes(g.store, now=_later())  # all of them, in the order they were found
    assert [f.subject for f in found] == [*map(subject, small), subject(rewritten), subject(approved)]

    monkeypatch.setattr(audit_chain, "MAX_ITEM_CHANGES", 3)
    found = audit_chain.item_changes(g.store, now=_later())
    assert [f.subject for f in found] == [subject(approved), subject(rewritten), subject(small[0]), "more"]
    assert found[-1].detail == "3 more item versions differ from the audit log and aren't listed."

    monkeypatch.setattr(audit_chain, "MAX_ITEM_CHANGES", 1)
    found = audit_chain.item_changes(g.store, now=_later())
    assert [f.subject for f in found] == [subject(approved), "more"]
    assert found[-1].detail == (
        "5 more item versions differ from the audit log and aren't listed. "
        "1 of them is approved or published in their table."
    )


def test_without_transactions_each_draft_has_its_attempt_and_its_done_row(g) -> None:
    store = NoTx(g.store)
    first = proposed_meaning(store, col="ZIP")
    asked = _ask_owner(store, proposed_meaning(store, col="CITY"))
    second = _change(store, proposed_meaning(store, col="STATE"), business_name="State")  # at version 2

    items.follow_scope(store, NOWHERE)
    assert _rows(g, first["meaning_id"]) == [(1, "paused", True)]
    assert _rows(g, asked["meaning_id"]) == [(1, "paused_owner", True)]
    assert _rows(g, second["meaning_id"]) == [(1, "proposed", False), (2, "paused", True)]
    for row, action in ((first, "status:paused"), (asked, "status:paused_owner"), (second, "status:paused")):
        assert _log(g, row["meaning_id"])[-2:] == [(action, DISCOVER, "attempt"), (action, DISCOVER, "done")]
    assert _check(g) == ([], []) and not _behind_the_log(g)
    _clean(g)

    items.follow_scope(store, {TABLE})
    assert _rows(g, second["meaning_id"]) == [(1, "proposed", False), (2, "proposed", True)]
    assert _log(g, second["meaning_id"])[-1] == ("status:proposed", DISCOVER, "done")
    assert _check(g) == ([], []) and not _behind_the_log(g)
    _clean(g)


class _DecidedMeanwhile:
    """A store on which somebody approves one draft between Gaia reading the drafts and moving them."""

    def __init__(self, inner: Any, mid: str) -> None:
        self._inner, self._mid, self._done = inner, mid, False

    def __getattr__(self, name: str) -> Any:
        got = getattr(self._inner, name)  # with or without ``transaction``, as the store inside
        if name != "select":
            return got

        def select(table: str, *a: Any, **kw: Any) -> Any:
            rows = got(table, *a, **kw)
            if table == T and not self._done:
                self._done = True
                mine = next(r for r in rows if r["meaning_id"] == self._mid)
                items.set_status(self._inner, "column_meaning", mine, Status.APPROVED, actor="eng@x")
            return rows  # as they were read: the approval isn't in them

        return select


@pytest.mark.parametrize("wrap", [lambda s: s, NoTx], ids=["with transactions", "without"])
def test_a_draft_decided_meanwhile_keeps_the_decision(g, wrap) -> None:
    store = wrap(g.store)
    decided = proposed_meaning(store, col="ZIP")
    others = [proposed_meaning(store, col=c) for c in ("CITY", "STATE")]

    items.follow_scope(_DecidedMeanwhile(store, decided["meaning_id"]), NOWHERE)
    assert _rows(g, decided["meaning_id"]) == [(1, "approved", True)]
    for row in others:
        assert _rows(g, row["meaning_id"]) == [(1, "paused", True)]
    said = _log(g, decided["meaning_id"])
    assert ("status:paused", DISCOVER, "done") not in said
    assert [x for x in said if x[0] == "status:approved"][-1][1] == "eng@x"
    assert _check(g) == ([], []) and not _behind_the_log(g)
    _clean(g)


def test_a_run_cut_off_while_it_puts_drafts_on_hold_is_settled(g) -> None:
    """The run stops answering after the statement that put them on hold: no ``done`` rows. The drafts show
    what became of the attempts (D-292), so nobody has to accept anything."""
    store = NoTx(g.store)
    drafts = [proposed_meaning(store, col=c) for c in ("ZIP", "CITY", "STATE")]
    with pytest.raises(Limit):
        items.follow_scope(CutOff(g.store, 2), NOWHERE)  # the attempt rows, and the change
    for row in drafts:
        assert _rows(g, row["meaning_id"]) == [(1, "paused", True)]
        assert _log(g, row["meaning_id"])[-1] == ("status:paused", DISCOVER, "attempt")

    still_open, (said,) = _check(g)
    assert not still_open
    assert said.startswith(f"{DISCOVER} started status:paused on 3 column_meaning items between ")
    assert "They landed: each item holds what was written." in said
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert res.ok and [n.kind for n in res.notices] == ["change_settled"]


def test_a_new_version_over_a_draft_on_hold(g) -> None:
    """Somebody rewrites a draft that is on hold: the new version waits like any new draft, and is put on hold
    by the next look at the scope. The version it replaced keeps the status it had, as history."""
    row = proposed_meaning(g.store)
    items.follow_scope(g.store, NOWHERE)
    held = items.get_current(g.store, "column_meaning", row["meaning_id"])
    assert held["status"] == "paused"

    _change(g.store, held, business_name="ZIP code")
    assert _rows(g, row["meaning_id"]) == [(1, "paused", False), (2, "proposed", True)]
    items.follow_scope(g.store, NOWHERE)
    assert _rows(g, row["meaning_id"]) == [(1, "paused", False), (2, "paused", True)]
    items.follow_scope(g.store, {TABLE})
    assert _rows(g, row["meaning_id"]) == [(1, "paused", False), (2, "proposed", True)]
    assert not _behind_the_log(g) and not audit_chain.reconcile_items(g.store, now=_later())
    _clean(g)


@pytest.mark.parametrize(
    ("src", "dst", "ok"),
    [
        ("proposed", "paused", True),
        ("needs_owner", "paused_owner", True),
        ("paused", "proposed", True),
        ("paused_owner", "needs_owner", True),
        ("paused", "approved", False),
        ("paused", "rejected", False),
        ("paused", "needs_owner", False),
        ("paused_owner", "approved", False),
        ("paused_owner", "proposed", False),
        ("proposed", "paused_owner", False),
        ("needs_owner", "paused", False),
        ("approved", "paused", False),
        ("published", "paused", False),
    ],
)
def test_a_draft_on_hold_only_goes_back_to_where_it_waited(src: str, dst: str, ok: bool) -> None:
    if ok:
        check_transition(src, dst)
    else:
        with pytest.raises(InvalidTransition):
            check_transition(src, dst)


def test_the_status_rules_know_every_status() -> None:
    """A status without rules made every checked change of such an item a ``KeyError``."""
    assert set(TRANSITIONS) == set(Status)
    for src in Status:
        for dst in Status:
            with contextlib.suppress(InvalidTransition):  # refused in words, or allowed: never a KeyError
                check_transition(src, dst)


def test_a_decision_on_a_draft_on_hold_is_refused_in_words(g) -> None:
    row = proposed_meaning(g.store)
    items.follow_scope(g.store, NOWHERE)
    held = items.get_current(g.store, "column_meaning", row["meaning_id"])
    before = _log(g, row["meaning_id"])
    with pytest.raises(InvalidTransition, match="cannot move an item from paused to approved"):
        items.set_status(g.store, "column_meaning", held, Status.APPROVED, actor="eng@x")
    assert _rows(g, row["meaning_id"]) == [(1, "paused", True)] and _log(g, row["meaning_id"]) == before
