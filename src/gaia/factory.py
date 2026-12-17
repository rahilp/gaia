"""Build a ``Gaia`` (config + adapters) for the configured adapter set."""

from __future__ import annotations

import argparse
from pathlib import Path

from gaia.domain.config import GaiaConfig, load_config
from gaia.llm.backends.base import ChatBackend
from gaia.services.container import Gaia


def make_backend(cfg: GaiaConfig) -> ChatBackend:
    if cfg.llm.backend == "fake":
        from gaia.llm.backends.fake import FakeBackend

        return FakeBackend(cfg.llm.fake_responses_dir)
    raise NotImplementedError(
        "the databricks LLM backend arrives in milestone M1 (Phase C); use llm.backend: fake locally"
    )


def build_local(
    cfg: GaiaConfig,
    data_dir: str | Path,
    state_path: str | Path = ":memory:",
    platform_path: str | Path | None = None,
    backend: ChatBackend | None = None,
) -> Gaia:
    from gaia.adapters.local import LocalContextCollector, LocalPlatform, LocalPublisher, LocalRuntime
    from gaia.adapters.local.engine import LocalSparkEngine
    from gaia.adapters.local.state import SQLiteStateStore

    if platform_path is None:
        platform_path = (
            ":memory:" if str(state_path) == ":memory:" else Path(state_path).with_suffix(".uc.db")
        )
    engine = LocalSparkEngine(data_dir)
    platform = LocalPlatform(data_dir, platform_path)
    return Gaia(
        cfg=cfg,
        store=SQLiteStateStore(state_path),
        engine=engine,
        collector=LocalContextCollector(engine, platform),
        publisher=LocalPublisher(platform, engine=engine),
        runtime=LocalRuntime(),
        llm_backend=backend or make_backend(cfg),
        extras={"platform": platform},
    )


def build_from_args(args: argparse.Namespace) -> Gaia:
    cfg = load_config(args.config)
    if getattr(args, "catalog", None):
        cfg.state.catalog = args.catalog
    if getattr(args, "schema", None):
        cfg.state.schema_ = args.schema
    if cfg.adapter == "local":
        if not args.data_dir:
            raise SystemExit("--data-dir is required for the local adapter")
        return build_local(cfg, args.data_dir, args.state or ":memory:")
    raise NotImplementedError("the databricks adapter arrives in milestone M1 (Phase C)")
