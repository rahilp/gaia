"""Pipelines jobs (spec 12.13). Each runs in ``gaia_runs``."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, run_job
from gaia.services.container import Gaia
from gaia.services.pipelines.draft import draft


def approved_projects(g: Gaia) -> list[str]:
    return [
        str(r["name"])
        for r in g.store.select("gaia_map_projects")
        if (r.get("status") or "active") == "active"
    ]


def job_draft(g: Gaia, *, projects: list[str] | None = None) -> Any:
    """Drafts code and expectations from approved mappings; deploys nothing."""
    names = projects or approved_projects(g)
    return run_job(g, "pipelines", "gaia-pipe-draft", lambda _rid: draft(g, names), notify=True)


def draft_main(argv: list[str] | None = None) -> None:
    """``--project`` may list several projects, comma-separated; empty = every active project."""
    g, a = _build(argv)
    names = [p.strip() for p in (a.project or "").split(",") if p.strip()]
    print(job_draft(g, projects=names or None))


def job_checks(g: Gaia, *, pipeline: str, update_id: str) -> Any:
    """Post-update task: the pipeline's dataset rules, recorded with run id ``pipe:<update_id>``."""
    from gaia.services.pipelines.checks import post_update

    return run_job(g, "pipelines", "gaia-pipe-checks", lambda _rid: post_update(g, pipeline, update_id))


def checks_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    if not a.pipeline or not a.update_id:
        raise SystemExit("--pipeline and --update-id are required")
    print(job_checks(g, pipeline=a.pipeline, update_id=a.update_id))
