"""Job identity and triggering other GAIA jobs through the Databricks SDK."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

log = logging.getLogger(__name__)


class DatabricksRuntime:
    def __init__(self, workspace: Any) -> None:
        self.w = workspace
        self._me: str | None = None

    def current_principal(self) -> str:
        if self._me is None:
            me = self.w.current_user.me()
            self._me = str(me.user_name or me.display_name or me.id)
        return self._me

    def current_groups(self) -> list[str]:
        me = self.w.current_user.me()
        return sorted(g.display for g in (me.groups or []) if getattr(g, "display", None))

    def secret(self, scope: str, key: str) -> str:
        from gaia.adapters.databricks.bi import secret

        return secret(self.w, scope, key)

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

    def trigger_job(self, job_name: str, params: dict[str, str] | None = None) -> str | None:
        """Run the job named ``job_name`` now. Returns the run id, or None if no such job is deployed."""
        job_id = self._job_id(job_name)
        if job_id is None:
            log.warning("job %s is not deployed; skipped", job_name)
            return None
        waiter = self.w.jobs.run_now(job_id=job_id, job_parameters=params or None)
        run_id = getattr(waiter, "run_id", None)
        if run_id is None and getattr(waiter, "response", None) is not None:
            run_id = waiter.response.run_id
        return str(run_id) if run_id is not None else None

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
        return {"state": "failed", "detail": message or f"{life} {result}".strip()}
