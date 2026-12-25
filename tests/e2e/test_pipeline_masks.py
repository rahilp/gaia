"""Masks on the tables Gaia's own pipelines build (D-230): proposed, approved, written into the code, taken off."""

from __future__ import annotations

import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.domain.assets import AssetRef
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.governance import job_apply, job_scan
from gaia.jobs.mapping import job_codegen
from gaia.services import governance as gov
from gaia.services import items, roles
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import masks, release
from gaia.services.pipelines.draft import draft, load_spec, out_of_step
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
PROMOTER = Actor(name="admin2@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
SEC = Actor(name="sam@crunchyfit.example", groups=["data-security"])
MODEL = """target: member_contact
description: One row per member with how to reach them.
write_mode: merge
load: {mode: full, scd_type: 1}
columns:
  - {name: member_id, type: string, required: true, business_key: true}
  - {name: reach_at, type: string, description: The email address of the member}
"""


@pytest.fixture(scope="module")
def world(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_masks")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.governance.policy_schema = "gaia_demo.policies"
    cfg.governance.clear_groups = ["member-care"]
    cfg.pipelines.prod_deploy = "gaia"
    g = build_local(cfg, data)
    job_setup(g, "core")
    for job in (job_discover, job_profile, job_infer):
        job(g)
    for module in ("mapping", "pipelines", "governance"):
        job_setup(g, module)
    admin = Actor(name=g.admin_principal())
    roles.grant(g.store, "data-security", "security", "*", actor=admin, reason="access", source="app")
    create_project(g, "contacts", MODEL, ["gaia_demo.crm.mbr_mstr"], "eng")
    propose(g, ["contacts"])
    rs = ReviewService(g.store)
    for r in g.store.select("gaia_mappings", {"is_current": True}):
        rs.approve("mapping", r["mapping_id"], ADMIN)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "contacts")), ADMIN)
    draft(g, ["contacts"])
    pid = next(t.pipeline_id for t in masks.tables(g) if t.name == "member_contact")
    spec = load_spec(g, pid)
    g.cfg.pipelines.prod_schema = f"{spec.catalog}.contacts_prod"
    dev, prod = (
        f"{spec.catalog}.{spec.schema_}.member_contact",
        f"{spec.catalog}.contacts_prod.member_contact",
    )
    _release(g, rs, pid)
    return g, rs, pid, dev, prod


def _release(g, rs, pid: str) -> None:
    rs.approve("pipeline_artifact", f"{pid}:code", ADMIN)
    assert release.deploy_dev(g, pid, timeout_s=60).ok
    _promote(g, pid)


def _promote(g, pid: str) -> None:
    assert release.promote(g, pid, PROMOTER).ok
    ref = release.deployed(g, pid)["prod"]
    uid = g.pipeline_ops.start_update(ref)  # what its schedule does
    assert g.pipeline_ops.update_status(ref, uid).state == "COMPLETED"


def _code(g, pid: str) -> dict[str, str]:
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    return {k.rsplit("/", 1)[-1]: v for k, v in items.loads(art["files_json"], {}).items()}


def _masks(g, asset: str) -> dict[str, str]:
    st = g.governance_ops.states([AssetRef.parse(asset)])[0][asset.lower()]
    return {c: m.function for c, m in st.masks.items()}


def _control(g, column: str = "reach_at"):
    (row,) = [r for r in gov.controls(g) if r["column_name"] == column and "pipeline" in r["params_json"]]
    return row


def test_scan_finds_the_column_from_where_it_comes(world) -> None:
    """Nobody put the pipeline's schema in scope, and "reach_at" doesn't sound like an email address."""
    g, _, pid, dev, prod = world
    assert "MASK" not in "".join(_code(g, pid).values())
    job_scan(g)
    r = _control(g)  # one for dev and prod together
    assert r["status"] == "proposed" and "It is made from a column" in r["evidence_json"]
    sql = items.loads(r["statements_json"], [])
    assert sql[0].startswith("CREATE OR REPLACE FUNCTION")
    for asset in (dev, prod, f"{dev}_quarantine", f"{prod}_quarantine"):
        name = ".".join(f"`{x}`" for x in asset.split("."))
        assert any(
            s.startswith(f"ALTER STREAMING TABLE {name} ") or s.startswith(f"ALTER MATERIALIZED VIEW {name} ")
            for s in sql
        ), asset
    assert not _masks(g, dev)
    n = len(gov.controls(g))
    job_scan(g)
    assert len(gov.controls(g)) == n and _control(g)["version"] == r["version"]


def test_approved_mask_is_on_both_tables_and_in_the_new_code(world) -> None:
    g, _, pid, dev, prod = world
    r = _control(g)
    AppModel(g, SEC).approve("gov_control", r["control_id"])
    fn = gov.control_of(r).function
    for asset in (dev, prod, f"{dev}_quarantine", f"{prod}_quarantine"):
        assert _masks(g, asset) == {"reach_at": fn}, asset
    # Gaia drafted the code again; an engineer still approves it
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    assert art["status"] == "proposed" and "reach_at is masked" in art["change_reasons_json"]
    assert art["change_class"] == "compatible"
    code, quoted = _code(g, pid), ".".join(f"`{x}`" for x in fn.split("."))
    for f in ("member_contact.sql", "member_contact_quarantine.sql"):
        assert f"`reach_at` STRING MASK {quoted}" in code[f], code[f]
    assert "_gaia_failed_rules STRING" in code["member_contact_quarantine.sql"]
    assert "MASK" not in code["stg_member_contact.sql"]
    assert not out_of_step(g, pid)


def test_a_mask_lost_to_an_update_of_old_code_is_found(world) -> None:
    g, _, _, dev, _ = world
    g.governance_ops.platform.set_governance(f"{dev}_quarantine", {"masks": {}}, actor="update")
    job_scan(g)
    r = _control(g)
    assert r["status"] == "proposed" and r["proposed_by"].startswith("drift:")
    assert masks.wanted(g, world[2])  # still wanted in the code while someone decides
    AppModel(g, SEC).approve("gov_control", r["control_id"])
    assert _control(g)["status"] == "published" and _masks(g, f"{dev}_quarantine")


def test_new_code_runs_with_the_mask(world) -> None:
    g, rs, pid, dev, prod = world
    _release(g, rs, pid)
    job_scan(g)
    assert _control(g)["status"] == "published" and _masks(g, dev) == _masks(g, prod) != {}


def test_code_without_the_mask_cannot_be_released(world) -> None:
    g, _, pid, _, _ = world
    art = items.get_current(g.store, "pipeline_artifact", f"{pid}:code")
    files = items.loads(art["files_json"], {})
    for name in ("member_contact.sql", "member_contact_quarantine.sql"):
        cut = {
            k: ("\n".join(x for x in v.split("\n") if "MASK" not in x) if k.endswith(f"/{name}") else v)
            for k, v in files.items()
        }
        assert masks.out_of_step(g, pid, cut), name
    assert not masks.out_of_step(g, pid, files)


def test_removal_waits_for_the_code_and_drops_the_function_last(world) -> None:
    g, rs, pid, dev, prod = world
    cid = _control(g)["control_id"]
    AppModel(g, ADMIN).propose_control_removal(cid, "the column is empty now")
    assert masks.wanted(g, pid)
    AppModel(g, SEC).approve("gov_control", cid)
    r = _control(g)
    assert r["status"] == "approved" and "Waiting for the pipeline's new code" in r["publish_error"]
    assert _masks(g, dev) and _masks(g, prod)  # nothing is open yet
    assert "MASK" not in "".join(_code(g, pid).values())
    job_apply(g)
    assert _control(g)["status"] == "approved"
    rs.approve("pipeline_artifact", f"{pid}:code", ADMIN)
    assert release.deploy_dev(g, pid, timeout_s=60).ok
    job_apply(g)
    assert "in prod" in _control(g)["publish_error"] and _masks(g, prod)
    _promote(g, pid)
    job_scan(g)  # the daily check finishes it
    r = _control(g)
    assert (r["status"], r["operation"]) == ("published", "remove") and not r["publish_error"]
    assert not any(_masks(g, a) for a in (dev, prod, f"{dev}_quarantine", f"{prod}_quarantine"))
    assert not out_of_step(g, pid)


def test_what_cant_be_masked_says_why(world) -> None:
    g, _, _, dev, _ = world
    m = AppModel(g, ADMIN)

    def ask(asset: str, column: str = "reach_at") -> None:
        m.propose_control("mask", asset, {"column": column, "strategy": "redact"}, "why")

    with pytest.raises(gov.CantPropose, match="Mask member_contact"):
        ask(f"{dev}_quarantine")
    with pytest.raises(gov.CantPropose, match="only mask its columns"):
        g.store.insert("gaia_assets", [{**g.store.select("gaia_assets")[0], "asset_id": dev}])
        m.propose_control("owner", dev, {"group": "x"}, "why")
    g.cfg.pipelines.prod_deploy = "git"
    with pytest.raises(gov.CantPropose, match="who runs this pipeline in production"):
        ask(dev)
    g.cfg.pipelines.prod_deploy = "gaia"
    g.cfg.governance.exempt_gaia_jobs = False
    with pytest.raises(gov.CantPropose, match="store masked values"):
        ask(dev)
    g.cfg.governance.exempt_gaia_jobs = True
    t = masks.find(g, dev)
    t.spec.dataset("member_contact").scd_type = 2
    assert "every version" in masks.problem(g, t)
