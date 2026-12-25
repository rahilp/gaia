"""Adapter conformance. Every StateStore / Publisher / ContextCollector implementation must pass these.

The Databricks Delta store runs here on local Spark with Delta Lake; the Unity Catalog parts that need a
workspace are covered with recorded responses in ``test_databricks_adapters.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime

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
