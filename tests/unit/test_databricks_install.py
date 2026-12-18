"""Install pieces that need no workspace: the grant script, module teardown, the Databricks factory."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.adapters.databricks.grants import grant_script, scope_targets
from gaia.domain import load_config


def _cfg(**over: Any):
    import conftest

    cfg = load_config(conftest.DEMO_CONFIG)
    return cfg.model_copy(update=over)


def test_scope_targets_split_catalogs_and_schemas() -> None:
    cfg = _cfg()
    cfg.scope.include = ["sales.*", "crm.core.*", "crm.core.t1", "ops.*.*"]
    cats, schemas = scope_targets(cfg)
    assert cats == ["sales", "ops"] and schemas == [("crm", "core")]
    cfg.scope.include = ["*.x.*"]
    with pytest.raises(ValueError):
        scope_targets(cfg)


def test_grant_script_covers_every_section() -> None:
    cfg = _cfg()
    cfg.scope.include = ["sales.*", "crm.core.*"]
    cfg.mapping.target_schema = "gaia_demo.curated"
    cfg.semantics.metric_view_schema = "gaia_demo.metrics"
    text = grant_script(cfg, "gaia-sp", app_principal="gaia-app")
    assert f"GRANT ALL PRIVILEGES ON SCHEMA `{cfg.state.catalog}`.`{cfg.state.schema_}` TO `gaia-sp`;" in text
    assert "GRANT USE SCHEMA, SELECT, MODIFY ON SCHEMA" in text and "TO `gaia-app`;" in text
    # the app reads in-scope data and lineage, never writes it
    assert "GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG `sales` TO `gaia-app`;" in text
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `crm`.`core` TO `gaia-app`;" in text
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA system.access TO `gaia-app`;" in text
    assert "MODIFY ON CATALOG `sales` TO `gaia-app`" not in text
    assert "GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG `sales` TO `gaia-sp`;" in text
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `crm`.`core` TO `gaia-sp`;" in text
    assert "SELECT ON SCHEMA system.query TO `gaia-sp`;" in text and "databricks_pii_access" in text
    assert "CREATE TABLE, MODIFY, SELECT ON SCHEMA `gaia_demo`.`curated`" in text
    assert "ON SCHEMA `gaia_demo`.`metrics`" in text
    assert "REVOKE" not in text  # governed mode off
    with pytest.raises(ValueError):
        grant_script(cfg, "bad`name")


def test_governed_mode_revokes_from_show_grants_and_template() -> None:
    cfg = _cfg()
    cfg.scope.include = ["sales.*", "crm.core.*"]
    cfg.publish.governed_mode = True
    text = grant_script(
        cfg,
        "gaia-sp",
        current_grants={"crm.core": [("analysts", "MODIFY"), ("gaia-sp", "MODIFY"), ("bi", "SELECT")]},
    )
    assert "REVOKE MODIFY ON SCHEMA `crm`.`core` FROM `analysts`;" in text
    assert "FROM `gaia-sp`" not in text and "FROM `bi`" not in text
    # no SHOW GRANTS output for the catalog: a template to fill in
    assert "-- SHOW GRANTS ON CATALOG `sales`;" in text


def test_teardown_and_purge(store) -> None:
    import conftest
    from gaia.jobs.core import job_setup, job_teardown
    from gaia.services import items
    from gaia.services.container import Gaia

    g = Gaia(
        cfg=load_config(conftest.DEMO_CONFIG),
        store=store,
        engine=None,
        collector=None,  # type: ignore[arg-type]
        publisher=None,
        runtime=None,
        llm_backend=None,
    )
    job_setup(g, "core")
    job_setup(g, "quality")
    assert "quality" in items.installed_modules(store)
    assert job_teardown(g, "quality") == []
    assert "quality" not in items.installed_modules(store) and store.table_exists("gaia_dq_rules")
    dropped = job_teardown(g, "quality", purge=True)
    assert "gaia_dq_rules" in dropped and not store.table_exists("gaia_dq_rules")
    assert store.table_exists("gaia_assets")  # core is never dropped
    with pytest.raises(ValueError):
        job_teardown(g, "core")
    job_setup(g, "quality")  # reinstall recreates the tables
    assert store.table_exists("gaia_dq_rules") and "quality" in items.installed_modules(store)


class _Workspace:
    class config:
        host = "https://dbc-test.cloud.databricks.com"

    class current_user:
        @staticmethod
        def me() -> Any:
            class U:
                user_name = "gaia-sp"
                groups = ()

            return U()


def test_build_databricks_wires_adapters(monkeypatch) -> None:
    from gaia.adapters.databricks import (
        DatabricksContextCollector,
        DatabricksEngine,
        DatabricksPublisher,
        DeltaStateStore,
    )
    from gaia.factory import build_databricks
    from gaia.llm.backends.fake import FakeBackend

    cfg = _cfg()
    cfg.semantics.metric_view_schema = "gaia_demo.metrics"
    runner = object()
    g = build_databricks(cfg, workspace=_Workspace(), runner=runner, backend=FakeBackend())
    assert isinstance(g.store, DeltaStateStore) and isinstance(g.engine, DatabricksEngine)
    assert isinstance(g.collector, DatabricksContextCollector) and isinstance(
        g.publisher, DatabricksPublisher
    )
    assert g.runtime.current_principal() == "gaia-sp"
    assert g.extras["runner"] is runner
    assert f"{cfg.state.catalog}.{cfg.state.schema_}" in g.collector.exclude_schemas
    assert "gaia_demo.metrics" in g.collector.exclude_schemas


def test_build_databricks_needs_a_warehouse_without_spark(monkeypatch) -> None:
    from gaia import factory

    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)
    monkeypatch.setattr(factory, "_active_spark", lambda: None)
    with pytest.raises(SystemExit):
        factory.build_databricks(_cfg(), workspace=_Workspace(), backend=object())  # type: ignore[arg-type]


def test_core_setup_creates_the_state_schema(store) -> None:
    import conftest
    from gaia.jobs.core import job_setup
    from gaia.services.container import Gaia

    calls: list[str] = []
    store.ensure_schema = lambda: calls.append("schema")  # type: ignore[attr-defined]
    g = Gaia(
        cfg=load_config(conftest.DEMO_CONFIG),
        store=store,
        engine=None,
        collector=None,  # type: ignore[arg-type]
        publisher=None,
        runtime=None,
        llm_backend=None,
    )
    job_setup(g, "core")
    assert calls == ["schema"]
