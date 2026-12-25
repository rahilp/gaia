"""Core jobs (spec 8.10). Each runs inside a ``gaia_runs`` record.

The ``*_main`` functions are the wheel entry points the Databricks bundle calls; they build a ``Gaia``
from ``--config`` and run one job.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import hashlib
import json
import logging
import re
import traceback
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, TypeVar

from gaia.domain import audit_context
from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import access, items, module_setup
from gaia.services.container import Gaia
from gaia.services.discovery import discover, profile_assets, setup_module
from gaia.services.drift import detect_drift
from gaia.services.meanings import infer_meanings
from gaia.services.publish import publish_pending

log = logging.getLogger(__name__)
T = TypeVar("T")


def _principal(g: Gaia) -> str:
    try:
        return str(g.runtime.current_principal())
    except Exception:  # tests and local runs may have no runtime
        return "gaia-job"


# Job parameters recorded with a run (D-112): never config paths, endpoints, reasons or free text.
_PARAM_ALLOW = (
    "module",
    "purge",
    "purge_flag",
    "force",
    "force_flag",
    "asset",
    "project",
    "pipeline",
    "update_id",
    "no_seal",
    "catalog",
    "schema",
)


def job_parameters(args: Any) -> dict[str, Any]:
    """The allow-listed, non-empty parameters of a job or CLI command."""
    out: dict[str, Any] = {}
    for k in _PARAM_ALLOW:
        v = getattr(args, k, None)
        if v in (None, "", False, [], "false"):
            continue
        out[k] = v
    return out


def config_fingerprint(g: Gaia) -> tuple[str, str]:
    """(sha256 of the effective config, settings versions and masking window; those versions as JSON). A run
    that starts while masking is off carries the window id (D-149, D-150)."""
    from gaia.services import masking_window
    from gaia.services import settings as settings_svc

    versions: dict[str, Any] = {}
    try:
        versions = {k: int(v.get("version") or 0) for k, v in settings_svc._latest(g.store).items()}
    except Exception as e:  # no settings table yet
        log.debug("no settings versions: %s", e)
    off = masking_window.current(g).masking_off_id
    if off:
        versions["masking_off_id"] = off
    try:
        cfg = g.cfg.model_dump(mode="json")
    except Exception:
        cfg = {}
    text = json.dumps({"cfg": cfg, "settings": versions, "masking_off_id": off}, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest(), json.dumps(versions, sort_keys=True)


def run_job(
    g: Gaia,
    module: str,
    job: str,
    fn: Callable[[str], T],
    *,
    notify: bool = False,
    params: Mapping[str, Any] | None = None,
    run_id: str | None = None,
) -> T:
    """``notify``: the job proposes review items; afterwards post who has new work (``databricks.notify_webhook``).

    ``gaia_runs`` holds each run's latest status; every change is also appended to ``gaia_run_events`` (D-102).
    The run records who asked, the channel, the correlation id, parameters, the platform run id and a config
    fingerprint (D-112); every row written inside it carries the run and correlation ids."""
    run_id = run_id or items.new_id()
    if _module_off(g, module, job):  # deployed but not turned on: a recorded no-op (D-155)
        fn = _skip(module)  # type: ignore[assignment]
        notify = False
    elif pending := setup_pending(g, job):  # installed, but an admin hasn't finished setup in the app (D-157)
        fn = _skip_setup(pending)  # type: ignore[assignment]
        notify = False
    started = items.now()
    actor = _principal(g)
    ctx = audit_context.current()
    correlation = ctx.correlation_id or run_id
    params = dict(params or g.extras.get("job_parameters") or {})  # type: ignore[call-overload]
    from gaia.services import masking_window

    try:
        masking_window.refresh(g, force=True)
    except Exception as e:  # masking stays as configured; the fingerprint still records it
        log.warning("couldn't read the masking state: %s", scrub_error(e))
    cfg_hash, settings_version = config_fingerprint(g)
    g.store.insert(
        "gaia_runs",
        [
            items.existing(
                g.store,
                "gaia_runs",
                {
                    "run_id": run_id,
                    "module": module,
                    "job": job,
                    "status": "running",
                    "started_at": items.now(),
                    "ended_at": None,
                    "stats_json": None,
                    "error": None,
                    "requested_by": ctx.requested_by
                    or (ctx.principal if ctx.channel in ("app", "cli") else None),
                    "channel": ctx.channel,
                    "correlation_id": correlation,
                    "parameters_json": json.dumps(params, sort_keys=True, default=str),
                    "platform_run_id": ctx.platform_run_id,
                    "config_hash": cfg_hash,
                    "settings_version": settings_version,
                },
            )
        ],
    )
    with audit_context.bind(run_id=run_id, correlation_id=correlation):
        items.run_event(g.store, run_id, module, job, "running", actor=actor)
        try:
            result = fn(run_id)
        except Exception as e:
            access.note_unaudited(g.store, ctx.principal or actor, e, action=job)
            tail = _error_text(
                scrub_error("".join(traceback.format_exception(e)))
            )  # errors can quote row values (D-121)
            n = g.store.update(
                "gaia_runs",
                {"status": "failed", "ended_at": items.now(), "error": tail},
                {"run_id": run_id, "status": "running"},
            )
            items.run_event(
                g.store,
                run_id,
                module,
                job,
                "failed",
                actor=actor,
                detail={"error": tail[-1000:], "record_updated": n != 0},
            )
            raise
        stats = dataclasses.asdict(result) if dataclasses.is_dataclass(result) else result  # type: ignore[arg-type]
        if isinstance(stats, dict) and isinstance(stats.get("errors"), list):
            stats["errors"] = [scrub_error(str(x)) for x in stats["errors"]]
        n = g.store.update(
            "gaia_runs",
            {"status": "succeeded", "ended_at": items.now(), "stats_json": json.dumps(stats, default=str)},
            {"run_id": run_id, "status": "running"},  # someone may have cancelled it meanwhile
        )
        items.run_event(
            g.store,
            run_id,
            module,
            job,
            "succeeded",
            actor=actor,
            detail={"stats": stats, "record_updated": n != 0},
        )
        if notify:
            from gaia.services.notify import after_job

            after_job(g, started)
    return result


# Tasks of deployed pipelines: they guard each update, so they keep running (fail closed) while the module is off.
_ALWAYS_RUN = frozenset({"gaia-pipe-precheck", "gaia-pipe-checks", "gaia-pipe-act"})


_MODULES = ("quality", "mapping", "semantics", "pipelines", "governance")  # core and demo jobs always run


_JVM_TRACE = re.compile(
    r"\n\s*JVM stacktrace:.*?(?=\n\n(?:During handling of|The above exception)|\Z)", re.DOTALL
)


def _error_text(trace: str) -> str:
    """What a failed run keeps: the end of the traceback, without the pages of Spark's own stack trace that
    follow its message. With them the end named nothing, and the explanation was a guess (D-232)."""
    return _JVM_TRACE.sub("", trace)[-4000:]


def _module_off(g: Gaia, module: str, job: str) -> bool:
    """A module job whose module isn't installed. Its setup, teardown and pipeline guard tasks always run."""
    if module not in _MODULES or job.endswith(("-setup", "-teardown")) or job in _ALWAYS_RUN:
        return False
    try:
        return module not in items.installed_modules(g.store)
    except Exception:  # can't tell: run as before
        return False


# Jobs that touch no customer data and call no model: they run before setup is finished in the app.
_SETUP_FREE = ("-setup", "-teardown", "-schedules", "-audit-verify", "-audit-archive", "-demo-reset")


def setup_pending(g: Gaia, job: str) -> list[str]:
    """What an admin still has to do in the app (Home, Get started) before this job may run (D-157): approve
    the model endpoints, and agree that GAIA's schema holds copies of sensitive data. Empty = it may run."""
    if job.endswith(_SETUP_FREE) or job in _ALWAYS_RUN:
        return []
    out = []
    if not g.cfg.llm.models_approved:
        out.append("approve the AI models")
    if not g.cfg.privacy.phi_store_acknowledged:
        out.append("agree that GAIA keeps copies of sensitive data")
    return out


def _skip_setup(pending: list[str]) -> Callable[[str], dict[str, str]]:
    why = "setup isn't finished: an admin needs to " + " and ".join(pending) + " in GAIA (Home, Get started)"

    def fn(_rid: str) -> dict[str, str]:
        log.info("run skipped: %s", why)
        return {"skipped": why}

    return fn


def _skip(module: str) -> Callable[[str], dict[str, str]]:
    def fn(_rid: str) -> dict[str, str]:
        log.info("%s isn't installed; run skipped", module)
        return {"skipped": f"{module} isn't installed"}

    return fn


def job_setup(g: Gaia, module: str = "core") -> list[str]:
    # setup creates gaia_runs on first install, so the run is recorded afterwards; the rows setup writes (role
    # reload diff, setup) already carry its run and correlation ids and the job principal as actor (D-112)
    rid = items.new_id()
    with audit_context.bind(run_id=rid, correlation_id=audit_context.current().correlation_id or rid):
        applied = setup_module(g, module, actor=_principal(g))

        def fn(_rid: str) -> dict[str, Any]:
            # a redeploy resets schedules: apply the saved ones (core: all, pausing modules that are off)
            return {
                "applied": applied,
                "schedules": _apply_schedules(g, None if module == "core" else [module]),
            }

        run_job(g, module, f"gaia-{module}-setup", fn, run_id=rid)
        module_setup.start_waiting(g, module, actor=_principal(g))
    return applied


def _apply_schedules(g: Gaia, modules: list[str] | None) -> dict[str, str]:
    from gaia.services import schedules

    try:
        return schedules.apply(g, modules)
    except Exception as e:  # never fails setup or teardown
        log.warning("couldn't apply job schedules: %s", scrub_error(e))
        return {}


def job_schedules(g: Gaia) -> dict[str, str]:
    """``gaia-core-schedules``: apply the schedules saved in the app (started by the app after a save)."""
    return run_job(g, "core", SCHEDULES_JOB, lambda _rid: _apply_schedules(g, None))


SCHEDULES_JOB = "gaia-core-schedules"


def job_discover(g: Gaia) -> Any:
    return run_job(g, "core", "gaia-core-discover", lambda _rid: discover(g))


def job_profile(g: Gaia, *, force: bool = False, assets: list[str] | None = None) -> Any:
    return run_job(
        g, "core", "gaia-core-profile", lambda rid: profile_assets(g, assets, force=force, run_id=rid)
    )


def job_infer(g: Gaia, *, force: bool = False, assets: list[str] | None = None) -> Any:
    return run_job(
        g,
        "core",
        "gaia-core-infer-meanings",
        lambda rid: infer_meanings(g, assets, force=force, run_id=rid),
        notify=True,
    )


def job_publish(g: Gaia) -> Any:
    def work(rid: str) -> Any:
        from gaia.services.semantics.kpifix import fix_failed

        stats = publish_pending(g)
        fix_failed(g, stats, rid)
        return stats

    return run_job(g, "core", "gaia-core-publish", work)


AUTOPILOT_JOB = "gaia-core-autopilot"


def job_autopilot(g: Gaia) -> dict[str, Any] | None:
    """Start what is ready and run failed jobs again (D-181, D-182), as the job principal. Part of the
    15-minute publish job, so it needs no job of its own; a run is recorded only when there was something to
    do. Never fails the caller."""
    from gaia.services import autopilot

    try:
        if not autopilot.has_work(g):
            return None
        from gaia.domain import audit_context

        # The sweep also runs inside a publish run the app starts on an approval. Nobody asked for what
        # autopilot does next, so it and the jobs it starts don't carry that person's name.
        with audit_context.bind(requested_by=None, correlation_id=None):
            return run_job(
                g,
                "core",
                AUTOPILOT_JOB,
                lambda rid: autopilot.advance(
                    g, actor=_principal(g), actor_type=ActorType.SERVICE, run_id=rid
                ),
            )
    except Exception as e:
        log.warning("autopilot pass skipped: %s", scrub_error(e, 300))
        return None


def job_genie(g: Gaia) -> dict[str, Any] | None:
    """Keep the Genie space in step with approved work and read its benchmark score (D-188). Part of the
    15-minute publish job. It makes no model call of Gaia's own, and says something only when it did
    something. Never fails the caller."""
    from gaia.services import genie

    try:
        with audit_context.bind(requested_by=None, correlation_id=None):
            stats = genie.sync(g, actor=_principal(g))
        return dataclasses.asdict(stats) if stats.any() else None
    except Exception as e:
        log.warning("Genie pass skipped: %s", scrub_error(e, 300))
        return None


def job_drift(g: Gaia) -> Any:
    return run_job(g, "core", "gaia-core-drift", lambda _rid: detect_drift(g))


# --- wheel entry points ------------------------------------------------------------------------------
def _build(argv: list[str] | None) -> tuple[Gaia, argparse.Namespace]:
    from gaia.factory import build_from_args

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--catalog")
    ap.add_argument("--schema")
    ap.add_argument("--data-dir", help="local adapter only")
    ap.add_argument("--state", help="local adapter only")
    ap.add_argument("--chat-endpoint", help="overrides llm.chat_endpoint (the bundle passes its variable)")
    ap.add_argument("--embed-endpoint", help="overrides llm.embed_endpoint")
    ap.add_argument("--warehouse-id", default="", help="databricks.warehouse_id when the config names none")
    ap.add_argument("--module", default="core", help="setup / teardown: which module")
    ap.add_argument("--purge", action="store_true", help="teardown: also drop the module's tables")
    ap.add_argument("--purge-flag", default="false", help="teardown from a job parameter: true / false")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--asset", default="", help="one table (catalog.schema.table); empty means all in scope")
    ap.add_argument("--force-flag", default="false", help="--force from a job parameter: true / false")
    ap.add_argument("--project", default="", help="mapping jobs: one project (id or name); empty means all")
    ap.add_argument("--pipeline", default="", help="pipelines jobs: pipeline id (pl:<subject area>)")
    ap.add_argument("--update-id", default="", help="pipelines jobs: the pipeline update to check")
    ap.add_argument("--reason", default="", help="teardown with purge: why (goes in the audit log)")
    ap.add_argument("--requested-by", default="", help="who asked for the run (the app passes the user)")
    ap.add_argument("--correlation-id", default="", help="ties the run to the app action that started it")
    ap.add_argument("--platform-run-id", default="", help="the Databricks job run id ({{job.run_id}})")
    ap.add_argument("--no-seal", action="store_true", help="audit verify: check only, seal nothing")
    ap.add_argument("--app-principal", default="", help="audit verify: the review app's principal (D-117)")
    args = ap.parse_args(argv)
    g = build_from_args(args)
    from gaia.services import identity

    me = identity.runtime_identity(g)
    audit_context.update(
        channel="job",
        auth_method=me.auth_method,
        principal=me.actor.name,
        requested_by=_clean(args.requested_by),
        correlation_id=_clean(args.correlation_id),
        platform_run_id=_clean(args.platform_run_id),
        request_id=None,
        session_id=None,
    )
    g.extras["job_parameters"] = job_parameters(args)
    from gaia.services import app_logs

    app_logs.configure(g, process=_job_name(argv))
    if _clean(args.app_principal):
        g.extras["app_principal"] = _clean(args.app_principal)
    return g, args


def _job_name(argv: list[str] | None) -> str:
    """The wheel entry point's name (process field of app logs)."""
    import sys

    name = (sys.argv[0] if argv is None and sys.argv else "") or "job"
    return name.rsplit("/", 1)[-1] or "job"


def _clean(v: Any) -> str | None:
    """An unset job parameter arrives empty, or as the literal reference on old platforms."""
    s = str(v or "").strip()
    return None if not s or s.startswith("{{") else s


def entry(fn: Callable[..., T]) -> Callable[..., T]:
    """Wheel entry points: the job's audit context lives for the call only. App logs are flushed on the way
    out (atexit may not run when the platform tears the task down)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> T:
        from gaia.services import app_logs

        try:
            with audit_context.bind():
                return fn(*args, **kwargs)
        finally:
            with contextlib.suppress(Exception):  # never mask the job's own outcome
                app_logs.flush()

    return wrapper


def job_teardown(
    g: Gaia, module: str, *, purge: bool = False, reason: str = "", requested_by: str = ""
) -> list[str]:
    """Spec 14.2: mark a module uninstalled; with ``purge`` also drop its tables (core is never dropped).

    A purge needs a reason, is refused under a legal hold, and archives every table before dropping it (D-107).
    Everything runs inside the run record, so a refusal shows as a failed run; every purge request that gets as
    far as the audit log also gets an outcome row (refused, failed or done)."""
    from gaia.migrations import module_tables
    from gaia.services import identity, retention
    from gaia.services.discovery import check_uninstall, uninstall_module

    claim = requested_by.strip()
    # On Databricks rows are the job principal's; the claim is kept in after (D-110). Locally --as is the actor.
    actor = _principal(g) if identity.on_databricks(g) else (claim or _principal(g))

    def fn(_rid: str) -> dict[str, Any]:
        check_uninstall(g, module)  # before any audit row, so a refused uninstall lists no tables
        tables: list[str] = []
        if purge:
            if not reason.strip():
                raise ValueError(f"Deleting {module}'s tables needs a reason. It goes in the audit log.")
            tables = [t for t in module_tables(module) if g.store.table_exists(t)]
            who = {"reason": reason, "requested_by": claim or actor, "principal": _principal(g)}

            def _log(action: str, extra: dict[str, Any]) -> None:
                items.audit(
                    g.store,
                    actor=actor,
                    actor_type=ActorType.USER,
                    entity_type="module",
                    entity_id=module,
                    action=action,
                    after={**who, **extra},
                )

            _log("purge_requested", {"tables": tables})
            try:
                retention.require_no_legal_hold(
                    g, f"delete {module}'s tables. You can still remove the module and keep its tables"
                )
            except retention.LegalHoldError as e:
                _log("purge_refused", {"why": str(e)})
                raise
            try:
                uninstall_module(g, module)
            except Exception as e:
                _log("purge_failed", {"stage": "uninstall", "error": scrub_error(e, 1000)})
                raise
            # purge_module writes its own outcome rows (archive, purge or purge_failed)
            archived = retention.purge_module(g, module, actor=actor, reason=reason, tables=tables)
            return {
                "purged": tables,
                "archived": [a.archived_as for a in archived],
                "schedules": _apply_schedules(g, [module]),  # its jobs are paused (D-155)
            }
        uninstall_module(g, module)
        return {"purged": [], "archived": [], "schedules": _apply_schedules(g, [module])}

    with audit_context.bind(reason=reason.strip() or None):
        return list(run_job(g, module, f"gaia-{module}-teardown", fn)["purged"])


def job_audit_verify(
    g: Gaia, *, seal: bool = True, now: datetime | None = None, sender: Any = None
) -> dict[str, Any]:
    """Nightly (D-104): verify seals, platform history and archives, then seal what is due. A failure seals
    nothing, is audited, goes to the review webhook and fails the run.

    ``now`` is for tests. It must not be in the future: the seal's own audit row carries the real time."""
    from gaia.services import audit_chain, notify

    a = g.cfg.audit
    lag = timedelta(hours=a.seal_lag_hours)

    def fn(_rid: str) -> dict[str, Any]:
        res = audit_chain.verify(
            g.store,
            lag=lag,
            now=now,
            admin_group=a.admin_group,
            anchor_path=a.anchor_path,
            checks=audit_checks(g, now=now),
            run_timeout=timedelta(hours=a.run_timeout_hours),
            reconcile_since=a.reconcile_since,
        )
        fresh = audit_chain.new_acknowledgements(g.store, res)  # before this check's own record
        audit_chain.record(g.store, res, actor=audit_chain.AUDITOR)
        notify.audit_ack_notice(g, fresh, sender=sender)
        if not res.ok:
            notify.audit_alert(g, res, sender=sender)
            raise audit_chain.AuditVerifyFailed(res)
        s = (
            audit_chain.seal(g.store, actor=audit_chain.AUDITOR, lag=lag, now=now, anchor_path=a.anchor_path)
            if seal
            else None
        )
        history_purged = _purge_history(g, now)
        return {
            "history_purged": history_purged,
            "seals_checked": res.seals_checked,
            "rows_checked": res.rows_checked,
            "unsealed_rows": res.unsealed_rows,
            # accepted findings stay visible in every run's output, with who accepted them
            "acknowledged": [
                {"finding_id": f.finding_id, "detail": f.detail, "by": f.acked_by, "at": f.acked_at}
                for f in res.acknowledged
            ],
            "notices": [
                {"finding_id": f.finding_id, "kind": f.kind, "detail": f.detail} for f in res.notices
            ],
            "checks": res.checks,
            "last_seal_hash": s["seal_hash"] if s else res.last_seal_hash,
            "sealed": {k: s[k] for k in ("seq", "to_at", "row_count")} if s else None,
        }

    return run_job(g, "core", "gaia-core-audit-verify", fn)


def job_audit_archive(g: Gaia, *, now: datetime | None = None, root: str | None = None) -> dict[str, Any]:
    """Daily (D-151): evidence rows since the last archive, as JSONL plus a sealed manifest; and turn masking
    back on if its window has expired (D-150)."""
    from gaia.services import archive, masking_window

    def fn(_rid: str) -> dict[str, Any]:
        masking = masking_window.expire_due(g, now)
        return {**archive.run(g, actor=_principal(g), now=now, root=root).as_dict(), "masking": masking}

    return run_job(g, "core", "gaia-core-audit-archive", fn)


def _purge_history(g: Gaia, now: datetime | None) -> dict[str, int] | str:
    """Profile and KPI-observation history past retention (D-138); skipped under a legal hold."""
    from gaia.services import history
    from gaia.services.retention import legal_hold_on

    if legal_hold_on(g):
        return "kept: legal hold"
    try:
        return history.purge(g, now)
    except Exception as e:  # never fails the verify run
        log.warning("history purge failed: %s", scrub_error(e))
        return "failed"


def audit_checks(g: Gaia, *, now: datetime | None = None) -> list[Callable[[], Any]]:
    """Extra verify checks: the platform cross-check (D-117)."""
    from gaia.services import platform_audit

    def platform() -> Any:
        return platform_audit.check(g, now=now)

    return [platform]


@entry
def setup_main(argv: list[str] | None = None) -> None:
    """``core_setup`` / ``gaia_setup --module quality``: creates or upgrades a module's tables."""
    g, a = _build(argv)
    if a.module != "core" and "core" not in items.installed_modules(g.store):
        job_setup(g, "core")
    print(job_setup(g, a.module))


@entry
def teardown_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    purge = a.purge or str(a.purge_flag).strip().lower() in ("true", "1", "yes")
    print(job_teardown(g, a.module, purge=purge, reason=a.reason, requested_by=a.requested_by))


@entry
def audit_verify_main(argv: list[str] | None = None) -> None:
    """``core_audit_verify``: the nightly gaia-core-audit-verify job."""
    g, a = _build(argv)
    print(json.dumps(job_audit_verify(g, seal=not a.no_seal), default=str))


@entry
def audit_archive_main(argv: list[str] | None = None) -> None:
    """``core_audit_archive``: the daily gaia-core-audit-archive job."""
    g, _ = _build(argv)
    print(json.dumps(job_audit_archive(g), default=str))


@entry
def schedules_main(argv: list[str] | None = None) -> None:
    """``core_schedules``: the gaia-core-schedules job."""
    g, _ = _build(argv)
    print(json.dumps(job_schedules(g), default=str))


@entry
def discover_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_discover(g))


def job_scope(a: argparse.Namespace) -> tuple[list[str] | None, bool]:
    """(assets, force) from the job's parameters: a comma list of tables or all, and whether to redo decided work."""
    assets = [x.strip() for x in str(getattr(a, "asset", "") or "").split(",") if x.strip()]
    return (assets or None), bool(a.force) or str(a.force_flag).lower() == "true"


@entry
def profile_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    assets, force = job_scope(a)
    print(job_profile(g, force=force, assets=assets))


@entry
def infer_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    assets, force = job_scope(a)
    print(job_infer(g, force=force, assets=assets))


@entry
def publish_main(argv: list[str] | None = None) -> None:  # also the autopilot pass
    g, _ = _build(argv)
    print(job_publish(g))
    if (did := job_autopilot(g)) is not None:
        print(did)
    if (wrote := job_genie(g)) is not None:
        print(wrote)


@entry
def drift_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_drift(g))
