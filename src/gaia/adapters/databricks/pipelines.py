"""PipelineOps on Databricks (spec 12.11): bundle files imported to the workspace folder, a serverless pipeline
that globs ``transformations/**``, and a scheduled job (refresh, then GAIA's checks and harvest jobs).

Verified against the Pipelines and Jobs REST APIs and databricks-sdk 0.178 (2026-12-19).
"""

from __future__ import annotations

import base64
import posixpath
from datetime import datetime
from typing import Any

from gaia.domain.pipelines import (
    DeployedRef,
    FullRefreshRefused,
    PipelineEvent,
    PipelineSpec,
    UpdateStatus,
    ValidationResult,
    code_hash,
)

_STATE = {
    "COMPLETED": "COMPLETED",
    "FAILED": "FAILED",
    "CANCELED": "CANCELED",
    "QUEUED": "QUEUED",
    "CREATED": "QUEUED",
    "WAITING_FOR_RESOURCES": "QUEUED",
}
CHECKS_JOB, HARVEST_JOB = "gaia-pipe-checks", "gaia-pipe-harvest"


def _ts(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, int | float):
        return datetime.fromtimestamp(v / 1000)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


class DatabricksPipelineOps:
    def __init__(self, workspace: Any, root: str) -> None:
        self.w = workspace
        self.root = root.rstrip("/")

    # -- files -------------------------------------------------------------------------------------------
    def _folder(self, spec: PipelineSpec, env: str) -> str:
        from gaia.services.pipelines.draft import slug

        return f"{self.root}/{slug(spec.subject_area)}/{env}"

    def _upload(self, folder: str, files: dict[str, str]) -> None:
        from databricks.sdk.service.workspace import ImportFormat

        made: set[str] = set()
        for path, text in sorted(files.items()):
            full = f"{folder}/{path}"
            parent = posixpath.dirname(full)
            if parent not in made:
                self.w.workspace.mkdirs(parent)
                made.add(parent)
            self.w.workspace.import_(
                full,
                content=base64.b64encode(text.encode()).decode(),
                format=ImportFormat.AUTO,
                overwrite=True,
            )

    # -- PipelineOps -------------------------------------------------------------------------------------
    def deploy(self, spec: PipelineSpec, files: dict[str, str], env: str) -> DeployedRef:
        from databricks.sdk.service.pipelines import PathPattern, PipelineLibrary

        spec.order()
        folder = self._folder(spec, env)
        self._upload(folder, files)
        name = spec.name if env == "prod" else f"{spec.name}_{env}"
        args: dict[str, Any] = {
            "name": name,
            "catalog": spec.catalog,
            "schema": spec.schema_,
            "serverless": True,
            "root_path": folder,
            "libraries": [PipelineLibrary(glob=PathPattern(include=f"{folder}/transformations/**"))],
            "configuration": dict(spec.configuration),
            "development": env != "prod",
            "tags": {"gaia_pipeline": spec.pipeline_id, "gaia_env": env},
        }
        existing = [
            p for p in self.w.pipelines.list_pipelines(filter=f"name LIKE '{name}'") if p.name == name
        ]
        if existing:
            pid = existing[0].pipeline_id
            self.w.pipelines.update(pid, **args)
        else:
            pid = self.w.pipelines.create(**args).pipeline_id
        job_id = self._job(spec, name, pid, env)
        return DeployedRef(
            pipeline_id=spec.pipeline_id,
            env=env,
            platform_id=pid,
            job_id=job_id,
            code_hash=code_hash(files),
            spec_hash=spec.spec_hash(),
        )

    def _job_id(self, name: str) -> int | None:
        for j in self.w.jobs.list(name=name):
            return int(j.job_id)
        return None

    def _job(self, spec: PipelineSpec, name: str, pid: str, env: str) -> str | None:
        """The scheduled job; dev deploys get no schedule (a person runs them)."""
        from databricks.sdk.service import jobs as J

        tasks = [J.Task(task_key="refresh", pipeline_task=J.PipelineTask(pipeline_id=pid))]
        for key, job in (("checks", CHECKS_JOB), ("harvest", HARVEST_JOB)):
            jid = self._job_id(job)
            if jid is None:
                continue  # module jobs not installed: the refresh still runs
            tasks.append(
                J.Task(
                    task_key=key,
                    depends_on=[J.TaskDependency(task_key="refresh")],
                    run_if=J.RunIf.ALL_DONE if key == "harvest" else J.RunIf.ALL_SUCCESS,
                    run_job_task=J.RunJobTask(job_id=jid, job_parameters={"pipeline": spec.pipeline_id}),
                )
            )
        settings: dict[str, Any] = {"name": name, "tasks": tasks, "tags": {"gaia_pipeline": spec.pipeline_id}}
        if env == "prod" and spec.schedule:
            settings["schedule"] = J.CronSchedule(
                quartz_cron_expression=spec.schedule, timezone_id=spec.timezone
            )
        jid = self._job_id(name)
        if jid is None:
            return str(self.w.jobs.create(**settings).job_id)
        self.w.jobs.reset(jid, J.JobSettings(**settings))
        return str(jid)

    def validate(self, ref: DeployedRef) -> ValidationResult:
        from gaia.services.pipelines.release import wait

        uid = self.w.pipelines.start_update(ref.platform_id, validate_only=True).update_id
        state = wait(self, ref, uid, timeout_s=1800, poll_s=10)
        errors = (
            []
            if state == "COMPLETED"
            else [e.message for e in self.events(ref) if e.update_id == uid and e.level == "ERROR"]
            or [f"validation {state.lower()}"]
        )
        datasets = sorted(
            {
                e.dataset
                for e in self.events(ref)
                if e.update_id == uid and e.dataset and e.event_type == "flow_definition"
            }
        )
        return ValidationResult(ok=state == "COMPLETED", errors=errors, datasets=datasets, update_id=uid)

    def start_update(self, ref: DeployedRef, full_refresh: list[str] | None = None) -> str:
        if full_refresh:
            spec, _ = self.current_spec(ref)
            names = [d.name for d in spec.published()] if full_refresh == ["*"] else full_refresh
            blocked = [n for n in names if not spec.dataset(n).resettable()]
            if blocked:
                raise FullRefreshRefused(f"full refresh isn't allowed for {', '.join(blocked)}")
            return str(self.w.pipelines.start_update(ref.platform_id, full_refresh_selection=names).update_id)
        return str(self.w.pipelines.start_update(ref.platform_id).update_id)

    def update_status(self, ref: DeployedRef, update_id: str) -> UpdateStatus:
        u = self.w.pipelines.get_update(ref.platform_id, update_id).update
        raw = u.state.value if u and u.state else "QUEUED"
        return UpdateStatus(
            update_id=update_id,
            state=_STATE.get(raw, "RUNNING"),
            started_at=_ts(getattr(u, "creation_time", None)),
            full_refresh=list(getattr(u, "full_refresh_selection", None) or []),
        )

    def events(self, ref: DeployedRef, since: datetime | None = None) -> list[PipelineEvent]:
        out: list[PipelineEvent] = []
        flt = f"timestamp > '{since.isoformat()}'" if since else None
        for e in self.w.pipelines.list_pipeline_events(
            ref.platform_id, filter=flt, order_by=["timestamp asc"]
        ):
            o = e.origin
            out.append(
                PipelineEvent(
                    id=e.id or "",
                    timestamp=_ts(e.timestamp) or datetime.min,
                    event_type=e.event_type or "",
                    update_id=(o.update_id if o else "") or "",
                    dataset=(o.flow_name or o.dataset_name) if o else None,
                    level=e.level.value if e.level else "INFO",
                    message=e.message or "",
                    details=e.as_dict().get("details", {}),
                )
            )
        return out

    def current_spec(self, ref: DeployedRef) -> tuple[PipelineSpec, dict[str, str]]:
        """What's deployed now: GAIA's spec copy plus every file under the pipeline's root folder."""
        from databricks.sdk.service.workspace import ExportFormat, ObjectType

        root = self.w.pipelines.get(ref.platform_id).spec.root_path
        files: dict[str, str] = {}
        stack = [root]
        while stack:
            for o in self.w.workspace.list(stack.pop()):
                if o.object_type == ObjectType.DIRECTORY:
                    stack.append(o.path)
                    continue
                data = self.w.workspace.export(o.path, format=ExportFormat.SOURCE).content or ""
                files[o.path[len(root) + 1 :]] = base64.b64decode(data).decode()
        spec = PipelineSpec.model_validate_json(files.pop(".gaia/spec.json", "{}"))
        return spec, files

    def delete(self, ref: DeployedRef) -> None:
        if ref.job_id:
            self.w.jobs.delete(int(ref.job_id))
        self.w.pipelines.delete(ref.platform_id)
