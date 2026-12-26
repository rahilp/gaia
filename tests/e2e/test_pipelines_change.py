"""Pipelines slice 8: breaking changes need two approvals, full refreshes of history are guarded, hand edits
and CI/CD deploys are caught as drift, and a dropped source column pauses the job before it runs."""

from __future__ import annotations

import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.domain.assets import TableSchema
from gaia.domain.enums import ActorType
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import bundle, drift, precheck, release
from gaia.services.pipelines.draft import draft, load_spec, pipeline_id, save
from gaia.services.review import PermissionDenied, ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ENGINEER = Actor(name="eng@insightglobal.example", groups=[])
OWNER = Actor(name="owner@insightglobal.example", groups=[])
ACCOUNT = """target: erp2_account_ch
write_mode: merge
load: {scd_type: 2}
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: cust_no, type: string, required: true, business_key: true}
  - {name: cust_name, type: string}
"""
# The fake model fills cust_no from LEGACY_CUST_NO, which 300 of the 800 customers have. The code's row count
# check then fails, and code whose checks failed can't be approved (D-194). A person corrects the mapping.
CUST_NO = {"transform_expr": "cust_hdr.CUST_NO", "source_refs_json": '["gaia_demo.erp2.cust_hdr.CUST_NO"]'}
PID = pipeline_id("General")
SRC = "gaia_demo.erp2.cust_hdr"


@pytest.fixture(scope="module")
def ch(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_change")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    now = items.now()
    g.store.insert(
        "gaia_roles",
        [
            {
                "principal": a.name,
                "principal_type": "user",
                "role": r,
                "scope_pattern": "*",
                "created_by": "t",
                "created_at": now,
            }
            for a, r in ((ENGINEER, "engineer"), (OWNER, "owner"))
        ],
    )
    create_project(g, "ch_account", ACCOUNT, [SRC], "eng")
    assert not propose(g, ["ch_account"]).errors
    rs = ReviewService(g.store)
    for t, k, i in (("gaia_map_joins", "map_join", "join_id"), ("gaia_mappings", "mapping", "mapping_id")):
        for r in g.store.select(t, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                fix = CUST_NO if r.get("target_column") == "cust_no" else None
                rs.approve(k, r[i], ADMIN, edits=fix)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "ch_account")), ADMIN)
    draft(g, ["ch_account"])
    rs.approve("pipeline_artifact", f"{PID}:code", ENGINEER)
    assert release.deploy_dev(g, PID, timeout_s=60).ok
    return g, rs


def _art(g):
    return items.get_current(g.store, "pipeline_artifact", f"{PID}:code")


def test_business_key_change_is_breaking_and_needs_two_approvals(ch) -> None:
    g, rs = ch
    spec = load_spec(g, PID)
    changed = spec.model_copy(deep=True)
    changed.dataset("erp2_account_ch").keys = ["cust_no"]
    assert save(g, changed, actor="gaia:pipe-draft")
    art = _art(g)
    assert art["change_class"] == "breaking" and art["status"] == "needs_owner"
    assert items.loads(art["approvals_needed_json"], []) == ["owner", "engineer"]
    assert any("identify a row change" in r for r in items.loads(art["change_reasons_json"], []))
    assert any("two approvals" in e for e in items.loads(art["evidence_json"], []))
    with pytest.raises(PermissionDenied, match="business owner"):
        rs.approve("pipeline_artifact", f"{PID}:code", ENGINEER)
    half = rs.approve("pipeline_artifact", f"{PID}:code", OWNER)
    assert half["status"] == "proposed" and items.loads(half["approvals_needed_json"], []) == ["engineer"]
    with pytest.raises(release.ReleaseError):
        release.deploy_dev(g, PID)  # not approved yet
    rs.reject("pipeline_artifact", f"{PID}:code", ENGINEER, reason="keep the composite key")
    assert save(g, spec, actor="gaia:pipe-draft")  # back to the approved shape: compared with what's approved
    art = _art(g)
    assert art["change_class"] == "compatible" and items.loads(art["approvals_needed_json"], []) == [
        "engineer"
    ]
    rs.approve("pipeline_artifact", f"{PID}:code", ENGINEER)
    assert release.deploy_dev(g, PID, timeout_s=60).ok


def test_a_draft_is_compared_with_approved_code_and_not_with_a_draft_nobody_approved(ch) -> None:
    g, rs = ch
    spec = load_spec(g, PID)
    first = spec.model_copy(deep=True)
    d = next(x for x in first.datasets if "cust_hdr.CUST_NAME AS" in (x.sql or ""))
    d.sql = d.sql.replace("cust_hdr.CUST_NAME AS", "UPPER(cust_hdr.CUST_NAME) AS")
    assert save(g, first, actor="gaia:pipe-draft")
    second = first.model_copy(deep=True)
    second.dataset("erp2_account_ch").comment = "Said better."
    assert save(g, second, actor="gaia:pipe-draft")
    art = _art(g)
    why = items.loads(art["change_reasons_json"], [])
    assert any("cust_name is filled in another way" in x and "UPPER(cust_hdr.CUST_NAME)" in x for x in why)
    assert "+" in art["diff_text"] and "UPPER(cust_hdr.CUST_NAME)" in art["diff_text"]
    assert any(str(x).startswith("Compared with version") for x in items.loads(art["evidence_json"], []))
    rs.reject("pipeline_artifact", f"{PID}:code", ENGINEER, reason="not now")
    assert save(g, spec, actor="gaia:pipe-draft")
    rs.approve("pipeline_artifact", f"{PID}:code", ENGINEER)
    assert release.deploy_dev(g, PID, timeout_s=60).ok
    assert items.loads(_art(g)["cost_estimate_json"], {}).get("monthly_estimate") is not None


def test_full_refresh_of_history_needs_the_owner_too(ch) -> None:
    g, _ = ch
    spec = load_spec(g, PID)
    assert not spec.dataset("erp2_account_ch").resettable()
    with pytest.raises(PermissionError):
        release.full_refresh(g, PID, ["erp2_account_ch"], OWNER)  # owners don't run refreshes
    with pytest.raises(release.ReleaseError, match="Older history is lost"):
        release.full_refresh(g, PID, ["erp2_account_ch"], ENGINEER)
    with pytest.raises(PermissionError):  # an engineer can't stand in for the owner
        release.approve_full_refresh(g, PID, ["erp2_account_ch"], ENGINEER)
    release.approve_full_refresh(g, PID, ["erp2_account_ch"], OWNER, note="backfilled from snapshot")
    out = release.full_refresh(g, PID, ["erp2_account_ch"], ENGINEER, timeout_s=60)
    assert out.ok, out.messages
    deployed_spec, _ = g.pipeline_ops.current_spec(release.deployed(g, PID)["dev"])
    assert not deployed_spec.dataset("erp2_account_ch").resettable()  # protection is back on
    acts = [a["action"] for a in g.store.select("gaia_audit_log", {"entity_type": "pipeline_full_refresh"})]
    assert acts.count("approve:owner") == 1 and "approve:engineer" in acts


def test_full_refresh_is_audited_and_the_owner_approval_is_single_use(ch) -> None:
    """D-131, D-135: the refresh above consumed the owner's approval; its platform writes all have outcomes."""
    g, _ = ch
    rows = g.store.select("gaia_audit_log", {"entity_type": "pipeline_full_refresh", "entity_id": PID})
    (approval,) = [r for r in rows if r["action"] == "approve:owner"]
    (consumed,) = [r for r in rows if r["action"] == "consume:owner"]
    assert items.loads(consumed["after_json"], {})["approval"] == approval["event_id"]
    with pytest.raises(release.ReleaseError, match="each approval is used once"):
        release.full_refresh(g, PID, ["erp2_account_ch"], ENGINEER)
    writes = g.store.select("gaia_audit_log", {"entity_type": "pipeline", "entity_id": PID})
    for op in ("unprotect_pipeline", "full_refresh", "reprotect_pipeline"):
        got = sorted(r["outcome"] for r in writes if r["action"] == f"platform:{op}")
        assert "attempt" in got and "done" in got and "failed" not in got, (op, got)
    from gaia.services import audit_chain

    assert not audit_chain.protection_findings(g.store)


def test_same_person_cannot_give_both_halves_of_a_refresh(ch, monkeypatch) -> None:
    g, _ = ch
    monkeypatch.setattr(g.cfg.review, "two_people", True)  # off, an admin may give both (D-255)
    release.approve_full_refresh(g, PID, ["erp2_account_ch"], ADMIN, note="admin as owner")
    with pytest.raises(PermissionError):
        release.full_refresh(g, PID, ["erp2_account_ch"], ADMIN)
    (d,) = g.store.select("gaia_audit_log", {"action": "denied:full_refresh_same_person"})
    assert items.loads(d["after_json"], {})["separation_of_duties"] is True
    (ov,) = [
        r
        for r in g.store.select("gaia_audit_log", {"action": "approve:owner", "entity_id": PID})
        if r["actor"] == ADMIN.name
    ]
    assert ov["is_override"] == "true" and "admin_override" in ov["sod_exception"]
    out = release.full_refresh(g, PID, ["erp2_account_ch"], ENGINEER, timeout_s=60)  # a second person
    assert out.ok, out.messages


def test_hand_edit_is_drift_then_restore_or_keep(ch) -> None:
    g, _ = ch
    assert drift.check(g, PID).drifted == []
    ref = release.deployed(g, PID)["dev"]
    f = next((g.pipeline_ops._dir(ref.platform_id) / "files" / "transformations").rglob("*.sql"))
    f.write_text(f.read_text() + "\n-- tuned by hand\n")
    assert drift.check(g, PID).drifted == ["dev"]
    drift.check(g, PID)
    (ev,) = drift.open_events(g, PID)  # one event, not one per run
    with pytest.raises(PermissionError):
        drift.restore(g, ev["drift_id"], OWNER)
    drift.restore(g, ev["drift_id"], ENGINEER)
    assert drift.check(g, PID).drifted == [] and not drift.open_events(g, PID)

    f.write_text(f.read_text() + "\n-- tuned again\n")
    drift.check(g, PID)
    (ev,) = drift.open_events(g, PID)
    drift.keep(g, ev["drift_id"], ENGINEER, note="the hint helps")
    art = _art(g)
    assert art["change_class"] == "drift" and art["status"] == "approved"
    assert drift.check(g, PID).drifted == []


def test_an_approved_version_nobody_released_is_no_hand_edit_and_never_the_repair(ch) -> None:
    g, _ = ch
    was = _art(g)
    ref = release.deployed(g, PID)["dev"]
    assert ref.code_hash == was["code_hash"]
    newer = items.loads(was["files_json"], {})
    name = next(n for n in newer if n.startswith("transformations/"))
    newer[name] += "\n-- version two\n"
    row = {
        **was,
        "files_json": items.dumps(newer),
        "code_hash": release.content_hash(newer),
        "status": "approved",
    }
    items.add_version(
        g.store,
        "pipeline_artifact",
        was,
        row,
        actor=ENGINEER.name,
        actor_type=ActorType.USER,
        action="approve:test",
    )
    assert drift.check(g, PID).drifted == [] and not drift.open_events(g, PID)
    f = next((g.pipeline_ops._dir(ref.platform_id) / "files" / "transformations").rglob("*.sql"))
    f.write_text(f.read_text() + "\n-- by hand\n")
    assert drift.check(g, PID).drifted == ["dev"]
    (ev,) = drift.open_events(g, PID)
    drift.restore(g, ev["drift_id"], ENGINEER)
    _, files = g.pipeline_ops.current_spec(release.deployed(g, PID)["dev"])
    assert not [n for n, text in files.items() if "-- version two" in text or "-- by hand" in text]
    back = {**was, "status": "approved"}  # for the tests after this one
    items.add_version(
        g.store,
        "pipeline_artifact",
        _art(g),
        back,
        actor=ENGINEER.name,
        actor_type=ActorType.USER,
        action="approve:test",
    )
    assert drift.check(g, PID).drifted == []


def test_ci_deploy_is_released_or_drifted(ch) -> None:
    g, _ = ch
    g.cfg.pipelines.prod_deploy = "git"
    g.cfg.pipelines.prod_schema = "gaia_demo.curated_prod_ch"
    with pytest.raises(release.ReleaseError, match="Deploy this version to dev"):
        release.promote(g, PID, ADMIN)  # the edit somebody kept above never ran
    assert release.deploy_dev(g, PID, timeout_s=60).ok
    out = release.promote(g, PID, ADMIN)
    g.extras["git_ops"].merge(out.pr_url)
    release.sync_release(g, PID)
    art = _art(g)
    spec = release.for_env(g, load_spec(g, PID), "prod")
    files = bundle.bundle_files(
        g, spec, items.loads(art["files_json"], {}), version=int(art["pipeline_version"])
    )
    g.pipeline_ops.deploy(spec, files, "prod")  # the customer's CI/CD
    assert drift.check(g, PID).released == ["prod"]
    rows = g.store.select("gaia_pipeline_deployments", {"pipeline_id": PID, "env": "prod"})
    assert max(rows, key=lambda r: str(r["deployed_at"]))["release_state"] == "released"
    edited = {
        **files,
        "transformations/silver/erp2_account_ch.sql": files["transformations/silver/erp2_account_ch.sql"]
        + "\n-- repo edit\n",
    }
    g.pipeline_ops.deploy(spec, edited, "prod")
    assert drift.check(g, PID).drifted == ["prod"]
    rows = g.store.select("gaia_pipeline_deployments", {"pipeline_id": PID, "env": "prod"})
    assert max(rows, key=lambda r: str(r["deployed_at"]))["release_state"] == "drifted"
    (ev,) = [e for e in drift.open_events(g, PID) if e["entity_id"].endswith("@prod")]
    with pytest.raises(release.ReleaseError, match="CI/CD"):
        drift.restore(g, ev["drift_id"], ENGINEER)


def test_the_check_before_a_run_goes_by_what_runs_and_not_by_a_newer_mapping(ch) -> None:
    g, _ = ch
    spec = load_spec(g, PID)
    before = precheck.running_columns(g, spec)
    assert before[SRC] == precheck.used_columns(g, spec.project_ids)[SRC]
    rows = g.store.select("gaia_mappings", {"project_id": spec.project_ids[0], "is_current": True})
    m = next(r for r in rows if r["transform_type"] == "direct" and SRC in str(r["source_refs_json"]))
    other = f"{SRC}.never_read"
    newer = {**m, "source_refs_json": items.dumps([other]), "transform_expr": "NULL", "status": "approved"}
    who = {"actor": ENGINEER.name, "actor_type": ActorType.USER, "action": "approve:test"}
    items.add_version(g.store, "mapping", m, newer, **who)
    assert "never_read" in precheck.used_columns(g, spec.project_ids)[SRC]
    assert precheck.running_columns(g, spec) == before
    cur = items.get_current(g.store, "mapping", m["mapping_id"])
    items.add_version(g.store, "mapping", cur, {**m, "status": "approved"}, **who)


def test_dropped_source_column_pauses_the_job(ch, monkeypatch) -> None:
    g, _ = ch
    used = precheck.used_columns(g, load_spec(g, PID).project_ids)
    assert "cust_nm" in used[SRC] or any("name" in c for c in used[SRC])
    assert precheck.precheck(g, PID).ok
    real = g.collector.describe
    gone = sorted(used[SRC])[-1]

    def describe(asset):
        s = real(asset)
        if asset.asset_id == SRC:
            return TableSchema(asset=s.asset, columns=[c for c in s.columns if c.name.lower() != gone])
        return s

    monkeypatch.setattr(g.collector, "describe", describe)
    stats = precheck.precheck(g, PID)
    assert not stats.ok and stats.blocked == {SRC: [gone]} and "dev" in stats.paused
    assert g.pipeline_ops.paused(release.deployed(g, PID)["dev"])
    inc = [i for i in g.store.select("gaia_dq_incidents") if i["kind"] == "schema_change_blocked"]
    assert len(inc) == 1 and gone in inc[0]["summary"]
    precheck.precheck(g, PID)
    assert len([i for i in g.store.select("gaia_dq_incidents") if i["kind"] == "schema_change_blocked"]) == 1
    with pytest.raises(RuntimeError, match="still missing"):
        precheck.unpause(g, PID, actor=ENGINEER.name)
    monkeypatch.setattr(g.collector, "describe", real)
    assert "dev" in precheck.unpause(g, PID, actor=ENGINEER.name)
    assert not g.pipeline_ops.paused(release.deployed(g, PID)["dev"])
