"""Approving many items on a SQL warehouse: a few statements for a group, with the same record as one at a time
(D-227). On the test workspace each item took 4 to 6 seconds, so 154 rules took a quarter of an hour."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.domain import Actor
from gaia.services import items
from gaia.services.review import TOGETHER_AT_ONCE, ReviewService, approvable_together

ADMIN = Actor(name="admin@x")


class Warehouse:
    """The store without transactions, as Delta is, counting the statements sent to it."""

    def __init__(self, store: Any, broken: bool = False) -> None:
        self._store, self.broken, self.sent = store, broken, 0

    def __getattr__(self, name: str) -> Any:
        if name == "transaction":
            raise AttributeError(name)
        got = getattr(self._store, name)
        if name not in ("select", "insert", "update"):
            return got

        def call(*a: Any, **kw: Any) -> Any:
            self.sent += 1
            if self.broken and name == "update" and a[1].get("status") == "approved":
                raise RuntimeError("warehouse stopped")
            return got(*a, **kw)

        return call


def _meaning(store: Any, col: str, conf: float = 0.95) -> str:
    row = {
        "asset_id": "cat.crm.t", "column_name": col, "data_type": "string", "business_name": "Name",
        "description": "Desc", "pii": "none", "alternatives_json": "[]", "status": "proposed", "confidence": conf,
        "evidence_json": "[]", "proposed_by": "ai:fake", "proposed_at": items.now(), "assigned_role": "engineer",
    }  # fmt: skip
    new = items.add_version(store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose")
    return str(new["meaning_id"])


@pytest.fixture()
def admin(store: Any) -> Any:
    store.insert(
        "gaia_roles",
        [{"principal": "admin@x", "principal_type": "user", "role": "admin", "scope_pattern": "*",
          "created_by": "t", "created_at": items.now()}],
    )  # fmt: skip
    return store


def test_a_group_takes_a_few_statements_and_is_recorded_item_by_item(admin: Any) -> None:
    ids = [_meaning(admin, f"C{i}") for i in range(TOGETHER_AT_ONCE)] + [_meaning(admin, "LOW", 0.5)]
    wh, told = Warehouse(admin), []
    rv = ReviewService(wh, on_approved=lambda t, r: told.append(r["meaning_id"]))
    res = rv.bulk_approve("column_meaning", ids, ADMIN)
    assert res.approved == ids[:-1] and list(res.skipped) == ids[-1:] and told == ids[:-1]
    assert wh.sent < 20, "statements, for 26 items"
    for iid in ids[:-1]:
        row = items.get_current(admin, "column_meaning", iid)
        assert row and row["status"] == "approved" and row["reviewer"] == "admin@x" and row["reviewed_at"]
        log = admin.select("gaia_audit_log", {"entity_id": iid, "action": "status:approved"})
        assert sorted(r["outcome"] for r in log) == ["attempt", "done"]
        attempt = next(r for r in log if r["outcome"] == "attempt")
        done = next(r for r in log if r["outcome"] == "done")
        assert items.loads(done["after_json"])["attempt"] == attempt["event_id"] and attempt["row_hash"]


def test_a_group_that_fails_goes_back_and_says_so(admin: Any) -> None:
    ids = [_meaning(admin, f"F{i}") for i in range(3)]
    with pytest.raises(RuntimeError, match="warehouse stopped"):
        ReviewService(Warehouse(admin, broken=True)).bulk_approve("column_meaning", ids, ADMIN)
    for iid in ids:
        assert items.get_current(admin, "column_meaning", iid)["status"] == "proposed"
        log = admin.select("gaia_audit_log", {"entity_id": iid, "action": "status:approved"})
        assert sorted(r["outcome"] for r in log) == ["attempt", "failed"]


def test_a_rule_gaia_could_not_try_is_never_one_of_the_sure_ones() -> None:
    row = {"status": "proposed", "assigned_role": "engineer", "confidence": 0.95}
    broken = {**row, "evidence_json": '["model: x", "dry run: could not run (no such table)"]'}
    assert approvable_together("dq_rule", {**row, "evidence_json": '["model: x"]'}, 0.9)
    assert not approvable_together("dq_rule", broken, 0.9)


class Interrupted(Warehouse):
    """Someone rejects an item after Gaia wrote its attempt and before it changes the item."""

    def __init__(self, store: Any, item: str) -> None:
        super().__init__(store)
        self._item = item

    def __getattr__(self, name: str) -> Any:
        got = super().__getattr__(name)
        if name != "update":
            return got

        def call(table: str, values: Any, where: Any) -> Any:
            if values.get("status") == "approved" and self._item:
                item, self._item = self._item, ""
                self._store.update(table, {"status": "rejected", "reviewer": "other@x"}, {"meaning_id": item})
            return got(table, values, where)

        return call


def test_a_decision_made_in_between_is_never_written_over(admin: Any) -> None:
    ids = [_meaning(admin, f"R{i}") for i in range(3)]
    res = ReviewService(Interrupted(admin, ids[1])).bulk_approve("column_meaning", ids, ADMIN)
    assert res.approved == [ids[0], ids[2]] and "someone else" in res.skipped[ids[1]]
    row = items.get_current(admin, "column_meaning", ids[1])
    assert row["status"] == "rejected" and row["reviewer"] == "other@x"
    log = admin.select("gaia_audit_log", {"entity_id": ids[1], "action": "status:approved"})
    assert sorted(r["outcome"] for r in log) == ["attempt", "failed"]

    one = _meaning(admin, "ALONE")
    with pytest.raises(items.ChangedMeanwhile):
        ReviewService(Interrupted(admin, one)).approve("column_meaning", one, ADMIN)
    assert items.get_current(admin, "column_meaning", one)["status"] == "rejected"


def test_a_group_undone_keeps_nothing_of_the_try(admin: Any) -> None:
    iid = _meaning(admin, "UNDO")
    with pytest.raises(RuntimeError):
        ReviewService(Warehouse(admin, broken=True)).bulk_approve("column_meaning", [iid], ADMIN)
    row = items.get_current(admin, "column_meaning", iid)
    assert row["status"] == "proposed" and not row["reviewer"] and not row["review_note"]


def test_deciding_twice_from_two_windows_keeps_the_first(admin: Any) -> None:
    iid = _meaning(admin, "TWICE")
    first = ReviewService(Warehouse(admin))
    second = ReviewService(Warehouse(admin))
    stale = second.get("column_meaning", iid)
    first.approve("column_meaning", iid, ADMIN)
    with pytest.raises(items.ChangedMeanwhile):
        items.set_status(
            Warehouse(admin), "column_meaning", stale, items.Status.APPROVED, actor=ADMIN.name,
            extra={"reviewer": ADMIN.name, "reviewed_at": items.now()},
        )  # fmt: skip
    assert items.get_current(admin, "column_meaning", iid)["status"] == "approved"


def test_a_store_that_cannot_count_is_asked_again(admin: Any) -> None:
    class Mute(Interrupted):
        def __getattr__(self, name: str) -> Any:
            got = super().__getattr__(name)
            return (lambda *a: (got(*a), -1)[1]) if name == "update" else got

    iid = _meaning(admin, "MUTE")
    with pytest.raises(items.ChangedMeanwhile):
        ReviewService(Mute(admin, iid)).approve("column_meaning", iid, ADMIN)
    assert items.get_current(admin, "column_meaning", iid)["status"] == "rejected"
    ok = _meaning(admin, "MUTE2")
    ReviewService(Mute(admin, "")).approve("column_meaning", ok, ADMIN)
    assert items.get_current(admin, "column_meaning", ok)["status"] == "approved"
