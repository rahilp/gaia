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


def test_a_new_job_title_moves_nothing(g) -> None:
    """D-262: only a changed owner's helper moves work. What someone was asked by name stays with them."""
    admin = AppModel(g, Actor(name=g.admin_principal()))
    item = _owner_items(admin, "erp.cust")[0]
    admin.reassign(item["item_type"], item["item_id"], "lee@crunchyfit.example")
    domains = admin.ownership()["domains"]
    next(d for d in domains if d["name"] == "Operations")["owner"] = "Elena Ruiz, COO"
    assert admin.save_ownership(domains, "New title") == 0
    assert admin.review.get(item["item_type"], item["item_id"])["assigned_to"] == "lee@crunchyfit.example"


def test_domains_are_validated_in_plain_english(g) -> None:
    admin = AppModel(g, Actor(name=g.admin_principal()))
    with pytest.raises(ValueError, match="Finance needs an owner and a helper"):
        admin.save_ownership([{"name": "Finance", "tables": "gaia_demo.pos.*", "owner": "", "stewards": ""}])
    with pytest.raises(ValueError, match="a unique name"):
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


def test_asking_someone_moves_it_to_them_and_says_when_they_could_not_answer(g) -> None:
    """D-258: what a person handed on isn't theirs any more, and nobody is asked what they can't decide."""
    from gaia.ui import asks

    ops, admin = AppModel(g, OPS), AppModel(g, Actor(name=g.admin_principal()))
    item = next(r for r in _owner_items(ops, "") if ops.review.may(OPS, r, r["item_type"], "approve"))
    t, iid, new = item["item_type"], item["item_id"], Actor(name="lee@crunchyfit.example")
    ops.reassign(t, iid, new.name, "Is this the store number?")
    row = next(r for r in admin.review.queue() if r["item_id"] == iid)
    assert ops._asking_me([row]) == []  # also from the queue's view, which has no note
    row = {**ops.review.get(t, iid), **row}
    assert ops._asking_me([row]) == [] and AppModel(g, new)._asking_me([row]) == [row]
    assert f"{OPS.name} asks: Is this the store number?" in asks.asked_by_someone(row, new.name)
    assert "sent to you" in asks.waits_for(row, AppModel(g, new).is_me)
    # the row in the question box says where it stands, to both (D-265)
    assert f"You asked {new.name}. You can still answer" in asks.passed_on(row, OPS.name)
    assert "Is this the store number?" in asks.passed_on(row, new.name)
    assert asks.passed_on({**row, "status": "proposed"}, OPS.name) == ""
    assert (
        admin.shut_out(new.name) and not admin.shut_out(OPS.groups[0]) and not ops.shut_out(admin.actor.name)
    )
    lee = AppModel(g, new)
    assert admin.cannot_decide(new.name, [item["asset"]]) == [item["asset"]]
    with pytest.raises(PermissionDenied):  # another owner's asking gives nobody a role
        lee.approve(t, iid)
    # their answer in words goes back to the owner who asked, who still decides (D-261)
    with pytest.raises(PermissionDenied):
        AppModel(g, Actor(name="visitor@crunchyfit.example")).reply(t, iid, "Yes")
    with pytest.raises(ValueError, match="Write your answer"):
        lee.reply(t, iid, " ")
    back = lee.reply(t, iid, "Yes: store 1 is Austin")
    assert back["assigned_to"] == OPS.name and ops._asking_me([{**row, **back}])
    assert f"{new.name} answered: Yes: store 1 is Austin" in asks.asked_by_someone(back, OPS.name)
    assert ops.review.may(OPS, back, t, "approve") and not lee.review.may(new, back, t, "approve")
    with pytest.raises(PermissionDenied):  # answered once: it isn't theirs any more
        lee.reply(t, iid, "And one more thing")
    admin.reassign(t, iid, new.name)
    assert lee.approve(t, iid)["status"] in ("approved", "published")  # an admin's does, for this one item


def test_whoever_gaia_asks_can_answer(g) -> None:
    """D-258: a table outside every domain is asked about at its catalog owner, who has no role in Gaia."""
    s, who = g.store, Actor(name="table.owner@crunchyfit.example")
    row = next(r for r in s.select("gaia_column_meanings", {"is_current": True, "status": "proposed"}))
    new = {**row, "meaning_id": "asked-by-gaia", "status": "needs_owner", "assigned_role": "owner"}
    s.insert("gaia_column_meanings", [{**new, "assigned_to": who.name}])
    assert (
        AppModel(g, Actor(name="visitor@crunchyfit.example")).review.may(
            Actor(name="visitor@crunchyfit.example"),
            {**new, "assigned_to": who.name},
            "column_meaning",
            "approve",
        )
        is False
    )
    assert AppModel(g, who).approve("column_meaning", "asked-by-gaia")["reviewer"] == who.name
