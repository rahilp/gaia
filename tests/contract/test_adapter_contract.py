"""Adapter conformance. Every StateStore / Publisher / ContextCollector implementation must pass these.

The Databricks Delta store runs here on local Spark with Delta Lake; the Unity Catalog parts that need a
workspace are covered with recorded responses in ``test_databricks_adapters.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from gaia.adapters.base import ById, ContextCollector, Engine, Publisher, StateStore
from gaia.domain import AssetRef, Scope
from gaia.migrations import apply_migrations, current_version


def _sqlite():
    from gaia.adapters.local.state import SQLiteStateStore

    return SQLiteStateStore()


def _delta():
    """The Databricks Delta store on local Spark with the Delta jars (``make jars``); a fresh schema each time."""
    import uuid

    from gaia.adapters.databricks import DeltaStateStore, SparkRunner
    from gaia.adapters.local.engine import delta_jars, get_spark

    if not delta_jars():
        pytest.skip("Delta jars not downloaded (make jars)")
    store = DeltaStateStore(SparkRunner(get_spark()), "spark_catalog", f"gaia_ct_{uuid.uuid4().hex[:8]}")
    store.ensure_schema()
    return store


STORES = [pytest.param(_sqlite, id="sqlite"), pytest.param(_delta, id="delta", marks=pytest.mark.spark)]


@pytest.fixture(params=STORES)
def fresh_store(request) -> StateStore:
    return request.param()


def test_store_protocol(fresh_store: StateStore) -> None:
    assert isinstance(fresh_store, StateStore)


def test_migrations_idempotent(fresh_store: StateStore) -> None:
    first = apply_migrations(fresh_store, "core")
    assert first and apply_migrations(fresh_store, "core") == []
    assert current_version(fresh_store, "core") == int(first[-1][:4])  # numbers may skip (D-141)


def test_crud_roundtrip(fresh_store: StateStore) -> None:
    apply_migrations(fresh_store, "core")
    now = datetime.now(UTC)
    fresh_store.insert(
        "gaia_runs",
        [
            {
                "run_id": "a",
                "module": "core",
                "job": "j",
                "status": "running",
                "started_at": now,
                "ended_at": None,
                "stats_json": None,
                "error": None,
            },
            {
                "run_id": "b",
                "module": "core",
                "job": "j",
                "status": "succeeded",
                "started_at": now,
                "ended_at": now,
                "stats_json": "{}",
                "error": None,
            },
        ],
    )
    assert len(fresh_store.select("gaia_runs", {"status": ["running", "succeeded"]})) == 2
    assert fresh_store.select("gaia_runs", {"ended_at": None})[0]["run_id"] == "a"
    assert fresh_store.update("gaia_runs", {"status": "failed"}, {"run_id": "a"}) == 1
    assert [r["run_id"] for r in fresh_store.select("gaia_runs", order_by="run_id DESC", limit=1)] == ["b"]
    each = ById("run_id", {"a": "it's one", "b": None})
    changed = fresh_store.update("gaia_runs", {"error": each, "status": "x"}, {"run_id": ["a", "b"]})
    assert changed in (2, -1)
    rows = fresh_store.select("gaia_runs", order_by="run_id")
    assert [(r["error"], r["status"]) for r in rows] == [("it's one", "x"), (None, "x")]
    assert fresh_store.delete("gaia_runs", {"run_id": "b"}) == 1
    assert fresh_store.select("gaia_runs", {"run_id": []}) == []


def test_a_row_may_leave_out_what_the_first_one_has_no_value_for(fresh_store: StateStore) -> None:
    """The columns came from the first row, so what only a later row had was dropped without a word."""
    apply_migrations(fresh_store, "core")
    base = {"module": "core", "job": "j", "status": "failed", "started_at": datetime.now(UTC)}
    fresh_store.insert("gaia_runs", [{"run_id": "a", **base}, {"run_id": "b", **base, "error": "why"}])
    got = fresh_store.select("gaia_runs", order_by="run_id")
    assert [(r["run_id"], r["error"]) for r in got] == [("a", None), ("b", "why")]


def test_a_row_goes_in_once(fresh_store: StateStore) -> None:
    """One version of an item is one row (D-242): the second writer is told that theirs didn't go in."""
    apply_migrations(fresh_store, "core")
    now = datetime.now(UTC)
    row = {"meaning_id": "m1", "version": 1, "asset_id": "c.s.t", "column_name": "ZIP", "confidence": 0.95,
           "proposed_at": now, "is_current": True, "unit": None, "business_name": "Postal code"}  # fmt: skip
    key = ("meaning_id", "version")
    assert fresh_store.insert_if_absent("gaia_column_meanings", dict(row), key) is True
    assert fresh_store.insert_if_absent("gaia_column_meanings", {**row, "business_name": "ZIP"}, key) is False
    assert fresh_store.insert_if_absent("gaia_column_meanings", {**row, "version": 2}, key) is True
    assert fresh_store.insert_if_absent("gaia_column_meanings", {**row, "meaning_id": "m2"}, key) is True
    got = fresh_store.select("gaia_column_meanings", order_by="meaning_id, version")
    assert [(r["meaning_id"], int(r["version"]), r["business_name"], r["unit"]) for r in got] == [
        ("m1", 1, "Postal code", None),
        ("m1", 2, "Postal code", None),
        ("m2", 1, "Postal code", None),
    ]
    with pytest.raises(ValueError, match="key column"):
        fresh_store.insert_if_absent("gaia_column_meanings", {**row, "meaning_id": None}, key)
    many = [{**row, "meaning_id": m} for m in ("m1", "m8", "m9")]
    assert fresh_store.insert_absent("gaia_column_meanings", many, key)[1:] == [True, True]
    assert fresh_store.insert_absent(
        "gaia_column_meanings", [{**m, "business_name": "ZIP"} for m in many], key
    ) == [
        False,
        False,
        False,
    ]
    got = fresh_store.select("gaia_column_meanings", {"meaning_id": ["m1", "m8", "m9"], "version": 1})
    assert len(got) == 3


def _at_once(stores: list[Any], rows: list[dict[str, Any]]) -> list[Any]:
    """Each store saves its row in the same moment. What each was told, or the error it got."""
    import threading

    start, told = threading.Barrier(len(stores)), [None] * len(stores)

    def save(n: int) -> None:
        start.wait()
        try:
            told[n] = stores[n].insert_if_absent("t_once", rows[n], ("id", "version"))
        except Exception as e:  # shown by the assert that reads ``told``
            told[n] = e

    threads = [threading.Thread(target=save, args=(n,)) for n in range(len(stores))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return told


@pytest.mark.spark
def test_two_writers_at_the_same_moment_leave_one_row_on_delta() -> None:
    """What went wrong on the test workspace on Dec 24: two jobs each inserted version 1 of one rule, and a
    plain INSERT lets both in. Of two statements that look and insert, Delta refuses the one that commits
    second; it is run again, finds the other's row and inserts nothing. Two different rows both go in."""
    from gaia.adapters.databricks import DeltaStateStore, SparkRunner
    from gaia.adapters.local.engine import get_spark

    one = _delta()
    two = DeltaStateStore(
        SparkRunner(get_spark()), one.catalog, one.schema
    )  # another job: its own session lock
    one.runner.execute(
        f"CREATE TABLE {one.qualified('t_once')} (id STRING, version INT, body STRING) USING delta"
    )
    plain = _plain_inserts(one, two)
    assert plain == 2, "a plain INSERT is expected to let both in: that is what this guards against"
    for n in range(4):
        same = [{"id": f"same{n}", "version": 1, "body": who} for who in ("a", "b")]
        told = _at_once([one, two], same)
        rows = one.select("t_once", {"id": f"same{n}"})
        assert sorted(told, key=str) == [False, True], told
        assert [r["body"] for r in rows] == [same[told.index(True)]["body"]]
        told = _at_once([one, two], [{"id": f"{who}{n}", "version": 1, "body": who} for who in ("a", "b")])
        assert told == [True, True], told
    assert len(one.select("t_once")) == 2 + 4 * 3


def _plain_inserts(one: Any, two: Any) -> int:
    import threading

    start = threading.Barrier(2)

    def save(store: Any) -> None:
        start.wait()
        store.insert("t_once", [{"id": "plain", "version": 1, "body": "x"}])

    threads = [threading.Thread(target=save, args=(s,)) for s in (one, two)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return len(one.select("t_once", {"id": "plain"}))


@pytest.mark.spark
def test_audit_log_is_append_only_on_delta() -> None:
    """D-102: Delta refuses changes to the audit log through GAIA's own store."""
    from gaia.services import items

    store = _delta()
    apply_migrations(store, "core")
    items.audit(store, actor="a", actor_type="user", entity_type="t", entity_id="1", action="x")
    with pytest.raises(Exception, match=r"(?i)append"):
        store.update("gaia_audit_log", {"action": "y"}, {"entity_id": "1"})
    with pytest.raises(Exception, match=r"(?i)append"):
        store.delete("gaia_audit_log", {"entity_id": "1"})
    props = {
        r["key"]: r["value"]
        for r in store.runner.query(f"SHOW TBLPROPERTIES {store.qualified('gaia_audit_log')}")
    }
    assert props["delta.appendOnly"] == "true"
    assert props["delta.logRetentionDuration"] == "interval 2190 days"
    row = store.select("gaia_audit_log")[0]
    from gaia.domain.evidence import row_hash

    assert row["row_hash"] == row_hash("gaia_audit_log", row)  # the hash survives a Delta read


def test_booleans_roundtrip(fresh_store: StateStore) -> None:
    apply_migrations(fresh_store, "core")
    fresh_store.insert("gaia_assets", [{"asset_id": "c.s.t", "in_scope": True}])
    assert bool(fresh_store.select("gaia_assets", {"in_scope": True})[0]["in_scope"]) is True


def test_rejects_injection_in_identifiers(fresh_store: StateStore) -> None:
    apply_migrations(fresh_store, "core")
    with pytest.raises(ValueError):
        fresh_store.select("gaia_runs; DROP TABLE gaia_runs")
    with pytest.raises(ValueError):
        fresh_store.select("gaia_runs", order_by="run_id; DROP TABLE x")


def test_select_window(fresh_store: StateStore) -> None:
    """``since <= t < until`` on instants, whatever offset the bound carries (D-145)."""
    from datetime import timedelta, timezone

    apply_migrations(fresh_store, "core")
    t0 = datetime(2026, 3, 1, 12, 0, 0, 500000, tzinfo=UTC)
    fresh_store.insert(
        "gaia_runs",
        [
            {
                "run_id": str(i),
                "module": "core",
                "job": "j",
                "status": "ok",
                "started_at": t0 + timedelta(hours=i),
            }
            for i in range(4)
        ],
    )
    win = fresh_store.select_window  # type: ignore[attr-defined]
    got = win(
        "gaia_runs", None, column="started_at", since=t0 + timedelta(hours=1), until=t0 + timedelta(hours=3)
    )
    assert sorted(r["run_id"] for r in got) == ["1", "2"]
    plus2 = timezone(timedelta(hours=2))
    got = win(
        "gaia_runs",
        {"module": "core"},
        column="started_at",
        since=(t0 + timedelta(hours=2)).astimezone(plus2),
    )
    assert sorted(r["run_id"] for r in got) == ["2", "3"]
    got = win("gaia_runs", None, column="started_at", order_by="started_at DESC", limit=2, offset=1)
    assert [r["run_id"] for r in got] == ["2", "1"]
    fresh_store.insert(
        "gaia_runs",
        [{"run_id": "late", "module": "core", "job": "k", "status": "ok", "started_at": t0}],
    )
    got = win("gaia_runs", None, column="started_at", newest_per=("module", "job"))
    assert sorted(r["run_id"] for r in got) == ["3", "late"]  # the latest of each job
    assert all(not k.startswith("_") for r in got for k in r)
    with pytest.raises(ValueError):
        win("gaia_runs", None, column="started_at; DROP TABLE x")


# --- platform adapters ------------------------------------------------------------------------------
def test_local_platform_adapters(gaia_local) -> None:
    g = gaia_local
    assert isinstance(g.collector, ContextCollector)
    assert isinstance(g.publisher, Publisher)
    assert isinstance(g.engine, Engine)
    assets = g.collector.list_assets(Scope(include=["gaia_demo.erp.*"]))
    assert [a.asset_id for a in assets] == ["gaia_demo.erp.cust", "gaia_demo.erp.loc"]
    loc = AssetRef.parse("gaia_demo.erp.loc")
    schema = g.collector.describe(loc)
    assert schema.column("LOC_NM").comment == "Store name"
    assert schema.owner == "ops-stewards@crunchyfit.example"
    g.publisher.set_column_comment(loc, "LOC_NM", "Location Name: x")
    assert g.publisher.get_column_comment(loc, "LOC_NM") == "Location Name: x"
    assert g.publisher.last_changed_by(loc, "LOC_NM") == "gaia-local-sp"
    lin = g.collector.lineage(loc)
    assert lin.upstream_tables == ["gaia_demo.raw.erp_store_extract"]
    assert len(g.collector.query_history(loc, 90)) > 0
    assert g.engine.sql(f"SELECT COUNT(*) AS n FROM {g.engine.table_name(loc)}")[0]["n"] == 25
