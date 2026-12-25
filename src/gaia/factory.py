"""Build a ``Gaia`` (config + adapters) for the configured adapter set."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gaia.adapters.base import StateStore
from gaia.domain.config import GaiaConfig, load_config
from gaia.domain.evidence import APPEND_ONLY_TABLES
from gaia.llm.backends.base import ChatBackend
from gaia.services import settings
from gaia.services.container import Gaia


def make_backend(cfg: GaiaConfig, workspace: Any = None) -> ChatBackend:
    if cfg.llm.backend == "fake":
        from gaia.llm.backends.fake import FakeBackend

        return FakeBackend(cfg.llm.fake_responses_dir)
    if not cfg.llm.models_approved:  # D-157: nothing goes to a model before an admin approves it
        from gaia.llm.backends.base import NotApprovedBackend

        return NotApprovedBackend(cfg.llm.chat_endpoint, cfg.llm.embed_endpoint)
    from gaia.llm.backends.databricks import DatabricksBackend

    return DatabricksBackend(
        workspace or _workspace(),
        cfg.llm.chat_endpoint,
        cfg.llm.embed_endpoint,
        response_format=cfg.llm.response_format,
    )


def _workspace() -> Any:
    from databricks.sdk import WorkspaceClient

    return WorkspaceClient()


def _active_spark() -> Any:
    try:
        from pyspark.sql import SparkSession
    except ImportError:
        return None
    if os.environ.get("DATABRICKS_RUNTIME_VERSION"):  # a job on Databricks compute: its session
        return SparkSession.builder.getOrCreate()
    return SparkSession.getActiveSession()


def build_databricks(
    cfg: GaiaConfig,
    *,
    spark: Any = None,
    workspace: Any = None,
    user_token: str | None = None,
    runner: Any = None,
    backend: ChatBackend | None = None,
    wrap: Callable[[StateStore], StateStore] | None = None,
) -> Gaia:
    """Adapters for a Databricks job (its Spark session) or the app / CLI (a SQL warehouse).

    ``user_token`` is the signed-in user's token in the app: their Unity Catalog permissions then apply
    to what the app reads (spec 12). ``wrap``: what the app puts in front of the state store before the first read."""
    from gaia.adapters.databricks import (
        DatabricksContextCollector,
        DatabricksEngine,
        DatabricksPublisher,
        DatabricksRuntime,
        DeltaStateStore,
        SparkRunner,
        WarehouseRunner,
    )
    from gaia.adapters.databricks.bi import databricks_bi_sources
    from gaia.adapters.databricks.genie import DatabricksGenieOps
    from gaia.adapters.databricks.governance import DatabricksGovernanceOps
    from gaia.adapters.databricks.pipelines import DatabricksPipelineOps

    w = workspace or _workspace()
    if runner is None:
        spark = spark or _active_spark()
        if spark is not None:
            spark.conf.set("spark.sql.session.timeZone", "UTC")
            runner = SparkRunner(spark)
        else:
            wid = cfg.databricks.warehouse_id or os.environ.get("DATABRICKS_WAREHOUSE_ID", "")
            if not wid:
                raise SystemExit("no Spark session and no databricks.warehouse_id / DATABRICKS_WAREHOUSE_ID")
            runner = WarehouseRunner(w.config.host, f"/sql/1.0/warehouses/{wid}", access_token=user_token)
    runtime = DatabricksRuntime(w)
    principal = runtime.current_principal()
    state = f"{cfg.state.catalog}.{cfg.state.schema_}"
    audit = cfg.audit.audit_schema
    store: StateStore = DeltaStateStore(
        runner,
        cfg.state.catalog,
        cfg.state.schema_,
        audit_schema=(audit.split(".")[0], audit.split(".")[1]) if audit else None,
        routed=APPEND_ONLY_TABLES,
        audit_owner=cfg.audit.admin_group,
    )
    if wrap is not None:
        store = wrap(store)
    unread: list[str] = []
    file_cfg, cfg = (
        cfg,
        settings.effective(cfg, store, unread),
    )  # settings changed in the app win (D-059, D-071)
    return Gaia(
        cfg=cfg,
        store=store,
        engine=DatabricksEngine(runner),
        collector=DatabricksContextCollector(
            runner,
            exclude_schemas=[state, *cfg.homes(cfg.semantics.metric_view_schema), cfg.audit.audit_schema],
            exclude_principals=[principal],
            lineage_days=cfg.context.query_history_days,
            history_table=cfg.context.query_history_table,
        ),
        publisher=DatabricksPublisher(
            runner, metric_view_schemas=cfg.homes(cfg.semantics.metric_view_schema)
        ),
        runtime=runtime,
        pipeline_ops=DatabricksPipelineOps(
            w,
            cfg.pipelines.workspace_path,
            cfg.databricks.warehouse_id or os.environ.get("DATABRICKS_WAREHOUSE_ID", ""),
        ),
        governance_ops=DatabricksGovernanceOps(runner),
        genie_ops=DatabricksGenieOps(
            w, cfg.databricks.warehouse_id or os.environ.get("DATABRICKS_WAREHOUSE_ID", "")
        ),
        llm_backend=backend or make_backend(cfg, w),
        extras={
            "settings_unread": unread,  # the app reads them once Databricks answers (D-228)
            "runner": runner,
            "workspace": w,
            "bi_sources": databricks_bi_sources(cfg, w),
            "file_cfg": file_cfg,
            "make_git_ops": lambda remote, ref: _git_ops(runtime, remote, ref),
        },
    )


def _git_ops(runtime: Any, remote: str, ref: str) -> Any:
    """GitHub access for pipeline promotion; the token comes from a secret reference, never config."""
    from gaia.adapters.databricks.git import GitHubGitOps

    scope, key = ref.strip("{} ").split("/")[1:3]
    return GitHubGitOps(remote, runtime.secret(scope, key))


def build_local(
    cfg: GaiaConfig,
    data_dir: str | Path,
    state_path: str | Path = ":memory:",
    platform_path: str | Path | None = None,
    backend: ChatBackend | None = None,
) -> Gaia:
    from gaia.adapters.local import LocalContextCollector, LocalPlatform, LocalPublisher, LocalRuntime
    from gaia.adapters.local.engine import LocalSparkEngine
    from gaia.adapters.local.genie import LocalGenieOps
    from gaia.adapters.local.git import LocalGitOps
    from gaia.adapters.local.governance import LocalGovernanceOps
    from gaia.adapters.local.pipelines import LocalPipelineOps
    from gaia.adapters.local.state import SQLiteStateStore
    from gaia.readers.sources import file_sources

    if platform_path is None:
        platform_path = (
            ":memory:" if str(state_path) == ":memory:" else Path(state_path).with_suffix(".uc.db")
        )
    manifest = Path(data_dir) / "manifest.json"  # which company's data this is
    catalog = json.loads(manifest.read_text()).get("catalog") if manifest.exists() else None
    engine = LocalSparkEngine(data_dir, catalog or "gaia_demo")
    platform = LocalPlatform(data_dir, platform_path)
    store = SQLiteStateStore(state_path)
    file_cfg, cfg = cfg, settings.effective(cfg, store)
    return Gaia(
        cfg=cfg,
        store=store,
        engine=engine,
        collector=LocalContextCollector(engine, platform),
        publisher=LocalPublisher(platform, engine=engine),
        runtime=LocalRuntime(),
        llm_backend=backend or make_backend(cfg),
        extras={
            "platform": platform,
            "bi_sources": file_sources(cfg),
            "file_cfg": file_cfg,
            "git_ops": LocalGitOps(Path(data_dir) / "_git"),
        },
        pipeline_ops=LocalPipelineOps(engine),
        governance_ops=LocalGovernanceOps(platform, engine),
        genie_ops=LocalGenieOps(),
    )


def build_from_args(args: argparse.Namespace) -> Gaia:
    cfg = load_config(args.config)
    if getattr(args, "catalog", None):
        cfg.state.catalog = args.catalog
    if getattr(args, "schema", None):
        cfg.state.schema_ = args.schema
    if getattr(args, "chat_endpoint", None):
        cfg.llm.chat_endpoint = args.chat_endpoint
    if getattr(args, "embed_endpoint", None):
        cfg.llm.embed_endpoint = args.embed_endpoint
    if getattr(args, "warehouse_id", None) and not cfg.databricks.warehouse_id:
        cfg.databricks.warehouse_id = args.warehouse_id  # a hand-written config may leave it out
    if cfg.adapter == "local":
        if not args.data_dir:
            raise SystemExit("--data-dir is required for the local adapter")
        return build_local(cfg, args.data_dir, args.state or ":memory:")
    return build_databricks(cfg)
