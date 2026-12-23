"""Mapping jobs (spec 10): ``gaia-map-propose``, ``gaia-map-codegen`` and ``gaia-map-match``. Each runs in ``gaia_runs``."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, entry, run_job
from gaia.services.container import Gaia
from gaia.services.mapping.codegen import codegen
from gaia.services.mapping.propose import propose
from gaia.services.matching.run import run as match


def job_propose(g: Gaia, *, projects: list[str] | None = None) -> Any:
    return run_job(
        g, "mapping", "gaia-map-propose", lambda rid: propose(g, projects, run_id=rid), notify=True
    )


def job_codegen(g: Gaia, *, projects: list[str] | None = None) -> Any:
    """Generates and validates code; creates nothing in the customer's schema."""
    return run_job(
        g, "mapping", "gaia-map-codegen", lambda rid: codegen(g, projects, run_id=rid), notify=True
    )


def job_match(g: Gaia, *, target: str = "", force: bool = False) -> Any:
    """Matches records across systems (D-211). Writes a table only for rules a person approved."""
    return run_job(
        g,
        "mapping",
        "gaia-map-match",
        lambda rid: match(g, target=target, force=force, run_id=rid),
        notify=True,
    )


@entry
def propose_main(argv: list[str] | None = None) -> None:
    """``--project`` comes from the job parameter the app sets when it creates a project (D-063)."""
    g, a = _build(argv)
    print(job_propose(g, projects=[a.project] if a.project.strip() else None))


@entry
def codegen_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_codegen(g, projects=[a.project] if a.project.strip() else None))


@entry
def match_main(argv: list[str] | None = None) -> None:
    """``--project`` is one set of rules or one thing to match; ``--force-flag true`` looks at all tables again."""
    g, a = _build(argv)
    print(job_match(g, target=a.project.strip(), force=a.force or a.force_flag.lower() == "true"))
