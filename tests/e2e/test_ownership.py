"""Business ownership (D-074): domains route owner decisions to stewards, who can decide for them;
admins edit domains in the app; items can be reassigned."""

from __future__ import annotations

import shutil

import pytest

from gaia.domain import Actor
from gaia.domain.config import load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.ownership import owner_for
from gaia.services.review import PermissionDenied
from gaia.ui.model import AppModel

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
OPS = Actor(name="ops@crunchyfit.example", groups=["ops-stewards@crunchyfit.example"])
NEW = Actor(name="kim@crunchyfit.example")


@pytest.fixture(scope="module")
def g(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("own_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


def _owner_items(m: AppModel, table: str) -> list[dict]:
    return [r for r in m.review.queue() if r["status"] == "needs_owner" and str(r["asset"]).endswith(table)]


def test_domains_name_the_accountable_owner_and_route_to_stewards(g) -> None:
    o = owner_for(g, "gaia_demo.erp.inv_lvl")
    assert (
        o.domain == "Operations"
        and o.owner.startswith("Elena Ruiz")
        and o.reviewer == "ops-stewards@crunchyfit.example"
    )
    assert owner_for(g, "elsewhere.x.y").domain is None  # no domain: catalog owner, then admin
    m = AppModel(g, Actor(name=g.admin_principal()))
    assert all(r["assigned_to"] == "ops-stewards@crunchyfit.example" for r in _owner_items(m, "erp.cust"))


def test_changing_stewards_moves_waiting_decisions_and_grants_review(g) -> None:
    admin = AppModel(g, Actor(name=g.admin_principal()))
    domains = admin.ownership()["domains"]
    ops = next(d for d in domains if d["name"] == "Operations")
    ops["stewards"] = "kim@crunchyfit.example"
    waiting = len(_owner_items(admin, "erp.cust"))
    moved = admin.save_ownership(domains, "Kim covers operations")
    assert moved >= waiting > 0
    item = _owner_items(admin, "erp.cust")[0]
    assert item["assigned_to"] == "kim@crunchyfit.example"
    kim = AppModel(g, NEW)
    assert (
        kim.approve(item["item_type"], item["item_id"], note="Owner sign-off: Elena Ruiz (email)")["status"]
        == "approved"
    )


def test_domains_are_validated_in_plain_english(g) -> None:
    admin = AppModel(g, Actor(name=g.admin_principal()))
    with pytest.raises(ValueError, match="Finance needs an owner and a helper"):
        admin.save_ownership([{"name": "Finance", "tables": "gaia_demo.pos.*", "owner": "", "stewards": ""}])
    with pytest.raises(ValueError, match="its own name"):
        row = {"name": "A", "tables": "x.*", "owner": "o", "stewards": "s"}
        admin.save_ownership([row, dict(row)])
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).save_ownership([])


def test_engineers_reassign_and_an_owner_passes_on_only_what_they_may_decide(g) -> None:
    eng = AppModel(g, ENGINEER)
    item = _owner_items(eng, "erp.cust")[0]
    assert eng.reassign(item["item_type"], item["item_id"], "someone@crunchyfit.example")["assigned_to"] == (
        "someone@crunchyfit.example"
    )
    with pytest.raises(ValueError):
        eng.reassign(item["item_type"], item["item_id"], " ")
    with pytest.raises(PermissionDenied):  # no role on the table
        AppModel(g, Actor(name="visitor@crunchyfit.example")).reassign(
            item["item_type"], item["item_id"], "x@crunchyfit.example"
        )
    passed = AppModel(g, OPS).reassign(item["item_type"], item["item_id"], "x@crunchyfit.example")  # D-227
    assert passed["assigned_to"] == "x@crunchyfit.example" and passed["assigned_role"] == "owner"
