"""Governance jobs (D-170): ``gaia-gov-scan`` (daily) and ``gaia-gov-apply`` (started by an approval)."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, entry, run_job
from gaia.services import governance
from gaia.services.container import Gaia


def job_scan(g: Gaia) -> Any:
    return run_job(
        g, "governance", governance.SCAN_JOB, lambda rid: governance.scan(g, run_id=rid), notify=True
    )


def job_apply(g: Gaia) -> Any:
    return run_job(g, "governance", governance.APPLY_JOB, lambda _rid: governance.apply_approved(g))


@entry
def scan_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_scan(g))


@entry
def apply_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_apply(g))
