"""D-063: a mapping project created from the review app, with the local adapter and the demo data."""

from __future__ import annotations

from pathlib import Path

import pytest

from gaia.domain import Actor, AssetRef
from gaia.jobs.core import job_discover, job_profile, job_setup
from gaia.jobs.mapping import job_propose
from gaia.ui.model import AppModel
from gaia.ui.target_form import check_target, rows_from_model, yaml_from_rows

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
OWNER = Actor(name="owner@crunchyfit.example", groups=[])
CUSTOMER_YAML = (Path(__file__).resolve().parents[2] / "demo" / "targets" / "customer.yaml").read_text()
SOURCES = ["gaia_demo.crm.mbr_mstr", "gaia_demo.crm.mbr_addr"]


@pytest.fixture()
def g(gaia_local):
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_setup(g, "mapping")
    return g


def test_create_from_the_app_starts_propose_for_that_project(g) -> None:
    m = AppModel(g, ENGINEER)
    opts = {o["asset_id"]: o for o in m.mapping_source_options()}
    assert set(SOURCES) <= set(opts) and opts[SOURCES[0]]["rows"]
    res = m.create_mapping_project("Customer 360", CUSTOMER_YAML, SOURCES)
    assert res["run_id"]
    assert g.runtime.triggered[-1] == ("gaia-map-propose", {"project": res["project_id"]})
    assert [p["name"] for p in m.mapping_projects()] == ["Customer 360"]
    assert m.propose_status(res["project_id"])["state"] == "queued"
    # the job, given that project, proposes for it; the status and the proposals follow
    job_propose(g, projects=[res["project_id"]])
    assert m.propose_status(res["project_id"])["state"] == "done"
    assert any(r.get("target_column") == "customer_id" for r in m.project_proposals(res["project_id"]))


def test_creating_a_project_writes_nothing_in_customer_schemas(g) -> None:
    # other tests share the demo data and may already have approved a customer table, so compare
    # before and after rather than assuming it is absent
    target = AssetRef.parse("gaia_demo.curated.customer")
    before = sorted(a.asset_id for a in g.engine.assets())
    existed = g.engine.table_exists(target)
    res = AppModel(g, ENGINEER).create_mapping_project("Customer 360", CUSTOMER_YAML, SOURCES)
    job_propose(g, projects=[res["project_id"]])
    assert sorted(a.asset_id for a in g.engine.assets()) == before
    assert g.engine.table_exists(target) == existed


def test_bad_yaml_is_explained_in_plain_english() -> None:
    broken = check_target("target: customer\ncolumns:\n  - { name: id, type: string\n")
    assert not broken.ok and broken.errors[0].where == "yaml" and "line" in broken.errors[0].message
    bad = check_target(
        "target: 9customer\ncolumns:\n  - { name: first name, type: varchar }\n  - { name: id, type: string }\n"
    )
    where = {i.where for i in bad.errors}
    assert {"target", "column:1"} <= where
    assert any("letters, numbers and underscores" in i.message for i in bad.errors)
    assert check_target("target: t\ncolumns: []\n").at("columns") == [
        "Add at least one column to the target table."
    ]
    dup = check_target("target: t\ncolumns:\n  - { name: a }\n  - { name: A }\n")
    assert "same name" in dup.errors[0].message


def test_no_business_key_warns_and_the_builder_round_trips() -> None:
    chk = check_target(CUSTOMER_YAML)
    assert chk.ok and not chk.warnings
    assert chk.model is not None
    again = check_target(
        yaml_from_rows(chk.model.target, chk.model.description or "", rows_from_model(chk.model))
    )
    assert again.model == chk.model
    no_key = check_target("target: t\ncolumns:\n  - { name: a }\n")
    assert no_key.ok and "Select Identifies a row" in no_key.warnings[0].message


def test_bad_yaml_blocks_creation(g) -> None:
    with pytest.raises(ValueError, match="letters, numbers and underscores"):
        AppModel(g, ENGINEER).create_mapping_project(
            "x", "target: 9bad\ncolumns:\n  - { name: a }\n", SOURCES
        )
    assert not g.runtime.triggered


def test_missing_target_schema_says_what_to_set(g) -> None:
    g.cfg = g.cfg.model_copy(update={"mapping": g.cfg.mapping.model_copy(update={"target_schema": ""})})
    m = AppModel(g, ENGINEER)
    with pytest.raises(ValueError, match="Write mapped tables to"):
        m.target_location("customer")
    with pytest.raises(ValueError, match="Settings → Modules → Mapping"):
        m.create_mapping_project("Customer 360", CUSTOMER_YAML, SOURCES)
    assert not m.mapping_projects() and not g.runtime.triggered


def test_unknown_source_is_refused(g) -> None:
    with pytest.raises(ValueError, match="isn't a table Gaia has found"):
        AppModel(g, ENGINEER).create_mapping_project("x", CUSTOMER_YAML, ["gaia_demo.crm.nope"])
    assert not g.runtime.triggered


def test_only_engineers_and_admins_create_projects(g) -> None:
    owner = AppModel(g, OWNER)
    assert not owner.can_create_mapping_project()
    with pytest.raises(PermissionError):
        owner.create_mapping_project("x", CUSTOMER_YAML, SOURCES)
    assert AppModel(g, Actor(name=g.admin_principal())).can_create_mapping_project()


def test_propose_not_deployed_is_reported(g) -> None:
    g.runtime.trigger_job = lambda job, params=None: None  # type: ignore[method-assign]
    res = AppModel(g, ENGINEER).create_mapping_project("Customer 360", CUSTOMER_YAML, SOURCES)
    assert res["run_id"] is None
    st = AppModel(g, ENGINEER).propose_status(res["project_id"])
    assert st["state"] == "not_deployed" and "Mapping bundle" in st["detail"]
