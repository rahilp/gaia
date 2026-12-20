"""Change and log stay together (D-116): one transaction on SQLite, audit-first on Delta, nightly reconciliation."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.enums import Status
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items

LAG = timedelta(hours=6)
ADMIN = Actor(name="gaia-admin@insightglobal.example")


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _fail_audit_inserts(store: Any, monkeypatch: Any) -> None:
    real = store.insert

    def insert(table: str, rows: Any) -> None:
        if table == "gaia_audit_log":
            raise RuntimeError("audit write failed")
        real(table, rows)

    monkeypatch.setattr(store, "insert", insert)


def test_sqlite_change_and_audit_are_atomic(g, monkeypatch) -> None:
    item = proposed_meaning(g.store)
    _fail_audit_inserts(g.store, monkeypatch)
    with pytest.raises(RuntimeError):
        items.set_status(g.store, "column_meaning", item, Status.APPROVED, actor="eng@x")
    with pytest.raises(RuntimeError):
        items.add_version(
            g.store, "column_meaning", item, {**item, "business_name": "x"}, actor="eng@x", actor_type="user",
            action="change",
        )  # fmt: skip
    rows = items.history(g.store, "column_meaning", item["meaning_id"])
    assert [(r["version"], r["status"], r["is_current"]) for r in rows] == [(1, "proposed", 1)]


class NoTx:
    """A store without transactions (as Delta), failing inserts into one table on demand."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.fail_table = ""

    def __getattr__(self, name: str) -> Any:
        if name == "transaction":
            raise AttributeError(name)
        return getattr(self._inner, name)

    def insert(self, table: str, rows: Any) -> None:
        if table == self.fail_table:
            raise RuntimeError(f"{table} insert failed")
        self._inner.insert(table, rows)


def test_audit_first_without_transactions(g) -> None:
    s = NoTx(g.store)
    item = proposed_meaning(s)  # type: ignore[arg-type]
    create, done = g.store.select("gaia_audit_log", {"entity_type": "column_meaning"}, order_by="event_at")
    assert create["outcome"] == "attempt" and done["outcome"] == "done"
    assert json.loads(done["after_json"]) == {"attempt": create["event_id"]}
    s.fail_table = "gaia_column_meanings"
    with pytest.raises(RuntimeError):
        items.add_version(
            s, "column_meaning", item, {**item, "business_name": "x"}, actor="eng@x", actor_type="user",  # type: ignore[arg-type]
            action="change",
        )  # fmt: skip
    rows = g.store.select("gaia_audit_log", {"entity_type": "column_meaning"}, order_by="event_at")
    assert [r["outcome"] for r in rows] == ["attempt", "done", "attempt", "failed"]
    assert json.loads(rows[3]["after_json"])["attempt"] == rows[2]["event_id"]
    cur = items.get_current(g.store, "column_meaning", item["meaning_id"])
    assert cur is not None and int(cur["version"]) == 1  # the previous version is current again
    later = items.now() + timedelta(hours=2)
    assert not audit_chain.reconcile_items(g.store, now=later)
    assert not audit_chain.unresolved_attempts(g.store, now=later)


def test_attempt_without_outcome_is_a_finding(g) -> None:
    """The process stopped between the attempt row and the change: whether it landed is unknown."""
    s = NoTx(g.store)
    item = proposed_meaning(s)  # type: ignore[arg-type]

    def die() -> None:
        raise SystemExit("killed")  # not an Exception: no failed row, like a killed process

    with pytest.raises(SystemExit):
        items.logged_change(
            s, die, actor="eng@x", actor_type="user", entity_type="column_meaning",  # type: ignore[arg-type]
            entity_id=item["meaning_id"], action="set_status", after={"status": "approved"},
        )  # fmt: skip
    assert not audit_chain.unresolved_attempts(g.store, now=items.now())  # within the grace period
    (f,) = audit_chain.unresolved_attempts(g.store, now=items.now() + timedelta(hours=2))
    assert f.kind == "change_unconfirmed" and "set_status" in f.detail


def test_reconcile_finds_item_without_audit_row(g) -> None:
    row = {"meaning_id": "m-x", "asset_id": "a.b.c", "column_name": "c", "status": "proposed", "version": 1,
           "is_current": True}  # fmt: skip
    g.store.insert("gaia_column_meanings", [row])
    res = audit_chain.verify(g.store, lag=LAG)
    (f,) = res.failures
    assert f.kind == "item_unaudited" and f.subject == "column_meaning:m-x:v1" and not res.ok
    audit_chain.acknowledge(g.store, f.finding_id, actor=ADMIN, reason="loaded by hand during migration")
    assert audit_chain.verify(g.store, lag=LAG).ok


def test_reconcile_finds_audit_row_without_item(g) -> None:
    items.audit(
        g.store, actor="eng@x", actor_type="user", entity_type="column_meaning", entity_id="m-gone",
        action="propose", after={"meaning_id": "m-gone", "version": 1, "is_current": True},
    )  # fmt: skip
    found = audit_chain.reconcile_items(g.store, now=items.now() + timedelta(hours=3))
    assert [f.kind for f in found] == ["audit_without_item"]
    assert not audit_chain.reconcile_items(g.store, now=items.now() + timedelta(minutes=30))  # still in grace


def test_reconcile_ignores_rows_before_module_install(g) -> None:
    old = items.now() - timedelta(days=3)
    row = {"event_id": "e-old", "event_at": old, "actor": "eng@x", "actor_type": "user",
           "entity_type": "column_meaning", "entity_id": "m-purged", "action": "propose",
           "after_json": json.dumps({"version": 1, "is_current": True})}  # fmt: skip
    g.store.insert("gaia_audit_log", [row])
    assert not audit_chain.reconcile_items(g.store, now=items.now())
    later = items.now() + timedelta(days=5)  # the same row after the install is a finding
    g.store.insert("gaia_audit_log", [{**row, "event_id": "e-new", "event_at": items.now()}])
    assert [f.subject for f in audit_chain.reconcile_items(g.store, now=later)] == [
        "column_meaning:m-purged:v1"
    ]
