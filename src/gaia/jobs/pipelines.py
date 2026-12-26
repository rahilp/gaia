"""Pipelines jobs (spec 12.13). Each runs in ``gaia_runs``."""

from __future__ import annotations

from typing import Any

from gaia.jobs.core import _build, entry, run_job
from gaia.services import items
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


@entry
def draft_main(argv: list[str] | None = None) -> None:
    """``--project`` may list several projects, comma-separated; empty = every active project."""
    g, a = _build(argv)
    names = [p.strip() for p in (a.project or "").split(",") if p.strip()]
    print(job_draft(g, projects=names or None))


def job_checks(g: Gaia, *, pipeline: str, update_id: str) -> Any:
    """Post-update task: the pipeline's dataset rules, recorded with run id ``pipe:<update_id>``."""
    from gaia.services.pipelines.checks import post_update

    return run_job(g, "pipelines", "gaia-pipe-checks", lambda _rid: post_update(g, pipeline, update_id))


@entry
def checks_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    if not a.pipeline:
        raise SystemExit("--pipeline is required")
    # From the scheduled job the update id isn't known; harvest links the run to its update by time.
    uid = a.update_id or "job-" + items.now().strftime("%Y%m%dT%H%M%S")
    print(job_checks(g, pipeline=a.pipeline, update_id=uid))


def job_validate(g: Gaia, *, pipeline: str) -> Any:
    """Validate-only update in dev plus the cost estimate; writes no data."""
    from gaia.services.pipelines.release import validate

    return run_job(g, "pipelines", "gaia-pipe-validate", lambda _rid: validate(g, pipeline), notify=True)


def job_deploy(g: Gaia, *, pipeline: str) -> Any:
    """Dev deploy and first run, only for approved code."""
    from gaia.services.pipelines.release import deploy_dev

    return run_job(g, "pipelines", "gaia-pipe-deploy", lambda _rid: deploy_dev(g, pipeline), notify=True)


def job_release(g: Gaia, *, pipeline: str) -> Any:
    """Follows the promotion pull request; deploys the merged commit only in ``git_then_gaia`` mode."""
    from gaia.services.pipelines.release import sync_release

    return run_job(g, "pipelines", "gaia-pipe-release", lambda _rid: sync_release(g, pipeline))


def _one(argv: list[str] | None, fn: Any) -> None:
    g, a = _build(argv)
    if not a.pipeline:
        raise SystemExit("--pipeline is required")
    print(fn(g, pipeline=a.pipeline))


@entry
def validate_main(argv: list[str] | None = None) -> None:
    _one(argv, job_validate)


@entry
def deploy_main(argv: list[str] | None = None) -> None:
    _one(argv, job_deploy)


@entry
def release_main(argv: list[str] | None = None) -> None:
    _one(argv, job_release)


def _pids(g: Gaia, pipeline: str) -> list[str]:
    """``pipeline``, or every deployed one; read inside the run so a module-off run skips first."""
    if pipeline:
        return [pipeline]
    return [r["pipeline_id"] for r in g.store.select("gaia_pipelines", {"is_current": True})]


def job_harvest(g: Gaia, *, pipeline: str = "") -> Any:
    """Event log → runs, Quality results, incidents and the cost cap; empty = every deployed pipeline."""
    from gaia.services.pipelines.harvest import harvest

    return run_job(
        g, "pipelines", "gaia-pipe-harvest", lambda _rid: {p: harvest(g, p) for p in _pids(g, pipeline)}
    )


@entry
def harvest_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_harvest(g, pipeline=a.pipeline))


def job_drift(g: Gaia, *, pipeline: str = "") -> Any:
    """Daily: deployed code vs approved code in every environment; release states for CI/CD deploys."""
    from gaia.services.pipelines.drift import check

    return run_job(
        g, "pipelines", "gaia-pipe-drift", lambda _rid: {p: check(g, p) for p in _pids(g, pipeline)}
    )


def job_precheck(g: Gaia, *, pipeline: str) -> Any:
    """Before each scheduled update; fails (so the refresh doesn't run) when a used source column is gone."""
    from gaia.services.pipelines.precheck import precheck

    stats = run_job(g, "pipelines", "gaia-pipe-precheck", lambda _rid: precheck(g, pipeline))
    # a skipped run (module off) returns a dict; what only dev misses doesn't stop the schedule
    if not getattr(stats, "ok", True) and getattr(stats, "stops_schedule", True):
        raise SystemExit(f"source schema changed; pipeline paused: {stats.blocked}")
    return stats


@entry
def drift_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_drift(g, pipeline=a.pipeline))


@entry
def precheck_main(argv: list[str] | None = None) -> None:
    _one(argv, job_precheck)


def job_act(g: Gaia, *, pipeline: str = "") -> Any:
    """Carries out actions people approved in the app: promote, full refresh, restore, unpause (D-093)."""
    from gaia.services.pipelines.requests import carry_out

    stats = run_job(g, "pipelines", "gaia-pipe-act", lambda _rid: carry_out(g, pipeline))
    if getattr(stats, "failed", None):
        raise SystemExit("; ".join(stats.failed.values()))
    return stats


@entry
def act_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    print(job_act(g, pipeline=a.pipeline))
