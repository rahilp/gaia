"""Actions people approve in the app and the ``gaia-pipe-act`` job carries out (D-093).

The app records who asked and checks their role; anything that touches the platform (deploys, refreshes,
pauses, pull requests) runs in the job, as the app has no rights on pipelines or the Git host.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from typing import Any

from gaia.domain.enums import ActorType, Role
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.review import ReviewService

TABLE = "gaia_pipeline_requests"
KINDS = {"promote", "full_refresh", "restore", "keep", "unpause"}
ENGINEERS = {Role.ENGINEER, Role.ADMIN}


@dataclass
class ActStats:
    done: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def _check(g: Gaia, pid: str, kind: str, actor: Actor, params: dict[str, Any]) -> None:
    from gaia.services.pipelines.release import ReleaseError, _approved, deployed, second_promoter

    if kind not in KINDS:
        raise ValueError(f"unknown action {kind}")
    if not ReviewService(g.store).roles_for(actor, None) & ENGINEERS:
        from gaia.services import access

        raise access.deny(
            g.store,
            actor,
            action=f"pipeline_{kind}",
            required="engineer or admin",
            message="Only an engineer or admin can do this.",
            entity_type="pipeline",
            entity_id=pid,
        )
    if kind == "promote":
        art = _approved(g, pid)
        dev = deployed(g, pid).get("dev")
        if dev is None or dev.code_hash != art["code_hash"]:
            raise ReleaseError("Deploy this version to dev and let it run before promoting it.")
        second_promoter(g, pid, art, actor)  # refused here, not later in the job
    if kind == "full_refresh" and not params.get("datasets"):
        raise ValueError("Pick at least one table to refresh.")
    if kind in ("restore", "keep") and not p_drift(params):
        raise ValueError("Which change? (drift_id is missing)")
    if kind == "restore" and g.cfg.pipelines.deploy_mode() == "git" and str(params.get("env")) == "prod":
        raise ReleaseError("Prod is released by your CI/CD in git mode: revert the change in the repository.")


def p_drift(params: dict[str, Any]) -> str:
    return str(params.get("drift_id") or "")


def request(g: Gaia, pid: str, kind: str, actor: Actor, params: dict[str, Any] | None = None) -> str:
    """Record an approved action for the job; refuses up front what the job would refuse."""
    params = dict(params or {})
    _check(g, pid, kind, actor, params)
    rid = items.new_id()
    g.store.insert(
        TABLE,
        [
            {
                "request_id": rid,
                "pipeline_id": pid,
                "kind": kind,
                "params_json": items.dumps(params),
                "requested_by": actor.name,
                "groups_json": items.dumps(actor.groups),
                "requested_at": items.now(),
                "status": "pending",
                "result": None,
                "done_at": None,
            }
        ],
    )
    items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_request",
        entity_id=rid,
        action=f"request:{kind}",
        after={"pipeline_id": pid, **params},
    )
    return rid


def pending(g: Gaia, pid: str | None = None) -> list[dict[str, Any]]:
    where: dict[str, Any] = {"status": "pending"}
    if pid:
        where["pipeline_id"] = pid
    return g.store.select(TABLE, where, order_by="requested_at")


def recent(g: Gaia, pid: str, limit: int = 20) -> list[dict[str, Any]]:
    return g.store.select(TABLE, {"pipeline_id": pid}, order_by="requested_at DESC", limit=limit)


def _run(g: Gaia, r: dict[str, Any]) -> str:
    from gaia.services.pipelines import drift, precheck, release

    actor = Actor(name=str(r["requested_by"]), groups=items.loads(r.get("groups_json"), []) or [])
    p = items.loads(r.get("params_json"), {}) or {}
    pid = str(r["pipeline_id"])
    kind = str(r["kind"])
    if kind == "promote":
        out = release.promote(g, pid, actor, note=str(p.get("note") or ""))
        return out.pr_url or "; ".join(out.messages) or out.action
    if kind == "full_refresh":
        out = release.full_refresh(
            g, pid, list(p["datasets"]), actor, env=str(p.get("env") or "dev"), note=str(p.get("note") or "")
        )
        if not out.ok:
            raise RuntimeError("; ".join(out.messages))
        return "; ".join(out.messages)
    if kind == "restore":
        drift.restore(g, str(p["drift_id"]), actor)
        return "approved code redeployed"
    if kind == "keep":
        drift.keep(g, str(p["drift_id"]), actor, note=str(p.get("note") or ""))
        return "the edit is now the approved code"
    envs = precheck.unpause(g, pid, actor=actor.name)
    return "resumed in " + (", ".join(envs) or "no environment")


def carry_out(g: Gaia, pid: str = "") -> ActStats:
    """Every pending request, oldest first. A failure is recorded on the request; the rest still run."""
    stats = ActStats()
    for r in pending(g, pid or None):
        try:
            result, status = _run(g, r), "done"
            stats.done.append(r["request_id"])
        except Exception as e:  # recorded for the person who asked
            result, status = scrub_error(e, 500), "failed"
            stats.failed[r["request_id"]] = result
        values = {"status": status, "result": result, "done_at": items.now()}
        items.logged_change(
            g.store,
            partial(g.store.update, TABLE, values, {"request_id": r["request_id"]}),
            actor="gaia:pipe-requests",
            actor_type=ActorType.SERVICE,
            entity_type="pipeline_request",
            entity_id=str(r["request_id"]),
            action=f"request:{status}",
            before={"status": r.get("status"), "result": r.get("result")},
            after={"status": status, "result": result},
        )
    return stats
