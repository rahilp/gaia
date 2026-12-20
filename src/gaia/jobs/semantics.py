"""Semantics jobs (spec 11): ``gaia-kpi-discover``. Certified KPIs publish through ``gaia-core-publish``."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, entry, run_job
from gaia.services.container import Gaia
from gaia.services.semantics.discover import discover


def job_discover(g: Gaia) -> Any:
    return run_job(g, "semantics", "gaia-kpi-discover", lambda rid: discover(g, run_id=rid), notify=True)


@entry
def discover_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_discover(g))
