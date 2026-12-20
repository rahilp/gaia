"""Release (spec 12.8): validate-only runs in dev, dev deploy after the code is approved, promotion by the
customer's setup (``pipelines.prod_deploy``), and the downloadable bundle.

Nothing here deploys, refreshes or merges without a recorded approval, and nothing reaches prod in ``git`` mode.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

from gaia.adapters.base import GitOps, PipelineOps
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.pipelines import DeployedRef, PipelineSpec, code_hash
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.services import access, items
from gaia.services.container import Gaia
from gaia.services.pipelines import bundle, cost
from gaia.services.pipelines.draft import load_spec
from gaia.services.review import ReviewService

TERMINAL = {"COMPLETED", "FAILED", "CANCELED"}
PROMOTERS = {Role.ENGINEER, Role.ADMIN}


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
    if content_hash(files) != art["code_hash"]:
        raise ReleaseError("The stored code doesn't match the approved hash; draft and review it again.")
    return art


def content_hash(files: dict[str, str]) -> str:
    """The code hash GAIA approves: generated files without their version header line."""
    return code_hash({k: v.split("\n", 1)[1] if "\n" in v else "" for k, v in files.items()})


def for_env(g: Gaia, spec: PipelineSpec, env: str) -> PipelineSpec:
    """Prod lands in ``pipelines.prod_schema`` (another catalog is fine); dev keeps the drafted schema."""
    p = g.cfg.pipelines
    if env != "prod" or not p.prod_schema:
        return spec
    cat, sch = p.prod_schema.split(".", 1)
    return spec.model_copy(update={"catalog": cat, "schema_": sch, "run_as": p.run_as_prod or spec.run_as})


def deployed(g: Gaia, pid: str) -> dict[str, DeployedRef]:
    cur = items.get_current(g.store, "pipeline", pid)
    raw = items.loads(cur["deployed_json"], {}) if cur else {}
    return {env: DeployedRef.model_validate(r) for env, r in raw.items()}


def _remember(g: Gaia, pid: str, ref: DeployedRef) -> None:
    refs = {env: r.model_dump() for env, r in deployed(g, pid).items()}
    refs[ref.env] = ref.model_dump()
    g.store.update(
        "gaia_pipelines", {"deployed_json": items.dumps(refs)}, {"pipeline_id": pid, "is_current": True}
    )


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
    }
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


# -- validate (no approval needed: a validate-only update writes no data) ----------------------------------
def validate(g: Gaia, pid: str, *, actor: str = "gaia:pipe-validate") -> ReleaseResult:
    art = _artifact(g, pid)
    spec = load_spec(g, pid)
    ops = _ops(g)
    ref = ops.deploy(spec, _bundle(g, spec, art), "dev")
    _remember(g, pid, ref)
    res = ops.validate(ref)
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
        {"artifact_id": art["artifact_id"], "is_current": True},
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
    spec = load_spec(g, pid)
    ops = _ops(g)
    try:
        ref = ops.deploy(spec, _bundle(g, spec, art), "dev")
    except Exception as e:
        _record(g, art, "dev", actor=actor, result="failed", error=str(e))
        raise
    ref = ref.model_copy(update={"code_hash": art["code_hash"], "spec_hash": spec.spec_hash()})
    _remember(g, pid, ref)
    uid = ops.start_update(ref)
    state = wait(ops, ref, uid, timeout_s=timeout_s)
    err = ops.update_status(ref, uid).error if state != "COMPLETED" else None
    out = ReleaseResult(pid, "dev", "deployed", ok=state == "COMPLETED", update_id=uid)
    if out.ok:
        out.messages = reconcile(g, spec)
    else:
        out.messages = [
            f"First dev run {state.lower()}: {scrub_error(err) if err else 'see the pipeline event log'}"
        ]
    _record(g, art, "dev", actor=actor, result="deployed" if out.ok else "failed", ref=ref, error=err)
    report = {
        **items.loads(art["validation_report_json"], {}),
        "first_run": {"update_id": uid, "state": state},
    }
    report["reconciliation"] = out.messages
    g.store.update(
        "gaia_pipeline_artifacts",
        {"validation_report_json": items.dumps(report)},
        {"artifact_id": art["artifact_id"], "is_current": True},
    )
    return out


def reconcile(g: Gaia, spec: PipelineSpec) -> list[str]:
    """Rows in each built target vs the mapping's validation report (current rows for SCD type 2)."""
    out: list[str] = []
    arts = {
        str(a["target_object"]).lower(): a
        for a in g.store.select("gaia_map_artifacts", {"is_current": True})
        if a["status"] == Status.APPROVED.value
    }
    for d in spec.published():
        if not d.target or d.layer in ("validation", "quarantine"):
            continue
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
                f"{d.name}: {got:,} rows vs {int(expected):,} in the approved mapping; check quarantine"
            )
    return out


# -- promotion (a separate approval by the technical owner) ------------------------------------------------
def promote(g: Gaia, pid: str, actor: Actor, *, note: str = "") -> ReleaseResult:
    art = _approved(g, pid)
    spec = load_spec(g, pid)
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
    dev = deployed(g, pid).get("dev")
    if dev is None or dev.code_hash != art["code_hash"]:
        raise ReleaseError("Deploy this version to dev and let it run before promoting it.")
    mode = g.cfg.pipelines.deploy_mode()
    items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_artifact",
        entity_id=art["artifact_id"],
        action=f"approve:promotion:{mode}",
        before=None,
        after={"version": art["pipeline_version"], "code_hash": art["code_hash"], "note": note},
    )
    if mode == "gaia":
        return _deploy_prod(g, spec, art, actor=actor.name)
    return _open_pr(g, spec, art, actor=actor.name, mode=mode, note=note)


def _deploy_prod(g: Gaia, spec: PipelineSpec, art: dict[str, Any], *, actor: str) -> ReleaseResult:
    ops = _ops(g)
    prod = for_env(g, spec, "prod")
    try:
        ref = ops.deploy(
            prod,
            bundle.bundle_files(
                g, prod, items.loads(art["files_json"], {}), version=int(art["pipeline_version"])
            ),
            "prod",
        )
    except Exception as e:
        _record(g, art, "prod", actor=actor, result="failed", error=str(e))
        raise
    ref = ref.model_copy(update={"code_hash": art["code_hash"], "spec_hash": spec.spec_hash()})
    _remember(g, spec.pipeline_id, ref)
    _record(g, art, "prod", actor=actor, result="deployed", ref=ref, release_state="released")
    return ReleaseResult(
        spec.pipeline_id, "prod", "released", messages=[f"Deployed v{art['pipeline_version']} to prod"]
    )


def git_ops(g: Gaia) -> GitOps:
    """The customer's Git host: ``extras["git_ops"]``, or built on demand by the platform factory."""
    if "git_ops" in g.extras:
        return cast(GitOps, g.extras["git_ops"])
    p = g.cfg.pipelines
    if not p.git_remote:
        raise ReleaseError("No Git remote is configured (Settings → Pipelines → Git remote).")
    if not p.git_token_secret:
        raise ReleaseError("Set Pipelines → Git token secret to a {{secrets/<scope>/<key>}} reference.")
    make = g.extras.get("make_git_ops")
    if not callable(make):
        raise ReleaseError("This deployment can't reach a Git host.")
    return cast(GitOps, make(p.git_remote, p.git_token_secret))


def pr_branch(spec: PipelineSpec, version: int) -> str:
    return f"gaia/{bundle.key(spec)}/v{version}"


def _open_pr(
    g: Gaia, spec: PipelineSpec, art: dict[str, Any], *, actor: str, mode: str, note: str
) -> ReleaseResult:
    p = g.cfg.pipelines
    version = int(art["pipeline_version"])
    branch = pr_branch(spec, version)
    if branch == p.release_branch:
        raise ReleaseError("Refusing to push to the release branch.")
    prod = for_env(g, spec, "prod")
    files = bundle.bundle_files(g, prod, items.loads(art["files_json"], {}), version=version)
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
    try:
        url = git_ops(g).open_pull_request(
            branch,
            p.release_branch,
            {f"{root}/{k}": v for k, v in files.items()},
            f"GAIA: {spec.name} v{version}",
            body,
        )
    except Exception as e:
        _record(g, art, "prod", actor=actor, result="failed", error=str(e))
        raise
    _record(g, art, "prod", actor=actor, result="pr_opened", pr_url=url, release_state="pending")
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
            g.store.update(
                "gaia_pipeline_deployments",
                {"release_state": "closed"},
                {"deployment_id": last["deployment_id"]},
            )
        return ReleaseResult(pid, "prod", "waiting_for_merge", ok=state == "open", pr_url=last["pr_url"])
    mode = g.cfg.pipelines.deploy_mode()
    art = _artifact(g, pid)
    if mode != "git_then_gaia":
        g.store.update(
            "gaia_pipeline_deployments", {"release_state": "merged"}, {"deployment_id": last["deployment_id"]}
        )
        return ReleaseResult(
            pid, "prod", "merged", pr_url=last["pr_url"], messages=["Merged; your CI/CD deploys it."]
        )
    spec = load_spec(g, pid)
    merged = gops.files_at(sha or "", bundle.folder(spec))
    code = {k: v for k, v in merged.items() if k in items.loads(art["files_json"], {})}
    if (
        art["status"] != Status.APPROVED.value
        or content_hash(code) != last["code_hash"]
        or len(code) != len(items.loads(art["files_json"], {}))
    ):
        g.store.update(
            "gaia_pipeline_deployments",
            {"release_state": "blocked"},
            {"deployment_id": last["deployment_id"]},
        )
        msg = "The merged code isn't the approved code (edited in the pull request?). Nothing was deployed."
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
    g.store.update(
        "gaia_pipeline_deployments", {"release_state": "merged"}, {"deployment_id": last["deployment_id"]}
    )
    out = _deploy_prod(g, spec, art, actor=actor)
    out.pr_url = last["pr_url"]
    return out


# -- export ------------------------------------------------------------------------------------------------
def export(g: Gaia, pid: str, *, env: str = "dev") -> bytes:
    """The bundle as a zip (approved or not: reading code deploys nothing)."""
    art = _artifact(g, pid)
    spec = for_env(g, load_spec(g, pid), env)
    files = bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"])
    )
    return bundle.archive(files, bundle.folder(spec))


# -- full refresh guard (spec 12.9): never on GAIA's own initiative ---------------------------------------
def approve_full_refresh(g: Gaia, pid: str, datasets: list[str], actor: Actor, *, note: str = "") -> None:
    """The business owner's half for tables that keep history (``pipelines.reset.allowed = false``)."""
    if not ReviewService(g.store).roles_for(actor, None) & {Role.OWNER, Role.ADMIN}:
        raise access.deny(
            g.store,
            actor,
            action="approve_full_refresh",
            required="owner or admin",
            message="Only the business owner (or an admin) can accept losing history.",
            entity_type="pipeline",
            entity_id=pid,
        )
    items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_full_refresh",
        entity_id=pid,
        action="approve:owner",
        after={"datasets": sorted(datasets), "note": note},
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
    owner's approval (by someone else) from ``approve_full_refresh``; they are reset by redeploying with the
    property lifted for this one update, then redeploying the approved code."""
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
    art = _approved(g, pid)
    spec = for_env(g, load_spec(g, pid), env)
    names = [d.name for d in spec.published()] if datasets == ["*"] else datasets
    locked = [n for n in names if not spec.dataset(n).resettable()]
    if locked:
        owners = [
            a
            for a in g.store.select(
                "gaia_audit_log", {"entity_type": "pipeline_full_refresh", "entity_id": pid}
            )
            if a["action"] == "approve:owner"
            and str(a.get("actor")) != actor.name
            and set(locked) <= set((items.loads(a.get("after_json"), {}) or {}).get("datasets", []))
        ]
        if not owners:
            raise ReleaseError(
                f"A full refresh of {', '.join(locked)} rebuilds it from what the sources hold today and loses "
                "older history. The business owner has to approve that first (a second person)."
            )
    items.audit(
        g.store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="pipeline_full_refresh",
        entity_id=pid,
        action="approve:engineer",
        after={"datasets": sorted(names), "env": env, "note": note, "history_lost": locked},
    )
    ops = _ops(g)
    files = bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"])
    )
    if locked:
        from gaia.domain.pipelines import RESET_ALLOWED

        unlocked = spec.model_copy(deep=True)
        for d in unlocked.datasets:
            if d.name in locked:
                d.properties.pop(RESET_ALLOWED, None)
        ops.deploy(unlocked, files, env)
    try:
        uid = ops.start_update(ref, full_refresh=names)
        state = wait(ops, ref, uid, timeout_s=timeout_s)
    finally:
        if locked:
            ops.deploy(spec, files, env)  # the approved code, with history protection back on
    return ReleaseResult(
        pid,
        env,
        "refreshed",
        ok=state == "COMPLETED",
        update_id=uid,
        messages=[f"full refresh {state.lower()}"],
    )
