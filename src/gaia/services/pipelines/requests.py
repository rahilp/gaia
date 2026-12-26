"""Actions people approve in the app and the ``gaia-pipe-act`` job carries out (D-093).

The app records who asked and checks their role; anything that touches the platform (deploys, refreshes,
pauses, pull requests) runs in the job, as the app has no rights on pipelines or the Git host.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from typing import Any

from gaia.domain.enums import ActorType, Role
from gaia.domain.pipelines import area_name
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.job_state import when
from gaia.services.review import ReviewService

TABLE = "gaia_pipeline_requests"
KINDS = {"promote", "full_refresh", "restore", "keep", "unpause", "run", "connect"}
ENGINEERS = {Role.ENGINEER, Role.ADMIN}


@dataclass
class ActStats:
    done: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def _check(g: Gaia, pid: str, kind: str, actor: Actor, params: dict[str, Any]) -> None:
    from gaia.services.pipelines.release import (
        ReleaseError,
        _approved,
        deployed,
        no_place,
        not_run_in_dev,
        open_edits,
        running_code,
        second_promoter,
    )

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
    if kind == "connect":  # ``pid`` is a system's id
        from gaia.services.pipelines.connect import check_create

        check_create(g, pid, actor)
        if any(r["kind"] == "connect" for r in pending(g, pid)):
            raise ValueError("Somebody already asked for this. It starts in a minute.")
    if kind == "promote":
        if (items.get_current(g.store, "pipeline", pid) or {}).get("status") == "retired":
            raise ReleaseError("This pipeline was retired. Reopen it before you release it.")
        art = _approved(g, pid)
        if why := not_run_in_dev(g, pid, art):
            raise ReleaseError(why)
        if why := no_place(g, pid):
            raise ReleaseError(why)
        if why := open_edits(g, pid, params.get("replaces") or ()):
            raise ReleaseError(why)
        second_promoter(g, pid, art, actor)  # refused here, not later in the job
        if left := undecided(g, pid):
            raise ReleaseError(f"Decide {left} first. Nothing goes to production with that open.")
    if kind == "run":
        if "prod" not in deployed(g, pid):
            raise ReleaseError("Gaia hasn't deployed this pipeline to production, so it can't start it.")
        if any(r["kind"] == "run" for r in pending(g, pid)):
            raise ValueError("Somebody already asked for a run. It starts in a minute.")
    if kind == "full_refresh":
        if not params.get("datasets"):
            raise ValueError("Pick at least one table to refresh.")
        running_code(g, pid, str(params.get("env") or "dev"))  # refused here, not later in the job
    if kind in ("restore", "keep") and not p_drift(params):
        raise ValueError("Which change? (drift_id is missing)")
    if kind == "restore" and g.cfg.pipelines.deploy_mode() == "git" and str(params.get("env")) == "prod":
        raise ReleaseError("Prod is released by your CI/CD in git mode: revert the change in the repository.")


def undecided(g: Gaia, pid: str) -> str:
    """What people still have to settle before this pipeline can go to production, in words (D-227)."""
    here = {"pipeline_id": pid, "is_current": True}
    n = sum(r["status"] in items.WAITING for r in g.store.select("gaia_pipeline_expectations", here))
    row = next(iter(g.store.select("gaia_pipelines", here)), {})
    left = [
        *([f"{n} check{'' if n == 1 else 's'}"] if n else []),
        *(["the schedule"] if row.get("status") in (*items.WAITING, "rejected") else []),
    ]
    return " and ".join(left)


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


ASK = "ask_release"


def ask_release(g: Gaia, pid: str, actor: Actor, note: str = "") -> bool:
    """The code's approver asks another engineer to deploy it (D-179). The ask only shows and notifies: it is
    never carried out, and the second engineer's own approval is what deploys. Returns whether it was sent out."""
    from gaia.services.notify import release_ask
    from gaia.services.pipelines.release import ReleaseError, _approved, not_run_in_dev

    if not ReviewService(g.store).roles_for(actor, None) & ENGINEERS:
        from gaia.services import access

        raise access.deny(
            g.store,
            actor,
            action="pipeline_ask_release",
            required="engineer or admin",
            message="Only an engineer or admin can do this.",
            entity_type="pipeline",
            entity_id=pid,
        )
    art = _approved(g, pid)
    if why := not_run_in_dev(g, pid, art):
        raise ReleaseError(why)
    if open_ask(g, pid):
        raise ValueError("Somebody already asked. It shows on every engineer's Home.")
    rid = items.new_id()
    params = {"code_hash": art["code_hash"], "note": note.strip()}
    g.store.insert(
        TABLE,
        [
            {
                "request_id": rid,
                "pipeline_id": pid,
                "kind": ASK,
                "params_json": items.dumps(params),
                "requested_by": actor.name,
                "groups_json": items.dumps(actor.groups),
                "requested_at": items.now(),
                "status": "asked",  # never "pending": the job must not pick it up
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
        action=f"request:{ASK}",
        after={"pipeline_id": pid, **params},
    )
    row = items.get_current(g.store, "pipeline", pid) or {}
    return release_ask(g, area_name(row) or pid, actor.name, note.strip())


def open_ask(g: Gaia, pid: str) -> dict[str, Any] | None:
    """The latest ask, while the same code is still approved and nobody has promoted it since."""
    if not g.store.table_exists(TABLE):
        return None
    rows = g.store.select(TABLE, {"pipeline_id": pid}, order_by="requested_at DESC", limit=50)
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code") or {}
    for r in rows:
        if r["kind"] == "promote" and r["status"] != "failed":
            return None
        if r["kind"] == ASK:
            asked = items.loads(r.get("params_json"), {}) or {}
            same = art.get("status") in ("approved", "published") and asked.get("code_hash") == art.get(
                "code_hash"
            )
            return {**r, "note": asked.get("note") or ""} if same else None
    return None


def pending(g: Gaia, pid: str | None = None) -> list[dict[str, Any]]:
    where: dict[str, Any] = {"status": "pending"}
    if pid:
        where["pipeline_id"] = pid
    return g.store.select(TABLE, where, order_by="requested_at")


def recent(g: Gaia, pid: str, limit: int = 20) -> list[dict[str, Any]]:
    return g.store.select(TABLE, {"pipeline_id": pid}, order_by="requested_at DESC", limit=limit)


def not_done(g: Gaia, days: int = 14) -> list[dict[str, Any]]:
    """The approved actions that couldn't be carried out and that nobody has asked for again since, newest first."""
    if not g.store.table_exists(TABLE):
        return []
    since = items.now() - timedelta(days=days)
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for r in g.store.select(TABLE, order_by="requested_at DESC", limit=200):
        if r["kind"] != ASK:
            newest.setdefault((str(r["pipeline_id"]), str(r["kind"])), r)
    return [
        r for r in newest.values() if r["status"] == "failed" and (when(r["requested_at"]) or since) > since
    ]


def _run(g: Gaia, r: dict[str, Any]) -> str:
    from gaia.services.pipelines import drift, precheck, release

    actor = Actor(name=str(r["requested_by"]), groups=items.loads(r.get("groups_json"), []) or [])
    p = items.loads(r.get("params_json"), {}) or {}
    pid = str(r["pipeline_id"])
    kind = str(r["kind"])
    if kind == "promote":
        if left := undecided(g, pid):  # it may have been reopened since the request, or asked before D-227
            raise release.ReleaseError(f"Decide {left} first. Nothing goes to production with that open.")
        out = release.promote(g, pid, actor, note=str(p.get("note") or ""), replaces=p.get("replaces") or ())
        return out.pr_url or " ".join(out.messages) or out.action
    if kind == "connect":
        from gaia.services.pipelines.connect import create

        return create(g, pid, actor)
    if kind == "run":
        out = release.run_now(g, pid, actor)
        if not out.ok:
            raise RuntimeError("; ".join(out.messages))
        return "; ".join(out.messages)
    if kind == "full_refresh":
        out = release.full_refresh(
            g, pid, list(p["datasets"]), actor, env=str(p.get("env") or "dev"), note=str(p.get("note") or "")
        )
        if not out.ok:
            raise RuntimeError("; ".join(out.messages))
        return "; ".join(out.messages)
    if kind == "restore":
        drift.restore(g, str(p["drift_id"]), actor)
        return "The approved code is back."
    if kind == "keep":
        drift.keep(g, str(p["drift_id"]), actor, note=str(p.get("note") or ""))
        return "The edit is the approved code now."
    envs = precheck.unpause(g, pid, actor=actor.name)
    where = " and ".join("production" if x == "prod" else x for x in envs)
    return f"It runs again in {where}." if where else "It wasn't paused anywhere."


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
