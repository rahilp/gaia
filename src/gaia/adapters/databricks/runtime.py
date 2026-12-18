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

    def trigger_job(self, job_name: str, params: dict[str, str] | None = None) -> str | None:
        """Run the job named ``job_name`` now. Returns the run id, or None if no such job is deployed.

        The app gets job ids from its resources (``GAIA_JOB_GAIA_CORE_PUBLISH`` etc. in app.yaml), which also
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
            if not jobs:
                log.warning("job %s is not deployed; skipped", job_name)
                return None
            job_id = jobs[0].job_id
        waiter = self.w.jobs.run_now(job_id=job_id, job_parameters=params or None)
        run_id = getattr(waiter, "run_id", None)
        if run_id is None and getattr(waiter, "response", None) is not None:
            run_id = waiter.response.run_id
        return str(run_id) if run_id is not None else None
