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
    cfg.scope.include, cfg.scope.exclude = ["sales.*", "crm.core.*"], []
    cfg.mapping.target_schema = "gaia_demo.curated"
    cfg.semantics.metric_view_schema = "gaia_demo.metrics"
    text = grant_script(cfg, "gaia-sp", app_principal="gaia-app")
    assert f"GRANT ALL PRIVILEGES ON SCHEMA `{cfg.state.catalog}`.`{cfg.state.schema_}` TO `gaia-sp`;" in text
    assert "GRANT USE SCHEMA, SELECT, MODIFY ON SCHEMA" in text and "TO `gaia-app`;" in text
    # the app reads in-scope data and lineage, never writes it
    assert "GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG `sales` TO `gaia-app`;" in text
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `crm`.`core` TO `gaia-app`;" in text
    assert "GRANT SELECT ON TABLE system.access.table_lineage TO `gaia-app`;" in text
    assert "GRANT SELECT ON TABLE system.access.audit TO `gaia-app`" not in text  # only the jobs read it
    assert "MODIFY ON CATALOG `sales` TO `gaia-app`" not in text
    assert "GRANT USE CATALOG, USE SCHEMA, SELECT ON CATALOG `sales` TO `gaia-sp`;" in text
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `crm`.`core` TO `gaia-sp`;" in text
    assert (
        "GRANT SELECT ON TABLE system.query.history TO `gaia-sp`;" in text and "databricks_pii_access" in text
    )
    assert "CREATE TABLE, MODIFY, SELECT ON SCHEMA `gaia_demo`.`curated`" in text
    assert "ON SCHEMA `gaia_demo`.`metrics`" in text
    assert (
        "`sales` FROM" not in text and "REVOKE MODIFY" not in text
    )  # governed mode off, nothing to take back
    with pytest.raises(ValueError):
        grant_script(cfg, "bad`name")


def test_the_maintenance_record_grant_is_offered_and_never_run() -> None:
    """D-200: the nightly check reads Databricks' record of its own table maintenance when it can. The
    grant for it is a comment: the installer stops on a grant that fails, and an upgrade waits for an admin
    on every new statement, so a line that only some workspaces can run must not be one of them."""
    from gaia.install.steps import statements

    text = grant_script(_cfg(), "gaia-sp", app_principal="gaia-app")
    log = "system.storage.predictive_optimization_operations_history"
    assert f"-- GRANT SELECT ON TABLE {log} TO `gaia-sp`;" in text
    assert not [s for s in statements(text) if "system.storage" in s]
    assert any("system.access.audit TO `gaia-sp`" in s for s in statements(text))  # the others are still run


def test_governed_mode_revokes_from_show_grants_and_template() -> None:
    cfg = _cfg()
    cfg.scope.include, cfg.scope.exclude = ["sales.*", "crm.core.*"], []
    cfg.publish.governed_mode = True
    text = grant_script(
        cfg,
        "gaia-sp",
        current_grants={"crm.core": [("analysts", "MODIFY"), ("gaia-sp", "MODIFY"), ("bi", "SELECT")]},
    )
    assert "REVOKE MODIFY ON SCHEMA `crm`.`core` FROM `analysts`;" in text
    section = text.split("-- 7. ")[1].split("-- 8. ")[0]
    assert "FROM `gaia-sp`" not in section and "FROM `bi`" not in text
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
    dropped = job_teardown(g, "quality", purge=True, reason="test", requested_by="t@x")
    assert "gaia_dq_rules" in dropped and not store.table_exists("gaia_dq_rules")
    archives = [r["name"] for r in store.raw_query("SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert any(a.startswith("gaia_dq_rules__archived_") for a in archives)  # archived before the drop (D-107)
    assert store.table_exists("gaia_assets")  # core is never dropped
    with pytest.raises(ValueError):
        job_teardown(g, "core")
    job_setup(g, "quality")  # reinstall recreates the tables
    assert store.table_exists("gaia_dq_rules") and "quality" in items.installed_modules(store)


def test_grant_script_audit_schema() -> None:
    cfg = _cfg()
    cfg.audit.audit_schema, cfg.audit.admin_group = "main.gaia_audit", "gaia-admins"
    text = grant_script(cfg, "gaia-sp", app_principal="gaia-app")
    assert "ALTER SCHEMA `main`.`gaia_audit` OWNER TO `gaia-admins`;" in text
    assert "GRANT USE SCHEMA, CREATE TABLE, SELECT ON SCHEMA `main`.`gaia_audit` TO `gaia-sp`;" in text
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `main`.`gaia_audit` TO `gaia-app`;" in text
    # INSERT alone, after the rest: a workspace that rejects it still leaves the other grants in place
    lines = text.splitlines()
    for who in ("gaia-sp", "gaia-app"):
        ins = lines.index(f"GRANT INSERT ON SCHEMA `main`.`gaia_audit` TO `{who}`;")
        assert ins > next(
            i for i, ln in enumerate(lines) if "USE SCHEMA" in ln and f"`{who}`" in ln and "gaia_audit" in ln
        )
    assert (
        "MODIFY ON SCHEMA `main`.`gaia_audit`" not in text
        and "ALL PRIVILEGES ON SCHEMA `main`.`gaia_audit`" not in text
    )
    default = grant_script(_cfg(), "gaia-sp")
    assert "gaia_audit" not in default and "audit.audit_schema" in default
    from gaia.domain.config import GaiaConfig

    with pytest.raises(ValueError, match="admin_group is needed"):
        GaiaConfig.model_validate({"audit": {"audit_schema": "main.x"}})


class _Runner:
    """Records statements; answers by the first matching regex."""

    def __init__(self, answers: list[tuple[str, Any]] | None = None) -> None:
        import re

        self.answers = [(re.compile(p), a) for p, a in answers or []]
        self.log: list[str] = []

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.log.append(sql)
        return next((a for p, a in self.answers if p.search(sql)), [])

    def execute(self, sql: str, params: Any = None) -> int:
        self.query(sql, params)
        return 1


AUDIT_ROUTED = ("gaia_audit_log", "gaia_llm_calls", "gaia_settings", "gaia_run_events", "gaia_audit_seals")


def test_delta_store_routes_audit_tables() -> None:
    import conftest
    from gaia.adapters.databricks import DeltaStateStore

    r = _Runner([(r"SHOW TABLES IN `main`.`gaia_audit`", [{"tableName": "gaia_audit_log"}])])
    s = DeltaStateStore(r, "main", "gaia", audit_schema=("main", "gaia_audit"), routed=AUDIT_ROUTED)
    assert s.qualified("gaia_audit_log") == "`main`.`gaia_audit`.`gaia_audit_log`"
    assert s.qualified("gaia_dq_rules__archived_20261220T000000Z").startswith("`main`.`gaia_audit`.")
    assert s.qualified("gaia_runs") == "`main`.`gaia`.`gaia_runs`"
    s.execute_script(
        (conftest.ROOT / "src/gaia/migrations/databricks/core/0009_audit_integrity.sql").read_text()
    )
    sent = r.log
    assert any(
        x.startswith("ALTER TABLE `main`.`gaia_audit`.`gaia_audit_log` SET TBLPROPERTIES") for x in sent
    )
    assert any(x.startswith("ALTER TABLE `main`.`gaia`.`gaia_runs` SET TBLPROPERTIES") for x in sent)
    assert any(
        x.startswith("CREATE TABLE IF NOT EXISTS `main`.`gaia_audit`.`gaia_audit_seals`") for x in sent
    )
    assert not any("CREATE TRIGGER" in x for x in sent)  # SQLite-only lines stay comments here
    assert s.table_exists("gaia_audit_log")
    assert r.log[-1] == "SHOW TABLES IN `main`.`gaia_audit` LIKE 'gaia_audit_log'"
    plain = DeltaStateStore(_Runner(), "main", "gaia", routed=AUDIT_ROUTED)  # no audit schema: no routing
    assert plain.qualified("gaia_audit_log") == "`main`.`gaia`.`gaia_audit_log`"


def test_databricks_0008_sets_properties() -> None:
    import re

    import conftest

    text = (conftest.ROOT / "src/gaia/migrations/databricks/core/0009_audit_integrity.sql").read_text()
    append_only = re.findall(r"\.(\w+) SET TBLPROPERTIES \('delta\.appendOnly' = 'true'", text)
    retained = re.findall(
        r"\.(\w+) SET TBLPROPERTIES \(.*'delta\.logRetentionDuration' = 'interval 2190 days'", text
    )
    assert sorted(append_only) == sorted(AUDIT_ROUTED)
    assert sorted(retained) == sorted([*AUDIT_ROUTED, "gaia_runs", "gaia_drift_events"])
    assert text.count("'delta.deletedFileRetentionDuration' = 'interval 2190 days'") == 7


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


BUNDLES = ("core", "quality", "mapping", "semantics", "pipelines", "governance")
LINEAGE_FLAGS = ("--requested-by", "--correlation-id", "--platform-run-id")


def _bundle(name: str) -> dict[str, Any]:
    import yaml

    import conftest

    return yaml.safe_load((conftest.ROOT / f"platforms/databricks/{name}/databricks.yml").read_text())


@pytest.mark.parametrize("name", BUNDLES)
def test_bundle_jobs_carry_lineage(name: str) -> None:
    b = _bundle(name)
    jobs = b["resources"]["jobs"]
    assert jobs
    for job_key, job in jobs.items():
        params = {p["name"] for p in job.get("parameters") or []}
        assert {"requested_by", "correlation_id"} <= params, job_key
        for task in job.get("tasks") or []:
            wheel = task.get("python_wheel_task")
            if wheel:
                args = wheel.get("parameters") or []
                assert all(f in args for f in LINEAGE_FLAGS), (job_key, task.get("task_key"))
                assert args[args.index("--platform-run-id") + 1] == "{{job.run_id}}"
    sp = b["targets"]["customer_sp"]
    want = {"service_principal_name": "${var.job_principal}"}
    if b["resources"].get("apps"):  # an app can't take target-level run_as: each job sets it instead
        assert "run_as" not in sp
        assert {k: v["run_as"] for k, v in sp["resources"]["jobs"].items()} == {k: want for k in jobs}
    else:
        assert sp["run_as"] == want
    assert "job_principal" in b["variables"]


def test_core_app_env_has_no_job_principal_override() -> None:
    import conftest

    assert (
        "GAIA_JOB_PRINCIPAL" not in (conftest.ROOT / "platforms/databricks/core/databricks.yml").read_text()
    )


def test_grant_script_explains_jobs_as_service_principal() -> None:
    assert "Jobs as a service principal" in grant_script(_cfg(), "gaia-sp", app_principal="gaia-app")


def test_databricks_0009_role_history_is_append_only() -> None:
    import conftest

    text = (conftest.ROOT / "src/gaia/migrations/databricks/core/0010_audit_context.sql").read_text()
    line = next(x for x in text.splitlines() if "gaia_role_history SET TBLPROPERTIES" in x)
    assert "'delta.appendOnly' = 'true'" in line
    assert "'delta.logRetentionDuration' = 'interval 2190 days'" in line


def test_databricks_0011_access_and_export_logs_are_retained() -> None:
    import conftest

    text = (conftest.ROOT / "src/gaia/migrations/databricks/core/0011_access_export_log.sql").read_text()
    for t in ("gaia_access_log", "gaia_export_log"):
        line = next(x for x in text.splitlines() if f"{t} SET TBLPROPERTIES" in x)
        assert "'delta.appendOnly' = 'true'" in line
        assert "'delta.logRetentionDuration' = 'interval 2190 days'" in line
        assert "'delta.deletedFileRetentionDuration' = 'interval 2190 days'" in line


def test_grant_script_volume_grants_can_wait_for_setup() -> None:
    from gaia.adapters.databricks.grants import archive_volume_grants

    cfg = _cfg()
    cfg.scope.include = ["sales.*"]
    cfg.audit.audit_schema, cfg.audit.admin_group = "acme_audit.evidence", "audit-admins"
    full = grant_script(cfg, "gaia-sp")
    early = grant_script(cfg, "gaia-sp", include_volume=False)
    assert " ON VOLUME " in full and " ON VOLUME " not in early
    assert "GRANT CREATE VOLUME ON SCHEMA `acme_audit`.`evidence` TO `gaia-sp`;" in early
    later = archive_volume_grants(cfg, "gaia-sp")
    assert later == [ln for ln in full.splitlines() if " ON VOLUME " in ln]
    assert "GRANT READ VOLUME ON VOLUME `acme_audit`.`evidence`.`gaia_archive` TO `audit-admins`;" in later


def test_grant_script_creates_target_schemas_and_pipeline_section() -> None:
    cfg = _cfg()
    cfg.scope.include = ["sales.*"]
    cfg.mapping.target_schema = "acme_curated.targets"
    cfg.semantics.metric_view_schema = "acme_curated.metrics"
    cfg.pipelines.dev_schema = cfg.pipelines.prod_schema = ""
    cfg.modules = []
    text = grant_script(cfg, "gaia-sp")
    assert "CREATE SCHEMA IF NOT EXISTS `acme_curated`.`targets`;" in text
    assert "CREATE SCHEMA IF NOT EXISTS `acme_curated`.`metrics`;" in text
    assert "-- 4b." not in text  # no pipeline schemas set
    cfg.pipelines.prod_schema = "acme_prod.curated"
    cfg.modules = ["mapping", "pipelines"]
    text = grant_script(cfg, "gaia-sp")
    assert "-- 4b. Pipeline schemas" in text
    assert "CREATE SCHEMA IF NOT EXISTS `acme_prod`.`curated`;" in text
    assert (
        "GRANT USE SCHEMA, CREATE TABLE, CREATE MATERIALIZED VIEW, MODIFY, SELECT, APPLY TAG ON SCHEMA "
        "`acme_prod`.`curated` TO `gaia-sp`;" in text
    )
    cfg.pipelines.prod_schema = ""
    text = grant_script(cfg, "gaia-sp")  # pipelines installed, dev defaults to the mapping target
    assert (
        "CREATE MATERIALIZED VIEW, MODIFY, SELECT, APPLY TAG ON SCHEMA `acme_curated`.`targets_dev`" in text
    )
    assert "CAN QUERY on both endpoints" in text


def test_core_app_can_run_setup_audit_and_schedule_jobs() -> None:
    """GUI after install (D-155): the app starts these jobs, so it holds CAN_MANAGE_RUN and their ids."""
    app = _bundle("core")["resources"]["apps"]["gaia_app"]
    res = {r["name"]: r for r in app["resources"]}
    env = {e["name"]: e for e in app["config"]["env"]}
    for name, job, var in [
        ("setup-job", "gaia_core_setup", "GAIA_JOB_GAIA_CORE_SETUP"),
        ("audit-verify-job", "gaia_core_audit_verify", "GAIA_JOB_GAIA_CORE_AUDIT_VERIFY"),
        ("audit-archive-job", "gaia_core_audit_archive", "GAIA_JOB_GAIA_CORE_AUDIT_ARCHIVE"),
        ("schedules-job", "gaia_core_schedules", "GAIA_JOB_GAIA_CORE_SCHEDULES"),
    ]:
        assert res[name]["job"] == {"id": f"${{resources.jobs.{job}.id}}", "permission": "CAN_MANAGE_RUN"}
        assert env[var]["value_from"] == name
    assert env["GAIA_SECRET_SCOPE"]["value"] == "${var.secret_scope}"
    assert "gaia_core_schedules" in _bundle("core")["resources"]["jobs"]
    assert all(
        r.get("job", {}).get("permission") != "CAN_MANAGE" for r in app["resources"]
    )  # never CAN_MANAGE


@pytest.mark.parametrize(
    ("name", "jobs"),
    [
        ("core", ["gaia_core_discover", "gaia_core_publish", "gaia_core_drift", "gaia_core_audit_verify",
                  "gaia_core_audit_archive"]),
        ("quality", ["gaia_dq_run"]),
        ("mapping", ["gaia_map_match"]),
        ("semantics", ["gaia_kpi_discover"]),
        ("pipelines", ["gaia_pipe_harvest", "gaia_pipe_drift"]),
    ],
)  # fmt: skip
def test_job_principal_can_change_scheduled_jobs(name: str, jobs: list[str]) -> None:
    """customer_sp: the job principal (not the app) gets CAN_MANAGE on the scheduled jobs, per job, so it can
    apply schedules saved in the app. The target's list is added to the job's own permissions on deploy."""
    b = _bundle(name)
    over = b["targets"]["customer_sp"]["resources"]["jobs"]
    for job in jobs:
        assert job in b["resources"]["jobs"], job
        perms = over[job]["permissions"]
        assert perms == [{"level": "CAN_MANAGE", "service_principal_name": "${var.job_principal}"}], job
    assert "permissions" not in b["targets"]["customer_sp"]  # target-wide would cover the app too


def test_app_reads_the_archive_volume() -> None:
    from gaia.adapters.databricks.grants import archive_volume_grants

    lines = archive_volume_grants(_cfg(), "gaia-sp", app_principal="gaia-app")
    assert any(ln.startswith("GRANT READ VOLUME") and "`gaia-app`" in ln for ln in lines)
    assert not any("WRITE VOLUME" in ln and "gaia-app" in ln for ln in lines)


def test_the_app_may_read_corrected_tables_to_show_what_a_switch_changes() -> None:
    cfg = _cfg()
    cfg.quality.corrected_schema = "gaia_demo.corrected"
    text = grant_script(cfg, "gaia-sp", app_principal="gaia-app")
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `gaia_demo`.`corrected` TO `gaia-app`;" in text
    assert "TO `gaia-app`" not in grant_script(cfg, "gaia-sp").split("-- 5b.")[1]


def test_jobs_that_delete_or_change_something_run_once() -> None:
    """Serverless compute retries a failed task by itself unless this is set, also with max_retries 0 (D-235)."""
    import yaml
    from tests import conftest

    once = {"gaia-gov-apply", "gaia-pipe-deploy", "gaia-pipe-release", "gaia-pipe-act"}
    seen = set()
    for f in sorted((conftest.ROOT / "platforms/databricks").glob("*/databricks.yml")):
        for job in (yaml.safe_load(f.read_text()).get("resources", {}).get("jobs") or {}).values():
            name = str(job["name"])
            if name in once or name.endswith("-teardown") or name.startswith("gaia-demo-"):
                seen.add(name)
                for task in job["tasks"]:
                    assert task["max_retries"] == 0 and task["disable_auto_optimization"] is True, name
    assert seen >= once | {"gaia-demo-reset", "gaia-governance-teardown"}
