"""Every external command the installer runs goes through a ``Runner`` (tests fake one object).

``Databricks`` wraps the CLI calls it needs. The guard refuses anything destructive before it runs.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from gaia.install import APP_NAME


@dataclass
class Result:
    rc: int
    out: str = ""
    err: str = ""

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def json(self) -> Any:
        try:
            return json.loads(self.out) if self.out.strip() else None
        except json.JSONDecodeError:
            return None

    def text(self) -> str:
        return (self.out + "\n" + self.err).strip()


class Runner(Protocol):
    def run(self, args: list[str], *, cwd: Path | None = None) -> Result: ...


class ForbiddenCommand(RuntimeError):
    pass


# The installer never removes, stops or replaces anything, and never touches the demo tools.
FORBIDDEN = (
    "bundle destroy",
    "_teardown",
    "apps delete",
    "apps stop",
    "set-permissions",
    "--force-lock",
    "demo_reset",
    "deployment unbind",
    "put-secret",  # the installer never writes secret values; admins set them in the app (D-155)
    "delete-scope",
    "delete-secret",
    "delete-acl",
)


def guard(args: list[str], cwd: Path | None = None) -> None:
    joined = " ".join(args)
    for bad in FORBIDDEN:
        if bad in joined:
            raise ForbiddenCommand(f"the installer never runs {bad!r}: {joined[:120]}")
    if cwd is not None and cwd.name == "demo":
        raise ForbiddenCommand("the installer never touches the demo bundle")
    if args[:3] == ["databricks", "api", "post"] and not (
        len(args) > 3 and args[3] == "/api/2.0/sql/statements"
    ):
        raise ForbiddenCommand(f"only the SQL statements API may be posted to: {joined[:120]}")


_SECRET_PATTERNS = [
    re.compile(r"dapi[0-9a-f]{32}(-\d+)?"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b(token|password|secret|client_secret)\s*[=:]\s*\S+"),
]


def scrub(text: str) -> str:
    """Strip personal access tokens, bearer tokens, key=value secrets and the values of the token variables."""
    for name in ("DATABRICKS_TOKEN", "DATABRICKS_CLIENT_SECRET", "DATABRICKS_PASSWORD"):
        v = os.environ.get(name, "")
        if len(v) >= 6:
            text = text.replace(v, "<redacted>")
    for pat in _SECRET_PATTERNS:
        text = pat.sub("<redacted>", text)
    return text


class SubprocessRunner:
    """Runs commands for real. ``profile`` / ``host`` pick the workspace; each command is logged (scrubbed)."""

    def __init__(self, *, profile: str = "", host: str = "", log_path: Path | None = None) -> None:
        self.env = dict(os.environ)
        if profile:
            self.env["DATABRICKS_CONFIG_PROFILE"] = profile
        elif host:
            self.env["DATABRICKS_HOST"] = host
        self.log_path = log_path

    def _log(self, line: str) -> None:
        if self.log_path is None:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a") as fh:
            fh.write(scrub(line).rstrip() + "\n")

    def run(self, args: list[str], *, cwd: Path | None = None) -> Result:
        guard(args, cwd)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._log(f"{stamp} $ {' '.join(args)}" + (f"   (in {cwd})" if cwd else ""))
        try:
            p = subprocess.run(args, cwd=cwd, env=self.env, text=True, capture_output=True)
        except FileNotFoundError as e:
            self._log(f"  not found: {e}")
            return Result(127, "", str(e))
        tail = (p.stdout + p.stderr).strip().splitlines()[-15:]
        self._log(f"  rc={p.returncode}\n" + "\n".join("  " + ln for ln in tail))
        return Result(p.returncode, p.stdout, p.stderr)


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    """CLI list output is either a JSON list or an object holding one under ``key``."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        v = data.get(key) or data.get(key.capitalize()) or []
        return [x for x in v if isinstance(x, dict)]
    return []


class SqlFailed(RuntimeError):
    pass


class Databricks:
    """Typed helpers over the Databricks CLI. Read-only except ``bundle``, the grant runs and the thumbnail."""

    def __init__(self, runner: Runner, *, root: Path, poll_seconds: float = 3.0) -> None:
        self.r = runner
        self.root = root
        self.poll = poll_seconds
        self.allowed_sql: set[str] = set()  # statements from grant files (the only non-SELECT SQL allowed)

    def cli(self, *args: str, cwd: Path | None = None) -> Result:
        return self.r.run(["databricks", *args], cwd=cwd)

    def get(self, *args: str) -> tuple[Result, Any]:
        r = self.cli(*args, "-o", "json")
        return r, r.json() if r.ok else None

    # -- identity and workspace ----------------------------------------------------------------------
    def version(self) -> str:
        r = self.cli("--version")
        m = re.search(r"v?(\d+\.\d+\.\d+)", r.out)
        return m.group(1) if r.ok and m else ""

    def auth(self) -> tuple[Result, Any]:
        return self.get("auth", "describe")

    def me(self) -> tuple[Result, Any]:
        return self.get("current-user", "me")

    def metastore(self) -> tuple[Result, Any]:
        return self.get("metastores", "current")

    def metastore_summary(self) -> tuple[Result, Any]:
        return self.get("metastores", "summary")

    def apps_available(self) -> Result:
        return self.cli("apps", "list", "--limit", "1", "-o", "json")

    def warehouse(self, wh: str) -> tuple[Result, Any]:
        return self.get("warehouses", "get", wh)

    def warehouse_permissions(self, wh: str) -> tuple[Result, Any]:
        return self.get("warehouses", "get-permissions", wh)

    def endpoint(self, name: str) -> tuple[Result, Any]:
        return self.get("serving-endpoints", "get", name)

    def catalog(self, name: str) -> tuple[Result, Any]:
        return self.get("catalogs", "get", name)

    def schema(self, full: str) -> tuple[Result, Any]:
        return self.get("schemas", "get", full)

    def system_schemas(self, metastore_id: str) -> tuple[Result, list[dict[str, Any]]]:
        r, data = self.get("system-schemas", "list", metastore_id)
        return r, _rows(data, "schemas")

    def table_exists(self, full: str) -> bool | None:
        """True / False, or None when the caller can't tell (no access)."""
        r, data = self.get("tables", "exists", full)
        if not r.ok:
            return False if "does not exist" in r.text().lower() or "not_found" in r.text().lower() else None
        return bool((data or {}).get("table_exists"))

    def effective_privileges(self, kind: str, full: str, principal: str) -> set[str] | None:
        """Effective privileges of ``principal`` on a securable; None when they can't be read."""
        r, data = self.get("grants", "get-effective", kind, full, "--principal", principal)
        if not r.ok:
            return None
        out: set[str] = set()
        for a in _rows(data, "privilege_assignments"):
            for p in a.get("privileges") or []:
                out.add(str(p.get("privilege", "")).upper())
        return out

    def app(self) -> dict[str, Any] | None:
        r, data = self.get("apps", "get", APP_NAME)
        return data if r.ok and isinstance(data, dict) else None

    def jobs_by_name(self, name: str) -> list[dict[str, Any]]:
        """Jobs with this exact name, each with ``settings.run_as`` filled from ``jobs get``."""
        r, data = self.get("jobs", "list", "--name", name)
        jobs = _rows(data, "jobs") if r.ok else []
        out = []
        for j in jobs:
            g, full = self.get("jobs", "get", str(j.get("job_id")))
            out.append(full if g.ok and isinstance(full, dict) else j)
        return out

    def service_principal(self, app_id: str) -> list[dict[str, Any]]:
        r, data = self.get("service-principals", "list", "--filter", f'applicationId eq "{app_id}"')
        return _rows(data, "resources") if r.ok else []

    def installed_modules(self, state_fq: str, warehouse_id: str) -> list[str] | None:
        """Modules turned on in GAIA (gaia_install); None when the table can't be read."""
        try:
            cat, sch = state_fq.split(".", 1)
            stmt = f"SELECT module FROM `{cat}`.`{sch}`.gaia_install WHERE status = 'installed'"
            rows = self.sql(stmt, warehouse_id)
        except (SqlFailed, ForbiddenCommand):
            return None
        return sorted({str(r[0]) for r in rows if r})

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        r, data = self.get("jobs", "get-run", str(run_id))
        return data if r.ok and isinstance(data, dict) else None

    # -- changes (bundles, grants) --------------------------------------------------------------------
    def bundle(
        self, bundle: str, verb: str, *, target: str, vars: Iterable[str], key: str = "", params: str = ""
    ) -> Result:
        args = ["bundle", verb, *([key] if key else []), "-t", target, *vars]
        if params:
            args += ["--params", params]
        return self.cli(*args, cwd=self.root / "platforms" / "databricks" / bundle)

    def latest_run_id(self, bundle: str, target: str, vars: Iterable[str], key: str) -> str:
        """Fallback when ``bundle run`` printed no run URL: the job's newest run."""
        r = self.cli(
            "bundle",
            "summary",
            "-t",
            target,
            *vars,
            "-o",
            "json",
            cwd=self.root / "platforms" / "databricks" / bundle,
        )
        job_id = (((r.json() or {}).get("resources") or {}).get("jobs") or {}).get(key, {}).get("id")
        if not job_id:
            return ""
        lr, data = self.get("jobs", "list-runs", "--job-id", str(job_id), "--limit", "1")
        runs = _rows(data, "runs") if lr.ok else []
        return str(runs[0].get("run_id", "")) if runs else ""

    def sql(self, stmt: str, warehouse_id: str, *, timeout_s: float = 600) -> list[list[Any]]:
        """One statement through the SQL statements API. Only SELECTs and grant-file statements are allowed."""
        if not stmt.lstrip().upper().startswith("SELECT") and stmt not in self.allowed_sql:
            raise ForbiddenCommand(f"not from a grant file: {stmt[:80]}")
        body = {
            "statement": stmt,
            "warehouse_id": warehouse_id,
            "wait_timeout": "50s",
            "on_wait_timeout": "CONTINUE",
        }
        r = self.cli("api", "post", "/api/2.0/sql/statements", "--json", json.dumps(body))
        data = r.json() if r.ok else None
        if not isinstance(data, dict):
            raise SqlFailed(f"{stmt[:80]}: {r.text()[-300:]}")
        start = time.monotonic()
        while (data.get("status") or {}).get("state") in ("PENDING", "RUNNING"):
            if time.monotonic() - start > timeout_s:
                raise SqlFailed(f"{stmt[:80]}: timed out")
            time.sleep(self.poll)
            g = self.cli("api", "get", f"/api/2.0/sql/statements/{data.get('statement_id')}")
            data = g.json() or {}
        status = data.get("status") or {}
        if status.get("state") != "SUCCEEDED":
            err = (status.get("error") or {}).get("message") or status.get("state") or "failed"
            raise SqlFailed(f"{stmt[:80]}: {err}")
        return [list(x) for x in ((data.get("result") or {}).get("data_array") or [])]


def run_url_id(text: str) -> str:
    """The run id from ``bundle run`` output (``Run URL: ...#job/<job>/run/<id>``, or ``.../runs/<id>``)."""
    m = re.search(r"/runs?/(\d+)", text)
    return m.group(1) if m else ""
