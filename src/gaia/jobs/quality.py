"""Quality jobs (spec 9): ``gaia-dq-draft``, ``gaia-dq-run``, ``gaia-dq-monitor``, ``gaia-dq-corrections``. Each runs in ``gaia_runs``."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, entry, job_scope, run_job
from gaia.services.container import Gaia
from gaia.services.publish import CORRECT_JOB, publish_corrections
from gaia.services.quality.drafting import draft_rules
from gaia.services.quality.monitor import monitor
from gaia.services.quality.rules import runnable_rules
from gaia.services.quality.run import run_quality


def job_draft(g: Gaia, *, assets: list[str] | None = None) -> Any:
    return run_job(g, "quality", "gaia-dq-draft", lambda rid: draft_rules(g, assets, run_id=rid), notify=True)


def job_run(g: Gaia, *, assets: list[str] | None = None) -> Any:
    """Deterministic: no gateway is created, so ``gaia_llm_calls`` has nothing for this run."""
    return run_job(g, "quality", "gaia-dq-run", lambda rid: run_quality(g, assets, run_id=rid))


def job_monitor(g: Gaia, *, dq_run_id: str | None = None, sender: Any = None) -> Any:
    return run_job(
        g, "quality", "gaia-dq-monitor", lambda rid: monitor(g, dq_run_id, job_run_id=rid, sender=sender)
    )


def job_corrections(g: Gaia) -> Any:
    """Corrections someone approved or took back, right after it, without waiting for ``gaia-core-publish``."""
    return run_job(g, "quality", CORRECT_JOB, lambda _rid: publish_corrections(g))


@entry
def draft_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_draft(g, assets=job_scope(a)[0]))


@entry
def run_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_run(g, assets=job_scope(a)[0]))


@entry
def corrections_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_corrections(g))


@entry
def monitor_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_monitor(g))


@entry
def export_dqx_main(argv: list[str] | None = None) -> None:
    """Writes ``<out>/<asset>.dqx.yaml`` for each asset with approved rules (``--out`` is a folder)."""
    import sys
    from pathlib import Path

    from gaia.services.quality.dqx import export_dqx

    out = "."
    args = list(sys.argv[1:] if argv is None else argv)
    if "--out" in args:
        i = args.index("--out")
        out = args[i + 1]
        del args[i : i + 2]
    g, _ = _build(args)
    folder = Path(out)
    folder.mkdir(parents=True, exist_ok=True)
    assets = sorted({r["asset_id"] for r in runnable_rules(g.store)})
    for a in assets:
        (folder / f"{a}.dqx.yaml").write_text(export_dqx(g, a))
    print({"exported": assets, "folder": str(folder)})
