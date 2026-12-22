"""Downloads from the app are logged with the sha256 of the bytes served (D-124), and the CLI's too."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import zipfile
from typing import Any

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import access_log, items
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines.draft import draft, pipeline_id
from gaia.services.review import PermissionDenied, ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ENGINEER = Actor(name="eng@insightglobal.example", groups=[])
VIEWER = Actor(name="nobody@insightglobal.example", groups=[])
ACCOUNT = """target: erp2_account_x
write_mode: merge
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: cust_no, type: string, required: true, business_key: true}
  - {name: cust_name, type: string}
"""
# The fake model fills cust_no from LEGACY_CUST_NO, which 300 of the 800 customers have. The code's row count
# check then fails, and code whose checks failed can't be approved (D-191). A person corrects the mapping.
CUST_NO = {"transform_expr": "cust_hdr.CUST_NO", "source_refs_json": '["gaia_demo.erp2.cust_hdr.CUST_NO"]'}
PID = pipeline_id("General")


@pytest.fixture(scope="module")
def eg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("export_log")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data, data / "state.db")
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    g.store.insert(
        "gaia_roles",
        [
            {
                "principal": ENGINEER.name,
                "principal_type": "user",
                "role": "engineer",
                "scope_pattern": "*",
                "created_by": "t",
                "created_at": items.now(),
            }
        ],
    )
    create_project(g, "x_account", ACCOUNT, ["gaia_demo.erp2.cust_hdr"], "eng")
    assert not propose(g, ["x_account"]).errors
    rs = ReviewService(g.store)
    for r in g.store.select("gaia_mappings", {"is_current": True}):
        if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
            fix = CUST_NO if r["target_column"] == "cust_no" else None
            rs.approve("mapping", r["mapping_id"], ADMIN, edits=fix)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "x_account")), ADMIN)
    draft(g, ["x_account"])
    return g


def _last(g: Any, what: str) -> dict[str, Any]:
    rows = [r for r in g.store.select("gaia_export_log") if r["what"] == what]
    return sorted(rows, key=lambda r: str(r["exported_at"]))[-1]


def _project_id(g: Any) -> str:
    return load_project(g, "x_account").project_id


def test_mapping_excel_logged_with_its_sha256(eg) -> None:
    access_log.DEDUPE.clear()
    m = AppModel(eg, ENGINEER, session_id="e1")
    data = m.download_mapping_document(_project_id(eg), "xlsx")
    assert data[:2] == b"PK"
    row = _last(eg, "mapping_document")
    assert row["sha256"] == hashlib.sha256(data).hexdigest() and row["size_bytes"] == len(data)
    assert row["format"] == "xlsx" and row["includes_values"] == 1 and row["session_id"] == "e1"
    its = json.loads(row["items_json"])
    assert {"map_project", "mapping"} <= {i["type"] for i in its}
    assert all(i.get("version") is not None for i in its if i["type"] == "mapping")


def test_mapping_document_denied_for_viewer(eg) -> None:
    n = len(eg.store.select("gaia_export_log"))
    with pytest.raises(PermissionDenied):
        AppModel(eg, VIEWER).download_mapping_document(_project_id(eg), "md")
    assert len(eg.store.select("gaia_export_log")) == n
    assert eg.store.select("gaia_audit_log", {"action": "denied:export_values", "actor": VIEWER.name})


def test_bundle_zip_logged_and_deterministic(eg) -> None:
    m = AppModel(eg, ENGINEER)
    a = m.download_pipeline_bundle(PID)
    first = _last(eg, "pipeline_bundle")
    b = m.download_pipeline_bundle(PID)
    assert a == b and first["sha256"] == hashlib.sha256(a).hexdigest()
    assert _last(eg, "pipeline_bundle")["sha256"] == first["sha256"]
    its = {i["type"]: i for i in json.loads(first["items_json"])}
    assert its["pipeline"]["id"] == PID and its["pipeline_artifact"].get("version") is not None
    names = zipfile.ZipFile(io.BytesIO(a)).namelist()
    assert any(n.endswith(".sql") for n in names)
    spec = items.get_current(eg.store, "pipeline", PID)
    if '"action": "quarantine"' in str(spec.get("spec_json")):
        assert any(n.endswith("governance/quarantine.sql") for n in names)


def test_cli_map_export_logs_the_file(eg, tmp_path, monkeypatch) -> None:
    import conftest
    from gaia import cli

    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: eg)
    out = tmp_path / "doc.xlsx"
    base = ["--config", str(conftest.DEMO_CONFIG), "--state", ":memory:"]
    assert cli.main([*base, "map-export", "x_account", "--xlsx", str(out), "--as", ENGINEER.name]) == 0
    row = _last(eg, "mapping_document")
    assert row["destination"] == f"file:{out}" and row["channel"] == "cli"
    assert row["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
