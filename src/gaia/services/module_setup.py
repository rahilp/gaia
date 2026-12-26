"""Turning on Pipelines together with Mapping (D-216).

Pipelines builds on Mapping's tables, and Mapping's setup is a job that takes minutes. A person who switches both
on asks once: Pipelines is written down as waiting, and Mapping's setup job starts it when it has finished."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from gaia.domain.enums import ActorType
from gaia.domain.evidence import canonical_time
from gaia.domain.scrub import scrub_error
from gaia.services import items, job_state, snapshot
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

NEEDS = {"pipelines": "mapping"}  # the one hard module dependency (12.20)
WAITING = "waiting"  # what turning on a module returns when it waits for another one
BUSY = ("queued", "running")
RECENT = timedelta(hours=1)  # a start whose run can't be read is taken as still going for this long


def last_read(module: str) -> snapshot.Read:
    """What ``last_action`` reads, so a page about every module can ask for all of them together."""
    about = {"entity_type": "module", "entity_id": module}
    return snapshot.read("gaia_audit_log", about, order_by="event_at DESC", limit=20)


def last_action(g: Gaia, module: str) -> dict[str, Any] | None:
    """The latest time ``module`` was turned on or off, with its job's state when readable. A module that waits
    for another is "waiting" while that one is being set up, "blocked" when its setup failed, and "not_started"
    when it is there and this one still wasn't started."""
    if not g.store.table_exists("gaia_audit_log"):
        return None
    _, table, where, more = last_read(module)
    for r in g.store.select(table, where, **more):
        act = str(r.get("action") or "").split(" ")[0]
        if act not in ("install", "uninstall"):
            continue
        after = items.loads(r.get("after_json"), {}) or {}
        out = {"action": act, "at": r.get("event_at"), "after": after.get("waits_for")}
        if out["after"]:
            return {**out, "state": _waiting_state(g, str(out["after"]))}
        run_id = str(after.get("run_id") or "")
        status = getattr(g.runtime, "run_status", None)
        state = status(run_id) if run_id and callable(status) else None
        word = (state or {}).get("state", "started")
        if word in BUSY and job_state.over(g, [run_id]):  # the platform says so up to a minute later
            word = job_state.DONE
        return {**out, "state": word}
    return None


def _waiting_state(g: Gaia, first: str) -> str:
    last = last_action(g, first) or {}
    if last.get("action") == "install" and last.get("state") in BUSY:
        return WAITING
    if first in items.installed_modules(g.store):
        return "not_started"
    return "started" if being_set_up(g, first) else "blocked"


def being_set_up(g: Gaia, module: str) -> bool:
    """``module`` was switched on and its setup hasn't ended, as far as Gaia can read."""
    last = last_action(g, module) or {}
    if last.get("action") != "install":
        return False
    if last.get("state") == "started":
        return (canonical_time(last.get("at")) or "") >= (canonical_time(items.now() - RECENT) or "")
    return last.get("state") in BUSY


def start_waiting(g: Gaia, installed: str, *, actor: str) -> list[str]:
    """``installed`` was just set up: start the setup of the modules that waited for it. Never raises, because
    the setup that calls this has worked."""
    started: list[str] = []
    for module, first in NEEDS.items():
        if first != installed:
            continue
        try:
            last = last_action(g, module)
            if not last or last["action"] != "install" or last["after"] != installed:
                continue
            if module in items.installed_modules(g.store):
                continue
            job = f"gaia-{module}-setup"
            run_id = g.runtime.trigger_job(job)
            if not run_id:
                log.warning("couldn't start %s: it isn't deployed", job)
                continue
            items.audit(
                g.store,
                actor=actor,
                actor_type=ActorType.SERVICE,
                entity_type="module",
                entity_id=module,
                action="install",
                after={"job": job, "run_id": run_id},
                reason=f"It was turned on together with {installed}, which is ready now",
            )
            started.append(module)
        except Exception as e:
            log.warning("couldn't start the setup of %s: %s", module, scrub_error(e, 200))
    return started
