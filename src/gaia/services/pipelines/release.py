"""Release (spec 12.8): validate-only runs in dev, dev deploy after the code is approved, promotion by the
customer's setup (``pipelines.prod_deploy``), and the downloadable bundle.

Nothing here deploys, refreshes or merges without a recorded approval, and nothing reaches prod in ``git`` mode.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, cast

from gaia.adapters.base import GitOps, PipelineOps
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.pipelines import DeployedRef, PipelineSpec, code_hash, written_for
from gaia.domain.review import SELF_APPROVAL, SELF_PROMOTION, Actor, Approval
from gaia.domain.scrub import plain_error, scrub_error
from gaia.services import access, items
from gaia.services.container import Gaia
from gaia.services.pipelines import bundle, cost
from gaia.services.pipelines.draft import load_spec, out_of_step, running_art, running_spec, spec_of
from gaia.services.platform_writes import Write, platform_write
from gaia.services.review import ReviewService

TERMINAL = {"COMPLETED", "FAILED", "CANCELED"}
PROMOTERS = {Role.ENGINEER, Role.ADMIN}

log = logging.getLogger(__name__)


class ReleaseError(RuntimeError):
    pass


@dataclass
class ReleaseResult:
    pipeline_id: str
    env: str
    action: str  # validated | deployed | pr_opened | waiting_for_merge | released | refused
    ok: bool = True
    update_id: str | None = None
    pr_url: str | None = None
    messages: list[str] = field(default_factory=list)


# -- helpers -----------------------------------------------------------------------------------------------
def _ops(g: Gaia) -> PipelineOps:
    if g.pipeline_ops is None:
        raise ReleaseError("Pipelines isn't set up in this deployment (no pipeline operations adapter).")
    return g.pipeline_ops


def _artifact(g: Gaia, pid: str) -> dict[str, Any]:
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    if art is None:
        raise ReleaseError(f"No code drafted for {pid}. Run Draft pipeline first.")
    return art


def _approved(g: Gaia, pid: str) -> dict[str, Any]:
    art = _artifact(g, pid)
    if art["status"] != Status.APPROVED.value:
        raise ReleaseError(
            f"The code for {pid} (v{art['pipeline_version']}) is {art['status']}. "
            "An engineer approves it before anything is deployed."
        )
    files = items.loads(art["files_json"], {})
    if why := _decided_since(g, pid, files):
        raise ReleaseError(why)
    if content_hash(files) != art["code_hash"]:
        raise ReleaseError("The stored code doesn't match the approved code. Draft and review it again.")
    return art


def running_code(g: Gaia, pid: str, env: str) -> dict[str, Any]:
    """The approved code that runs there, for a rebuild: a newer version that still waits doesn't stop it."""
    art = running_art(g, pid, env)
    if art is None or art["status"] not in (Status.APPROVED.value, Status.PUBLISHED.value):
        return _approved(g, pid)
    if content_hash(items.loads(art["files_json"], {})) != art["code_hash"]:
        raise ReleaseError("The stored code doesn't match the approved code. Draft and review it again.")
    return art


def spec_for(g: Gaia, pid: str, art: dict[str, Any]) -> PipelineSpec:
    """The pipeline this code was written for, on the schedule people agreed to. An edit that was kept is code of the
    version it was made in, which isn't always the newest one."""
    now = load_spec(g, pid)
    own = spec_of(g, pid, art)
    if own is None:
        return now
    own.schedule, own.timezone = now.schedule, now.timezone
    return own


def next_spec(g: Gaia, pid: str) -> PipelineSpec:
    """The pipeline that a release of the current code would put into production."""
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    return spec_for(g, pid, art) if art else load_spec(g, pid)


def _decided_since(g: Gaia, pid: str, files: dict[str, str]) -> str | None:
    """What people decided that this code doesn't do: it can't be released (D-222)."""
    if refused := _refused(g, pid, files):
        return (
            f"Someone rejected {refused} of {pid}, and the code still has it. Reopen it, or change it and draft "
            "the pipeline again."
        )
    if out_of_step(g, pid):
        return (
            f"A mapping, a check or a mask of {pid} was changed after this code was written. Draft the pipeline again, then approve "
            "the new code."
        )
    return None


PARTS = (  # table, what a person calls it, the field that names it in the code
    ("gaia_pipelines", "the schedule", ""),
    ("gaia_pipeline_sources", "how a source is loaded", "asset_id"),
)


def schedule_waits(g: Gaia, pid: str) -> bool:
    """Production runs this code on another schedule than the one people agreed to since."""
    ref = deployed(g, pid).get("prod")
    if ref is None:
        return False
    spec = load_spec(g, pid)
    cur = items.get_current(g.store, "pipeline", pid) or {}
    drafted = items.loads(cur.get("spec_json"), {})
    was = ref.schedule or f"{drafted.get('schedule')} {drafted.get('timezone')}"
    return was != f"{spec.schedule} {spec.timezone}"


def _refused(g: Gaia, pid: str, files: dict[str, str]) -> str | None:
    """A part of the pipeline a person said no to and that this code still has: it can't be released (D-222)."""
    code = "\n".join(files.values()).lower()
    for table, what, named in PARTS:
        where = {"pipeline_id": pid, "is_current": True, "status": Status.REJECTED.value}
        for r in g.store.select(table, where):
            if not named or str(r.get(named) or "").rsplit(".", 1)[-1].lower() in code:
                return what
    return None


def content_hash(files: dict[str, str]) -> str:
    """The code hash GAIA approves: generated files without their version header line."""
    return code_hash({k: v.split("\n", 1)[1] if "\n" in v else "" for k, v in files.items()})


def for_env(g: Gaia, spec: PipelineSpec, env: str) -> PipelineSpec:
    """Prod lands in ``pipelines.prod_schema`` (another catalog is fine); dev keeps the drafted schema."""
    p = g.cfg.pipelines
    if env != "prod" or not p.prod_schema:
        return spec
    cat, sch = g.cfg.pipeline_prod_schema(spec.catalog).split(".", 1)
    return spec.model_copy(update={"catalog": cat, "schema_": sch, "run_as": p.run_as_prod or spec.run_as})


def deployed(g: Gaia, pid: str) -> dict[str, DeployedRef]:
    cur = items.get_current(g.store, "pipeline", pid)
    raw = items.loads(cur["deployed_json"], {}) if cur else {}
    return {env: DeployedRef.model_validate(r) for env, r in raw.items()}


def _remember(g: Gaia, pid: str, ref: DeployedRef, *, actor: str = "gaia:pipe-deploy") -> None:
    """Where the pipeline is deployed, changed with its before and after (D-131)."""
    old = {env: r.model_dump() for env, r in deployed(g, pid).items()}
    refs = {**old, ref.env: ref.model_dump()}
    if refs == old:
        return
    items.logged_change(
        g.store,
        lambda: g.store.update(
            "gaia_pipelines", {"deployed_json": items.dumps(refs)}, {"pipeline_id": pid, "is_current": True}
        ),
        actor=actor,
        actor_type=_actor_type(actor),
        entity_type="pipeline",
        entity_id=pid,
        action="deployed_ref",
        before={"deployed": old},
        after={"deployed": refs},
    )


def _actor_type(actor: str) -> ActorType:
    return ActorType.USER if "@" in actor else ActorType.SERVICE


def _set_release_state(g: Gaia, row: dict[str, Any], state: str, *, actor: str) -> None:
    """A deployment's release state, changed with its before and after (D-131)."""
    if row.get("release_state") == state:
        return
    items.logged_change(
        g.store,
        lambda: g.store.update(
            "gaia_pipeline_deployments", {"release_state": state}, {"deployment_id": row["deployment_id"]}
        ),
        actor=actor,
        actor_type=_actor_type(actor),
        entity_type="pipeline_deployment",
        entity_id=str(row["deployment_id"]),
        action="release_state",
        before={"release_state": row.get("release_state")},
        after={"release_state": state},
    )


def _target(spec: PipelineSpec, env: str, **kw: Any) -> dict[str, Any]:
    return {"object": f"pipeline {spec.name} ({env})", "kind": "pipeline", "env": env, **kw}


def _record(
    g: Gaia,
    art: dict[str, Any],
    env: str,
    *,
    actor: str,
    result: str,
    ref: DeployedRef | None = None,
    error: str | None = None,
    pr_url: str | None = None,
    release_state: str | None = None,
    update_id: str | None = None,
    approval_ref: str | None = None,
    attempt_id: str | None = None,
) -> str:
    did = uuid.uuid4().hex[:12]
    row = {
        "deployment_id": did,
        "pipeline_id": art["pipeline_id"],
        "artifact_id": art["artifact_id"],
        "artifact_version": art["version"],
        "env": env,
        "platform_pipeline_id": ref.platform_id if ref else None,
        "job_id": ref.job_id if ref else None,
        "code_hash": art["code_hash"],
        "deployed_by": actor,
        "approved_by": art.get("reviewer"),
        "deployed_at": items.now(),
        "result": result,
        "error": scrub_error(error, 500) if error else error,  # platform errors quote row values (D-121)
        "pr_url": pr_url,
        "release_state": release_state,
        "update_id": update_id,
        "approval_ref": approval_ref,
        "attempt_id": attempt_id,
    }
    row = items.existing(g.store, "gaia_pipeline_deployments", row)
    g.store.insert("gaia_pipeline_deployments", [row])
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER if "@" in actor else ActorType.SERVICE,
        entity_type="pipeline_deployment",
        entity_id=did,
        action=f"{result}:{env}",
        before=None,
        after=row,
    )
    return did


def wait(ops: PipelineOps, ref: DeployedRef, uid: str, *, timeout_s: float = 3600, poll_s: float = 15) -> str:
    deadline = time.monotonic() + timeout_s
    while True:
        st = ops.update_status(ref, uid)
        if st.state in TERMINAL or time.monotonic() > deadline:
            return st.state if st.state in TERMINAL else "TIMED_OUT"
        time.sleep(poll_s)


def _bundle(g: Gaia, spec: PipelineSpec, art: dict[str, Any]) -> dict[str, str]:
    return bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"])
    )


def _put(g: Gaia, ops: PipelineOps, spec: PipelineSpec, files: dict[str, str], env: str) -> DeployedRef:
    """Deploy these files, and check that they are what the pipeline runs now: a file that an earlier version left
    behind would load its table with the new version."""
    ref = ops.deploy(spec, files, env, earlier=_earlier(g, spec.pipeline_id))
    _, there = ops.current_spec(ref)
    want = approved_part(files)
    if (got := approved_part(there, ref.others)) != want:
        odd = sorted(k for k in {*got, *want} if got.get(k) != want.get(k))
        raise ReleaseError(
            "The files in Databricks don't match this version, so it wasn't run. These differ: "
            f"{', '.join(odd[:5])}{' and more' if len(odd) > 5 else ''}. Deploy it again. If it "
            "happens again, someone else is changing this folder."
        )
    return ref


def _earlier(g: Gaia, pid: str) -> set[str]:
    """The files of every version of this pipeline's code."""
    rows = items.history(g.store, "pipeline_artifact", f"{pid}:code")
    return {path for r in rows for path in items.loads(r["files_json"], {})}


CODE = ("transformations/", "governance/", "tasks/")


def approved_part(files: dict[str, str], others: Collection[str] = ()) -> dict[str, str]:
    """The files a person approves: ``governance/`` is reviewed and hashed with the code too (D-126). ``others``: files
    somebody else had there when Gaia deployed. In ``governance/`` and ``tasks/`` they never run; in
    ``transformations/`` they do as soon as someone points the pipeline at the whole folder, so there they count."""
    idle = {x for x in others if not x.startswith("transformations/")}
    return {k: v for k, v in files.items() if k.startswith(CODE) and k not in idle}


def _others(ref: DeployedRef) -> list[str]:
    if not ref.others:
        return []
    return [
        (
            "The pipeline's folder also has files that Gaia didn't write: "
            f"{', '.join(ref.others[:5])}{' and more' if len(ref.others) > 5 else ''}. They don't run "
            "with this version and were left in place."
        )
    ]


def _this_version(art: dict[str, Any]) -> dict[str, Any]:
    """Where a report about this code goes: a newer version can be drafted while the test runs, and it wasn't tested."""
    return {"artifact_id": art["artifact_id"], "version": art["version"]}


# -- validate (no approval needed: a validate-only update writes no data) ----------------------------------
def validate(g: Gaia, pid: str, *, actor: str = "gaia:pipe-validate") -> ReleaseResult:
    art = _artifact(g, pid)
    spec = spec_for(g, pid, art)
    ops = _ops(g)
    with platform_write(
        g.store,
        actor=actor,
        entity_type="pipeline",
        entity_id=pid,
        op="validate_pipeline",
        target=_target(spec, "dev", code_hash=art["code_hash"]),
        before={
            "deployed": (
                items.loads((items.get_current(g.store, "pipeline", pid) or {}).get("deployed_json"), {})
                or {}
            ).get("dev")
        },
    ) as w:
        ref = _put(g, ops, spec, _bundle(g, spec, art), "dev")
        w.note(platform_pipeline_id=ref.platform_id, job_id=ref.job_id)
        _remember(g, pid, ref, actor=actor)  # deployed even if validating fails, so pause/drift see it
        res = ops.validate(ref)
        w.note(ok=res.ok, errors=len(res.errors))
    est = cost.estimate(g, spec, cap=_cap(g, pid))
    report = {
        "ok": res.ok,
        "errors": res.errors,
        "datasets": res.datasets,
        "validated_at": items.now(),
        "code_hash": art["code_hash"],
        "env": "dev",
    }
    g.store.update(
        "gaia_pipeline_artifacts",
        {"validation_report_json": items.dumps(report), "cost_estimate_json": items.dumps(est)},
        _this_version(art),
    )
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="pipeline_artifact",
        entity_id=art["artifact_id"],
        action="validate:" + ("passed" if res.ok else "failed"),
        before=None,
        after=report,
    )
    return ReleaseResult(pid, "dev", "validated", ok=res.ok, messages=res.errors)


def _cap(g: Gaia, pid: str) -> float:
    cur = items.get_current(g.store, "pipeline", pid)
    return (
        float(cur["monthly_cost_alert"])
        if cur and cur.get("monthly_cost_alert")
        else g.cfg.pipelines.monthly_cost_alert
    )


# -- dev deploy (after the code is approved) ---------------------------------------------------------------
def deploy_dev(
    g: Gaia, pid: str, *, actor: str = "gaia:pipe-deploy", timeout_s: float = 3600
) -> ReleaseResult:
    art = _approved(g, pid)
    spec = spec_for(g, pid, art)
    ops = _ops(g)
    prev = deployed(g, pid).get("dev")
    w: Write | None = None
    try:
        with platform_write(
            g.store,
            actor=actor,
            entity_type="pipeline",
            entity_id=pid,
            op="deploy_pipeline",
            target=_target(spec, "dev", code_hash=art["code_hash"]),
            before={"code_hash": prev.code_hash if prev else None},
        ) as w:
            ref = _put(g, ops, spec, _bundle(g, spec, art), "dev")
            w.note(platform_pipeline_id=ref.platform_id, job_id=ref.job_id, code_hash=art["code_hash"])
            w.note(others=ref.others)
    except Exception as e:
        _record(
            g, art, "dev", actor=actor, result="failed", error=str(e), attempt_id=w.attempt_id if w else None
        )
        raise
    ref = ref.model_copy(
        update={
            "code_hash": art["code_hash"],
            "spec_hash": spec.spec_hash(),
            "schedule": f"{spec.schedule} {spec.timezone}",
        }
    )
    _remember(g, pid, ref, actor=actor)
    edits = _replaced(g, pid, "dev", actor)
    uid, state, err = _run_update(g, pid, spec, ref, "dev", actor=actor, timeout_s=timeout_s)
    out = ReleaseResult(pid, "dev", "deployed", ok=state == "COMPLETED", update_id=uid)
    if out.ok:
        out.messages = [
            *(
                ["It replaced an edit that someone had made to the code in dev outside Gaia."]
                if edits
                else []
            ),
            *_others(ref),
            *reconcile(g, spec),
        ]
    else:
        out.messages = [
            f"The run in dev {'was canceled' if state == 'CANCELED' else 'failed'}. "
            + (
                plain_error(err)
                if err
                else "Databricks gave no reason. See the event log on its pipeline page."
            )
        ]
    _record(
        g,
        art,
        "dev",
        actor=actor,
        result="deployed" if out.ok else "failed",
        ref=ref,
        error=err,
        update_id=uid,
        attempt_id=w.attempt_id if w else None,
    )
    report = {
        **items.loads(art["validation_report_json"], {}),
        "first_run": {"update_id": uid, "state": state},
    }
    report["reconciliation"] = out.messages
    values = {"validation_report_json": items.dumps(report)}
    if not items.loads(art.get("cost_estimate_json"), {}):  # the release window says what it will cost
        values["cost_estimate_json"] = items.dumps(cost.estimate(g, spec, cap=_cap(g, pid)))
    g.store.update(
        "gaia_pipeline_artifacts",
        values,
        _this_version(art),
    )
    _collect(g, pid)
    return out


RUN_ENDED = {
    "COMPLETED": "The run finished.",
    "CANCELED": "The run was cancelled.",
    "TIMED_OUT": "The run hasn't ended yet, and Gaia stopped waiting for it.",
}
REBUILD_ENDED = {
    "COMPLETED": "The tables are rebuilt.",
    "CANCELED": "The rebuild was cancelled.",
    "TIMED_OUT": "The rebuild hasn't ended yet, and Gaia stopped waiting for it.",
}


def _run_update(
    g: Gaia,
    pid: str,
    spec: PipelineSpec,
    ref: DeployedRef,
    env: str,
    *,
    actor: str,
    timeout_s: float,
    full_refresh: list[str] | None = None,
    approval_ref: str | None = None,
    history_lost: list[str] | None = None,
) -> tuple[str, str, str | None]:
    """Start an update and wait for it, audited as a platform write (D-131): failed unless it COMPLETED."""
    ops = _ops(g)
    op = "full_refresh" if full_refresh is not None else "start_update"
    state, err = "", None
    uid = ""
    try:
        with platform_write(
            g.store,
            actor=actor,
            entity_type="pipeline",
            entity_id=pid,
            op=op,
            target=_target(spec, env),
            intended={"datasets": spec.with_asides(full_refresh), "history_lost": history_lost or []}
            if full_refresh is not None
            else None,
            approval_ref=approval_ref,
        ) as w:
            uid = (
                ops.start_update(ref, full_refresh=full_refresh)
                if full_refresh is not None
                else ops.start_update(ref)
            )
            w.note(update_id=uid)
            state = wait(ops, ref, uid, timeout_s=timeout_s)
            w.note(state=state)
            if state != "COMPLETED":
                err = ops.update_status(ref, uid).error
                raise ReleaseError(
                    f"update {state.lower()}: {scrub_error(err) if err else 'see the event log'}"
                )
    except ReleaseError:
        pass  # the failed row is written; callers report the state
    return uid, state, err


def reconcile(g: Gaia, spec: PipelineSpec) -> list[str]:
    """Rows in each built target vs the mapping's validation report (current rows for SCD type 2)."""
    out: list[str] = []
    arts = {
        str(a["target_object"]).lower(): a
        for a in g.store.select("gaia_map_artifacts", {"is_current": True})
        if a["status"] in (Status.APPROVED.value, Status.PUBLISHED.value)  # published once its table is built
    }
    for d in spec.published():
        if not d.target or d.layer in ("validation", "quarantine") or d.kind == "merge_task":
            continue  # a SQL job writes into a table that also holds other rows
        a = arts.get(d.target.lower())
        if a is None:
            continue
        expected = (
            items.loads(a["validation_report_json"], {}).get("checks", {}).get("row_count", {}) or {}
        ).get("target_rows")
        table = g.engine.table_name(AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=d.name))
        where = " WHERE __END_AT IS NULL" if d.scd_type == 2 else ""
        try:
            got = int(g.engine.sql(f"SELECT count(*) AS n FROM {table}{where}")[0]["n"])
        except Exception as e:
            out.append(f"{d.name}: couldn't count rows ({scrub_error(e, 120)})")
            continue
        if expected is None:
            out.append(f"{d.name}: {got:,} rows (the mapping report has no row count)")
        elif got == int(expected):
            out.append(f"{d.name}: {got:,} rows, same as the approved mapping")
        else:
            out.append(
                f"{d.name}: {got:,} rows. The approved mapping had {int(expected):,} when it was checked. A check "
                "can have kept rows aside, or the source has changed since"
            )
    return out


def no_place(g: Gaia, pid: str, spec: PipelineSpec | None = None) -> str:
    """Why production has nowhere to put this pipeline's tables, or "". Two pipelines can't share a table, and a
    pipeline can't replace one Mapping built (D-229). A SQL job writes into the tables that are there."""
    spec = spec or next_spec(g, pid)
    if spec.style == "sql_job":
        return ""
    home = "Choose another schema in Settings, Modules, Pipelines, Production tables go to."
    prod = for_env(g, spec, "prod")
    where = f"{prod.catalog}.{prod.schema_}"
    if where.lower() == f"{spec.catalog}.{spec.schema_}".lower():
        return f"Production would write to {where}, where this pipeline's dev tables are. {home}"
    built = {
        str(r["target_object"]).lower() for r in g.store.select("gaia_map_artifacts") if r.get("published_at")
    }
    taken = sorted(d.name for d in prod.published() if f"{where}.{d.name}".lower() in built)
    if taken:
        return (
            f"Mapping already built {', '.join(taken[:3])}{' and more' if len(taken) > 3 else ''} in {where}, and "
            f"a pipeline can't replace a table it didn't make. {home}"
        )
    return ""


def dev_failed(art: dict[str, Any]) -> bool:
    ran = items.loads(art.get("validation_report_json"), {}).get("first_run") or {}
    return bool(ran) and ran.get("state") != "COMPLETED"


def not_run_in_dev(g: Gaia, pid: str, art: dict[str, Any]) -> str:
    """Why this code can't go to production yet, or "": it has to be in dev, and its last run there has to have ended
    well. The record of that run counts. That the same code is in dev isn't enough: a test without writing also puts
    it there, and so does an edit someone kept."""
    dev = deployed(g, pid).get("dev")
    runs = [
        r
        for r in g.store.select("gaia_pipeline_deployments", {"pipeline_id": pid, "env": "dev"})
        if r["code_hash"] == art["code_hash"] and r["result"] in ("deployed", "failed")
    ]
    if dev is None or dev.code_hash != art["code_hash"] or not runs:
        return "Deploy this version to dev and let it run before promoting it."
    if dev_failed(art) or max(runs, key=lambda r: str(r["deployed_at"]))["result"] == "failed":
        return "This version's last run in dev failed. Test it again before promoting it."
    return ""


# -- promotion (a separate approval by the technical owner) ------------------------------------------------
def alone(g: Gaia, actor: Actor) -> bool:
    """An admin may give both halves of an approval, flagged, unless this company wants two people (D-255)."""
    return not g.cfg.review.two_people and Role.ADMIN in ReviewService(g.store).global_roles(actor)


def second_promoter(g: Gaia, pid: str, art: dict[str, Any], actor: Actor) -> bool:
    """Refuse the code's reviewer as its promoter (D-135) unless an admin turned that off for a one-engineer
    team, or the reviewer is an admin who may do both. Returns whether it is a (flagged) self-promotion."""
    same = str(art.get("reviewer") or "").lower() == actor.name.lower()
    strict = g.cfg.pipelines.promotion_second_person or g.cfg.review.two_people
    if same and strict and not alone(g, actor):
        raise access.deny(
            g.store,
            actor,
            action="promote_same_person",
            required="a second engineer",
            message="You approved this code, so another engineer or admin has to promote it.",
            entity_type="pipeline",
            entity_id=pid,
            extra={"separation_of_duties": True, "first_half_by": [art.get("reviewer")]},
        )
    return same


def _replaced(g: Gaia, pid: str, env: str, actor: str) -> int:
    """The code Gaia just deployed took the place of these edits, so nobody can decide on them any more."""
    from gaia.services.pipelines import drift

    return drift.close_gone(g, pid, env, "replaced", actor)


def open_edits(g: Gaia, pid: str, replaces: Collection[str], *, env: str = "prod", look: bool = False) -> str:
    """Why the code can't be deployed there, or "": someone edited it outside Gaia, and the person who asks wasn't
    told. ``replaces``: the edits they were told about. ``look``: read the code in Databricks once more."""
    from gaia.services.pipelines import drift

    if env not in deployed(g, pid):
        return ""
    if look:
        drift.check(g, pid)
    new = [
        x
        for x in drift.open_events(g, pid)
        if str(x["entity_id"]).endswith(f"@{env}") and str(x["drift_id"]) not in replaces
    ]
    if not new:
        return ""
    return (
        f"Someone edited the code in {'production' if env == 'prod' else env} outside Gaia, and "
        "this would replace that edit. First decide in the step Run and watch: keep the edit or "
        "restore the approved code."
    )


def promote(
    g: Gaia, pid: str, actor: Actor, *, note: str = "", replaces: Collection[str] = ()
) -> ReleaseResult:
    art = _approved(g, pid)
    spec = spec_for(g, pid, art)
    roles = ReviewService(g.store).roles_for(actor, None)
    if not roles & PROMOTERS:
        raise access.deny(
            g.store,
            actor,
            action="promote_pipeline",
            required="engineer or admin",
            message="Only an engineer or admin can promote a pipeline to production.",
            entity_type="pipeline",
            entity_id=pid,
        )
    if why := not_run_in_dev(g, pid, art):
        raise ReleaseError(why)
    if why := no_place(g, pid, spec):
        raise ReleaseError(why)
    if why := open_edits(g, pid, replaces, look=True):
        raise ReleaseError(why)
    same = second_promoter(g, pid, art, actor)
    mode = g.cfg.pipelines.deploy_mode()
    approval = items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_artifact",
        entity_id=art["artifact_id"],
        action=f"approve:promotion:{mode}",
        before=None,
        after={"version": art["pipeline_version"], "code_hash": art["code_hash"], "note": note},
        approval=Approval(kind="promotion", exceptions=(SELF_PROMOTION,) if same else ()),
    )
    if mode == "gaia":
        return _deploy_prod(g, spec, art, actor=actor.name, approval_ref=approval)
    return _open_pr(g, spec, art, actor=actor.name, mode=mode, note=note, approval_ref=approval)


def _deploy_prod(
    g: Gaia, spec: PipelineSpec, art: dict[str, Any], *, actor: str, approval_ref: str | None = None
) -> ReleaseResult:
    ops = _ops(g)
    prod = for_env(g, spec, "prod")
    prev = deployed(g, spec.pipeline_id).get("prod")
    w: Write | None = None
    try:
        with platform_write(
            g.store,
            actor=actor,
            actor_type=_actor_type(actor),
            entity_type="pipeline",
            entity_id=spec.pipeline_id,
            op="deploy_pipeline",
            target=_target(prod, "prod", code_hash=art["code_hash"]),
            before={
                "code_hash": prev.code_hash if prev else None,
                "platform_pipeline_id": prev.platform_id if prev else None,
            },
            approval_ref=approval_ref,
        ) as w:
            ref = _put(
                g,
                ops,
                prod,
                bundle.bundle_files(
                    g,
                    prod,
                    items.loads(art["files_json"], {}),
                    version=int(art["pipeline_version"]),
                    home=spec,
                ),
                "prod",
            )
            w.note(platform_pipeline_id=ref.platform_id, job_id=ref.job_id, code_hash=art["code_hash"])
            w.note(others=ref.others)
    except Exception as e:
        _record(
            g,
            art,
            "prod",
            actor=actor,
            result="failed",
            error=str(e),
            approval_ref=approval_ref,
            attempt_id=w.attempt_id if w else None,
        )
        raise
    ref = ref.model_copy(
        update={
            "code_hash": art["code_hash"],
            "spec_hash": spec.spec_hash(),
            "schedule": f"{spec.schedule} {spec.timezone}",
        }
    )
    _remember(g, spec.pipeline_id, ref, actor=actor)
    _replaced(g, spec.pipeline_id, "prod", actor)
    _record(
        g,
        art,
        "prod",
        actor=actor,
        result="deployed",
        ref=ref,
        release_state="released",
        approval_ref=approval_ref,
        attempt_id=w.attempt_id if w else None,
    )
    return ReleaseResult(
        spec.pipeline_id,
        "prod",
        "released",
        messages=[f"Version {art['pipeline_version']} runs in production now.", *_others(ref)],
    )


def git_ops(g: Gaia) -> GitOps:
    """The customer's Git host: ``extras["git_ops"]``, or built on demand by the platform factory."""
    if "git_ops" in g.extras:
        return cast(GitOps, g.extras["git_ops"])
    p = g.cfg.pipelines
    if not p.git_remote:
        raise ReleaseError("No Git remote is configured (Settings → Modules → Pipelines → Git remote).")
    if not p.git_token_secret:
        raise ReleaseError("Set Pipelines → Git token secret to a {{secrets/<scope>/<key>}} reference.")
    make = g.extras.get("make_git_ops")
    if not callable(make):
        raise ReleaseError("This deployment can't reach a Git host.")
    return cast(GitOps, make(p.git_remote, p.git_token_secret))


def pr_branch(spec: PipelineSpec, version: int) -> str:
    return f"gaia/{bundle.key(spec)}/v{version}"


def _open_pr(
    g: Gaia,
    spec: PipelineSpec,
    art: dict[str, Any],
    *,
    actor: str,
    mode: str,
    note: str,
    approval_ref: str | None = None,
) -> ReleaseResult:
    p = g.cfg.pipelines
    version = int(art["pipeline_version"])
    branch = pr_branch(spec, version)
    if branch == p.release_branch:
        raise ReleaseError("Refusing to push to the release branch.")
    prod = for_env(g, spec, "prod")
    files = bundle.bundle_files(g, prod, items.loads(art["files_json"], {}), version=version, home=spec)
    root = bundle.folder(spec)
    report = items.loads(art["validation_report_json"], {})
    est = items.loads(art["cost_estimate_json"], {})
    body = "\n".join(
        [
            f"GAIA pipeline **{spec.name}** v{version} ({spec.subject_area}).",
            "",
            f"- Code approved by {art.get('reviewer') or '?'} at {art.get('reviewed_at') or '?'}",
            f"- Promotion approved by {actor}" + (f": {note}" if note else ""),
            f"- Code hash `{art['code_hash']}`; change class {art.get('change_class') or 'new'}",
            f"- Dev validation: {'passed' if report.get('ok') else 'not passed'}"
            + (f"; first run {report['first_run']['state']}" if report.get("first_run") else ""),
            *[f"  - {m}" for m in report.get("reconciliation", [])],
            f"- Estimated cost: ${est.get('monthly_estimate', 0):,.0f}/month (cap ${est.get('monthly_cap', 0):,.0f})",
            "",
            "Deploy with `databricks bundle deploy -t prod` from "
            + f"`{root}`."
            + (" GAIA deploys the merged commit itself once this merges." if mode == "git_then_gaia" else ""),
        ]
    )
    w: Write | None = None
    try:
        with platform_write(
            g.store,
            actor=actor,
            actor_type=_actor_type(actor),
            entity_type="pipeline",
            entity_id=spec.pipeline_id,
            op="open_pull_request",
            target={"object": f"{p.git_remote or 'git'}:{branch}", "kind": "pull_request", "env": "prod"},
            intended={"branch": branch, "base": p.release_branch, "code_hash": art["code_hash"]},
            approval_ref=approval_ref,
        ) as w:
            git, earlier = git_ops(g), _earlier(g, spec.pipeline_id)
            left = [  # the bundle runs its whole folder, so what an earlier version left there goes
                f"{root}/{k}"
                for k, v in git.files_at(p.release_branch, root).items()
                if k not in files and k in earlier and written_for(spec, v)
            ]
            url = git.open_pull_request(
                branch,
                p.release_branch,
                {f"{root}/{k}": v for k, v in files.items()},
                f"GAIA: {spec.name} v{version}",
                body,
                delete=left,
            )
            w.note(pr_url=url, branch=branch, deleted=left)
    except Exception as e:
        _record(
            g,
            art,
            "prod",
            actor=actor,
            result="failed",
            error=str(e),
            approval_ref=approval_ref,
            attempt_id=w.attempt_id if w else None,
        )
        raise
    _record(
        g,
        art,
        "prod",
        actor=actor,
        result="pr_opened",
        pr_url=url,
        release_state="pending",
        approval_ref=approval_ref,
        attempt_id=w.attempt_id if w else None,
    )
    return ReleaseResult(
        spec.pipeline_id, "prod", "pr_opened", pr_url=url, messages=[f"Pull request opened: {url}"]
    )


def sync_release(g: Gaia, pid: str, *, actor: str = "gaia:pipe-release") -> ReleaseResult:
    """Follow the open pull request. ``git_then_gaia``: deploy the merged commit when its code is the approved
    code. ``git``: record the merge; the customer's CI/CD deploys (drift marks it released)."""
    rows = [
        r
        for r in g.store.select("gaia_pipeline_deployments", where={"pipeline_id": pid, "env": "prod"})
        if r.get("pr_url")
    ]
    if not rows:
        return ReleaseResult(pid, "prod", "refused", ok=False, messages=["No pull request to follow."])
    last = max(rows, key=lambda r: str(r["deployed_at"]))
    if last.get("release_state") not in ("pending", "merged"):
        return ReleaseResult(pid, "prod", str(last.get("release_state")), pr_url=last["pr_url"])
    gops = git_ops(g)
    state, sha = gops.pull_request_state(last["pr_url"])
    if state != "merged":
        if state == "closed":
            _set_release_state(g, last, "closed", actor=actor)
        return ReleaseResult(pid, "prod", "waiting_for_merge", ok=state == "open", pr_url=last["pr_url"])
    mode = g.cfg.pipelines.deploy_mode()
    art = _artifact(g, pid)
    if mode != "git_then_gaia":
        _set_release_state(g, last, "merged", actor=actor)
        return ReleaseResult(
            pid, "prod", "merged", pr_url=last["pr_url"], messages=["Merged; your CI/CD deploys it."]
        )
    spec = spec_for(g, pid, art)
    merged = gops.files_at(sha or "", bundle.folder(spec))
    code = {k: v for k, v in merged.items() if k in items.loads(art["files_json"], {})}
    files = items.loads(art["files_json"], {})
    msg = None
    from gaia.services.pipelines.requests import undecided

    if (
        art["code_hash"] != last["code_hash"]
    ):  # neither the one that was merged nor the new one may go out by itself
        msg = (
            "Gaia wrote a newer version of the code after this pull request was opened. Release that version "
            "instead. Nothing was deployed."
        )
    elif (
        art["status"] != Status.APPROVED.value
        or content_hash(code) != last["code_hash"]
        or len(code) != len(files)
    ):
        msg = "The merged code isn't the approved code (edited in the pull request?). Nothing was deployed."
    elif why := _decided_since(g, pid, files):  # someone said no while the pull request was open
        msg = f"{why} Nothing was deployed."
    elif left := undecided(g, pid):  # reopened while the pull request was open
        msg = f"Decide {left} first, then release it again. Nothing was deployed."
    elif why := open_edits(g, pid, _known_edits(g, pid, last), look=True):  # made while it was open
        msg = f"{why} Nothing was deployed."
    if msg:
        _set_release_state(g, last, "blocked", actor=actor)
        items.audit(
            g.store,
            actor=actor,
            actor_type=ActorType.SERVICE,
            entity_type="pipeline_deployment",
            entity_id=last["deployment_id"],
            action="refuse:prod",
            before=None,
            after={"sha": sha, "reason": msg},
        )
        return ReleaseResult(pid, "prod", "refused", ok=False, pr_url=last["pr_url"], messages=[msg])
    _set_release_state(g, last, "merged", actor=actor)
    out = _deploy_prod(g, spec, art, actor=actor, approval_ref=last.get("approval_ref"))
    out.pr_url = last["pr_url"]
    return out


def _known_edits(g: Gaia, pid: str, asked: dict[str, Any]) -> list[str]:
    """The edits in production that were open when this release was asked for, so its window named them."""
    from gaia.domain.evidence import canonical_time
    from gaia.services.pipelines.drift import open_events

    at = canonical_time(asked["deployed_at"]) or ""
    return [str(x["drift_id"]) for x in open_events(g, pid) if (canonical_time(x["detected_at"]) or "") <= at]


# -- export ------------------------------------------------------------------------------------------------
def export(g: Gaia, pid: str, *, env: str = "dev") -> bytes:
    """The bundle as a zip (approved or not: reading code deploys nothing)."""
    art = _artifact(g, pid)
    home = spec_for(g, pid, art)
    spec = for_env(g, home, env)
    files = bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"]), home=home
    )
    return bundle.archive(files, bundle.folder(spec))


# -- full refresh guard (spec 12.9): never on GAIA's own initiative ---------------------------------------
def approve_full_refresh(g: Gaia, pid: str, datasets: list[str], actor: Actor, *, note: str = "") -> str:
    """The business owner's half for tables that keep history (``pipelines.reset.allowed = false``). Used once
    (D-135). An admin without the owner role gives it as a flagged override (D-134). Returns its event id."""
    roles = ReviewService(g.store).roles_for(actor, None)
    if not roles & {Role.OWNER, Role.ADMIN}:
        raise access.deny(
            g.store,
            actor,
            action="approve_full_refresh",
            required="owner or admin",
            message="Only the business owner (or an admin) can accept losing history.",
            entity_type="pipeline",
            entity_id=pid,
        )
    override = Role.OWNER not in roles
    return items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_full_refresh",
        entity_id=pid,
        action="approve:owner",
        after={"datasets": sorted(datasets), "note": note},
        approval=Approval(
            kind="refresh_owner", override=override, override_of="owner role" if override else None
        ),
    )


def _owner_approvals(g: Gaia, pid: str, locked: list[str]) -> list[dict[str, Any]]:
    """Owner approvals still usable for ``locked`` (D-135): they cover the datasets, no ``consume:owner`` row
    names them, and they're newer than the last engineer refresh that lost history of the same datasets (so an
    approval recorded before single use existed is used once too). Newest first."""
    rows = g.store.select("gaia_audit_log", {"entity_type": "pipeline_full_refresh", "entity_id": pid})
    consumed = {
        str((items.loads(r.get("after_json"), {}) or {}).get("approval"))
        for r in rows
        if r.get("action") == "consume:owner"
    }
    last_used = max(
        (
            str(r.get("event_at"))
            for r in rows
            if r.get("action") == "approve:engineer"
            and set((items.loads(r.get("after_json"), {}) or {}).get("history_lost") or []) & set(locked)
        ),
        default="",
    )
    out = [
        a
        for a in rows
        if a.get("action") == "approve:owner"
        and str(a["event_id"]) not in consumed
        and str(a.get("event_at")) > last_used
        and set(locked) <= set((items.loads(a.get("after_json"), {}) or {}).get("datasets", []))
    ]
    return sorted(out, key=lambda a: str(a.get("event_at")), reverse=True)


def _collect(g: Gaia, pid: str) -> None:
    """Every run someone asked for shows in the list of runs straight away; the scheduled harvest also picks it up."""
    from gaia.services.pipelines.harvest import harvest

    try:
        harvest(g, pid)
    except Exception as e:
        log.info("couldn't collect the run of %s: %s", pid, scrub_error(e, 200))


def run_now(g: Gaia, pid: str, actor: Actor, *, env: str = "prod", timeout_s: float = 3600) -> ReleaseResult:
    """One normal load now, besides the schedule: the approved code that is already there, no rebuild (D-180)."""
    from gaia.services.pipelines.precheck import precheck

    if not ReviewService(g.store).roles_for(actor, None) & PROMOTERS:
        raise access.deny(
            g.store,
            actor,
            action="run_pipeline",
            required="engineer or admin",
            message="Only an engineer or admin can run a pipeline.",
            entity_type="pipeline",
            entity_id=pid,
        )
    ref = deployed(g, pid).get(env)
    if ref is None:
        raise ReleaseError(f"{pid} isn't deployed to {env}.")
    ready = precheck(g, pid, actor=actor.name)
    if ready.stops(env):  # what only another environment reads doesn't stop this one
        gone = ready.missing(env)
        raise ReleaseError("A source column is gone: " + "; ".join(f"{a}: {c}" for a, c in gone.items()))
    spec = for_env(g, load_spec(g, pid), env)
    uid, state, err = _run_update(g, pid, spec, ref, env, actor=actor.name, timeout_s=timeout_s)
    _collect(g, pid)
    return ReleaseResult(
        pid,
        env,
        "ran",
        ok=state == "COMPLETED",
        update_id=uid,
        messages=[RUN_ENDED.get(state, "The run failed.") + (f" {scrub_error(err, 200)}" if err else "")],
    )


def full_refresh(
    g: Gaia,
    pid: str,
    datasets: list[str],
    actor: Actor,
    *,
    env: str = "dev",
    note: str = "",
    timeout_s: float = 3600,
) -> ReleaseResult:
    """An engineer's request, which is itself the recorded approval. Tables that keep history also need the
    owner's approval (by someone else, used once) from ``approve_full_refresh``; they are reset by redeploying
    with the property lifted for this one update, then redeploying the approved code. A failed re-protect is a
    critical incident (D-131)."""
    if not ReviewService(g.store).roles_for(actor, None) & PROMOTERS:
        raise access.deny(
            g.store,
            actor,
            action="full_refresh",
            required="engineer or admin",
            message="Only an engineer or admin can run a full refresh.",
            entity_type="pipeline",
            entity_id=pid,
        )
    ref = deployed(g, pid).get(env)
    if ref is None:
        raise ReleaseError(f"{pid} isn't deployed to {env}.")
    art = running_code(g, pid, env)
    home = running_spec(g, pid, env)
    spec = for_env(g, home, env)
    if gone := [n for n in datasets if n != "*" and n not in {d.name for d in spec.published()}]:
        raise ReleaseError(f"The deployed version doesn't build {', '.join(gone)}.")
    names = [d.name for d in spec.published()] if datasets == ["*"] else datasets
    locked = [n for n in names if not spec.dataset(n).resettable()]
    open_code: dict[str, str] = {}
    if locked:  # before the approval is used: these two only refuse
        if why := open_edits(g, pid, (), env=env, look=True):
            raise ReleaseError(why)
        open_code = _unlocked(spec, items.loads(art["files_json"], {}), locked)
    approval_ref: str | None = None
    flags: tuple[str, ...] = ()
    if locked:
        usable = _owner_approvals(g, pid, locked)
        both = alone(g, actor)
        others = [a for a in usable if both or str(a.get("actor")).lower() != actor.name.lower()]
        if usable and not others:
            raise access.deny(
                g.store,
                actor,
                action="full_refresh_same_person",
                required="the owner's approval given by someone else",
                message="You gave the owner's approval for this full refresh, so someone else has to run it.",
                entity_type="pipeline",
                entity_id=pid,
                extra={"separation_of_duties": True, "first_half_by": usable[0].get("actor")},
            )
        if not others:
            raise ReleaseError(
                (
                    f"A full refresh of {', '.join(locked)} rebuilds it from what the sources hold today. "
                    "Older history is lost. "
                )
                + (
                    "Accept that first"
                    if both
                    else "The business owner has to approve that first (a second person)"
                )
                + "; each approval is used once."
            )
        approval_ref = str(others[0]["event_id"])
        if str(others[0].get("actor")).lower() == actor.name.lower():
            flags = (SELF_APPROVAL,)
    items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_full_refresh",
        entity_id=pid,
        action="approve:engineer",
        after={
            "datasets": sorted(names),
            "env": env,
            "note": note,
            "history_lost": locked,
            "owner_approval": approval_ref,
        },
        approval=Approval(kind="refresh_engineer", exceptions=flags),
    )
    if approval_ref:  # consumed before anything changes: a failed refresh still uses it (D-135)
        items.audit(
            g.store,
            actor=actor.name,
            actor_type=ActorType.USER,
            entity_type="pipeline_full_refresh",
            entity_id=pid,
            action="consume:owner",
            after={"approval": approval_ref, "datasets": locked},
        )
    ops = _ops(g)
    files = bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"]), home=home
    )
    who = actor.name
    uid, state = "", "FAILED"
    try:
        if locked:  # inside the try: a partly applied unprotect is re-protected too
            from gaia.domain.pipelines import RESET_ALLOWED

            unlocked = spec.model_copy(deep=True)
            for d in unlocked.datasets:
                if d.name in locked:
                    d.properties[RESET_ALLOWED] = "true"
            with platform_write(
                g.store,
                actor=who,
                actor_type=ActorType.USER,
                entity_type="pipeline",
                entity_id=pid,
                op="unprotect_pipeline",
                target=_target(spec, env),
                before={"protected": locked},
                approval_ref=approval_ref,
            ) as w:
                opened = bundle.bundle_files(
                    g, unlocked, open_code, version=int(art["pipeline_version"]), home=home
                )
                _put(g, ops, unlocked, opened, env)
                w.note(unprotected=locked)
        uid, state, _err = _run_update(
            g,
            pid,
            spec,
            ref,
            env,
            actor=who,
            timeout_s=timeout_s,
            full_refresh=names,
            approval_ref=approval_ref,
            history_lost=locked,
        )
    finally:
        if locked:
            _reprotect(g, pid, spec, files, env, art, actor=who, approval_ref=approval_ref)
    _collect(g, pid)
    return ReleaseResult(
        pid,
        env,
        "refreshed",
        ok=state == "COMPLETED",
        update_id=uid,
        messages=[
            REBUILD_ENDED.get(state, "The rebuild failed. Look at the last run in the step Run and watch.")
        ],
    )


_LOCK = re.compile(r"""(['"])pipelines\.reset\.allowed\1\s*=\s*(['"]?)false\2""", re.IGNORECASE)


def _unlocked(spec: PipelineSpec, code: dict[str, str], names: list[str]) -> dict[str, str]:
    """The approved code with a full refresh allowed for these tables only. Databricks goes by the property in the
    code of the table (docs, 2026-12-26: ``pipelines.reset.allowed`` "controls whether a full refresh is allowed for
    this table"), so it is said there and not only in Gaia's own copy of the settings."""
    from gaia.services.pipelines import render

    out = dict(code)
    for n in names:
        path = render.path(spec.dataset(n))
        text, found = _LOCK.subn("'pipelines.reset.allowed' = 'true'", out.get(path, ""))
        if not found:
            raise ReleaseError(
                f"The setting in {path} that protects the history of {n} is missing, so the table can't "
                "be rebuilt. Restore the approved code, or draft the pipeline again."
            )
        out[path] = text
    return out


def _reprotect(
    g: Gaia,
    pid: str,
    spec: PipelineSpec,
    files: dict[str, str],
    env: str,
    art: dict[str, Any],
    *,
    actor: str,
    approval_ref: str | None,
) -> None:
    """Redeploy the approved code with history protection back on; retried once. A final failure is a critical
    incident: failed row, critical audit row, incident or alert, an ``unprotected`` deployment record."""
    ops = _ops(g)

    def critical(e: BaseException, w: Write) -> None:
        msg = (
            f"History protection is OFF for {spec.name} ({env}) after a full refresh: redeploy the approved code "
            f"now. {scrub_error(e, 200)}"
        )
        items.audit(
            g.store,
            actor=actor,
            actor_type=ActorType.USER,
            entity_type="pipeline",
            entity_id=pid,
            action="critical:history_protection_off",
            after={"env": env, "attempt": w.attempt_id, "error": scrub_error(e, 300)},
        )
        from gaia.services.pipelines.harvest import INCIDENTS, HarvestStats, _incident

        if g.store.table_exists(INCIDENTS):
            _incident(
                g,
                HarvestStats(),
                actor=actor,
                run=f"full_refresh:{pid}:{items.now().strftime('%Y%m%dT%H%M%S')}",
                asset=f"{spec.catalog}.{spec.schema_}",
                kind="history_protection_off",
                key=f"history_protection_off:{pid}:{env}",
                summary=msg,
                cause="The redeploy after a full refresh failed.",
                action="Redeploy the approved code (Pipelines → Deploy) and check the history tables.",
            )
        else:
            from gaia.services.notify import critical as notify_critical

            notify_critical(g, msg)
        _record(
            g,
            art,
            env,
            actor=actor,
            result="unprotected",
            error=str(e),
            approval_ref=approval_ref,
            attempt_id=w.attempt_id,
        )

    with platform_write(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="pipeline",
        entity_id=pid,
        op="reprotect_pipeline",
        target=_target(spec, env),
        approval_ref=approval_ref,
        critical=critical,
    ) as w:
        try:
            _put(g, ops, spec, files, env)
            w.note(retried=False)
        except Exception as first:
            w.note(retried=True, first_error=scrub_error(first, 200))
            _put(g, ops, spec, files, env)
