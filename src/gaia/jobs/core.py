"""Core jobs (spec 8.10). Each runs inside a ``gaia_runs`` record.

The ``*_main`` functions are the wheel entry points the Databricks bundle calls; they build a ``Gaia``
from ``--config`` and run one job.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, TypeVar

from gaia.domain.enums import ActorType
from gaia.services import items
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


def run_job(g: Gaia, module: str, job: str, fn: Callable[[str], T], *, notify: bool = False) -> T:
    """``notify``: the job proposes review items; afterwards post who has new work (``databricks.notify_webhook``).

    ``gaia_runs`` holds each run's latest status; every change is also appended to ``gaia_run_events`` (D-102)."""
    run_id = items.new_id()
    started = items.now()
    actor = _principal(g)
    g.store.insert(
        "gaia_runs",
        [
            {
                "run_id": run_id,
                "module": module,
                "job": job,
                "status": "running",
                "started_at": items.now(),
                "ended_at": None,
                "stats_json": None,
                "error": None,
            }
        ],
    )
    items.run_event(g.store, run_id, module, job, "running", actor=actor)
    try:
        result = fn(run_id)
    except Exception as e:
        tail = "".join(traceback.format_exception(e))
        n = g.store.update(
            "gaia_runs",
            {"status": "failed", "ended_at": items.now(), "error": tail[-4000:]},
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


def job_setup(g: Gaia, module: str = "core") -> list[str]:
    applied = setup_module(g, module)  # creates gaia_runs on first install, so record afterwards
    run_job(g, module, f"gaia-{module}-setup", lambda _rid: {"applied": applied})
    return applied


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
    return run_job(g, "core", "gaia-core-publish", lambda _rid: publish_pending(g))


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
    ap.add_argument("--requested-by", default="", help="teardown with purge: who asked for it")
    ap.add_argument("--no-seal", action="store_true", help="audit verify: check only, seal nothing")
    args = ap.parse_args(argv)
    return build_from_args(args), args


def job_teardown(
    g: Gaia, module: str, *, purge: bool = False, reason: str = "", requested_by: str = ""
) -> list[str]:
    """Spec 14.2: mark a module uninstalled; with ``purge`` also drop its tables (core is never dropped).

    A purge needs a reason, is refused under a legal hold, and archives every table before dropping it (D-107).
    Everything runs inside the run record, so a refusal shows as a failed run; every purge request that gets as
    far as the audit log also gets an outcome row (refused, failed or done)."""
    from gaia.migrations import module_tables
    from gaia.services import retention
    from gaia.services.discovery import check_uninstall, uninstall_module

    actor = requested_by.strip() or _principal(g)

    def fn(_rid: str) -> dict[str, Any]:
        check_uninstall(g, module)  # before any audit row, so a refused uninstall lists no tables
        tables: list[str] = []
        if purge:
            if not reason.strip():
                raise ValueError(f"Deleting {module}'s tables needs a reason. It goes in the audit log.")
            tables = [t for t in module_tables(module) if g.store.table_exists(t)]
            who = {"reason": reason, "requested_by": actor, "principal": _principal(g)}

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
                _log("purge_failed", {"stage": "uninstall", "error": str(e)[:1000]})
                raise
            # purge_module writes its own outcome rows (archive, purge or purge_failed)
            archived = retention.purge_module(g, module, actor=actor, reason=reason, tables=tables)
            return {"purged": tables, "archived": [a.archived_as for a in archived]}
        uninstall_module(g, module)
        return {"purged": [], "archived": []}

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
            g.store, lag=lag, now=now, admin_group=a.admin_group, anchor_path=a.anchor_path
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
        return {
            "seals_checked": res.seals_checked,
            "rows_checked": res.rows_checked,
            "unsealed_rows": res.unsealed_rows,
            # accepted findings stay visible in every run's output, with who accepted them
            "acknowledged": [
                {"finding_id": f.finding_id, "detail": f.detail, "by": f.acked_by, "at": f.acked_at}
                for f in res.acknowledged
            ],
            "last_seal_hash": s["seal_hash"] if s else res.last_seal_hash,
            "sealed": {k: s[k] for k in ("seq", "to_at", "row_count")} if s else None,
        }

    return run_job(g, "core", "gaia-core-audit-verify", fn)


def setup_main(argv: list[str] | None = None) -> None:
    """``core_setup`` / ``gaia_setup --module quality``: creates or upgrades a module's tables."""
    g, a = _build(argv)
    if a.module != "core" and "core" not in items.installed_modules(g.store):
        job_setup(g, "core")
    print(job_setup(g, a.module))


def teardown_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    purge = a.purge or str(a.purge_flag).strip().lower() in ("true", "1", "yes")
    print(job_teardown(g, a.module, purge=purge, reason=a.reason, requested_by=a.requested_by))


def audit_verify_main(argv: list[str] | None = None) -> None:
    """``core_audit_verify``: the nightly gaia-core-audit-verify job."""
    g, a = _build(argv)
    print(json.dumps(job_audit_verify(g, seal=not a.no_seal), default=str))


def discover_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_discover(g))


def job_scope(a: argparse.Namespace) -> tuple[list[str] | None, bool]:
    """(assets, force) from the job's parameters: a comma list of tables or all, and whether to redo decided work."""
    assets = [x.strip() for x in str(getattr(a, "asset", "") or "").split(",") if x.strip()]
    return (assets or None), bool(a.force) or str(a.force_flag).lower() == "true"


def profile_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    assets, force = job_scope(a)
    print(job_profile(g, force=force, assets=assets))


def infer_main(argv: list[str] | None = None) -> None:
    g, a = _build(argv)
    assets, force = job_scope(a)
    print(job_infer(g, force=force, assets=assets))


def publish_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_publish(g))


def drift_main(argv: list[str] | None = None) -> None:
    g, _ = _build(argv)
    print(job_drift(g))
