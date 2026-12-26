"""Drift (spec 12.8, 12.9): ``gaia-pipe-drift`` compares what runs in each environment with the approved code.
A prod pipeline deployed by the customer's CI/CD marks its release *released* (same code) or *drifted*; a hand
edit opens a drift event that a person resolves by keeping the edit (it becomes GAIA's approved code) or
restoring GAIA's version."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gaia.domain import evidence
from gaia.domain.enums import ActorType, Status
from gaia.domain.review import Actor
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.pipelines import bundle, masks
from gaia.services.pipelines.draft import load_spec, running_art, running_spec, spec_of
from gaia.services.pipelines.release import (
    PROMOTERS,
    ReleaseError,
    _ops,
    _record,
    _remember,
    _set_release_state,
    _target,
    content_hash,
    deployed,
    for_env,
)
from gaia.services.platform_writes import platform_write
from gaia.services.review import ReviewService

ENTITY = "pipeline_code"


@dataclass
class DriftStats:
    checked: list[str] = field(default_factory=list)  # envs compared
    drifted: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def approved_artifact(g: Gaia, pid: str) -> dict[str, Any] | None:
    """The newest approved version of the code (a newer draft may be waiting for review)."""
    rows = items.history(g.store, "pipeline_artifact", f"{pid}:code")
    ok = [r for r in rows if r["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)]
    return max(ok, key=lambda r: int(r["version"])) if ok else None


def expected_artifact(g: Gaia, pid: str, env: str) -> dict[str, Any] | None:
    """The approved code that should run there: the one released to it. A newer approved version that nobody has
    released yet isn't a hand edit, and must not reach the environment as a repair."""
    art = running_art(g, pid, env)
    ok = art is not None and art["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)
    return art if ok else approved_artifact(g, pid)


def _code(files: dict[str, str]) -> dict[str, str]:
    # governance/ is reviewed and hashed with the code (D-126), so it is compared too
    return {k: v for k, v in files.items() if k.startswith(("transformations/", "governance/"))}


def check(g: Gaia, pid: str, *, actor: str = "gaia:pipe-drift") -> DriftStats:
    stats = DriftStats()
    art = approved_artifact(g, pid)
    if art is None:
        return stats
    ops = _ops(g)
    spec = load_spec(g, pid)
    refs = deployed(g, pid)
    if "prod" not in refs and (found := ops.find(for_env(g, spec, "prod"), "prod")) is not None:
        refs["prod"] = found  # deployed by the customer's CI/CD
        _remember(g, pid, found)
    for env, ref in refs.items():
        try:
            _, files = ops.current_spec(ref)
        except Exception as e:
            stats.errors.append(f"{env}: can't read the deployed code ({str(e)[:160]})")
            continue
        stats.checked.append(env)
        h = content_hash(_code(files))
        there = expected_artifact(g, pid, env) or art
        runs = running_art(g, pid, env)  # its approval may have been undone since: still nobody's edit
        same = h in (there["code_hash"], art["code_hash"], runs["code_hash"] if runs else "")
        if same and ref.code_hash != h:  # the customer's CI/CD deployed it
            _remember(g, pid, ref.model_copy(update={"code_hash": h}))
        if env == "prod":
            _release_state(g, pid, "released" if same else "drifted", h)
            if same:
                stats.released.append(env)
        if same:
            continue
        stats.drifted.append(env)
        _open_event(g, pid, env, platform=h, gaia=str(there["code_hash"]), actor=actor)
    return stats


def _release_state(g: Gaia, pid: str, state: str, h: str) -> None:
    rows = [
        r
        for r in g.store.select("gaia_pipeline_deployments", {"pipeline_id": pid, "env": "prod"})
        if r.get("release_state") in ("pending", "merged", "released", "drifted")
    ]
    if rows:
        last = max(rows, key=lambda r: str(r["deployed_at"]))
        _set_release_state(g, last, state, actor="gaia:pipe-drift")


def open_events(g: Gaia, pid: str) -> list[dict[str, Any]]:
    return [
        r
        for r in g.store.select("gaia_drift_events", {"entity_type": ENTITY, "status": "open"})
        if str(r["entity_id"]).startswith(f"{pid}@")
    ]


def _open_event(g: Gaia, pid: str, env: str, *, platform: str, gaia: str, actor: str) -> None:
    eid = f"{pid}@{env}"
    if any(r["entity_id"] == eid and r["platform_value"] == platform for r in open_events(g, pid)):
        return
    row = {
        "drift_id": items.new_id(),
        "entity_type": ENTITY,
        "entity_id": eid,
        "platform_value": platform,
        "gaia_value": gaia,
        "changed_by": None,
        "detected_at": items.now(),
        "status": "open",
    }
    g.store.insert("gaia_drift_events", [row])
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="drift_event",
        entity_id=str(row["drift_id"]),
        action="open",
        after=row,
    )


def _event(g: Gaia, drift_id: str) -> dict[str, Any]:
    rows = g.store.select("gaia_drift_events", {"drift_id": drift_id})
    if not rows or rows[0]["entity_type"] != ENTITY:
        raise ReleaseError("No such pipeline drift event.")
    if rows[0]["status"] != "open":
        raise ReleaseError(f"This drift event is already {rows[0]['status']}.")
    return rows[0]


def _close(g: Gaia, ev: dict[str, Any], status: str, actor: Actor) -> None:
    """Resolve an event: who resolved it goes in ``resolved_by``; ``changed_by`` keeps who edited (D-137)."""
    values = items.existing(
        g.store,
        "gaia_drift_events",
        {"status": status, "resolved_by": actor.name, "resolved_at": items.now(), "resolution": status},
    )
    if "resolved_by" not in values:  # before migration core/0012
        values["changed_by"] = actor.name
    items.logged_change(
        g.store,
        lambda: g.store.update("gaia_drift_events", values, {"drift_id": ev["drift_id"]}),
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="drift_event",
        entity_id=str(ev["drift_id"]),
        action=status,
        before=ev,
        after={"status": status, "resolved_by": actor.name, "resolution": status},
    )


def _engineer(g: Gaia, actor: Actor) -> None:
    if not ReviewService(g.store).roles_for(actor, None) & PROMOTERS:
        from gaia.services import access

        raise access.deny(
            g.store,
            actor,
            action="resolve_pipeline_drift",
            required="engineer or admin",
            message="Only an engineer or admin can resolve pipeline drift.",
            entity_type="pipeline_drift",
        )


def restore(g: Gaia, drift_id: str, actor: Actor) -> None:
    """Redeploy GAIA's approved code where it was edited."""
    _engineer(g, actor)
    ev = _event(g, drift_id)
    pid, env = str(ev["entity_id"]).rsplit("@", 1)
    art = expected_artifact(g, pid, env)
    if art is None:
        raise ReleaseError("There's no approved code to restore.")
    if env == "prod" and g.cfg.pipelines.deploy_mode() == "git":
        raise ReleaseError("Prod is released by your CI/CD in git mode: revert the change in the repository.")
    runs = running_art(g, pid, env)
    own = running_spec(g, pid, env) if runs and runs["version"] == art["version"] else spec_of(g, pid, art)
    spec = for_env(g, own or load_spec(g, pid), env)
    files = bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"])
    )
    with platform_write(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline",
        entity_id=pid,
        op="deploy_pipeline",
        target=_target(spec, env, code_hash=art["code_hash"], restore=True),
        before={"platform_value_sha256": evidence.sha256(str(ev.get("platform_value") or ""))},
    ) as w:
        ref = _ops(g).deploy(spec, files, env)
        w.note(platform_pipeline_id=ref.platform_id, job_id=ref.job_id, code_hash=art["code_hash"])
    ref = ref.model_copy(
        update={"code_hash": art["code_hash"], "schedule": f"{spec.schedule} {spec.timezone}"}
    )
    _remember(g, pid, ref, actor=actor.name)
    _record(g, art, env, actor=actor.name, result="restored", ref=ref, attempt_id=w.attempt_id)
    _close(g, ev, "restored", actor)


def keep(g: Gaia, drift_id: str, actor: Actor, *, note: str = "") -> None:
    """Accept the edit: the deployed files become a new approved version of the code."""
    _engineer(g, actor)
    ev = _event(g, drift_id)
    pid, env = str(ev["entity_id"]).rsplit("@", 1)
    ref = deployed(g, pid).get(env)
    if ref is None:
        raise ReleaseError(f"{pid} isn't deployed to {env}.")
    _, files = _ops(g).current_spec(ref)
    code = _code(files)
    if masks.out_of_step(g, pid, code):
        raise ReleaseError(
            "This code isn't in step with the masks the security role approved. Restore the approved code, or "
            "draft the pipeline again. To take a mask off, propose removing it in Governance."
        )
    cur = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    row = {
        **(cur or {}),
        "files_json": items.dumps(code),
        "code_hash": content_hash(code),
        "change_class": "drift",
        "change_reasons_json": items.dumps([f"edit made in {env}, kept by {actor.name}"]),
        "evidence_json": items.dumps([f"kept from {env}" + (f": {note}" if note else "")]),
        "status": Status.APPROVED.value,
        "reviewer": actor.name,
        "reviewed_at": items.now(),
        "review_note": note or None,
    }
    items.add_version(
        g.store,
        "pipeline_artifact",
        cur,
        row,
        actor=actor.name,
        actor_type=ActorType.USER,
        action="approve:keep_drift",
    )
    _remember(g, pid, ref.model_copy(update={"code_hash": row["code_hash"]}), actor=actor.name)  # runs this
    _close(g, ev, "kept", actor)
