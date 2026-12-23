"""Who acted, and how they proved it (D-110): signed-in identity on Databricks, --as only locally."""

from __future__ import annotations

import json
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, FakeDatabricksRuntime, gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain import audit_context as ac
from gaia.jobs.core import job_setup
from gaia.services import identity, items


def _cli(monkeypatch: Any, g: Any) -> Any:
    import conftest
    from gaia import cli

    monkeypatch.setattr("gaia.factory.build_from_args", lambda _args: g)
    base = ["--config", str(conftest.DEMO_CONFIG), "--state", ":memory:"]
    return lambda *a: cli.main([*base, *a])


@pytest.fixture()
def dbx(store) -> Any:
    """GAIA on Databricks as far as identity goes: a fake signed-in engineer, the local store."""
    g = gaia(store, publish__mode="manual")
    job_setup(g, "core")
    g.cfg.adapter = "databricks"  # type: ignore[assignment]
    g.runtime = FakeDatabricksRuntime("real@x", [ENGINEER_GROUP])  # type: ignore[assignment]
    return g


def test_cli_as_refused_on_databricks(dbx, monkeypatch) -> None:
    item = proposed_meaning(dbx.store)
    run = _cli(monkeypatch, dbx)
    assert run("approve", item["meaning_id"], "--as", "forged@x") == 2
    (row,) = dbx.store.select("gaia_audit_log", {"action": "denied:act_as"})
    assert row["actor"] == "real@x" and row["entity_id"] == "forged@x" and row["channel"] == "cli"
    assert row["auth_method"] == ac.AUTH_TOKEN  # the verified identity that was refused
    assert items.get_current(dbx.store, "column_meaning", item["meaning_id"])["status"] == "proposed"


def test_cli_without_as_uses_signed_in_identity_and_ignores_groups(dbx, monkeypatch, capsys) -> None:
    item = proposed_meaning(dbx.store)
    run = _cli(monkeypatch, dbx)
    assert run("approve", item["meaning_id"], "--groups", "admins") == 0
    assert "--groups is ignored" in capsys.readouterr().err
    (row,) = dbx.store.select("gaia_audit_log", {"action": "status:approved"})
    assert row["actor"] == "real@x" and row["channel"] == "cli" and row["auth_method"] == ac.AUTH_TOKEN
    assert json.loads(row["roles_json"]) == ["engineer"]  # from the runtime's groups, not --groups


def test_service_principal_identity(store) -> None:
    g = gaia(
        store, adapter="databricks", runtime=FakeDatabricksRuntime("0f3e1c2a-1111-2222-3333-444455556666")
    )
    g.runtime.kind = "service_principal"  # type: ignore[attr-defined]
    me = identity.runtime_identity(g)
    assert me.auth_method == ac.AUTH_SP and me.verified


def test_databricks_runtime_principal_kind() -> None:
    from types import SimpleNamespace

    from gaia.adapters.databricks.runtime import DatabricksRuntime

    def ws(name: str) -> Any:
        me = SimpleNamespace(user_name=name, display_name=None, id="1", groups=[])
        return SimpleNamespace(current_user=SimpleNamespace(me=lambda: me))

    assert (
        DatabricksRuntime(ws("0f3e1c2a-1111-2222-3333-444455556666")).principal_kind() == "service_principal"
    )
    assert DatabricksRuntime(ws("someone@x")).principal_kind() == "user"


def test_local_as_is_unverified(store, monkeypatch) -> None:
    g = gaia(store)
    job_setup(g, "core")
    item = proposed_meaning(store)
    run = _cli(monkeypatch, g)
    assert (
        run("reject", item["meaning_id"], "--reason", "wrong", "--as", "eng@x", "--groups", ENGINEER_GROUP)
        == 0
    )
    (row,) = store.select("gaia_audit_log", {"action": "status:rejected"})
    assert row["actor"] == "eng@x" and row["auth_method"] == ac.AUTH_LOCAL and row["channel"] == "cli"
    assert row["reason"] == "wrong"
    with pytest.raises(SystemExit, match="--as is required"):
        run("approve", item["meaning_id"])


def test_local_app_picker_rows_unverified(store) -> None:
    from gaia.ui.model import AppModel

    g = gaia(store)
    job_setup(g, "core")
    AppModel(g, Actor(name="eng@x", groups=[ENGINEER_GROUP])).start_job("gaia-core-discover")
    AppModel(g, Actor(name="eng2@x", groups=[ENGINEER_GROUP]), auth_method=ac.AUTH_HEADERS).start_job(
        "gaia-core-drift"  # not the same job: it is queued, so a second start is refused (D-202)
    )
    rows = {r["actor"]: r for r in store.select("gaia_audit_log", {"action": "start"})}
    assert rows["eng@x"]["auth_method"] == ac.AUTH_LOCAL
    assert rows["eng2@x"]["auth_method"] == ac.AUTH_HEADERS


def test_job_identity_on_databricks_ignores_requested_by_as_actor(store) -> None:
    from gaia.jobs.core import job_teardown

    g = gaia(store)
    job_setup(g, "core")
    job_setup(g, "quality")
    g.cfg.adapter = "databricks"  # type: ignore[assignment]
    g.runtime = FakeDatabricksRuntime("job-sp@x")  # type: ignore[assignment]
    job_teardown(g, "quality", purge=True, reason="client exit", requested_by="claimed@x")
    (req,) = store.select("gaia_audit_log", {"action": "purge_requested"})
    assert req["actor"] == "job-sp@x" and json.loads(req["after_json"])["requested_by"] == "claimed@x"
    assert req["reason"] == "client exit"
