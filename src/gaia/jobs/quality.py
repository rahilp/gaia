"""Quality jobs (spec 9): ``gaia-dq-draft``, ``gaia-dq-run``, ``gaia-dq-monitor``. Each runs in ``gaia_runs``."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, run_job
from gaia.services.container import Gaia
from gaia.services.quality.drafting import draft_rules
from gaia.services.quality.monitor import monitor
from gaia.services.quality.run import run_quality


def job_draft(g: Gaia, *, assets: list[str] | None = None) -> Any:
    return run_job(g, "quality", "gaia-dq-draft", lambda rid: draft_rules(g, assets, run_id=rid))


def job_run(g: Gaia, *, assets: list[str] | None = None) -> Any:
    """Deterministic: no gateway is created, so ``gaia_llm_calls`` has nothing for this run."""
    return run_job(g, "quality", "gaia-dq-run", lambda rid: run_quality(g, assets, run_id=rid))


def job_monitor(g: Gaia, *, dq_run_id: str | None = None, sender: Any = None) -> Any:
    return run_job(
        g, "quality", "gaia-dq-monitor", lambda rid: monitor(g, dq_run_id, job_run_id=rid, sender=sender)
    )


def draft_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_draft(g))


def run_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_run(g))


def monitor_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_monitor(g))
