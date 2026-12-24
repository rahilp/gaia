"""Job identity and triggering other GAIA jobs through the Databricks SDK."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_GAIA_JOB = re.compile(r"^(\[.*\] )?gaia-")
LINEAGE_KEYS = ("requested_by", "correlation_id")
_UNRECORDED = {
    "gaia-demo-load",
    "gaia-demo-drop",
}  # jobs that write no gaia_runs record (gaia-demo-prep records every run, refusals too)


WAITING_STATES = {"QUEUED", "PENDING", "BLOCKED", "WAITING_FOR_RETRY"}  # a run that hasn't started its task


_PAUSED = re.compile(r"new runs .{0,120}disabled|quota .{0,40}exceeded|exceeded .{0,40}quota", re.I | re.S)


class JobsPaused(ValueError):
    """Databricks refuses every new run for the account (D-228): said in words, not as a crashed page."""


class DatabricksRuntime:
    def __init__(self, workspace: Any) -> None:
        self.w = workspace
        self._me: str | None = None

    def current_principal(self) -> str:
        if self._me is None:
            me = self.w.current_user.me()
            self._me = str(me.user_name or me.display_name or me.id)
        return self._me

    def principal_kind(self) -> str:
        """A service principal's user name is its application id (a UUID)."""
        return "service_principal" if _UUID.match(self.current_principal()) else "user"

    def current_groups(self) -> list[str]:
        me = self.w.current_user.me()
        return sorted(g.display for g in (me.groups or []) if getattr(g, "display", None))

    def secret(self, scope: str, key: str) -> str:
        from gaia.adapters.databricks.bi import secret

        return secret(self.w, scope, key)

    def put_secret(self, scope: str, key: str, value: str) -> None:
        """Write a secret value (D-155). The value is never logged or returned."""
        self.w.secrets.put_secret(scope=scope, key=key, string_value=value)

    def job_schedule(self, job_name: str) -> dict[str, Any] | None:
        """The deployed schedule of a job: cron, timezone, every_minutes, paused, failure_emails, job_id."""
        job_id = self._job_id(job_name, strict=True)
        if job_id is None:
            return None
        st = self.w.jobs.get(job_id=job_id).settings
        out: dict[str, Any] = {"job_id": job_id, "cron": None, "timezone": "UTC", "every_minutes": None}
        sched = getattr(st, "schedule", None)
        trig = getattr(st, "trigger", None)
        pause = None
        if sched is not None:
            out["cron"], out["timezone"] = sched.quartz_cron_expression, sched.timezone_id or "UTC"
            pause = sched.pause_status
        elif trig is not None and getattr(trig, "periodic", None) is not None:
            unit = str(getattr(trig.periodic.unit, "value", trig.periodic.unit) or "MINUTES")
            mult = {"MINUTES": 1, "HOURS": 60, "DAYS": 1440, "WEEKS": 10080}.get(unit, 1)
            out["every_minutes"] = int(trig.periodic.interval) * mult
            pause = trig.pause_status
        out["paused"] = str(getattr(pause, "value", pause) or "") == "PAUSED"
        mails = getattr(st, "email_notifications", None)
        out["failure_emails"] = list(getattr(mails, "on_failure", None) or [])
        return out

    def set_job_schedule(
        self,
        job_name: str,
        *,
        cron: str | None = None,
        timezone: str | None = None,
        every_minutes: int | None = None,
        paused: bool = False,
        failure_emails: list[str] | None = None,
    ) -> None:
        """A partial update: only the schedule or trigger, its pause status and failure emails change."""
        from databricks.sdk.service import jobs

        job_id = self._job_id(job_name, strict=True)
        if job_id is None:
            raise LookupError(f"{job_name} isn't deployed")
        pause = jobs.PauseStatus.PAUSED if paused else jobs.PauseStatus.UNPAUSED
        new = jobs.JobSettings()
        if every_minutes:
            new.trigger = jobs.TriggerSettings(
                periodic=jobs.PeriodicTriggerConfiguration(
                    interval=int(every_minutes), unit=jobs.PeriodicTriggerConfigurationTimeUnit.MINUTES
                ),
                pause_status=pause,
            )
        elif cron:
            new.schedule = jobs.CronSchedule(
                quartz_cron_expression=cron, timezone_id=timezone or "UTC", pause_status=pause
            )
        if failure_emails is not None:
            new.email_notifications = jobs.JobEmailNotifications(on_failure=list(failure_emails))
        self.w.jobs.update(job_id=job_id, new_settings=new)

    def _job_id(self, job_name: str, *, strict: bool = False) -> int | None:
        """The app gets job ids from its resources (``GAIA_JOB_GAIA_CORE_PUBLISH`` etc. in app.yaml), which also
        works in development mode where deployed job names carry a prefix."""
        env_key = "GAIA_JOB_" + re.sub(r"[^A-Z0-9]", "_", job_name.upper())
        job_id: int | None = int(os.environ[env_key]) if os.environ.get(env_key, "").isdigit() else None
        if job_id is None:
            jobs = list(self.w.jobs.list(name=job_name))
            if not jobs:  # development mode prefixes names: "[dev someone] gaia-dq-draft"
                jobs = [
                    j
                    for j in self.w.jobs.list()
                    if str(getattr(getattr(j, "settings", None), "name", "") or "").endswith(f"] {job_name}")
                ]
            if not jobs or (strict and len(jobs) > 1):  # strict: never guess between dev copies
                return None
            job_id = jobs[0].job_id
        return job_id

    def job_id(self, job_name: str, *, strict: bool = True) -> int | None:
        """The deployed job's id; ``strict``: None when several dev copies match."""
        return self._job_id(job_name, strict=strict)

    def trigger_job(
        self, job_name: str, params: dict[str, str] | None = None, *, strict: bool = False
    ) -> str | None:
        """Run the job named ``job_name`` now. Returns the run id, or None if no such job is deployed (with
        ``strict``, also when it can't be told apart from another dev copy)."""
        job_id = self._job_id(job_name, strict=strict)
        if job_id is None:
            log.warning("job %s is not deployed; skipped", job_name)
            return None
        from gaia.domain import audit_context

        merged = {**audit_context.job_parameters(), **(params or {})}
        try:
            waiter = self.w.jobs.run_now(job_id=job_id, job_parameters=merged or None)
        except Exception as e:
            msg = str(e)
            undefined = "parameter" in msg.lower() and any(
                k in msg for k in ("not defined", "unknown", "Unknown", "INVALID_PARAMETER_VALUE")
            )
            if _PAUSED.search(msg):
                raise JobsPaused(
                    "Databricks isn't starting new jobs for this account right now, usually because the account "
                    "has reached its usage limit. Nothing you saved is lost. Try again later, or ask whoever "
                    "manages the Databricks account to look at its limits."
                ) from e
            if not undefined or not any(k in merged for k in LINEAGE_KEYS):
                raise
            # an older job definition without the lineage parameters (D-112): run it without them
            log.warning("job %s doesn't take the lineage parameters; started without them: %s", job_name, e)
            plain = {k: v for k, v in merged.items() if k not in LINEAGE_KEYS or k in (params or {})}
            waiter = self.w.jobs.run_now(job_id=job_id, job_parameters=plain or None)
        run_id = getattr(waiter, "run_id", None)
        if run_id is None and getattr(waiter, "response", None) is not None:
            run_id = waiter.response.run_id
        return str(run_id) if run_id is not None else None

    def job_waiting(self, job_name: str) -> bool:
        """A run of the job is waiting to start. It has read nothing yet, so it will see whatever is approved
        or undone now, and another run would only repeat its work on compute the customer pays for."""
        job_id = self._job_id(job_name)
        if job_id is None:
            return False
        for run in self.w.jobs.list_runs(job_id=job_id, active_only=True):
            state = getattr(getattr(run, "state", None), "life_cycle_state", None)
            if str(getattr(state, "value", state) or "").upper() in WAITING_STATES:
                return True
        return False

    def active_runs(self) -> list[dict[str, Any]] | None:
        """Every run in the workspace that is queued or going and that the app may see, in one call that uses no
        compute (D-202): job_id, name, run_id, state, params, started_at and whether its schedule started it. None
        when it can't be read."""
        try:
            runs = list(self.w.jobs.list_runs(active_only=True))
        except Exception as e:  # the caller falls back to GAIA's own records
            log.warning("couldn't list the active runs: %s", e)
            return None
        out: list[dict[str, Any]] = []
        for r in runs:
            life = getattr(getattr(r, "state", None), "life_cycle_state", None)
            word = str(getattr(life, "value", life) or "").upper()
            start = getattr(r, "start_time", None)
            trigger = getattr(r, "trigger", None)
            out.append(
                {
                    "job_id": r.job_id,
                    "name": re.sub(r"^\[.*?\] ", "", str(getattr(r, "run_name", "") or "")),
                    "run_id": str(r.run_id),
                    "state": "queued" if word in WAITING_STATES else "running",
                    "params": {
                        str(p.name): str(p.value)
                        for p in getattr(r, "job_parameters", None) or []
                        if getattr(p, "value", None)
                    },
                    "started_at": datetime.fromtimestamp(start / 1000, UTC) if start else None,
                    "scheduled": str(getattr(trigger, "value", trigger) or "") in ("PERIODIC", "CRON"),
                }
            )
        return out

    def last_run(self, job_name: str) -> dict[str, Any] | None:
        """The job's run that is going now, or else its newest, whoever started it: ``run_status`` with its run id
        and start time. None when it never ran, or can't be read for certain."""
        try:
            job_id = self._job_id(job_name, strict=True)
            if job_id is None:
                return None
            # a run asked for while another was going is newer, but skipped
            run = next(iter(self.w.jobs.list_runs(job_id=job_id, active_only=True)), None) or next(
                iter(self.w.jobs.list_runs(job_id=job_id, limit=1)), None
            )
        except Exception as e:  # the caller falls back to what it can see itself
            log.warning("couldn't read the runs of %s: %s", job_name, e)
            return None
        if run is None or run.run_id is None:
            return None
        status = self.run_status(str(run.run_id))
        if status is None:
            return None
        began = datetime.fromtimestamp(run.start_time / 1000, UTC) if run.start_time else None
        return {"run_id": str(run.run_id), "started_at": began, **status}

    def cancel_job(self, job_name: str) -> int | None:
        """Cancel every active run of a job, scheduled or started from the app. Returns how many, or None
        when the job can't be found for certain."""
        job_id = self._job_id(job_name, strict=True)
        if job_id is None:
            return None
        n = 0
        for run in self.w.jobs.list_runs(job_id=job_id, active_only=True):
            if run.run_id is not None:
                self.w.jobs.cancel_run(run_id=run.run_id)
                n += 1
        return n

    def cancel_run(self, platform_run_id: str) -> bool | None:
        """Cancel one platform run. None when the id isn't a Databricks run id."""
        if not str(platform_run_id).isdigit():
            return None
        self.w.jobs.cancel_run(run_id=int(platform_run_id))
        return True

    def job_run_as(self, job_name: str) -> str | None:
        """Who the job runs as (its run_as user or service principal)."""
        job_id = self._job_id(job_name, strict=True)
        if job_id is None:
            return None
        job = self.w.jobs.get(job_id=job_id)
        return getattr(job, "run_as_user_name", None) or None

    def gaia_jobs(self) -> dict[str, str]:
        """Platform job id -> name of every deployed GAIA job that records its runs (dev copies included). The
        demo bundle's jobs don't go through run_job, so they are left out. For run comparison only: a job's
        name proves nothing about who owns it."""
        out: dict[str, str] = {}
        for j in self.w.jobs.list():
            name = str(getattr(getattr(j, "settings", None), "name", "") or "")
            plain = re.sub(r"^\[.*\] ", "", name)
            if _GAIA_JOB.match(name) and plain not in _UNRECORDED and j.job_id is not None:
                out[str(j.job_id)] = plain
        return out

    def run_status(self, run_id: str) -> dict[str, str] | None:
        """A job run's state in plain terms: queued, running, done or failed (with the platform's message)."""
        if not str(run_id).isdigit():
            return None
        try:
            run = self.w.jobs.get_run(run_id=int(run_id))
        except Exception as e:  # the app may not be allowed to read the run; the caller falls back
            log.warning("couldn't read run %s: %s", run_id, e)
            return None
        state = getattr(run, "state", None)
        life = str(getattr(getattr(state, "life_cycle_state", None), "value", "") or "")
        result = str(getattr(getattr(state, "result_state", None), "value", "") or "")
        message = str(getattr(state, "state_message", "") or "")
        if life in ("QUEUED", "PENDING", "BLOCKED", "WAITING_FOR_RETRY"):
            return {"state": "queued"}
        if life in ("RUNNING", "TERMINATING"):
            return {"state": "running"}
        if result == "SUCCESS":
            return {"state": "done"}
        out: dict[str, Any] = {"state": "failed", "detail": message or f"{life} {result}".strip()}
        if life == "SKIPPED":  # never started (e.g. another run of a max_concurrent_runs=1 job was running)
            out["skipped"] = True
        return out
