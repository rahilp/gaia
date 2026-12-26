"""One Declarative Automation Bundle per pipeline (spec 12.8): the SQL files, ``databricks.yml`` with the
pipeline, a scheduled job (refresh, then GAIA's checks and harvest), and dev and prod targets."""

from __future__ import annotations

import io
import zipfile
from typing import Any

import yaml

from gaia.domain.pipelines import PipelineSpec
from gaia.services.container import Gaia

CHECKS_JOB, HARVEST_JOB, PRECHECK_JOB = "gaia-pipe-checks", "gaia-pipe-harvest", "gaia-pipe-precheck"


def folder(spec: PipelineSpec) -> str:
    """Where the bundle lives: in the repo (Git) and under ``pipelines.workspace_path`` (decision 5)."""
    return f"pipelines/{key(spec)}"


def key(spec: PipelineSpec) -> str:
    """Folder and branch name: the subject area, plus ``_jobs`` for its SQL-job sibling."""
    return spec.name.removeprefix("gaia_")


def workspace_root(g: Gaia, spec: PipelineSpec, env: str) -> str:
    return f"{g.cfg.pipelines.workspace_path.rstrip('/')}/{key(spec)}/{env}"


def _split(schema: str, fallback: tuple[str, str]) -> tuple[str, str]:
    return tuple(schema.split(".", 1)) if schema and "." in schema else fallback  # type: ignore[return-value]


def databricks_yml(g: Gaia, spec: PipelineSpec, *, version: int, home: PipelineSpec | None = None) -> str:
    """``home``: the pipeline as drafted, when ``spec`` is the one for production. Both targets are always in the
    file, and the dev one must never write to production's schema."""
    p = g.cfg.pipelines
    name = spec.name
    home = home or spec
    dev = (home.catalog, home.schema_)
    prod = _split(g.cfg.pipeline_prod_schema(home.catalog), dev)
    tasks: list[dict] = [
        {
            "task_key": "precheck",
            "run_job_task": {
                "job_id": "${var.gaia_precheck_job}",
                "job_parameters": {"pipeline": spec.pipeline_id},
            },
        },
    ]
    last = ["refresh"]
    if spec.style == "sql_job":
        last = []
        for d in spec.datasets:
            if d.kind != "merge_task":
                continue
            for step, dep in (("check", "precheck"), ("write", f"{d.name}_check")):
                tasks.append(
                    {
                        "task_key": f"{d.name}_{step}",
                        "depends_on": [{"task_key": dep}],
                        "sql_task": {
                            "file": {"path": f"./tasks/{d.name}_{step}.sql"},
                            "warehouse_id": "${var.warehouse_id}",
                        },
                    }
                )
            last.append(f"{d.name}_write")
    else:
        tasks.append(
            {
                "task_key": "refresh",
                "depends_on": [{"task_key": "precheck"}],
                "pipeline_task": {"pipeline_id": f"${{resources.pipelines.{name}.id}}"},
            }
        )
    for task, var in (("checks", "gaia_checks_job"), ("harvest", "gaia_harvest_job")):
        tasks.append(
            {
                "task_key": task,
                "depends_on": [{"task_key": k} for k in last],
                "run_if": "ALL_DONE" if task == "harvest" else "ALL_SUCCESS",
                "run_job_task": {
                    "job_id": f"${{var.{var}}}",
                    "job_parameters": {"pipeline": spec.pipeline_id},
                },
            }
        )
    prod_target: dict = {
        "workspace": {"root_path": workspace_root(g, spec, "prod")},
        "variables": {"catalog": prod[0], "schema": prod[1]},
    }
    if p.run_as_prod:
        prod_target["run_as"] = {"service_principal_name": p.run_as_prod}
    dev_target: dict = {
        "default": True,
        "workspace": {"root_path": workspace_root(g, spec, "dev")},
        "variables": {"catalog": dev[0], "schema": dev[1]},
    }
    if p.run_as_dev:
        dev_target["run_as"] = {"service_principal_name": p.run_as_dev}
    doc: dict[str, Any] = {
        "bundle": {"name": f"gaia-{key(spec).replace('_', '-')}"},
        "variables": {
            "catalog": {"description": "Catalog the pipeline publishes to", "default": dev[0]},
            "schema": {"description": "Schema the pipeline publishes to", "default": dev[1]},
            "gaia_precheck_job": {
                "description": "GAIA's source schema pre-check job",
                "lookup": {"job": PRECHECK_JOB},
            },
            "gaia_checks_job": {
                "description": "GAIA's post-update checks job",
                "lookup": {"job": CHECKS_JOB},
            },
            "gaia_harvest_job": {
                "description": "GAIA's event-log harvest job",
                "lookup": {"job": HARVEST_JOB},
            },
        },
        "resources": {
            "pipelines": {
                name: {
                    "name": name,
                    "catalog": "${var.catalog}",
                    "schema": "${var.schema}",
                    "serverless": True,
                    "root_path": ".",
                    "libraries": [{"glob": {"include": "transformations/**"}}],
                    "configuration": dict(spec.configuration),
                    "tags": {"gaia_pipeline": key(spec), "gaia_version": str(version)},
                }
            },
            "jobs": {
                f"{name}_job": {
                    "name": name,
                    "schedule": {"quartz_cron_expression": spec.schedule, "timezone_id": spec.timezone},
                    "tasks": tasks,
                }
            },
        },
        "targets": {"dev": dev_target, "prod": prod_target},
    }
    head = (
        f"# Generated by GAIA: pipeline {name} v{version} ({spec.subject_area}).\n"
        "# Change it in GAIA, which regenerates it after review; hand edits show up as drift.\n"
    )
    if spec.style == "sql_job":
        del doc["resources"]["pipelines"]
        doc["variables"]["warehouse_id"] = {
            "description": "SQL warehouse the job's SQL tasks run on",
            "default": g.cfg.databricks.warehouse_id or "",
        }
    return head + yaml.safe_dump(doc, sort_keys=False, width=120)


def readme(spec: PipelineSpec, version: int) -> str:
    targets = ", ".join(sorted(d.name for d in spec.published() if d.layer != "validation"))
    return (
        f"# {spec.name} (GAIA pipeline, v{version})\n\n"
        f"Subject area: {spec.subject_area}. Tables: {targets}.\n\n"
        "Generated by GAIA from approved mappings and quality rules. Review and change it in GAIA.\n\n"
        "Deploy: `databricks bundle deploy -t dev` (or `-t prod`). The job runs the pipeline on its schedule, "
        "then GAIA's checks and harvest.\n"
    )


def bundle_files(
    g: Gaia, spec: PipelineSpec, code: dict[str, str], *, version: int, home: PipelineSpec | None = None
) -> dict[str, str]:
    return {
        "databricks.yml": databricks_yml(g, spec, version=version, home=home),
        "README.md": readme(spec, version),
        ".gaia/spec.json": spec.model_dump_json(by_alias=True, indent=1),  # read back for drift
        **code,
    }


def archive(files: dict[str, str], root: str = "") -> bytes:
    """The downloadable bundle (always available, Git or not)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, text in sorted(files.items()):
            # fixed timestamps: the same bundle has the same sha256 in the export log (D-124)
            info = zipfile.ZipInfo(
                f"{root.rstrip('/')}/{path}" if root else path, date_time=(1980, 1, 1, 0, 0, 0)
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, text)
    return buf.getvalue()
