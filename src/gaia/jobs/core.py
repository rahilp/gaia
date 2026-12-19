"""Core jobs (spec 8.10). Each runs inside a ``gaia_runs`` record.

The ``*_main`` functions are the wheel entry points the Databricks bundle calls; they build a ``Gaia``
from ``--config`` and run one job.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import traceback
from collections.abc import Callable
from typing import Any, TypeVar

from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.discovery import discover, profile_assets, setup_module
from gaia.services.drift import detect_drift
from gaia.services.meanings import infer_meanings
from gaia.services.publish import publish_pending

log = logging.getLogger(__name__)
T = TypeVar("T")


def run_job(g: Gaia, module: str, job: str, fn: Callable[[str], T], *, notify: bool = False) -> T:
    """``notify``: the job proposes review items; afterwards post who has new work (``databricks.notify_webhook``)."""
    run_id = items.new_id()
    started = items.now()
    g.store.insert(
        "gaia_runs",
        [
            {
                "run_id": run_id,
                "module": module,
                "job": job,
                "status": "running",
                "started_at": items.now(),
                "ended_at": None,
                "stats_json": None,
                "error": None,
            }
        ],
    )
    try:
        result = fn(run_id)
    except Exception as e:
        g.store.update(
            "gaia_runs",
            {
                "status": "failed",
                "ended_at": items.now(),
                "error": "".join(traceback.format_exception(e))[-4000:],
            },
            {"run_id": run_id, "status": "running"},
        )
        raise
    stats = dataclasses.asdict(result) if dataclasses.is_dataclass(result) else result  # type: ignore[arg-type]
    g.store.update(
        "gaia_runs",
        {"status": "succeeded", "ended_at": items.now(), "stats_json": json.dumps(stats, default=str)},
        {"run_id": run_id, "status": "running"},  # someone may have cancelled it meanwhile
    )
    if notify:
        from gaia.services.notify import after_job

        after_job(g, started)
    return result


def job_setup(g: Gaia, module: str = "core") -> list[str]:
    applied = setup_module(g, module)  # creates gaia_runs on first install, so record afterwards
    run_job(g, module, f"gaia-{module}-setup", lambda _rid: {"applied": applied})
    return applied


def job_discover(g: Gaia) -> Any:
    return run_job(g, "core", "gaia-core-discover", lambda _rid: discover(g))


def job_profile(g: Gaia, *, force: bool = False, assets: list[str] | None = None) -> Any:
    return run_job(
        g, "core", "gaia-core-profile", lambda rid: profile_assets(g, assets, force=force, run_id=rid)
    )


def job_infer(g: Gaia, *, force: bool = False, assets: list[str] | None = None) -> Any:
    return run_job(
        g,
        "core",
        "gaia-core-infer-meanings",
        lambda rid: infer_meanings(g, assets, force=force, run_id=rid),
        notify=True,
    )


def job_publish(g: Gaia) -> Any:
    return run_job(g, "core", "gaia-core-publish", lambda _rid: publish_pending(g))


def job_drift(g: Gaia) -> Any:
    return run_job(g, "core", "gaia-core-drift", lambda _rid: detect_drift(g))


# --- wheel entry points ------------------------------------------------------------------------------
def _build(argv: list[str] | None) -> tuple[Gaia, argparse.Namespace]:
    from gaia.factory import build_from_args

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--catalog")
    ap.add_argument("--schema")
    ap.add_argument("--data-dir", help="local adapter only")
    ap.add_argument("--state", help="local adapter only")
    ap.add_argument("--chat-endpoint", help="overrides llm.chat_endpoint (the bundle passes its variable)")
    ap.add_argument("--embed-endpoint", help="overrides llm.embed_endpoint")
    ap.add_argument("--module", default="core", help="setup / teardown: which module")
    ap.add_argument("--purge", action="store_true", help="teardown: also drop the module's tables")
    ap.add_argument("--purge-flag", default="false", help="teardown from a job parameter: true / false")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--asset", default="", help="one table (catalog.schema.table); empty means all in scope")
    ap.add_argument("--force-flag", default="false", help="--force from a job parameter: true / false")
    ap.add_argument("--project", default="", help="mapping jobs: one project (id or name); empty means all")
    ap.add_argument("--pipeline", default="", help="pipelines jobs: pipeline id (pl:<subject area>)")
    ap.add_argument("--update-id", default="", help="pipelines jobs: the pipeline update to check")
    args = ap.parse_args(argv)
    return build_from_args(args), args


def job_teardown(g: Gaia, module: str, *, purge: bool = False) -> list[str]:
    """Spec 14.2: mark a module uninstalled; with ``purge`` also drop its tables (core is never dropped)."""
    from gaia.migrations import module_tables
    from gaia.services.discovery import uninstall_module

    uninstall_module(g, module)
    dropped: list[str] = []
    if purge:
        for t in module_tables(module):
            g.store.execute_script(f"DROP TABLE IF EXISTS {g.store.qualified(t)}")
            dropped.append(t)
        # forget the module's migrations so a later setup recreates its tables
        g.store.delete("gaia_install", {"module": module})
    run_job(g, module, f"gaia-{module}-teardown", lambda _rid: {"purged": dropped})
    return dropped


def setup_main(argv: list[str] | None = None) -> None:
    """``core_setup`` / ``gaia_setup --module quality``: creates or upgrades a module's tables."""
    g, a = _build(argv)
    if a.module != "core" and "core" not in items.installed_modules(g.store):
        job_setup(g, "core")
    print(job_setup(g, a.module))


def teardown_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    purge = a.purge or str(a.purge_flag).strip().lower() in ("true", "1", "yes")
    print(job_teardown(g, a.module, purge=purge))


def discover_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_discover(g))


def job_scope(a: argparse.Namespace) -> tuple[list[str] | None, bool]:
    """(assets, force) from the job's parameters: a comma list of tables or all, and whether to redo decided work."""
    assets = [x.strip() for x in str(getattr(a, "asset", "") or "").split(",") if x.strip()]
    return (assets or None), bool(a.force) or str(a.force_flag).lower() == "true"


def profile_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    assets, force = job_scope(a)
    print(job_profile(g, force=force, assets=assets))


def infer_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    assets, force = job_scope(a)
    print(job_infer(g, force=force, assets=assets))


def publish_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_publish(g))


def drift_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_drift(g))
