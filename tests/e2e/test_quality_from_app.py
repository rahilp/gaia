"""Quality in the app (gap audit): rule files, DQX, hand-written rules, one-table runs, incidents."""

from __future__ import annotations

import shutil

import pytest
import yaml

from gaia.domain import Actor
from gaia.domain.config import load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.quality import job_draft
from gaia.services import items
from gaia.ui.model import AppModel

VIEWER = Actor(name="viewer@crunchyfit.example")
TABLE = "gaia_demo.crm.mbr_mstr"


@pytest.fixture(scope="module")
def g(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("dq_app_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    job_draft(g, assets=[TABLE])
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


@pytest.fixture(scope="module")
def admin(g):
    return AppModel(g, Actor(name=g.admin_principal()))


def test_a_hand_written_rule_is_test_run_and_reviewed(g, admin) -> None:
    col = admin.table_columns(TABLE)[0]
    out = admin.write_rule(TABLE, "not_null", col, {}, "error", "Every member has this")
    assert out["proposed"] == 1 and not out["errors"]
    rule = next(
        r
        for r in g.store.select("gaia_dq_rules", {"asset_id": TABLE, "is_current": True})
        if str(r["rule_id"]).endswith("_manual")
    )
    assert rule["status"] in ("proposed", "needs_owner") and rule["dryrun_fail_rate"] is not None
    bad = admin.write_rule(TABLE, "not_null", "NO_SUCH_COLUMN", {}, "warn", "")
    assert bad["proposed"] == 0 and bad["errors"]
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).write_rule(TABLE, "not_null", col, {}, "warn", "")


def test_rules_export_import_and_dqx(g, admin) -> None:
    text = admin._export_rules(TABLE, include_proposed=True)
    data = yaml.safe_load(text)
    assert data["asset"] == TABLE and data["rules"]
    data["rules"] = [{**data["rules"][0], "id": "copied_rule", "severity": "warn"}]
    assert admin.import_rules(yaml.safe_dump(data))["proposed"] == 1
    r = next(r for r in admin.review.queue() if r["item_type"] == "dq_rule" and r["asset"] == TABLE)
    admin.approve("dq_rule", r["item_id"])
    assert "check" in admin._export_dqx(TABLE)
    assert TABLE in admin.rule_tables()


def test_one_table_runs_pass_the_table_and_force(g, admin) -> None:
    admin.run_for_table("gaia-dq-run", TABLE)
    admin.run_for_table("gaia-core-infer-meanings", TABLE, force=True)
    assert g.runtime.triggered[-2:] == [
        ("gaia-dq-run", {"asset": TABLE, "force": "false"}),
        ("gaia-core-infer-meanings", {"asset": TABLE, "force": "true"}),
    ]
    with pytest.raises(ValueError, match="isn't a table"):
        admin.run_for_table("gaia-dq-run", "x.y.z")


def test_incidents_can_be_assigned_and_reopened(g, admin) -> None:
    g.store.insert(
        "gaia_dq_incidents",
        [
            {
                "incident_id": "inc-1",
                "asset_id": TABLE,
                "kind": "volume_drop",
                "status": "resolved",
                "summary": "rows dropped",
                "opened_at": items.now(),
            }
        ],
    )
    admin.set_incident("inc-1", "open")
    admin.assign_incident("inc-1", "data-engineers@crunchyfit.example")
    row = g.store.select("gaia_dq_incidents", {"incident_id": "inc-1"})[0]
    assert row["status"] == "open" and row["assignee"] == "data-engineers@crunchyfit.example"
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).set_incident("inc-1", "dismissed")


def test_job_parameters_reach_the_jobs() -> None:
    import argparse

    from gaia.jobs.core import job_scope

    a = argparse.Namespace(asset=TABLE, force=False, force_flag="true")
    assert job_scope(a) == ([TABLE], True)
    assert job_scope(argparse.Namespace(asset="", force=False, force_flag="false")) == (None, False)


def test_mapping_projects_can_be_edited_archived_and_restored(g, admin) -> None:
    from pathlib import Path

    job_setup(g, "mapping")
    target = Path("demo/targets/customer.yaml").read_text()
    out = admin.create_mapping_project("Customer 360", target, [TABLE])
    pid = out["project_id"]
    edited = target.replace("description:", "description: Edited.", 1)
    admin.create_mapping_project("Customer 360", edited, [TABLE])
    assert len([p for p in admin.mapping_projects() if p["name"] == "Customer 360"]) == 1
    assert "Edited." in admin.project(pid)["target_model_yaml"]
    admin.set_project_archived(pid, True)
    from gaia.services.mapping.project import list_projects

    assert pid not in {p.project_id for p in list_projects(g)}
    admin.set_project_archived(pid, False)
    assert pid in {p.project_id for p in list_projects(g)}
    admin.generate_code(pid)
    assert g.runtime.triggered[-1] == ("gaia-map-codegen", {"project": pid})
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).set_project_archived(pid, True)
