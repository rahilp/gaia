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


def run_job(g: Gaia, module: str, job: str, fn: Callable[[str], T]) -> T:
    run_id = items.new_id()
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
            {"run_id": run_id},
        )
        raise
    stats = dataclasses.asdict(result) if dataclasses.is_dataclass(result) else result  # type: ignore[arg-type]
    g.store.update(
        "gaia_runs",
        {"status": "succeeded", "ended_at": items.now(), "stats_json": json.dumps(stats, default=str)},
        {"run_id": run_id},
    )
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
        g, "core", "gaia-core-infer-meanings", lambda rid: infer_meanings(g, assets, force=force, run_id=rid)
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
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    return build_from_args(args), args


def setup_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_setup(g, "core"))


def discover_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_discover(g))


def profile_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_profile(g, force=a.force))


def infer_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_infer(g, force=a.force))


def publish_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_publish(g))


def drift_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_drift(g))
