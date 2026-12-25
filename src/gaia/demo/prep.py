"""DEV AND DEMO ONLY (D-153): the day-before demo prep (docs/DEMO_SCRIPT.md 2.3 and 2.4) as one command.

Never part of a customer install. It refuses unless the run passes ``confirm=prep-demo``, GAIA's schema is
marked dev (``gaia.env=dev``, D-108), the demo catalog carries the GAIA demo marker, and no legal hold is on.

Every decision goes through the app's own model (``AppModel``) and services, as two named stand-ins:
``demo-prep-admin@gaia.demo`` and ``demo-prep-engineer@gaia.demo``. Their rows are stamped
``auth_method=demo_prep`` (unverified) and carry the reason "Demo prep (DEMO_SCRIPT ...)". The real
identity running the prep (the job principal, or ``--as`` locally) grants the stand-in admin; the stand-in
admin grants the stand-in engineer, so nobody grants themselves a role (D-135).

Long work runs in the module jobs: on Databricks they are started like the app starts them and awaited;
locally (``LocalRuntime`` only records a trigger) the same job functions run in this process.

Entry points: ``prep_main`` (wheel ``demo_prep``, job ``gaia-demo-prep`` in the demo bundle) and the CLI
``gaia demo-prep``. Both run ``run_prep``.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import logging
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from gaia.domain import audit_context
from gaia.domain.enums import ActorType, Role
from gaia.domain.review import DEMO_PREP_STAND_IN, Actor
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.leftout import agreeing

log = logging.getLogger(__name__)

CONFIRM = "prep-demo"
PREP_ADMIN = "demo-prep-admin@gaia.demo"
PREP_ENGINEER = "demo-prep-engineer@gaia.demo"
JOB = "gaia-demo-prep"
REASON = "Demo prep (DEMO_SCRIPT {ref})"
SCHEMAS = ("crm", "pos", "erp", "erp2")  # 2.2 step 1
DQ_TABLES = ("crm.mbr_addr", "crm.mbr_mstr", "erp.loc")  # 2.3 step 3; pos.* and erp.cust stay for Act 7
ZIP_TABLE = "crm.mbr_addr"
ZIP_COLUMN = "ZIP5"
ZIP_TARGET = 0.15  # the anomaly is planted once a share this high of ZIP5 is blank (1% -> about 20%)
SALES = "Sales & Finance"
LANDING = "Landing"
WAITING = ("proposed", "needs_owner")
DONE = ("approved", "published")
# (project, target file, sources), in the order 2.3 runs them
ORDER = ("crunchy_order", "order.yaml", ("pos.txn_hdr", "erp.loc"))
CUSTOMER_PROJECTS = (
    ("customer_account", "customer_account.yaml", ("erp2.cust_hdr", "erp2.cust_addr")),
    ("customer_master", "customer_master.yaml", ("erp.cust", "erp2.cust_hdr")),
    ("crunchy_customer", "customer.yaml", ("crm.mbr_mstr", "crm.mbr_addr", "erp.cust")),
)
# mapping items of a project, approved in this order (reference tables before the mappings that use them)
MAP_TYPES = (
    ("map_branch", "gaia_map_branches", "branch_id"),
    ("map_join", "gaia_map_joins", "join_id"),
    ("map_filter", "gaia_map_filters", "filter_id"),
    ("map_aggregation", "gaia_map_aggregations", "aggregation_id"),
    ("map_precedence", "gaia_map_precedence", "precedence_id"),
    ("ref_table", "gaia_ref_tables", "ref_table_id"),
    ("mapping", "gaia_mappings", "mapping_id"),
)
DB_JOBS = (
    "gaia-core-discover",
    "gaia-dq-draft",
    "gaia-dq-run",
    "gaia-kpi-discover",
    "gaia-map-propose",
    "gaia-map-codegen",
    "gaia-pipe-draft",
    "gaia-pipe-validate",
    "gaia-pipe-deploy",
    "gaia-core-publish",
)
AUDIT_JOBS = ("gaia-core-audit-verify", "gaia-core-audit-archive")
SKIP_RETRIES = 30  # a skipped plain job start is retried; with skip_wait_s that covers a 30-minute blocker


class PrepRefused(RuntimeError):
    """A safety check failed; nothing was written."""


class StepFailed(RuntimeError):
    """One step failed; the message says what to do next."""


class RunSkipped(StepFailed):
    """Databricks skipped the run (another run of the job was going): it never started, so starting it again
    is safe."""


class PrepFailed(RuntimeError):
    def __init__(self, message: str, report: PrepReport) -> None:
        super().__init__(message)
        self.report = report


@dataclass
class PrepOptions:
    confirm: str
    demo_catalog: str = "gaia_demo"
    bootstrap: Actor | None = None  # who authorises the stand-ins; None = the runtime identity
    bootstrap_auth: str = ""  # its auth method; "" = the runtime identity's
    prep_admin: str = PREP_ADMIN
    prep_engineer: str = PREP_ENGINEER
    engineer: str = ""  # 2.2 step 4: the presenter's helper logins
    auditor: str = ""
    only: list[str] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)
    from_step: str = ""
    retry: list[str] = field(default_factory=list)  # destructive steps allowed to try again after a failure
    audit_jobs: bool = False
    release_stand_ins: bool = False
    job_timeout_s: int = 7200
    poll_s: int = 20


@dataclass
class StepResult:
    step: str
    status: str = "not run"
    detail: str = ""
    seconds: float = 0.0


@dataclass
class CheckLine:
    act: str
    check: str
    expected: str
    found: str
    ok: bool
    notice: bool = False  # informational: never fails the run


@dataclass
class PrepReport:
    steps: list[StepResult] = field(default_factory=list)
    checks: list[CheckLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def checks_ok(self) -> bool:
        return all(c.ok or c.notice for c in self.checks)


# ---- markers and the demo data ---------------------------------------------------------------------


class Markers(Protocol):
    """Where the dev and demo markers and the demo tables are read (and the ZIP anomaly written)."""

    where: str

    def dev_marked(self) -> bool: ...

    def demo_marked(self, catalog: str) -> bool: ...

    def zip_blank_share(self, catalog: str) -> float: ...

    def plant_zip(self, catalog: str) -> None: ...


class LocalMarkers:
    """Local adapter: the dev tag on GAIA's schema (``gaia demo-mark-dev``) and the demo manifest's marker."""

    where = "local"

    def __init__(self, g: Gaia) -> None:
        self.g = g
        self.engine: Any = g.engine  # LocalSparkEngine: data_dir, sql, refresh

    def dev_marked(self) -> bool:
        from gaia.demo.load import DEV_PROPERTY, DEV_VALUE

        st = self.g.cfg.state
        platform: Any = self.g.extras["platform"]
        return platform.get_tags(f"{st.catalog}.{st.schema_}").get(DEV_PROPERTY) == DEV_VALUE

    def _manifest(self) -> dict[str, Any]:
        path = Path(self.engine.data_dir) / "manifest.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def demo_marked(self, catalog: str) -> bool:
        from gaia.demo.load import MARKER

        m = self._manifest()
        return m.get("marker") == MARKER and m.get("catalog") == catalog

    def zip_blank_share(self, catalog: str) -> float:
        from gaia.domain.assets import AssetRef

        name = self.engine.table_name(AssetRef.parse(f"{catalog}.{ZIP_TABLE}"))
        rows = self.engine.sql(f"SELECT AVG(CASE WHEN ZIP5 IS NULL THEN 1.0 ELSE 0.0 END) AS s FROM {name}")
        return float(rows[0]["s"] or 0) if rows else 0.0

    def plant_zip(self, catalog: str) -> None:
        from gaia.demo.generator import set_zip_blank_rate

        set_zip_blank_rate(Path(self.engine.data_dir), 0.20)
        self.engine.refresh()


class _RunnerTarget:
    """``gaia.demo.load.Target`` reads over GAIA's SQL runner."""

    def __init__(self, runner: Any) -> None:
        self.runner = runner

    def sql(self, statement: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.runner.query(statement)]

    def write_table(self, full_name: str, table: Any) -> None:  # never used by the prep
        raise NotImplementedError

    def write_file(self, path: str, text: str) -> None:
        raise NotImplementedError


class DatabricksMarkers:
    """Databricks: ``DESCRIBE SCHEMA EXTENDED`` for gaia.env=dev and the demo catalog's comment."""

    where = "Databricks"

    def __init__(self, g: Gaia) -> None:
        self.g = g
        self.runner: Any = g.extras["runner"]

    def dev_marked(self) -> bool:
        from gaia.adapters.databricks.sql import quote_name
        from gaia.demo.load import dev_marked

        st = self.g.cfg.state
        rows = self.runner.query(f"DESCRIBE SCHEMA EXTENDED {quote_name(st.catalog, st.schema_)}")
        return dev_marked(v for r in rows for v in dict(r).values())

    def demo_marked(self, catalog: str) -> bool:
        from gaia.demo.load import catalog_state

        return catalog_state(_RunnerTarget(self.runner), catalog) == "demo"

    def zip_blank_share(self, catalog: str) -> float:
        from gaia.adapters.databricks.sql import quote_name

        t = quote_name(catalog, *ZIP_TABLE.split("."))
        rows = self.runner.query(f"SELECT AVG(CASE WHEN ZIP5 IS NULL THEN 1.0 ELSE 0.0 END) AS s FROM {t}")
        return float(next(iter(dict(rows[0]).values())) or 0) if rows else 0.0

    def plant_zip(self, catalog: str) -> None:
        self.runner.execute(zip_update_sql(catalog))


def zip_update_sql(catalog: str) -> str:
    """2.3 step 5: 1% blank ZIPs become about 20%. Only ever on the marked demo catalog."""
    from gaia.adapters.databricks.sql import quote_name

    t = quote_name(catalog, *ZIP_TABLE.split("."))
    return f"UPDATE {t} SET ZIP5 = NULL WHERE ZIP5 IS NOT NULL AND pmod(hash(MBR_ID), 100) < 19"


# ---- running jobs ----------------------------------------------------------------------------------


class PrepRuntime:
    """Wraps ``g.runtime`` for the prep: child runs carry no lineage claim (``requested_by``,
    ``correlation_id``), so verify doesn't look for an app or CLI row behind them (D-112). The prep's own
    ``job:start`` audit row, with the platform run id, is the link. Jobs resolve strictly: never a guess
    between dev copies."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def trigger_job(self, job_name: str, params: dict[str, str] | None = None, **_: Any) -> str | None:
        from gaia.adapters.databricks.runtime import LINEAGE_KEYS

        plain = {k: v for k, v in (params or {}).items() if k not in LINEAGE_KEYS}
        with audit_context.bind(principal=None, requested_by=None, correlation_id=None):
            return self.inner.trigger_job(job_name, plain or None, strict=True)


class JobRunner(Protocol):
    def wait(self, job: str, run_id: str | None, step: str, params: dict[str, str] | None = None) -> None: ...


def _not_deployed(job: str, step: str) -> StepFailed:
    return StepFailed(
        f"{job} isn't deployed (or several dev copies match). Deploy the module's bundle, then re-run with "
        f"FROM={step}."
    )


class DatabricksJobs:
    """Waits for a job run the prep started, then checks Gaia recorded it as succeeded. Never cancels and
    never starts a run again."""

    def __init__(
        self,
        g: Gaia,
        runtime: Any,
        *,
        timeout_s: int = 7200,
        poll_s: int = 20,
        skip_wait_s: int = 60,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.g, self.runtime = g, runtime
        self.timeout_s, self.poll_s, self.skip_wait_s = timeout_s, poll_s, skip_wait_s
        self.sleep, self.clock = sleep, clock

    def wait(self, job: str, run_id: str | None, step: str, params: dict[str, str] | None = None) -> None:
        if not run_id:
            raise _not_deployed(job, step)
        start = self.clock()
        while True:
            st = self.runtime.run_status(run_id)
            if st is None:
                raise StepFailed(
                    f"Couldn't read {job} run {run_id}. Check it in Databricks Jobs; once it has finished, "
                    f"re-run with FROM={step}."
                )
            if st.get("state") == "failed" and st.get("skipped"):
                self.sleep(self.skip_wait_s)  # let the run that blocked it get further before a new start
                raise RunSkipped(
                    f"Databricks skipped {job} run {run_id} (another run of it was going). Wait for that run to "
                    f"finish, then re-run with FROM={step}."
                )
            if st.get("state") == "failed":
                raise StepFailed(
                    f"{job} run {run_id} failed: {st.get('detail') or 'no message'}. Open it in Databricks Jobs "
                    f"(or Home → Activity), fix the cause, then re-run with FROM={step}."
                )
            if st.get("state") == "done":
                break
            if self.clock() - start > self.timeout_s:
                raise StepFailed(
                    f"{job} run {run_id} is still running after {self.timeout_s // 60} min; it keeps running. "
                    f"Re-run with FROM={step} once it finishes: the step is skipped when its work is there."
                )
            self.sleep(self.poll_s)
        rows = self.g.store.select("gaia_runs", {"platform_run_id": str(run_id)})
        if not rows or any(r.get("status") != "succeeded" for r in rows):
            raise StepFailed(
                f"Databricks finished {job} run {run_id} but Gaia recorded no successful run for it. Check "
                f"Home → Activity, then re-run with FROM={step}."
            )


class InProcessJobs:
    """Local adapter: ``LocalRuntime`` only records a trigger, so the job's own functions run here, as the
    runtime identity (never as a stand-in)."""

    def __init__(self, g: Gaia) -> None:
        self.g = g

    def wait(self, job: str, run_id: str | None, step: str, params: dict[str, str] | None = None) -> None:
        from gaia.jobs import core, mapping, pipelines, quality, semantics

        g, p = self.g, params or {}
        project = [p["project"]] if p.get("project") else None
        pid = p.get("pipeline", "")
        fns: dict[str, Callable[[], Any]] = {
            "gaia-core-discover": lambda: (core.job_discover(g), core.job_profile(g), core.job_infer(g)),
            "gaia-dq-draft": lambda: quality.job_draft(g),
            "gaia-dq-run": lambda: (quality.job_run(g), quality.job_monitor(g)),
            "gaia-kpi-discover": lambda: semantics.job_discover(g),
            "gaia-map-propose": lambda: mapping.job_propose(g, projects=project),
            "gaia-map-codegen": lambda: mapping.job_codegen(g, projects=project),
            "gaia-pipe-draft": lambda: pipelines.job_draft(g),
            "gaia-pipe-validate": lambda: pipelines.job_validate(g, pipeline=pid),
            "gaia-pipe-deploy": lambda: pipelines.job_deploy(g, pipeline=pid),
            "gaia-core-publish": lambda: core.job_publish(g),
            "gaia-core-audit-verify": lambda: core.job_audit_verify(g),
            "gaia-core-audit-archive": lambda: core.job_audit_archive(g),
        }
        if job not in fns:
            raise StepFailed(f"{job} has no local equivalent")
        me = _runtime_actor(g)
        with audit_context.bind(
            principal=me,
            auth_method=audit_context.AUTH_LOCAL,
            requested_by=None,
            correlation_id=None,
            reason=None,
            roles=None,
            request_id=None,
        ):
            try:
                fns[job]()
            except Exception as e:
                raise StepFailed(f"{job} failed: {e}. Fix the cause, then re-run with FROM={step}.") from e


def _runtime_actor(g: Gaia) -> str:
    from gaia.services import identity

    return identity.runtime_identity(g).actor.name


# ---- steps -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    name: str
    ref: str  # where it is in DEMO_SCRIPT
    title: str
    opt_in: bool = False


STEPS = (
    Step("roles", "2.2 step 4", "Stand-in and helper roles"),
    Step("scope", "2.2 step 1", "All four demo schemas in scope"),
    Step("describe", "2.3 step 1", "Find and describe tables"),
    Step("dq_draft", "2.3 step 2", "Draft quality rules"),
    Step("dq_approve", "2.3 step 3", "Approve rules for crm.mbr_addr, crm.mbr_mstr, erp.loc"),
    Step("dq_baseline", "2.3 step 4", "Run approved rules three times"),
    Step("zip_anomaly", "2.3 step 5", "Plant the ZIP anomaly"),
    Step("dq_after", "2.3 step 5", "Run approved rules once more"),
    Step("kpi_find", "2.3 step 6", "Find KPIs"),
    Step("kpi_certify", "2.3 step 7", "Certify Active Members v1"),
    Step("order_build", "2.3 step 8 / 2.4", "Build crunchy_order"),
    Step("customer_projects", "2.3 step 9 / 2.4", "Create the three customer projects"),
    Step("pipe_draft", "2.3 step 10", "Draft pipelines"),
    Step("pipe_dev", "2.3 step 11", "Sales & Finance: approve code, deploy to dev"),
    Step("audit", "2.3 step 12", "Run audit verify and archive", opt_in=True),
    Step("release", "D-153", "Revoke the stand-in roles", opt_in=True),
    Step("check", "2.5", "Check what each act needs"),
)
NAMES = [s.name for s in STEPS]
DESTRUCTIVE = {"zip_anomaly", "pipe_dev"}


def split_list(v: str | list[str] | None) -> list[str]:
    """Step lists use ``+`` (``bundle run --params`` splits on commas) or commas."""
    if isinstance(v, list):
        v = "+".join(v)
    return [x.strip() for x in str(v or "").replace(",", "+").split("+") if x.strip()]


def select_steps(only: list[str], skip: list[str], from_step: str) -> list[Step]:
    """The steps to run, in order. ``check`` always runs."""
    names = [*only, *skip, *([from_step] if from_step else [])]
    bad = [n for n in names if n not in NAMES]
    if bad:
        raise ValueError(f"unknown step {', '.join(bad)}; steps are: {', '.join(NAMES)}")
    start = NAMES.index(from_step) if from_step else 0
    out = []
    for i, s in enumerate(STEPS):
        if s.name == "check" or (i >= start and (not only or s.name in only) and s.name not in skip):
            out.append(s)
    return out


class _Prep:
    def __init__(self, g: Gaia, opts: PrepOptions, markers: Markers, runner: JobRunner) -> None:
        self.g, self.opts, self.markers, self.runner = g, opts, markers, runner
        self.cat = opts.demo_catalog
        self.db = g.cfg.adapter == "databricks"
        self.boot, self.boot_auth = _bootstrap(g, opts)
        self._models: dict[str, Any] = {}

    # -- who acts -------------------------------------------------------------------------------------
    def model(self, who: str, auth: str = audit_context.AUTH_DEMO_PREP, actor: Actor | None = None) -> Any:
        from gaia.ui.model import AppModel, remask_on_approval

        if who not in self._models:
            m = AppModel(self.g, actor or Actor(name=who), auth_method=auth)
            if (
                self.db
            ):  # no untracked publish runs: the steps that need it start gaia-core-publish themselves
                m.review.on_approved = lambda t, r: remask_on_approval(self.g, t, r)
            self._models[who] = m
        return self._models[who]

    @contextlib.contextmanager
    def acting(self, who: str, ref: str) -> Iterator[Any]:
        """Decisions as ``who``: the stand-ins are stamped demo_prep; the channel stays job (or cli)."""
        if who == self.boot.name:
            m = self.model(who, self.boot_auth, self.boot)
            auth = self.boot_auth
        else:
            m = self.model(who)
            auth = audit_context.AUTH_DEMO_PREP
        held = sorted(r.value for r in m.review.roles_for(m.actor, None))
        with audit_context.bind(
            principal=who,
            auth_method=auth,
            roles=held,
            reason=REASON.format(ref=ref),
            request_id=audit_context.new_id(),
            correlation_id=None,
            requested_by=None,
        ):
            yield m

    def job(self, step: Step, job: str, params: dict[str, str] | None = None, *, start: Any = None) -> str:
        """Start ``job`` as the prep engineer the way the app does (``start(m)`` overrides how; it may return
        ``(run_id, params)`` when the parameters are only known once started), then wait.

        A plain start that Databricks skipped (it never ran) is started again, up to ``SKIP_RETRIES`` times.
        A custom start can carry a decision with it, so a skip there stops the step instead."""
        for attempt in range(SKIP_RETRIES + 1):
            with self.acting(self.opts.prep_engineer, step.ref) as m:
                run_id = start(m) if start is not None else m.start_job(job, params)
            if isinstance(run_id, tuple):
                run_id, params = run_id
            if not run_id:
                raise _not_deployed(job, step.name)
            try:
                self.runner.wait(job, run_id, step.name, params)
            except RunSkipped:
                if start is not None or attempt == SKIP_RETRIES:
                    raise
                log.info("%s run %s was skipped; starting it again", job, run_id)
                continue
            return str(run_id)
        raise AssertionError("unreachable")

    def publish(self, step: Step) -> str:
        return self.job(step, "gaia-core-publish")

    # -- reads ----------------------------------------------------------------------------------------
    def a(self, short: str) -> str:
        return f"{self.cat}.{short}"

    def cur(self, table: str, where: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if not self.g.store.table_exists(table):
            return []
        return self.g.store.select(table, {**(where or {}), "is_current": True})

    def in_scope(self) -> list[str]:
        """In-scope source tables of the four demo schemas (Gaia's own outputs, like curated.order, aren't)."""
        if not self.g.store.table_exists("gaia_assets"):
            return []
        pats = [self.a(f"{s}.*").lower() for s in SCHEMAS]
        return sorted(
            str(r["asset_id"])
            for r in self.g.store.select("gaia_assets", {"in_scope": True})
            if any(fnmatch.fnmatch(str(r["asset_id"]).lower(), x) for x in pats)
        )

    def project(self, name: str) -> dict[str, Any] | None:
        if not self.g.store.table_exists("gaia_map_projects"):
            return None
        rows = self.g.store.select("gaia_map_projects", {"name": name})
        return rows[0] if rows else None

    def artifact(self, name: str) -> dict[str, Any] | None:
        from gaia.services.mapping.codegen import artifact_id
        from gaia.services.mapping.project import load_project

        if self.project(name) is None:
            return None
        return items.get_current(self.g.store, "map_artifact", artifact_id(load_project(self.g, name)))

    def pipeline(self, name: str) -> dict[str, Any] | None:
        rows = [r for r in self.cur("gaia_pipelines") if r.get("subject_area") == name]
        return rows[0] if rows else None

    def dq_runs(self, asset: str) -> int:
        if not self.g.store.table_exists("gaia_dq_results"):
            return 0
        return len({r["run_id"] for r in self.g.store.select("gaia_dq_results", {"asset_id": asset})})

    def zip_incident(self) -> dict[str, Any] | None:
        if not self.g.store.table_exists("gaia_dq_incidents"):
            return None
        # by the incident's key (a rule on ZIP5, or the ZIP5 null-rate stat), never by the model's wording
        rows = self.g.store.select(
            "gaia_dq_incidents", {"asset_id": self.a(ZIP_TABLE), "status": ["open", "acknowledged"]}
        )
        for r in rows:
            key = str(r.get("rule_id") or "")
            if ZIP_COLUMN.lower() in key.lower().split(":"):
                return r
            rules = self.g.store.select("gaia_dq_rules", {"rule_id": key}) if key else []
            if any(str(x.get("column_name") or "").lower() == ZIP_COLUMN.lower() for x in rules):
                return r
        return None

    def decider(self, row: dict[str, Any]) -> str:
        """Owner-routed items: the stand-in admin (a flagged override, as the presenter's click would be);
        the rest: the stand-in engineer."""
        owner = row.get("assigned_role") == Role.OWNER.value or row.get("status") == "needs_owner"
        return self.opts.prep_admin if owner else self.opts.prep_engineer

    # -- steps: done (detail) or None ------------------------------------------------------------------
    def done_roles(self) -> str | None:
        want = self.grants()
        missing = [g for g in want if not self.holds(g[0], g[1])]
        return None if missing else f"{len(want)} roles held"

    def done_scope(self) -> str | None:
        missing = self.scope_missing()
        return None if missing else "4 demo schemas in scope"

    def done_describe(self) -> str | None:
        assets = self.in_scope()
        pats = [self.a(f"{s}.*") for s in SCHEMAS]
        if not assets or any(not any(fnmatch.fnmatch(a, p) for a in assets) for p in pats):
            return None
        meant = {r["asset_id"] for r in self.cur("gaia_column_meanings")}
        described = {r["asset_id"] for r in self.cur("gaia_table_descriptions")}
        if set(assets) - meant or set(assets) - described:
            return None
        return f"{len(assets)} tables described"

    def done_dq_draft(self) -> str | None:
        assets = self.in_scope()
        ruled = {r["asset_id"] for r in self.cur("gaia_dq_rules")}
        if assets and not set(assets) - ruled:
            return f"rules on {len(assets)} tables"
        runs = {
            r["job"]: r
            for r in sorted(
                self.g.store.select("gaia_runs", {"status": "succeeded"}), key=lambda r: str(r["started_at"])
            )
            if r["job"] in ("gaia-dq-draft", "gaia-core-infer-meanings")
        }
        d, i = runs.get("gaia-dq-draft"), runs.get("gaia-core-infer-meanings")
        if d and i and str(d["started_at"]) >= str(i["started_at"]):
            return "drafted after the last describe"
        return None

    def drafted_rules(self) -> list[dict[str, Any]]:
        """Rules on the 3 prep tables from Draft quality rules. A rule an incident suggests later (the ZIP
        anomaly's) is left for Act 7."""
        keep = {self.a(t) for t in DQ_TABLES}
        return [
            r
            for r in self.cur("gaia_dq_rules")
            if r["asset_id"] in keep and "dq_incident" not in str(r.get("proposed_by") or "")
        ]

    def done_dq_approve(self) -> str | None:
        rows = self.drafted_rules()
        if rows and not any(r["status"] in WAITING for r in rows):
            return f"{sum(r['status'] in DONE for r in rows)} rules approved"
        return None

    def done_dq_baseline(self) -> str | None:
        n = self.dq_runs(self.a(ZIP_TABLE))
        return f"{n} runs" if n >= 3 else None

    def done_zip(self) -> str | None:
        share = self.markers.zip_blank_share(self.cat)
        return f"{share:.0%} of ZIP5 blank" if share >= ZIP_TARGET else None

    def done_dq_after(self) -> str | None:
        inc = self.zip_incident()
        return f"incident open: {inc['summary']}" if inc else None

    def kpi_candidates(self) -> tuple[str, str]:
        return f"{self.a('pos.txn_hdr')}:revenue", f"{self.a('crm.mbr_mstr')}:active_members"

    def done_kpi_find(self) -> str | None:
        ids = {r["candidate_id"] for r in self.cur("gaia_kpi_candidates")}
        return "Revenue and Active Members found" if set(self.kpi_candidates()) <= ids else None

    def active_kpis(self) -> list[dict[str, Any]]:
        return [
            k
            for k in self.cur("gaia_kpis")
            if k.get("source_asset") == self.a("crm.mbr_mstr") and k.get("certified_at")
        ]

    def done_kpi_certify(self) -> str | None:
        ks = [k for k in self.active_kpis() if k["status"] == "published"]
        return f"{ks[0]['name']} published" if ks else None

    def done_order(self) -> str | None:
        art = self.artifact(ORDER[0])
        return f"{art['target_object']} built" if art and art["status"] == "published" else None

    def done_customers(self) -> str | None:
        for name, _, _ in CUSTOMER_PROJECTS:
            p = self.project(name)
            if p is None or not self.cur("gaia_mappings", {"project_id": p["project_id"]}):
                return None
        return "3 projects proposed"

    def done_pipe_draft(self) -> str | None:
        return "both drafted" if self.pipeline(SALES) and self.pipeline(LANDING) else None

    def sales_state(self) -> tuple[str, dict[str, Any] | None, Any]:
        from gaia.services.pipelines import release

        p = self.pipeline(SALES)
        if p is None:
            return "", None, None
        pid = str(p["pipeline_id"])
        art = items.get_current(self.g.store, "pipeline_artifact", f"{pid}:code")
        return pid, art, release.deployed(self.g, pid).get("dev")

    def done_pipe_dev(self) -> str | None:
        _, art, dev = self.sales_state()
        if not art or dev is None or dev.code_hash != art.get("code_hash"):
            return None
        first = (items.loads(art.get("validation_report_json"), {}) or {}).get("first_run") or {}
        return f"in dev: {art['code_hash'][:8]}" if first.get("state") == "COMPLETED" else None

    # -- steps: actions --------------------------------------------------------------------------------
    def grants(self) -> list[tuple[str, str, str, str]]:
        """(principal, role, granted by, reason)."""
        o = self.opts
        out = [
            (o.prep_admin, "admin", self.boot.name, "stand-in admin for the scripted prep"),
            (o.prep_engineer, "engineer", o.prep_admin, "stand-in engineer for the scripted prep"),
        ]
        if o.engineer:
            out.append((o.engineer, "engineer", o.prep_admin, "engineer for the presenter's helper login"))
        if o.auditor:
            out.append((o.auditor, "auditor", o.prep_admin, "auditor for the presenter's helper login"))
        return out

    def holds(self, who: str, role: str) -> bool:
        return any(
            str(r["principal"]).lower() == who.lower()
            and r["role"] == role
            and (r.get("scope_pattern") or "*") == "*"
            for r in self.g.store.select("gaia_roles")
        )

    def run_roles(self, step: Step) -> str:
        done = 0
        for who, role, by, why in self.grants():
            if self.holds(who, role):
                continue
            ref = "2.2 step 4" if who in (self.opts.engineer, self.opts.auditor) else "2.3"
            with self.acting(by, ref) as m:
                m.add_role(who, role, "*", reason=f"{REASON.format(ref=ref)}: {why}")
            done += 1
        return f"{done} granted"

    def scope_missing(self) -> list[str]:
        have = {p.lower() for p in self.g.cfg.scope.include}
        return [p for p in (self.a(f"{s}.*") for s in SCHEMAS) if p.lower() not in have]

    def run_scope(self, step: Step) -> str:
        missing = self.scope_missing()
        if self.db:
            raise StepFailed(
                f"{', '.join(missing)} isn't in scope: put it in gaia.yaml before the reset (2.2 step 1)."
            )
        with self.acting(self.opts.prep_admin, "2.2 step 1") as m:
            m.save_settings(
                "scope",
                {"include": [*self.g.cfg.scope.include, *missing]},
                note=f"{REASON.format(ref='2.2 step 1 / Appendix D')}: erp2 in scope",
            )
        return f"added {', '.join(missing)}"

    def run_describe(self, step: Step) -> str:
        rid = self.job(step, "gaia-core-discover")
        return f"run {rid}; meanings and descriptions left for Act 4"

    def run_dq_draft(self, step: Step) -> str:
        return f"run {self.job(step, 'gaia-dq-draft')}"

    def run_dq_approve(self, step: Step) -> str:
        bulk = single = 0
        for t in DQ_TABLES:
            asset = self.a(t)
            drafted = {r["rule_id"] for r in self.drafted_rules()}
            thr = self.g.cfg.review.bulk_approve_min_confidence
            with self.acting(self.opts.prep_engineer, step.ref) as m:
                # the app's "Approve all N confident quality rules" for the table, drafted rules only
                sure = [
                    r["item_id"]
                    for r in m.waiting(["dq_rule"], asset)
                    if r["item_id"] in drafted and float(r.get("confidence") or 0) >= thr
                ]
                bulk += len(m.bulk_approve("dq_rule", sure).approved)
                rest = [r for r in m.waiting(["dq_rule"], asset) if r["item_id"] in drafted]
            for r in rest:
                with self.acting(self.decider(r), step.ref) as m:
                    m.approve("dq_rule", r["item_id"], note="Demo prep")
                    single += 1
        return f"{bulk} in bulk, {single} one by one"

    def run_dq_baseline(self, step: Step) -> str:
        n = self.dq_runs(self.a(ZIP_TABLE))
        ids = [self.job(step, "gaia-dq-run") for _ in range(3 - n)]
        return f"runs {', '.join(ids)}"

    def last_attempt_failed(self, entity_type: str, entity_id: str, op: str) -> bool:
        rows = self.g.store.select(
            "gaia_audit_log",
            {"entity_type": entity_type, "entity_id": entity_id, "action": f"platform:{op}"},
            order_by="event_at DESC",
        )
        if not rows:
            return False
        attempts = [r for r in rows if r.get("outcome") == "attempt"]
        last = attempts[0] if attempts else None
        outcome = [
            r
            for r in rows
            if last and (items.loads(r.get("after_json"), {}) or {}).get("attempt") == last["event_id"]
        ]
        return bool(last) and (not outcome or outcome[0].get("outcome") != "done")

    def run_zip(self, step: Step) -> str:
        from gaia.services.platform_writes import platform_write

        if self.dq_runs(self.a(ZIP_TABLE)) < 3:
            raise StepFailed(
                "The anomaly check needs three runs before the change. Run dq_baseline first (or reload the demo: "
                "Appendix B)."
            )
        entity = self.a(ZIP_TABLE)
        if (
            self.last_attempt_failed("demo", entity, "demo_plant_anomaly")
            and "zip_anomaly" not in self.opts.retry
        ):
            raise StepFailed(
                "The last attempt to plant the ZIP anomaly failed or didn't finish. Check the table, then re-run "
                "with FROM=zip_anomaly RETRY=zip_anomaly."
            )
        if not self.markers.demo_marked(self.cat):  # again, right before the write
            raise StepFailed(f"{self.cat} has lost the GAIA demo marker; not changing it.")
        with (
            audit_context.bind(reason=REASON.format(ref=step.ref), roles=None),
            platform_write(
                self.g.store,
                actor=_runtime_actor(self.g),
                entity_type="demo",
                entity_id=entity,
                op="demo_plant_anomaly",
                target={"object": entity, "kind": "table"},
            ) as w,
        ):
            self.markers.plant_zip(self.cat)
            w.note(blank_share=round(self.markers.zip_blank_share(self.cat), 3))
        return f"{self.markers.zip_blank_share(self.cat):.0%} of ZIP5 blank"

    def run_dq_after(self, step: Step) -> str:
        rid = self.job(step, "gaia-dq-run")
        if not self.zip_incident():
            raise StepFailed(
                "No ZIP incident opened: the anomaly needs three runs before it and one after. Check Data quality "
                "→ Fix what fails; reload the demo (Appendix B) if the runs are out of order."
            )
        return f"run {rid}; incident open"

    def run_kpi_find(self, step: Step) -> str:
        rid = self.job(step, "gaia-kpi-discover")
        if not self.done_kpi_find():
            raise StepFailed(
                "Find KPIs ran but didn't find Revenue and Active Members. Check the query history."
            )
        return f"run {rid}"

    def run_kpi_certify(self, step: Step) -> str:
        from gaia.services.semantics.decide import KPIChoice

        _, active = self.kpi_candidates()
        if not self.active_kpis():
            cand = items.get_current(self.g.store, "kpi_candidate", active)
            if cand is None:
                raise StepFailed("No Active Members candidate. Run kpi_find first.")
            with self.acting(self.opts.prep_admin, step.ref) as m:
                m.certify(active, [KPIChoice(name=str(cand["kpi_name"]), variant="v1")], note="Demo prep")
        if not self.done_kpi_certify():
            self.publish(step)
        if not self.done_kpi_certify():
            raise StepFailed("Active Members is certified but not published. See KPI library → Publish.")
        return "Active Members v1 certified and published; Revenue left for Act 9"

    def project_items(self, project_id: str) -> list[tuple[str, dict[str, Any]]]:
        refs: set[str] = set()
        out = []
        for t, table, _ in MAP_TYPES:
            if t == "ref_table":
                rows = [r for r in self.cur(table) if r["ref_table_id"] in refs]
            else:
                rows = self.cur(table, {"project_id": project_id})
            if t == "mapping":
                rows = [r for r in rows if r.get("transform_type") != "unmapped"]
            for r in rows:
                if t == "mapping" and r.get("ref_table_id"):
                    refs.add(str(r["ref_table_id"]))
                if r["status"] in WAITING:
                    out.append((t, r))
        return out

    def run_order(self, step: Step) -> str:
        from gaia.services.mapping.codegen import artifact_id
        from gaia.services.mapping.project import load_project

        name, target, sources = ORDER
        p = self.project(name)
        if p is None:
            self._create_project(step, name, target, sources)
            p = self.project(name)
            assert p is not None
        pid = str(p["project_id"])
        approved = 0
        art = self.artifact(name)
        if not art or art["status"] not in DONE:
            # mapping refs first: the refs of mappings live on the mapping rows
            for t, r in sorted(self.project_items(pid), key=lambda x: [m[0] for m in MAP_TYPES].index(x[0])):
                id_col = next(c for k, _, c in MAP_TYPES if k == t)
                with self.acting(self.decider(r), step.ref) as m:
                    try:
                        agreeing(m.approve, t, r[id_col], note="Demo prep")
                    except ValueError as e:
                        raise StepFailed(
                            f"Couldn't approve {t} {r[id_col]}: {e}. Decide it in Mapping."
                        ) from e
                approved += 1
            if self.artifact(name) is None or (self.artifact(name) or {}).get("status") in (
                "rejected",
                "retired",
            ):
                self.job(step, "gaia-map-codegen", {"project": pid}, start=lambda m: m.generate_code(pid))
            art = self.artifact(name)
            if art is None or art.get("validation_status") != "passed":
                raise StepFailed(
                    f"The generated code for {name} didn't pass validation "
                    f"({(art or {}).get('validation_status')}). See Mapping → Approve and build."
                )
            if art["status"] in WAITING:
                with self.acting(self.opts.prep_engineer, step.ref) as m:
                    agreeing(
                        m.approve,
                        "map_artifact",
                        artifact_id(load_project(self.g, name)),
                        note="Demo prep",
                    )
        if not self.done_order():
            self.publish(step)
        if not self.done_order():
            raise StepFailed(f"{name}'s code is approved but not built. See Mapping → Approve and build.")
        return (
            f"{approved} decisions, code approved, {(self.artifact(name) or {}).get('target_object')} built"
        )

    def _create_project(self, step: Step, name: str, target: str, sources: tuple[str, ...]) -> None:
        """Create the project and propose it (the app's New mapping project), or propose it again."""
        p = self.project(name)
        if p is None:
            text, srcs = target_yaml(target), [self.a(s) for s in sources]

            def create(m: Any) -> tuple[Any, dict[str, str]]:
                made = m.create_mapping_project(name, text, srcs)
                return made["run_id"], {"project": made["project_id"]}

            self.job(step, "gaia-map-propose", start=create)
            return
        pid = str(p["project_id"])
        self.job(step, "gaia-map-propose", {"project": pid}, start=lambda m: m.propose_project(pid))

    def run_customers(self, step: Step) -> str:
        made = []
        for name, target, sources in CUSTOMER_PROJECTS:
            p = self.project(name)
            if p is not None and self.cur("gaia_mappings", {"project_id": p["project_id"]}):
                continue
            self._create_project(step, name, target, sources)
            made.append(name)
        return f"proposed {', '.join(made)}; decisions left for Act 6"

    def run_pipe_draft(self, step: Step) -> str:
        art = self.artifact(ORDER[0])
        if not art or art["status"] not in DONE:
            raise StepFailed("crunchy_order's code isn't approved yet. Run order_build first.")
        rid = self.job(step, "gaia-pipe-draft")
        if not self.done_pipe_draft():
            raise StepFailed("Draft pipelines ran but Sales & Finance or Landing is missing. See Pipelines.")
        return f"run {rid}; Landing left unapproved"

    def run_pipe_dev(self, step: Step) -> str:
        from gaia.services.pipelines import release

        pid, art, _ = self.sales_state()
        if not pid or art is None:
            raise StepFailed("No Sales & Finance pipeline. Run pipe_draft first.")
        rep = items.loads(art.get("validation_report_json"), {}) or {}
        if rep.get("code_hash") != art.get("code_hash"):
            self.job(
                step,
                "gaia-pipe-validate",
                {"pipeline": pid},
                start=lambda m: m.start_pipeline_job("gaia-pipe-validate", pid),
            )
            art = items.get_current(self.g.store, "pipeline_artifact", f"{pid}:code") or art
        if art["status"] in WAITING:
            if "owner" in (items.loads(art.get("approvals_needed_json"), []) or []):
                with self.acting(self.opts.prep_admin, step.ref) as m:
                    m.review.approve("pipeline_artifact", f"{pid}:code", m.actor, note="Demo prep")
            with self.acting(self.opts.prep_engineer, step.ref) as m:
                m.review.approve(
                    "pipeline_artifact",
                    f"{pid}:code",
                    m.actor,
                    note="Demo prep",
                    exceptions=(DEMO_PREP_STAND_IN,),
                )
        self._settle_release(step, pid)
        last = self.g.store.select(
            "gaia_pipeline_deployments",
            {"pipeline_id": pid, "env": "dev"},
            order_by="deployed_at DESC",
            limit=1,
        )
        if last and last[0].get("result") == "failed" and "pipe_dev" not in self.opts.retry:
            raise StepFailed(
                "The last deploy to dev failed. Read the error on Pipelines → Test in dev, fix it, then re-run with "
                "FROM=pipe_dev RETRY=pipe_dev."
            )
        if release.deployed(self.g, pid).get("dev") is None or not self.done_pipe_dev():
            self.job(
                step,
                "gaia-pipe-deploy",
                {"pipeline": pid},
                start=lambda m: m.start_pipeline_job("gaia-pipe-deploy", pid),
            )
        if not self.done_pipe_dev():
            raise StepFailed(
                "Deploy to dev finished but its first run didn't complete. See Pipelines → Test in dev."
            )
        return f"{pid} approved by {self.opts.prep_engineer}, in dev"

    def _settle_release(self, step: Step, pid: str) -> None:
        """The checks and the schedule are decided too, or Act 8 can't go to production (D-227)."""
        here = {"pipeline_id": pid, "is_current": True}
        open_: list[tuple[str, str]] = [
            ("pipeline_expectation", str(r["expectation_id"]))
            for r in self.g.store.select("gaia_pipeline_expectations", here)
            if r["status"] in WAITING
        ]
        row = next(iter(self.g.store.select("gaia_pipelines", here)), {})
        if row.get("status") in WAITING:
            open_.append(("pipeline", pid))
        if not open_:
            return
        with self.acting(self.opts.prep_engineer, step.ref) as m:
            for kind, iid in open_:
                m.review.approve(kind, iid, m.actor, note="Demo prep", exceptions=(DEMO_PREP_STAND_IN,))

    def run_audit(self, step: Step) -> str:
        if not self.opts.audit_jobs:
            return ""
        ids = []
        for job in AUDIT_JOBS:
            me = _runtime_actor(self.g)
            with audit_context.bind(reason=REASON.format(ref=step.ref), roles=None):
                rid = self.g.runtime.trigger_job(job)
                items.audit(
                    self.g.store,
                    actor=me,
                    actor_type=ActorType.USER if "@" in me else ActorType.SERVICE,
                    entity_type="job",
                    entity_id=job,
                    action="start",
                    after={"run_id": rid},
                )
            if not rid:
                raise _not_deployed(job, step.name)
            self.runner.wait(job, rid, step.name)
            ids.append(str(rid))
        return f"runs {', '.join(ids)}"

    def run_release(self, step: Step) -> str:
        n = 0
        for who, role, by in (
            (self.opts.prep_engineer, "engineer", self.opts.prep_admin),
            (self.opts.prep_admin, "admin", self.boot.name),
        ):
            if not self.holds(who, role):
                continue
            with self.acting(by, step.ref) as m:
                n += m.remove_role(who, role, "*", reason=f"{REASON.format(ref='D-153')}: stand-in released")
        return f"{n} revoked"

    def step_fns(self) -> dict[str, tuple[Callable[[], str | None], Callable[[Step], str]]]:
        return {
            "roles": (self.done_roles, self.run_roles),
            "scope": (self.done_scope, self.run_scope),
            "describe": (self.done_describe, self.run_describe),
            "dq_draft": (self.done_dq_draft, self.run_dq_draft),
            "dq_approve": (self.done_dq_approve, self.run_dq_approve),
            "dq_baseline": (self.done_dq_baseline, self.run_dq_baseline),
            "zip_anomaly": (self.done_zip, self.run_zip),
            "dq_after": (self.done_dq_after, self.run_dq_after),
            "kpi_find": (self.done_kpi_find, self.run_kpi_find),
            "kpi_certify": (self.done_kpi_certify, self.run_kpi_certify),
            "order_build": (self.done_order, self.run_order),
            "customer_projects": (self.done_customers, self.run_customers),
            "pipe_draft": (self.done_pipe_draft, self.run_pipe_draft),
            "pipe_dev": (self.done_pipe_dev, self.run_pipe_dev),
            "audit": (lambda: None, self.run_audit),
            "release": (lambda: None if self.opts.release_stand_ins else "", self.run_release),
        }


def target_yaml(file_name: str) -> str:
    """A demo target model: from the wheel (``gaia/demo/targets``) or the repository's ``demo/targets``."""
    from importlib.resources import files

    packaged = files("gaia.demo").joinpath("targets", file_name)
    if packaged.is_file():
        return packaged.read_text()
    return (Path(__file__).resolve().parents[3] / "demo" / "targets" / file_name).read_text()


def _bootstrap(g: Gaia, opts: PrepOptions) -> tuple[Actor, str]:
    from gaia.services import identity

    if opts.bootstrap is not None:
        auth = opts.bootstrap_auth or audit_context.current().auth_method or audit_context.AUTH_LOCAL
        return opts.bootstrap, auth
    me = identity.runtime_identity(g)
    return me.actor, me.auth_method


# ---- safety --------------------------------------------------------------------------------------


def preflight(g: Gaia, opts: PrepOptions, markers: Markers) -> list[str]:
    """Every reason to refuse, together (``PrepRefused``); returns warnings. Reads only."""
    from gaia.services import retention
    from gaia.services.review import ReviewService

    if opts.confirm != CONFIRM:
        raise PrepRefused(
            f"Refusing: the demo prep acts as stand-in users and must be asked for explicitly. Run it with "
            f"confirm={CONFIRM} (dev and demo workspaces only)."
        )
    cat, st = opts.demo_catalog, g.cfg.state
    why: list[str] = []
    try:
        if not markers.dev_marked():
            hint = (
                "make demo-load-dev marks it"
                if markers.where == "Databricks"
                else "run gaia demo-mark-dev --confirm mark-dev"
            )
            why.append(f"GAIA's schema {st.catalog}.{st.schema_} isn't marked dev (gaia.env=dev): {hint}.")
    except Exception as e:
        why.append(f"Couldn't read the dev marker on {st.catalog}.{st.schema_}: {e}")
    try:
        if not markers.demo_marked(cat):
            hint = "make demo-load-dev" if markers.where == "Databricks" else "make demo-data"
            why.append(f"{cat} doesn't carry the GAIA demo marker: load the demo with {hint}.")
    except Exception as e:
        why.append(f"Couldn't read the demo marker on {cat}: {e}")
    try:
        if retention.legal_hold_on(g):
            why.append("A legal hold is on. The prep never runs under a legal hold.")
    except Exception as e:
        why.append(f"Couldn't check the legal hold: {e}")
    c = g.cfg
    # empty dev_schema means mapping.target_schema; empty metric view / prod schemas mean nothing is written there
    outputs = {
        "mapping.target_schema": c.mapping.target_schema,
        "semantics.metric_view_schema": c.semantics.metric_view_schema or None,
        "pipelines.dev_schema": c.pipelines.dev_schema or c.mapping.target_schema,
        "pipelines.prod_schema": c.pipelines.prod_schema or None,
        **{f"scope.include {p}": p for p in c.scope.include},
    }
    for k, v in outputs.items():
        if v is not None and not str(v).lower().startswith(f"{cat}.".lower()):
            why.append(
                f"{k} is {v or '(empty)'}, outside the demo catalog {cat}; the prep only writes there."
            )
    if st.catalog.lower() == cat.lower():
        why.append(f"GAIA's state lives in the demo catalog {cat}; keep it apart.")
    try:
        mods = set(items.installed_modules(g.store))
        need = {"core", "quality", "mapping", "semantics", "pipelines"}
        if need - mods:
            why.append(f"Install these modules first: {', '.join(sorted(need - mods))}.")
    except Exception as e:
        why.append(f"Couldn't read the installed modules (has setup run?): {e}")
    boot, _ = _bootstrap(g, opts)
    try:
        rv = ReviewService(g.store, domains=lambda: g.cfg.ownership.domains)
        if Role.ADMIN not in rv.roles_for(boot, None):
            why.append(
                f"{boot.name} isn't a Gaia admin: only another admin (or the install file) can create the stand-in "
                "admin (D-135)."
            )
    except Exception as e:
        why.append(f"Couldn't read roles: {e}")
    mine = {p.lower() for p in boot.principals}
    for flag, who in (("--engineer", opts.engineer), ("--auditor", opts.auditor)):
        if who and who.lower() in mine:
            why.append(
                f"{flag} {who} is you (or a group you're in). The prep never grants you a role: its stand-in admin "
                "was created by you, so that would be a self-grant (D-135)."
            )
    for who in (opts.prep_admin, opts.prep_engineer):
        if who.lower() in mine:
            why.append(f"The stand-in {who} can't be you.")
    if opts.auditor:
        held = {
            str(r["role"])
            for r in _roles(g)
            if str(r["principal"]).lower() == opts.auditor.lower() and r["role"] != "auditor"
        }
        if held:
            why.append(
                f"--auditor {opts.auditor} already holds {', '.join(sorted(held))}; an auditor holds no other role."
            )
    if markers.where == "Databricks":
        rt = g.runtime
        jobs = [*DB_JOBS, *(AUDIT_JOBS if opts.audit_jobs else ())]
        missing = [j for j in jobs if getattr(rt, "job_id", lambda *_a, **_k: None)(j, strict=True) is None]
        if missing:
            why.append(f"These jobs aren't deployed (or several dev copies match): {', '.join(missing)}.")
        want = [f"{cat}.{s}.*" for s in SCHEMAS]
        absent = [p for p in want if p.lower() not in {x.lower() for x in c.scope.include}]
        if absent:
            why.append(
                f"{', '.join(absent)} isn't in scope: put it in gaia.yaml before the reset (2.2 step 1)."
            )
    if why:
        raise PrepRefused("The demo prep won't run:\n- " + "\n- ".join(why))
    warn = []
    if not c.pipelines.prod_schema:
        warn.append("pipelines.prod_schema is empty: Act 8's promotion to production has nowhere to go.")
    if not c.pipelines.promotion_second_person:
        warn.append("A second engineer promotes to production is off: Act 8's two-person story changes.")
    if c.publish.overwrite_existing_column_comments or c.descriptions.overwrite_existing:
        warn.append("Replacing comments someone else wrote is on: Act 5 shows a kept comment (2.2 step 7).")
    if len(c.ownership.domains) < 3:
        warn.append("Fewer than three business domains: Act 5 expects Members, Sales & Finance, Operations.")
    if c.pipelines.deploy_mode() != "gaia" and not c.pipelines.git_remote:
        warn.append("Pipelines deploy through Git but no Git remote is set: Act 8 promotion needs one.")
    return warn


def _roles(g: Gaia) -> list[dict[str, Any]]:
    return g.store.select("gaia_roles") if g.store.table_exists("gaia_roles") else []


# ---- the run ---------------------------------------------------------------------------------------


def run_prep(g: Gaia, opts: PrepOptions, *, markers: Markers, runner: JobRunner) -> PrepReport:
    """Preflight, then each selected step in order: skipped when its work is there, stops at the first
    failure (``PrepFailed`` with the report). ``check`` always runs last."""
    steps = select_steps(opts.only, opts.skip, opts.from_step)
    report = PrepReport(warnings=preflight(g, opts, markers))
    chosen = {s.name for s in steps}
    report.steps = [
        StepResult(s.name, "not run" if s.name in chosen else "skipped: --skip/--only/--from") for s in STEPS
    ]
    by = {r.step: r for r in report.steps}
    p = _Prep(g, opts, markers, runner)
    fns = p.step_fns()
    inner = g.runtime
    g.runtime = PrepRuntime(inner)
    failed: StepFailed | None = None
    try:
        for s in steps:
            r = by[s.name]
            if s.name == "check":
                continue
            if s.opt_in and not (opts.audit_jobs if s.name == "audit" else opts.release_stand_ins):
                r.status = "skipped: opt-in"
                continue
            t0 = time.monotonic()
            try:
                done, run = fns[s.name]
                detail = done()
                if detail is not None:
                    r.status, r.detail = "skipped: already done", detail
                    continue
                r.detail = run(s)
                r.status = "done"
            except StepFailed as e:
                r.status, r.detail = "failed", str(e)
                failed = e
                break
            except Exception as e:  # anything else: stop, say where
                r.status, r.detail = (
                    "failed",
                    f"{type(e).__name__}: {e}. Fix it, then re-run with FROM={s.name}.",
                )
                failed = StepFailed(r.detail)
                break
            finally:
                r.seconds = round(time.monotonic() - t0, 1)
    finally:
        g.runtime = inner
    c = by["check"]
    t0 = time.monotonic()
    try:
        report.checks = check_state(g, opts)
        c.status = "done"
        c.detail = f"{sum(x.ok for x in report.checks)} of {len(report.checks)} ok"
    except Exception as e:
        c.status, c.detail = "failed", f"{type(e).__name__}: {e}"
    c.seconds = round(time.monotonic() - t0, 1)
    if failed is not None:
        raise PrepFailed(str(failed), report)
    return report


# ---- what each act needs (2.5) ----------------------------------------------------------------------


def check_state(g: Gaia, opts: PrepOptions) -> list[CheckLine]:
    """The 2.5 checklist and what each act expects to still be open. Reads only."""
    from gaia.services import audit_view, masking_window, retention

    p = _Prep.__new__(_Prep)
    p.g, p.opts, p.cat, p.db = g, opts, opts.demo_catalog, g.cfg.adapter == "databricks"
    p.boot, p.boot_auth = _bootstrap(g, opts)  # on a job: the runtime identity, as _Prep resolves it
    out: list[CheckLine] = []

    def line(act: str, what: str, expected: Any, found: Any, ok: Any, notice: bool = False) -> None:
        out.append(CheckLine(act, what, str(expected), str(found), bool(ok), notice))

    def status(row: dict[str, Any] | None) -> str:
        return str((row or {}).get("status") or "missing")

    def waits(row: dict[str, Any] | None) -> bool:
        return status(row) in WAITING

    # Acts 1, 3 and 4: nothing about the sources is decided yet
    assets = set(p.in_scope())
    means = [r for r in p.cur("gaia_column_meanings") if r["asset_id"] in assets]
    done_m = sum(r["status"] in DONE for r in means)
    wait_m = sum(r["status"] in WAITING for r in means)
    line("1, 4", "source column meanings approved", 0, done_m, done_m == 0)
    line("4", "column meanings waiting", "> 0", wait_m, wait_m > 0)
    st = next((r for r in means if r["asset_id"] == p.a("erp.cust") and r["column_name"] == "STATUS"), None)
    owner = waits(st) and (status(st) == "needs_owner" or (st or {}).get("assigned_role") == "owner")
    line(
        "4",
        "erp.cust STATUS waits for the owner",
        "owner",
        f"{status(st)}/{(st or {}).get('assigned_role')}",
        owner,
    )
    tm = sum(r["status"] in WAITING for r in p.cur("gaia_table_meanings") if r["asset_id"] in assets)
    line("3, 4", "table names waiting", len(assets), tm, tm == len(assets) and tm > 0)
    td = next((r for r in p.cur("gaia_table_descriptions") if r["asset_id"] == p.a("pos.txn_dtl")), None)
    line("4", "pos.txn_dtl description waiting", "waiting", status(td), waits(td))

    # Act 6: the mapping decisions are open; crunchy_order is built
    def proj(name: str) -> str:
        pr = p.project(name)
        return str(pr["project_id"]) if pr else "-"

    fan = [
        j
        for j in p.cur("gaia_map_joins", {"project_id": proj("customer_account")})
        if waits(j) and (j.get("fan_out") or '"summary": "' in str(j.get("fix_json") or ""))
    ]
    line("6", "customer_account repeated-rows join waiting", ">= 1", len(fan), fan)
    prec = [r for r in p.cur("gaia_map_precedence", {"project_id": proj("customer_master")}) if waits(r)]
    line("6", "customer_master precedence rules waiting", ">= 1", len(prec), prec)
    ref = next((r for r in p.cur("gaia_ref_tables") if r.get("name") == "member-status"), None)
    line("6", "member-status reference table waiting", "waiting", status(ref), waits(ref))
    art = p.artifact(ORDER[0])
    line("6", "crunchy_order built", "published", status(art), status(art) == "published")
    br = [r for r in p.cur("gaia_business_rules") if r["status"] in DONE]
    line("6", "business rules approved", 0, len(br), not br)

    # Act 7: rules on pos.* and erp.cust wait; four runs and the ZIP incident
    dq = p.cur("gaia_dq_rules")
    stray = sorted({r["asset_id"] for r in dq if r["status"] in DONE} - {p.a(t) for t in DQ_TABLES})
    line(
        "7",
        "approved rules only on the 3 prep tables",
        "none elsewhere",
        ", ".join(stray) or "none",
        not stray,
    )
    for t in ("pos.txn_hdr", "erp.cust"):
        n = sum(r["status"] in WAITING for r in dq if r["asset_id"] == p.a(t))
        line("7", f"{t} rules waiting", ">= 1", n, n >= 1)
    runs = p.dq_runs(p.a(ZIP_TABLE))
    line("7", "quality runs on crm.mbr_addr", ">= 4", runs, runs >= 4)
    inc = p.zip_incident()
    line("7", "ZIP incident open", "open", (inc or {}).get("summary", "none"), inc)

    # Act 8: the stand-in engineer approved the code, so the presenter can promote it
    pid, sart, dev = p.sales_state() if g.store.table_exists("gaia_pipelines") else ("", None, None)
    rev = str((sart or {}).get("reviewer") or "-")
    line(
        "8",
        "Sales & Finance code approved by",
        opts.prep_engineer,
        rev,
        rev == opts.prep_engineer and rev.lower() != p.boot.name.lower(),
    )
    code = str((sart or {}).get("code_hash") or "")
    line(
        "8",
        "Sales & Finance in dev with this code",
        code[:8] or "-",
        dev.code_hash[:8] if dev else "-",
        dev and code and dev.code_hash == code,
    )
    prod = [
        r
        for r in (
            g.store.select("gaia_pipeline_deployments", {"pipeline_id": pid, "env": "prod"}) if pid else []
        )
        if r.get("result") == "deployed"
    ]
    line("8", "Sales & Finance in production", 0, len(prod), not prod)
    lp = p.pipeline(LANDING)
    lart = items.get_current(g.store, "pipeline_artifact", f"{lp['pipeline_id']}:code") if lp else None
    line("8", "Landing code waiting", "waiting", status(lart), waits(lart))
    second = g.cfg.pipelines.promotion_second_person
    line("8", "a second engineer promotes", "on", "on" if second else "off", second)

    # Act 9: Active Members published; Revenue open
    act = [k for k in p.active_kpis() if k["status"] == "published"]
    line("9", "Active Members certified and published", "published", act[0]["name"] if act else "none", act)
    has_c = g.store.table_exists("gaia_kpi_candidates")
    revc = items.get_current(g.store, "kpi_candidate", f"{p.a('pos.txn_hdr')}:revenue") if has_c else None
    revk = [k for k in p.cur("gaia_kpis") if k.get("source_asset") == p.a("pos.txn_hdr")]
    line(
        "9",
        "Revenue candidate waiting, no Revenue KPIs",
        "waiting, 0",
        f"{status(revc)}, {len(revk)}",
        waits(revc) and not revk,
    )

    # Acts 10 and 11
    want = [(opts.prep_admin, "admin"), (opts.prep_engineer, "engineer")]
    want += [(opts.engineer, "engineer")] if opts.engineer else []
    want += [(opts.auditor, "auditor")] if opts.auditor else []
    held = sum(p.holds(w, r) for w, r in want)
    rel = opts.release_stand_ins
    line("10, 11", "stand-in and helper roles held", len(want), held, held == len(want) or rel, notice=rel)
    stand = {opts.prep_admin.lower(), opts.prep_engineer.lower()}
    mine = {x.lower() for x in p.boot.principals} if p.boot.name else set()
    given = [
        r
        for r in _roles(g)
        if str(r["principal"]).lower() in mine and str(r.get("created_by") or "").lower() in stand
    ]
    line("10, 11", "roles the prep gave the presenter", 0, len(given), not given)
    hold = retention.legal_hold_on(g)
    line("11", "legal hold", "off", "on" if hold else "off", not hold)
    off = masking_window.current(g).masking_off_id
    line("11", "masking window open", "none", off or "none", not off)
    lv = audit_view.integrity(g.store, g).get("last_verify") or {}
    verdict = "Not run" if not lv else ("Passed" if lv.get("passed") else "Failed")
    seals = len(g.store.select("gaia_audit_seals")) if g.store.table_exists("gaia_audit_seals") else 0
    young = verdict == "Not run" or seals == 0  # rows younger than 6 hours aren't sealed yet
    line(
        "11",
        "last audit check, seals",
        "Passed, >= 1",
        f"{verdict}, {seals}",
        verdict != "Failed",
        notice=young and verdict != "Failed",
    )
    n = len(g.store.select(items.QUEUE_VIEW)) if g.store.table_exists(items.QUEUE_VIEW) else 0
    line("1", "decisions waiting (Home headline)", "> 0", n, n > 0)
    return out


def format_table(report: PrepReport) -> str:
    def table(head: list[str], rows: list[list[str]]) -> list[str]:
        w = [
            max(len(head[i]), *(len(r[i]) for r in rows)) if rows else len(head[i]) for i in range(len(head))
        ]
        fmt = " | ".join(f"{{:<{x}}}" for x in w)
        return [fmt.format(*head), "-+-".join("-" * x for x in w), *(fmt.format(*r) for r in rows)]

    out = ["Demo prep (DEV ONLY, D-153)"]
    out += table(
        ["step", "status", "detail", "seconds"],
        [[r.step, r.status, r.detail.replace("\n", " ")[:160], f"{r.seconds:g}"] for r in report.steps],
    )
    if report.checks:
        out += ["", "What each act needs (2.5)"]
        out += table(
            ["act", "check", "expected", "found", "ok"],
            [
                [
                    c.act,
                    c.check,
                    c.expected,
                    c.found[:60],
                    "ok" if c.ok and not c.notice else "notice" if c.notice else "NO",
                ]
                for c in report.checks
            ],
        )
    for w in report.warnings:
        out.append(f"warning: {w}")
    return "\n".join(out)


# ---- entry points --------------------------------------------------------------------------------


def _parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="DEV ONLY: scripted demo prep (DEMO_SCRIPT 2.3/2.4)")
    ap.add_argument("--config", required=True)
    ap.add_argument("--gaia-state", required=True, help="GAIA's catalog.schema")
    ap.add_argument("--demo-catalog", default="gaia_demo")
    ap.add_argument("--confirm", default="")
    for k in (
        "only",
        "skip",
        "from-step",
        "retry",
        "engineer",
        "auditor",
        "requested-by",
        "correlation-id",
        "platform-run-id",
    ):
        ap.add_argument(f"--{k}", default="")
    ap.add_argument("--prep-admin", default=PREP_ADMIN)
    ap.add_argument("--prep-engineer", default=PREP_ENGINEER)
    ap.add_argument("--job-timeout-minutes", default="120")
    ap.add_argument("--audit-jobs", default="false")
    ap.add_argument("--release-stand-ins", default="false")
    return ap.parse_args(argv)


def _flag(v: Any) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _clean(v: Any) -> str:
    s = str(v or "").strip()
    return "" if s.startswith("{{") else s


def options_from(a: Any, confirm: str) -> PrepOptions:
    minutes = _clean(getattr(a, "job_timeout_minutes", "")) or "120"
    return PrepOptions(
        confirm=confirm,
        demo_catalog=_clean(a.demo_catalog) or "gaia_demo",
        prep_admin=_clean(a.prep_admin) or PREP_ADMIN,
        prep_engineer=_clean(a.prep_engineer) or PREP_ENGINEER,
        engineer=_clean(a.engineer),
        auditor=_clean(a.auditor),
        only=split_list(_clean(a.only)),
        skip=split_list(_clean(a.skip)),
        from_step=_clean(a.from_step),
        retry=split_list(_clean(a.retry)),
        audit_jobs=_flag(_clean(a.audit_jobs)),
        release_stand_ins=_flag(_clean(a.release_stand_ins)),
        job_timeout_s=int(float(minutes) * 60),
    )


def record_refusal(g: Gaia, err: Exception) -> None:
    """A Databricks run of the prep must have a Gaia run record, or audit verify reports it as
    ``platform_run_unrecorded``: the refusal is stored as a failed run, as other jobs' refusals are."""
    from gaia.jobs.core import run_job

    def refuse(_rid: str) -> None:
        raise err

    try:
        run_job(g, "demo", JOB, refuse, params={"refused": "true"})
    except Exception as e:
        if e is not err:
            log.warning("couldn't record the refused prep run: %s", e)


def execute(
    g: Gaia, opts: PrepOptions, markers: Markers, runner: JobRunner, *, record_refusals: bool = False
) -> int:
    """Shared by both front ends: refusal 2, failed step 1, a check that doesn't match 3, else 0.
    ``record_refusals`` (the Databricks job): a refusal is also a failed run record; locally it writes nothing."""
    from gaia.jobs.core import run_job

    try:
        steps = select_steps(opts.only, opts.skip, opts.from_step)
        preflight(g, opts, markers)  # reads only
    except (PrepRefused, ValueError) as e:
        print(str(e), file=sys.stderr)
        if record_refusals:
            record_refusal(g, e)
        return 2
    names = "+".join(s.name for s in steps)
    try:
        report = run_job(
            g,
            "demo",
            JOB,
            lambda _rid: run_prep(g, opts, markers=markers, runner=runner),
            params={"steps": names},
        )
    except PrepFailed as e:
        print(format_table(e.report))
        print(f"\nStopped: {e}", file=sys.stderr)
        return 1
    print(format_table(report))
    return 0 if report.checks_ok else 3


def _entry(fn: Callable[[list[str] | None], int]) -> Callable[[list[str] | None], int]:
    from gaia.jobs.core import entry

    return entry(fn)


def prep_main(argv: list[str] | None = None) -> None:
    """Wheel entry point ``demo_prep`` (job ``gaia-demo-prep``)."""
    code = _prep_main(argv)
    if code:
        raise SystemExit(code)


@_entry
def _prep_main(argv: list[str] | None = None) -> int:
    a = _parse(argv)
    from gaia.jobs.core import _build

    state = str(a.gaia_state).strip()
    if state.count(".") != 1:  # a bundle misconfiguration: there is no state to record the run in
        print("--gaia-state must be catalog.schema", file=sys.stderr)
        return 2
    cat, sch = state.split(".")
    argv2 = ["--config", a.config, "--catalog", cat, "--schema", sch]
    for k in ("requested_by", "correlation_id", "platform_run_id"):
        if _clean(getattr(a, k)):
            argv2 += [f"--{k.replace('_', '-')}", _clean(getattr(a, k))]
    g, _ = _build(argv2)
    on_db = g.cfg.adapter == "databricks"
    if a.confirm != CONFIRM:  # before anything is read; on Databricks the refusal is a failed run record
        msg = (
            "DEV ONLY. This runs the day-before demo prep (DEMO_SCRIPT 2.3 and 2.4) as stand-in users "
            f"{PREP_ADMIN} and {PREP_ENGINEER}: roles, discovery, quality rules and runs, the ZIP anomaly, KPIs, "
            f"mapping projects and the Sales & Finance pipeline in dev. Run it again with confirm={CONFIRM}."
        )
        print(msg, file=sys.stderr)
        if on_db:
            record_refusal(g, PrepRefused(msg))
        return 2
    opts = options_from(a, a.confirm)
    if on_db:
        markers: Markers = DatabricksMarkers(g)
        runner: JobRunner = DatabricksJobs(g, g.runtime, timeout_s=opts.job_timeout_s, poll_s=opts.poll_s)
    else:
        markers, runner = LocalMarkers(g), InProcessJobs(g)
    return execute(g, opts, markers, runner, record_refusals=on_db)
