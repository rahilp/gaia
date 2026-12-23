"""Context on every audit row (D-111), and old rows still verifying after migration core/0009."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia

from gaia.domain import Actor, evidence
from gaia.domain import audit_context as ac
from gaia.jobs.core import entry, job_setup
from gaia.services import audit_chain, items

LAG = timedelta(hours=6)


def _store_up_to(monkeypatch: Any, last: int) -> Any:
    """A SQLite store with core migrations 0001..``last`` only."""
    from gaia import migrations
    from gaia.adapters.local.state import SQLiteStateStore

    real = migrations.list_migrations
    monkeypatch.setattr(
        migrations, "list_migrations", lambda d, m: [x for x in real(d, m) if m != "core" or x.number <= last]
    )
    s = SQLiteStateStore()
    migrations.apply_migrations(s, "core")
    monkeypatch.setattr(migrations, "list_migrations", real)
    return s


def test_bind_nests_and_resets() -> None:
    assert ac.current().channel == "system"
    with ac.bind(channel="app", request_id="r1") as outer:
        assert ac.current() is outer
        with ac.bind(reason="why"):
            assert ac.current().reason == "why" and ac.current().request_id == "r1"
        assert ac.current().reason is None
    assert ac.current().channel == "system"

    @entry
    def job(_argv: list[str] | None = None) -> str:
        ac.update(channel="job", correlation_id="c")
        return ac.current().channel

    assert job() == "job"
    assert ac.current().channel == "system" and ac.current().correlation_id is None


def test_app_action_row_has_context(store) -> None:
    from gaia.ui.model import AppModel

    g = gaia(store)
    job_setup(g, "core")
    m = AppModel(g, Actor(name="eng@x", groups=[ENGINEER_GROUP]), session_id="s-1")
    m.start_job("gaia-core-discover")
    (row,) = store.select("gaia_audit_log", {"action": "start"})
    assert row["channel"] == "app" and row["auth_method"] == ac.AUTH_LOCAL
    assert row["request_id"] and row["request_id"] == row["correlation_id"]
    assert row["roles_json"] == '["engineer"]' and row["session_id"] == "s-1"
    assert row["row_hash"] == evidence.row_hash("gaia_audit_log", row)


def test_roles_only_for_signed_in_actor(store) -> None:
    with ac.bind(channel="app", principal="a@x", roles=["admin"]):
        items.audit(
            store, actor="gaia:publisher", actor_type="service", entity_type="t", entity_id="1", action="x"
        )
        items.audit(store, actor="A@x", actor_type="user", entity_type="t", entity_id="2", action="x")
    rows = {r["entity_id"]: r for r in store.select("gaia_audit_log")}
    assert rows["1"]["roles_json"] is None and rows["2"]["roles_json"] == '["admin"]'


def test_cli_rows_have_context(store, monkeypatch) -> None:
    import conftest
    from gaia import cli

    g = gaia(store)
    job_setup(g, "core")
    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: g)
    base = ["--config", str(conftest.DEMO_CONFIG), "--state", ":memory:"]
    assert cli.main([*base, "drift"]) == 0
    run = store.select("gaia_runs", {"job": "gaia-core-drift"})[0]
    assert run["channel"] == "cli" and run["requested_by"] == "gaia-local-sp"
    ev = store.select("gaia_run_events", {"run_id": run["run_id"]})
    assert {e["channel"] for e in ev} == {"cli"} and {e["auth_method"] for e in ev} == {ac.AUTH_LOCAL}
    assert {e["correlation_id"] for e in ev} == {run["correlation_id"]}


def test_audit_before_migration_0010_drops_context_and_verifies(monkeypatch) -> None:
    s = _store_up_to(monkeypatch, 9)
    assert "channel" not in s.column_types("gaia_audit_log")
    with ac.bind(channel="app", request_id="r", principal="a", roles=["admin"], reason="x"):
        items.audit(s, actor="a", actor_type="user", entity_type="t", entity_id="1", action="x")
        items.run_event(s, "run", "core", "j", "running", actor="a")
    assert audit_chain.verify(s, lag=LAG).ok


def _old_rows(s: Any, at: Any) -> None:
    for i in range(3):
        row = {
            "event_id": f"old-{i}",
            "event_at": at - timedelta(hours=i + 1),
            "actor": "someone@x",
            "actor_type": "user",
            "entity_type": "thing",
            "entity_id": str(i),
            "action": "x",
            "after_json": json.dumps({"n": i}),
        }
        s.insert("gaia_audit_log", [evidence.stamp(s, "gaia_audit_log", row)])
    items.run_event(s, "r-old", "core", "j", "running", actor="someone@x")
    call = {
        "call_id": "c-old",
        "module": "core",
        "purpose": "p",
        "backend": "fake",
        "model": "m",
        "input_tokens": 1,
        "est_cost": 0.0,
        "status": "ok",
        "called_at": at - timedelta(hours=2),
    }
    s.insert("gaia_llm_calls", [evidence.stamp(s, "gaia_llm_calls", call)])


def test_old_rows_still_verify_after_0010(monkeypatch) -> None:
    from gaia import migrations

    s = _store_up_to(monkeypatch, 9)
    t0 = items.now() - timedelta(days=2)
    _old_rows(s, t0)
    assert audit_chain.seal(s, actor="test", lag=LAG, now=t0 + timedelta(hours=8))
    assert migrations.apply_migrations(s, "core") == [
        "0010_audit_context",
        "0011_access_export_log",
        "0012_slice4_lineage_writes",
        "0013_audit_tooling",
        "0014_table_keys",
        "0015_second_opinions",
        "0016_genie_spaces",
        "0017_genie_areas",
    ]
    res = audit_chain.verify(s, lag=LAG)
    assert res.ok, res.findings
    with ac.bind(channel="app", request_id="r2", correlation_id="c2", principal="a@x", roles=["admin"]):
        rid = items.audit(s, actor="a@x", actor_type="user", entity_type="t", entity_id="n", action="x")
        items.run_event(s, "r-new", "core", "j", "running", actor="a@x")
    res = audit_chain.verify(s, lag=LAG)  # new rows are unsealed yet, but their hashes are checked
    assert res.ok and res.unsealed_rows >= 2
    s.raw_query("DROP TRIGGER gaia_audit_log_no_update")
    s.raw_query("UPDATE gaia_audit_log SET correlation_id = 'forged' WHERE event_id = ?", [rid])
    assert "row_changed" in {f.kind for f in audit_chain.verify(s, lag=LAG).failures}


def test_new_time_columns_are_canonical(store) -> None:
    from gaia.services import roles

    roles.grant(store, "x@x", "viewer", actor="admin@x", reason="test")
    (h,) = store.select("gaia_role_history")
    assert h["row_hash"] == evidence.row_hash("gaia_role_history", h)
    assert h["valid_from"] and h["recorded_at"]


@pytest.mark.parametrize("roles_value", [None, ("b", "a")])
def test_roles_json_is_a_sorted_string(store, roles_value: Any) -> None:
    with ac.bind(principal="p", roles=roles_value):
        items.audit(store, actor="p", actor_type="user", entity_type="t", entity_id="1", action="x")
    (row,) = store.select("gaia_audit_log")
    assert row["roles_json"] == (None if roles_value is None else '["a", "b"]')
