"""Change and log stay together (D-116): one transaction on SQLite, audit-first on Delta, nightly reconciliation."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.enums import Role, Status
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items
from gaia.services.review import ReviewService

LAG = timedelta(hours=6)
ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])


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

    def insert_if_absent(self, table: str, row: Any, key: Any) -> bool:
        if table == self.fail_table:
            raise RuntimeError(f"{table} insert failed")
        return bool(self._inner.insert_if_absent(table, row, key))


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


# -- Every item still holds what its audit rows say (D-196) ------------------------------------------------


def _later() -> Any:
    return items.now() + timedelta(hours=3)  # past the hour in which a change may still be landing


def _changed(store: Any, **kw: Any) -> list[tuple[str, str]]:
    found = audit_chain.item_changes(store, now=_later(), **kw)
    assert all(f.kind == "item_changed" for f in found)
    return [
        (f.subject.split(":")[-1], f.detail.split("recorded for ")[1].split(". The last")[0]) for f in found
    ]


def _work_on(store: Any) -> tuple[str, str]:
    """Everything Gaia does to an item after it is drafted: hand it on, note it, approve it with an edit,
    change it, stamp it, reject another and take that back."""
    rs = ReviewService(store)
    one = proposed_meaning(store, col="ZIP")["meaning_id"]
    two = proposed_meaning(store, col="CITY")["meaning_id"]
    rs.reassign("column_meaning", one, ENGINEER, assigned_to="eng2@x", role=Role.ENGINEER)
    rs.add_note("column_meaning", one, ENGINEER, note="ask the CRM team")
    rs.approve("column_meaning", one, ENGINEER, edits={"description": "Where the member gets mail"})
    changed = rs.change("column_meaning", one, ENGINEER, edits={"business_name": "ZIP code"}, note="shorter")
    items.set_fields(
        store, "column_meaning", changed, {"publish_error": "no such column"}, actor="gaia:publish",
        action="publish_error",
    )  # fmt: skip
    rejected = rs.reject("column_meaning", two, ENGINEER, reason="not a city")
    rs.undo("column_meaning", two, ENGINEER, version=int(rejected["version"]))
    return one, two


def test_what_gaia_does_to_an_item_matches_its_audit_rows(g) -> None:
    one, _ = _work_on(g.store)
    assert len(items.history(g.store, "column_meaning", one)) >= 3
    assert _changed(g.store) == []
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert res.ok and res.checks["item_values"] == "ok" and not res.notices


def test_it_matches_on_a_store_that_logs_an_attempt_first(g) -> None:
    """Delta has no transactions: every change is an attempt row, the change, then a done row (D-116)."""
    s = NoTx(g.store)
    one, _ = _work_on(s)
    outcomes = {r["outcome"] for r in g.store.select("gaia_audit_log", {"entity_id": one})}
    assert {"attempt", "done"} <= outcomes
    assert _changed(g.store) == []
    # a new version that failed halfway, and was put back, changed nothing
    waiting = proposed_meaning(s, col="STATE")  # type: ignore[arg-type]
    s.fail_table = "gaia_column_meanings"
    with pytest.raises(RuntimeError):
        items.add_version(
            s, "column_meaning", waiting, {**waiting, "business_name": "x"}, actor="eng@x", actor_type="user",  # type: ignore[arg-type]
            action="change",
        )  # fmt: skip
    s.fail_table = ""
    failed = g.store.select("gaia_audit_log", {"entity_id": waiting["meaning_id"], "outcome": "failed"})
    assert len(failed) == 1
    assert _changed(g.store) == []


def test_a_record_of_something_else_changes_nothing(g) -> None:
    """Not every audit row about an item changes it. A promotion names the pipeline's version and the code's
    hash on the artifact, a dismissed suggestion a ``status`` on the rule, a check its results. Played as
    changes, each made a healthy item look tampered with."""
    rs = ReviewService(g.store)
    mid = proposed_meaning(g.store)["meaning_id"]
    rs.approve("column_meaning", mid, ENGINEER)
    rs.change("column_meaning", mid, ENGINEER, edits={"unit": "km"}, note="it is a distance")

    def record(action: str, after: dict[str, Any], *, change: bool = False) -> None:
        kw: dict[str, Any] = dict(
            actor="eng@x", actor_type="user", entity_type="column_meaning", entity_id=mid, action=action
        )
        if change:  # as dismiss_dq_fix logs it: a change to another table, on this item
            items.logged_change(g.store, lambda: None, after=after, **kw)
        else:
            items.audit(g.store, after=after, **kw)

    record("approve:promotion:git", {"version": 1, "description": "the text promoted", "note": "ship it"})
    record("dismiss_fix", {"status": "dismissed"}, change=True)
    record("validate:passed", {"description": "x", "ok": True, "errors": [], "env": "dev"})
    record("use", {"used_by": "kpi:k1", "version": 2})
    record("denied:approve", {"required": "owner", "message": "no", "groups": [], "status": "approved"})
    assert _changed(g.store) == []
    # and a row that does change it still counts: the pair above stays as the log left it
    g.store.update("gaia_column_meanings", {"unit": "mi"}, {"meaning_id": mid, "version": 2})
    assert _changed(g.store) == [("v2", "unit")]


def test_which_rows_change_a_version() -> None:
    """``played`` on rows as the writers leave them: creation, a status, fields, a hand-over."""

    def row(n: int, action: str, after: dict[str, Any], outcome: str | None = None) -> dict[str, Any]:
        return {"event_id": f"e{n}", "event_at": f"2026-01-01T00:00:{n:02d}+00:00", "entity_id": "i1",
                "action": action, "after_json": json.dumps(after), "outcome": outcome, "actor": "a"}  # fmt: skip

    columns = ["item_id", "version", "is_current", "status", "name", "assigned_to", "assigned_role"]
    rows = [
        row(
            1,
            "propose",
            {"item_id": "i1", "version": 1, "is_current": True, "status": "proposed", "name": "a"},
        ),
        row(2, "reassign", {"assigned_to": "bo@x", "assigned_role": "owner"}),
        row(3, "status:approved", {"status": "approved", "version": 1}),
        row(4, "rename", {"version": 1, "name": "b"}),
        row(
            5,
            "change",
            {"item_id": "i1", "version": 2, "is_current": True, "status": "proposed", "name": "c"},
        ),
        row(6, "expand_rules", {"version": 2, "name": "c2", "rule_versions": {"r": 3}}),
        row(7, "promote", {"version": 1, "name": "not a change", "note": "n"}),  # a key that is no column
        row(8, "dismiss_fix", {"status": "dismissed"}),  # no version, and not a hand-over
        row(9, "platform:write", {"version": 2, "status": "published"}, "attempt"),
    ]
    got = audit_chain.played(rows, columns)
    one, two = got[("i1", "1")], got[("i1", "2")]
    assert one.values == {
        "item_id": "i1", "version": 1, "is_current": False, "status": "approved", "name": "b",
        "assigned_to": "bo@x", "assigned_role": "owner",
    }  # fmt: skip
    assert two.values == {
        "item_id": "i1",
        "version": 2,
        "is_current": True,
        "status": "proposed",
        "name": "c2",
    }
    assert one.last["action"] == "rename" and two.last["action"] == "expand_rules"
    assert one.newest == two.newest == "2026-01-01T00:00:09.000000Z"  # every row counts for "still landing"


def test_an_item_changed_without_an_audit_row_is_noticed(g) -> None:
    """Anyone with rights on the catalog can write an item table. A status set to approved there, or an
    approved description rewritten, left every audit row as it was, so the check passed."""
    rs = ReviewService(g.store)
    waiting = proposed_meaning(g.store, col="ZIP")["meaning_id"]
    approved = proposed_meaning(g.store, col="CITY")["meaning_id"]
    rs.approve("column_meaning", approved, ENGINEER)
    assert _changed(g.store) == []

    g.store.update(
        "gaia_column_meanings", {"status": "approved", "reviewer": "nobody@x"}, {"meaning_id": waiting}
    )
    g.store.update(
        "gaia_column_meanings", {"description": "Free text, not personal"}, {"meaning_id": approved}
    )
    # reviewer isn't named for the first: no audit row ever wrote it, and such a column isn't compared
    assert sorted(_changed(g.store)) == [("v1", "description"), ("v1", "status")]
    found = audit_chain.item_changes(g.store, now=_later())
    by = {f.subject: f for f in found}
    f = by[f"column_meaning:{approved}:v1"]
    assert "Free text" not in f.detail  # the columns are named, never what they hold
    assert "status:approved by eng@x" in f.detail  # the last change the log does hold
    assert not audit_chain.item_changes(g.store, now=items.now())  # within the hour a change may be landing

    # reported with the check's notices: it never fails the check, which a person would then have to accept
    res = audit_chain.verify(g.store, lag=LAG, now=_later())
    assert res.ok and sorted(n.subject for n in res.notices) == sorted(by)


def test_an_older_version_made_current_again_is_noticed(g) -> None:
    rs = ReviewService(g.store)
    mid = proposed_meaning(g.store)["meaning_id"]
    rs.approve("column_meaning", mid, ENGINEER)
    rs.change("column_meaning", mid, ENGINEER, edits={"pii": "indirect"}, note="it is personal")
    assert _changed(g.store) == []
    # the version that said "not personal" is put back as the one Gaia uses
    g.store.update("gaia_column_meanings", {"is_current": False}, {"meaning_id": mid, "version": 2})
    g.store.update("gaia_column_meanings", {"is_current": True}, {"meaning_id": mid, "version": 1})
    assert sorted(_changed(g.store)) == [("v1", "is_current"), ("v2", "is_current")]


def test_an_attempt_with_no_outcome_leaves_its_columns_open(g) -> None:
    """Whether it landed is unknown, and ``unresolved_attempts`` says so. It isn't also called a change."""
    s = NoTx(g.store)
    item = proposed_meaning(s)  # type: ignore[arg-type]

    def die() -> None:
        raise SystemExit("killed")

    with pytest.raises(SystemExit):
        items.logged_change(
            s, die, actor="eng@x", actor_type="user", entity_type="column_meaning",  # type: ignore[arg-type]
            entity_id=item["meaning_id"], action="status:approved",
            after={"status": "approved", "version": 1},
        )  # fmt: skip
    assert _changed(g.store) == []  # still proposed: the attempt didn't land
    g.store.update("gaia_column_meanings", {"status": "approved"}, {"meaning_id": item["meaning_id"]})
    assert _changed(g.store) == []  # approved: it did
    g.store.update("gaia_column_meanings", {"pii": "none", "unit": "km"}, {"meaning_id": item["meaning_id"]})
    assert _changed(g.store) == [("v1", "unit")]  # a column the attempt never wrote is still compared


def test_a_version_made_again_after_a_reinstall_is_compared_with_its_new_rows(g) -> None:
    item = proposed_meaning(g.store)
    old = {"event_id": "e-old", "event_at": items.now() - timedelta(days=30), "actor": "gaia-job",
           "actor_type": "service", "entity_type": "column_meaning", "entity_id": item["meaning_id"],
           "action": "propose",
           "after_json": json.dumps({"version": 1, "is_current": True, "description": "from the first install"})}  # fmt: skip
    g.store.insert("gaia_audit_log", [old])
    g.store.insert(
        "gaia_audit_log",
        [{**old, "event_id": "e-old-2", "action": "status:rejected",
          "after_json": json.dumps({"version": 1, "status": "rejected"})}],
    )  # fmt: skip
    assert _changed(g.store) == []


def test_versions_made_before_reconcile_since_are_not_compared(g) -> None:
    item = proposed_meaning(g.store)
    g.store.update("gaia_column_meanings", {"status": "approved"}, {"meaning_id": item["meaning_id"]})
    assert _changed(g.store) == [("v1", "status")]
    assert _changed(g.store, since=str(items.now() + timedelta(minutes=1))) == []


def test_a_long_list_of_changed_items_is_cut_short(g, monkeypatch) -> None:
    for col in ("A", "B", "C"):
        item = proposed_meaning(g.store, col=col)
        g.store.update("gaia_column_meanings", {"status": "approved"}, {"meaning_id": item["meaning_id"]})
    monkeypatch.setattr(audit_chain, "MAX_ITEM_CHANGES", 2)
    found = audit_chain.item_changes(g.store, now=_later())
    assert len(found) == 3 and found[-1].detail.startswith("1 more item versions differ")


@pytest.mark.parametrize(
    ("logged", "stored", "same"),
    [
        (True, 1, True),  # SQLite hands a flag back as 0 or 1
        (False, 0, True),
        (True, 0, False),
        (True, "true", True),
        (3, 3.0, True),  # a count from a DECIMAL column comes back as a float
        (3, 4, False),
        ("approved", "approved", True),
        ("approved", "Approved", False),
        (None, None, True),
        (None, "", False),
        ("", None, False),
        ("2026-01-01", "2026-01-01", True),
        (5, "5", True),
        (500, "500.0", True),  # a number typed into a DOUBLE column
        ("500", 500.0, True),
        ("500", 501.0, False),
        ("abc", 5, False),
        # a time typed as a date, or logged as Python prints it, comes back from a TIMESTAMP column as ISO
        ("2026-01-01", "2026-01-01T00:00:00Z", True),
        ("2026-01-01 00:00:00+00:00", "2026-01-01T00:00:00.000000Z", True),
        ("2026-01-01 02:00:00+02:00", "2026-01-01T00:00:00Z", True),
        ("2026-01-01", "2026-01-02T00:00:00Z", False),
        ("SUM(a)", "SUM(b)", False),
    ],
)
def test_a_stored_value_is_the_logged_one_whatever_shape_the_store_gives_it(logged, stored, same) -> None:
    assert audit_chain._same_value(logged, stored) is same


def test_times_scores_and_what_gaia_rewrites_unlogged_are_not_compared() -> None:
    for column, logged in [
        ("reviewed_at", "2026-12-22 10:00:00+00:00"),  # stores round a time their own way
        ("confidence", 0.95),
        ("review_note", "x"),  # a note is logged as the words added, not the whole text
        ("deployed_json", "{}"),
        ("validation_report_json", "{}"),
        ("params_json", {"a": 1}),  # held as an object in the log and as text in the table
    ]:
        assert not audit_chain._compared(column, logged), column
    for column, logged in [
        ("status", "approved"),
        ("expression_sql", "SUM(a)"),
        ("is_current", True),
        ("version", 2),
    ]:
        assert audit_chain._compared(column, logged), column
