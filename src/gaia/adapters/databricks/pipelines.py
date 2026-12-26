"""PipelineOps on Databricks (spec 12.11): bundle files imported to the workspace folder, a serverless pipeline
that globs ``transformations/**``, and a scheduled job (refresh, then GAIA's checks and harvest jobs).

Verified against the Pipelines and Jobs REST APIs and databricks-sdk 0.178 (2026-12-19).
"""

from __future__ import annotations

import base64
import logging
import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import UTC, datetime
from functools import partial
from typing import Any
from urllib.parse import quote

from gaia.domain.connect import IngestRef
from gaia.domain.pipelines import (
    DeployedRef,
    FullRefreshRefused,
    PipelineEvent,
    PipelineSpec,
    UpdateStatus,
    ValidationResult,
    code_hash,
    written_for,
)
from gaia.domain.scrub import plain_error

_STATE = {
    "COMPLETED": "COMPLETED",
    "FAILED": "FAILED",
    "CANCELED": "CANCELED",
    "QUEUED": "QUEUED",
    "CREATED": "QUEUED",
    "WAITING_FOR_RESOURCES": "QUEUED",
}
_GONE = re.compile(r"does not exist|not found|was deleted", re.IGNORECASE)
_TAKEN = re.compile(r"Could not materialize (\S+) because a \w+ table already exists")
_RESOURCE = re.compile(r"^\$\{resources\.pipelines\.(\w+)\.id\}$")
CHECKS_JOB, HARVEST_JOB, PRECHECK_JOB = "gaia-pipe-checks", "gaia-pipe-harvest", "gaia-pipe-precheck"

MOST_FILES = 100  # Databricks: a pipeline that names its files one by one can have this many (2026-12-26)


_LONG_AGO = datetime.min.replace(tzinfo=UTC)


def _ts(v: Any) -> datetime | None:
    """Always with a time zone: the jobs API counts milliseconds and the event log writes text, and one of each
    is subtracted for how long a run took."""
    if v in (None, ""):
        return None
    if isinstance(v, int | float):
        return datetime.fromtimestamp(v / 1000, UTC)
    at = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _why(e: dict[str, Any]) -> str:
    """What went wrong, for an event that carries its reason: Databricks keeps it in ``error.exceptions``, and the
    message alone says only that a flow couldn't be resolved."""
    text = str(e.get("message") or "")
    causes = [str(x["message"]) for x in (e.get("error") or {}).get("exceptions") or [] if x.get("message")]
    if not causes:
        return text
    why = plain_error(causes[0])
    if taken := _TAKEN.search(why):
        name = taken[1].replace("`", "")
        why = (
            f"{name} is already a table that this pipeline didn't make, and a pipeline can't replace it. Choose "
            "another schema for the pipeline's tables under Settings, Modules."
        )
    flow = _short((e.get("origin") or {}).get("flow_name"))
    return f"{flow}: {why}" if flow else why


def _short(name: Any) -> str:
    """``catalog.schema.table`` -> ``table``: the event log writes full names, the spec has the short ones."""
    return str(name or "").replace("`", "").rsplit(".", 1)[-1]


def _details(e: dict[str, Any]) -> dict[str, Any]:
    """The details as Gaia reads them: an update's state on top, expectations with their dataset's short name."""
    d = dict(e.get("details") or {})
    if e.get("event_type") in ("update_progress", "create_update"):
        return dict(d.get(str(e["event_type"])) or d)
    if fp := d.get("flow_progress"):
        dq = dict(fp.get("data_quality") or {})
        dq["expectations"] = [
            {**x, "dataset": _short(x.get("dataset"))} for x in dq.get("expectations") or []
        ]
        return {**d, "flow_progress": {**fp, "data_quality": dq}}
    return d


def _said_once(messages: Iterable[str]) -> list[str]:
    """Each reason once: Databricks reports the same one for the flow and again for the whole run."""
    out: list[str] = []
    for m in messages:
        if any(m in x for x in out):
            continue
        out = [*(x for x in out if x not in m), m]
    return out


def _with_ids(value: Any, ids: dict[str, str]) -> Any:
    """``${resources.pipelines.<name>.id}`` replaced by the id that pipeline got."""
    if isinstance(value, dict):
        return {k: _with_ids(v, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [_with_ids(v, ids) for v in value]
    if isinstance(value, str) and (m := _RESOURCE.match(value)):
        return ids[m.group(1)]
    return value


class DatabricksPipelineOps:
    def __init__(self, workspace: Any, root: str, warehouse_id: str = "") -> None:
        self.w = workspace
        self.root = root.rstrip("/")
        self.warehouse_id = warehouse_id  # sql_job style runs its SQL tasks here

    # -- files -------------------------------------------------------------------------------------------
    def _folder(self, spec: PipelineSpec, env: str) -> str:
        return f"{self.root}/{spec.name.removeprefix('gaia_')}/{env}"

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

    def _walk(self, root: str) -> Iterator[tuple[str, Any]]:
        """Every file in a workspace folder and its folders: (its path below the folder, the object)."""
        from databricks.sdk.service.workspace import ObjectType

        stack = [(root, "")]
        while stack:
            folder, below = stack.pop()
            for o in self.w.workspace.list(folder):
                rel = below + posixpath.basename(str(o.path))
                if o.object_type == ObjectType.DIRECTORY:
                    stack.append((str(o.path), f"{rel}/"))
                else:
                    yield rel, o

    def _text(self, path: str) -> str:
        from databricks.sdk.service.workspace import ExportFormat

        data = self.w.workspace.export(path, format=ExportFormat.SOURCE).content or ""
        return base64.b64decode(data).decode(errors="replace")  # somebody's picture is no reason to stop

    def _clear(
        self, spec: PipelineSpec, folder: str, files: dict[str, str], earlier: Collection[str]
    ) -> list[str]:
        """Delete the files of an earlier version that this one doesn't have: a pipeline runs every file in its
        folder. Only files that Gaia wrote for this pipeline, by their name and first line. Returns the others."""
        others = []
        for path, o in list(self._walk(folder)):
            if path in files:
                continue
            if path in earlier and written_for(spec, self._text(str(o.path))):
                self.w.workspace.delete(str(o.path))
            else:
                others.append(path)
        return sorted(others)

    @staticmethod
    def _source(folder: str, files: dict[str, str], others: list[str]) -> list[dict[str, Any]]:
        """What the pipeline runs: its whole folder, or the files one by one when somebody else's file is in it."""
        if not any(x.startswith("transformations/") for x in others):
            return [{"glob": {"include": f"{folder}/transformations/**"}}]
        own = [f for f in sorted(files) if f.startswith("transformations/")]
        if len(own) > MOST_FILES:
            raise ValueError(
                f"{folder}/transformations has files that Gaia didn't write: {', '.join(others[:5])}. They would run "
                "with this version. Move them to another folder, then try again."
            )
        return [{"glob": {"include": f"{folder}/{f}"}} for f in own]

    # -- PipelineOps -------------------------------------------------------------------------------------
    def deploy(
        self, spec: PipelineSpec, files: dict[str, str], env: str, *, earlier: Collection[str] = ()
    ) -> DeployedRef:
        spec.order()
        folder = self._folder(spec, env)
        self._upload(folder, files)
        others = self._clear(spec, folder, files, earlier)
        name = spec.name if env == "prod" else f"{spec.name}_{env}"
        if spec.style == "sql_job":
            jid = self._sql_job(spec, name, folder, env)
            return DeployedRef(
                pipeline_id=spec.pipeline_id,
                env=env,
                platform_id=f"job:{jid}",
                job_id=jid,
                code_hash=code_hash(files),
                spec_hash=spec.spec_hash(),
                others=others,
            )
        self._schema(spec.catalog, spec.schema_)
        # Raw REST body: the SDK preinstalled on job compute can predate glob libraries and root_path
        body: dict[str, Any] = {
            "name": name,
            "catalog": spec.catalog,
            "schema": spec.schema_,
            "serverless": True,
            "root_path": folder,
            "libraries": self._source(folder, files, others),
            "configuration": dict(spec.configuration),
            "development": env != "prod",
            "tags": {"gaia_pipeline": spec.pipeline_id, "gaia_env": env},
        }
        existing = [
            p for p in self.w.pipelines.list_pipelines(filter=f"name LIKE '{name}'") if p.name == name
        ]
        if existing:
            pid = str(existing[0].pipeline_id)
            self.w.api_client.do("PUT", f"/api/2.0/pipelines/{pid}", body={**body, "id": pid})
        else:
            pid = str(self.w.api_client.do("POST", "/api/2.0/pipelines", body=body)["pipeline_id"])
        job_id = self._job(spec, name, pid, env)
        return DeployedRef(
            pipeline_id=spec.pipeline_id,
            env=env,
            platform_id=pid,
            job_id=job_id,
            code_hash=code_hash(files),
            spec_hash=spec.spec_hash(),
            others=others,
        )

    def _job_id(self, name: str) -> int | None:
        for j in self.w.jobs.list(name=name):
            return int(j.job_id)
        return None

    def _job(self, spec: PipelineSpec, name: str, pid: str, env: str) -> str | None:
        """The scheduled job; dev deploys get no schedule (a person runs them)."""
        from databricks.sdk.service import jobs as J

        params = {"pipeline": spec.pipeline_id}
        tasks = [J.Task(task_key="refresh", pipeline_task=J.PipelineTask(pipeline_id=pid))]
        pre = self._job_id(PRECHECK_JOB)
        if pre is not None:  # source schema pre-check before the refresh (12.9)
            tasks[0].depends_on = [J.TaskDependency(task_key="precheck")]
            tasks.insert(
                0, J.Task(task_key="precheck", run_job_task=J.RunJobTask(job_id=pre, job_parameters=params))
            )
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

    def _sql_job(self, spec: PipelineSpec, name: str, folder: str, env: str) -> str:
        """sql_job style (12.6): a check task, then a write task, per target; no pipeline."""
        from databricks.sdk.service import jobs as J

        if not self.warehouse_id:
            raise ValueError("SQL jobs need a SQL warehouse: set databricks.warehouse_id")
        params = {"pipeline": spec.pipeline_id}
        tasks: list[Any] = []
        pre = self._job_id(PRECHECK_JOB)
        if pre is not None:
            tasks.append(
                J.Task(task_key="precheck", run_job_task=J.RunJobTask(job_id=pre, job_parameters=params))
            )
        last: list[str] = []
        for d in spec.datasets:
            if d.kind != "merge_task":
                continue
            for step in ("check", "write"):
                dep = f"{d.name}_check" if step == "write" else ("precheck" if pre is not None else None)
                tasks.append(
                    J.Task(
                        task_key=f"{d.name}_{step}",
                        depends_on=[J.TaskDependency(task_key=dep)] if dep else None,
                        sql_task=J.SqlTask(
                            warehouse_id=self.warehouse_id,
                            file=J.SqlTaskFile(
                                path=f"{folder}/tasks/{d.name}_{step}.sql", source=J.Source.WORKSPACE
                            ),
                        ),
                    )
                )
            last.append(f"{d.name}_write")
        for key, job in (("checks", CHECKS_JOB), ("harvest", HARVEST_JOB)):
            jid = self._job_id(job)
            if jid is not None:
                tasks.append(
                    J.Task(
                        task_key=key,
                        depends_on=[J.TaskDependency(task_key=k) for k in last],
                        run_if=J.RunIf.ALL_DONE if key == "harvest" else J.RunIf.ALL_SUCCESS,
                        run_job_task=J.RunJobTask(job_id=jid, job_parameters=params),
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
        if ref.platform_id.startswith("job:"):
            # SQL tasks have no validate-only mode; the check task runs first on every run instead.
            spec, _ = self.current_spec(ref)
            return ValidationResult(ok=True, datasets=[d.name for d in spec.datasets])
        from gaia.services.pipelines.release import wait

        uid = self.w.pipelines.start_update(ref.platform_id, validate_only=True).update_id
        state = wait(self, ref, uid, timeout_s=1800, poll_s=10)
        errors = [] if state == "COMPLETED" else self._errors(ref, uid) or [f"validation {state.lower()}"]
        datasets = sorted(
            {
                e.dataset
                for e in self.events(ref)
                if e.update_id == uid and e.dataset and e.event_type == "flow_definition"
            }
        )
        return ValidationResult(ok=state == "COMPLETED", errors=errors, datasets=datasets, update_id=uid)

    def start_update(self, ref: DeployedRef, full_refresh: list[str] | None = None) -> str:
        if ref.platform_id.startswith("job:"):
            if full_refresh:
                raise FullRefreshRefused("SQL jobs merge into existing tables; there's no full refresh")
            return str(self.w.jobs.run_now(int(ref.platform_id[4:])).run_id)
        if full_refresh:
            spec, _ = self.current_spec(ref)
            names = [d.name for d in spec.published()] if full_refresh == ["*"] else full_refresh
            blocked = [n for n in names if not spec.dataset(n).resettable()]
            if blocked:
                raise FullRefreshRefused(f"full refresh isn't allowed for {', '.join(blocked)}")
            tables = spec.with_asides(names)  # by plain name, like the code of the pipeline has them
            return str(
                self.w.pipelines.start_update(ref.platform_id, full_refresh_selection=tables).update_id
            )
        return str(self.w.pipelines.start_update(ref.platform_id).update_id)

    def files(self, path: str) -> list[str]:
        out, todo = [], [path.rstrip("/")]
        while todo:
            for e in self.w.files.list_directory_contents(todo.pop()):
                if e.is_directory:
                    todo.append(str(e.path).rstrip("/"))
                else:
                    out.append(str(e.path).removeprefix(path.rstrip("/") + "/"))
        return out

    def _errors(self, ref: DeployedRef, update_id: str) -> list[str]:
        return _said_once(
            e.message for e in self.events(ref) if e.update_id == update_id and e.level == "ERROR"
        )

    def _schema(self, catalog: str, schema: str) -> None:
        """A pipeline doesn't make the schema it publishes to."""
        from databricks.sdk.errors import NotFound

        try:
            self.w.schemas.get(f"{catalog}.{schema}")
        except NotFound:
            self.w.schemas.create(name=schema, catalog_name=catalog)

    def update_status(self, ref: DeployedRef, update_id: str) -> UpdateStatus:
        if ref.platform_id.startswith("job:"):
            run = self.w.jobs.get_run(int(update_id))
            life = run.state.life_cycle_state.value if run.state and run.state.life_cycle_state else "PENDING"
            result = run.state.result_state.value if run.state and run.state.result_state else ""
            state = (
                ("COMPLETED" if result == "SUCCESS" else "CANCELED" if result == "CANCELED" else "FAILED")
                if life in ("TERMINATED", "INTERNAL_ERROR", "SKIPPED")
                else "QUEUED"
                if life in ("PENDING", "QUEUED", "BLOCKED")
                else "RUNNING"
            )
            return UpdateStatus(
                update_id=update_id,
                state=state,
                started_at=_ts(run.start_time),
                ended_at=_ts(run.end_time) if run.end_time else None,
                error=(run.state.state_message or None) if state == "FAILED" and run.state else None,
            )
        u = self.w.pipelines.get_update(ref.platform_id, update_id).update
        raw = u.state.value if u and u.state else "QUEUED"
        return UpdateStatus(
            update_id=update_id,
            state=_STATE.get(raw, "RUNNING"),
            error=" ".join(self._errors(ref, update_id)) or None if raw == "FAILED" else None,
            started_at=_ts(getattr(u, "creation_time", None)),
            full_refresh=list(getattr(u, "full_refresh_selection", None) or []),
        )

    def events(self, ref: DeployedRef, since: datetime | None = None) -> list[PipelineEvent]:
        out: list[PipelineEvent] = []
        if ref.platform_id.startswith("job:"):
            for r in self.w.jobs.list_runs(job_id=int(ref.platform_id[4:]), limit=25):
                st = self.update_status(ref, str(r.run_id))
                if since is None or (st.started_at and st.started_at > since):
                    out.append(
                        PipelineEvent(
                            id=str(r.run_id),
                            timestamp=st.ended_at or st.started_at or _LONG_AGO,
                            event_type="update_progress",
                            update_id=str(r.run_id),
                            level="ERROR" if st.state == "FAILED" else "INFO",
                            message=st.error or st.state.lower(),
                            details={"state": st.state},
                        )
                    )
            return out
        for e in self._raw_events(ref.platform_id, since):
            o = e.get("origin") or {}
            out.append(
                PipelineEvent(
                    id=str(e.get("id") or ""),
                    timestamp=_ts(e.get("timestamp")) or _LONG_AGO,
                    event_type=str(e.get("event_type") or ""),
                    update_id=str(o.get("update_id") or ""),
                    dataset=_short(o.get("flow_name") or o.get("dataset_name")) or None,
                    level=str(e.get("level") or "INFO"),
                    message=_why(e),
                    details=_details(e),
                )
            )
        return out

    def _raw_events(self, platform_id: str, since: datetime | None) -> Iterator[dict[str, Any]]:
        """Raw REST: the SDK's event class drops ``details``, where the row counts and expectations are."""
        query: dict[str, Any] = {"max_results": 250, "order_by": "timestamp asc"}
        if since:
            query["filter"] = f"timestamp > '{since.isoformat()}'"
        while True:
            page = self.w.api_client.do("GET", f"/api/2.0/pipelines/{platform_id}/events", query=query)
            yield from page.get("events") or []
            if not (token := page.get("next_page_token")):
                return
            query = {"max_results": 250, "page_token": token}

    def current_spec(self, ref: DeployedRef) -> tuple[PipelineSpec, dict[str, str]]:
        """What's deployed now: GAIA's spec copy plus every file under the pipeline's root folder. A file in
        ``transformations/`` that the pipeline's settings leave out doesn't run, so it isn't there."""
        from databricks.sdk.errors import DatabricksError

        runs: list[str] | None = None  # None: the whole folder
        if ref.platform_id.startswith("job:"):
            job = self.w.jobs.get(int(ref.platform_id[4:]))
            first = next(t for t in job.settings.tasks if t.sql_task and t.sql_task.file)
            root = first.sql_task.file.path.rsplit("/tasks/", 1)[0]
        else:
            got = self.w.api_client.do("GET", f"/api/2.0/pipelines/{ref.platform_id}")
            root = got["spec"]["root_path"]
            named = [
                str((x.get("glob") or {}).get("include") or "") for x in got["spec"].get("libraries") or []
            ]
            if named and all(x.startswith(f"{root}/") and "*" not in x for x in named):
                runs = [x[len(root) + 1 :] for x in named]
        files: dict[str, str] = {}
        for path, o in self._walk(root):
            if runs is not None and path not in runs and path.startswith("transformations/"):
                continue
            try:
                files[path] = self._text(str(o.path))
            except DatabricksError:
                if path.startswith(("transformations/", "governance/", "tasks/", ".gaia/")):
                    raise
                logging.getLogger(__name__).info("couldn't read %s, which is not part of the pipeline", path)
        spec = PipelineSpec.model_validate_json(files.pop(".gaia/spec.json", "{}"))
        return spec, files

    def find(self, spec: PipelineSpec, env: str) -> DeployedRef | None:
        name = spec.name if env == "prod" else f"{spec.name}_{env}"
        if spec.style == "sql_job":
            jid = self._job_id(name)
            return (
                DeployedRef(pipeline_id=spec.pipeline_id, env=env, platform_id=f"job:{jid}", job_id=str(jid))
                if jid
                else None
            )
        hit = [p for p in self.w.pipelines.list_pipelines(filter=f"name LIKE '{name}'") if p.name == name]
        if not hit:
            return None
        ref = DeployedRef(pipeline_id=spec.pipeline_id, env=env, platform_id=hit[0].pipeline_id, job_id=None)
        jid = self._job_id(name)
        return ref.model_copy(update={"job_id": str(jid) if jid else None})

    def set_paused(self, ref: DeployedRef, paused: bool) -> None:
        from databricks.sdk.service import jobs as J

        if not ref.job_id:
            return
        job = self.w.jobs.get(int(ref.job_id))
        sched = job.settings.schedule if job.settings else None
        if sched is None:
            return
        sched.pause_status = J.PauseStatus.PAUSED if paused else J.PauseStatus.UNPAUSED
        self.w.jobs.update(int(ref.job_id), new_settings=J.JobSettings(schedule=sched))

    def delete(self, ref: DeployedRef) -> None:
        if ref.job_id:
            self.w.jobs.delete(int(ref.job_id))
        if not ref.platform_id.startswith("job:"):
            self.w.pipelines.delete(ref.platform_id)

    def remove(self, ref: DeployedRef, catalog: str) -> str:
        """Both are checked before either is deleted. A SQL job has no catalog of its own: its tag decides."""
        sql_job = ref.platform_id.startswith("job:")
        job = self._if_there(lambda: self.w.jobs.get(int(ref.job_id or 0))) if ref.job_id else None
        pipe = (
            None
            if sql_job
            else self._if_there(
                lambda: self.w.api_client.do("GET", f"/api/2.0/pipelines/{ref.platform_id}")["spec"]
            )
        )
        if job is None and pipe is None:
            return "gone"
        if job is not None and (job.settings.tags or {}).get("gaia_pipeline") != ref.pipeline_id:
            return "not_ours"
        if pipe is not None and (
            (pipe.get("tags") or {}).get("gaia_pipeline") != ref.pipeline_id
            or str(pipe.get("catalog") or "").lower() != catalog.lower()
        ):
            return "not_ours"
        folder = str((pipe or {}).get("root_path") or "")
        if sql_job and job is not None:
            files = [t.sql_task.file.path for t in job.settings.tasks or [] if t.sql_task and t.sql_task.file]
            folder = files[0].rsplit("/tasks/", 1)[0] if files else ""
        if job is not None:
            self.w.jobs.delete(int(ref.job_id or 0))
        if pipe is not None:
            self.w.pipelines.delete(ref.platform_id)  # its streaming tables and materialized views go too
        if folder.startswith(self.root + "/") and ".." not in folder:
            self._if_there(lambda: self.w.workspace.delete(folder, recursive=True))
        return "removed"

    # -- new systems (D-208) -------------------------------------------------------------------------------
    def connection_type(self, name: str) -> str | None:
        got = self._if_there(
            lambda: self.w.api_client.do("GET", f"/api/2.1/unity-catalog/connections/{quote(name, safe='')}")
        )
        return str(got.get("connection_type") or "") if got else None

    def deploy_ingestion(self, system_id: str, resources: dict[str, Any]) -> IngestRef:
        """Raw REST bodies, as in ``deploy``. Every name is looked up before anything is made, so a pipeline or
        job of the customer's with the same name stops it with nothing created."""
        pipes, jobs = resources["pipelines"], resources["jobs"]
        there: dict[str, str] = {}
        for name in pipes:
            for p in self.w.pipelines.list_pipelines(filter=f"name LIKE '{name}'"):
                if p.name != name:
                    continue
                spec = self.w.api_client.do("GET", f"/api/2.0/pipelines/{p.pipeline_id}")["spec"]
                self._ours(spec.get("tags"), system_id, "pipeline", name)
                there[name] = str(p.pipeline_id)
        (job,) = jobs.values()
        jid = self._job_id(job["name"])
        if jid is not None:
            settings = self.w.api_client.do("GET", "/api/2.2/jobs/get", query={"job_id": jid})["settings"]
            self._ours(settings.get("tags"), system_id, "job", job["name"])
        ids: dict[str, str] = {}
        for name, body in pipes.items():  # the gateway comes first: the load refers to its id
            body = _with_ids(body, ids)
            if name in there:
                pid = there[name]
                self.w.api_client.do("PUT", f"/api/2.0/pipelines/{pid}", body={**body, "id": pid})
            else:
                pid = str(self.w.api_client.do("POST", "/api/2.0/pipelines", body=body)["pipeline_id"])
            ids[name] = pid
        settings = _with_ids(job, ids)
        if jid is None:
            jid = int(self.w.api_client.do("POST", "/api/2.2/jobs/create", body=settings)["job_id"])
        else:
            self.w.api_client.do(
                "POST", "/api/2.2/jobs/reset", body={"job_id": jid, "new_settings": settings}
            )
        return IngestRef(system_id=system_id, pipelines=ids, job_id=str(jid))

    @staticmethod
    def _ours(tags: dict[str, str] | None, system_id: str, what: str, name: str) -> None:
        if (tags or {}).get("gaia_system") != system_id:
            raise ValueError(
                f"A {what} named {name} already exists, and Gaia did not make it. Nothing was changed."
            )

    def remove_ingestion(self, ref: IngestRef, catalog: str) -> str:
        jid = int(ref.job_id or 0)
        job = self._if_there(lambda: self.w.jobs.get(jid)) if jid else None
        specs = {}
        for pid in ref.pipelines.values():
            got = self._if_there(partial(self.w.api_client.do, "GET", f"/api/2.0/pipelines/{pid}"))
            if got is not None:
                specs[pid] = got["spec"]
        if job is None and not specs:
            return "gone"
        if job is not None and (job.settings.tags or {}).get("gaia_system") != ref.system_id:
            return "not_ours"
        for s in specs.values():
            if (s.get("tags") or {}).get("gaia_system") != ref.system_id or str(
                s.get("catalog") or ""
            ).lower() != catalog.lower():
                return "not_ours"
        if job is not None:
            self.w.jobs.delete(jid)
        for pid in specs:
            self.w.pipelines.delete(pid)
        return "removed"

    @staticmethod
    def _if_there(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except Exception as e:
            if _GONE.search(str(e)):
                return None
            raise
