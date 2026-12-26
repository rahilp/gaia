"""Undo right after a decision (D-177): the draft waits again and what the approval published is taken back."""

from __future__ import annotations

import shutil
from datetime import timedelta

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef
from gaia.domain.config import load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items
from gaia.services.publish import comment_text, publish_pending
from gaia.ui.model import AppModel


@pytest.fixture(scope="module")
def g(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("undo_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


@pytest.fixture()
def admin(g):
    return AppModel(g, Actor(name=g.admin_principal()))


def _next(admin: AppModel, kind: str = "column_meaning") -> dict:
    return next(r for r in admin.waiting([kind]) if r["status"] == "proposed")


def _live(g, row) -> str | None:
    return g.publisher.get_column_comment(AssetRef.parse(row["asset_id"]), row["column_name"])


def test_undoing_an_approval_clears_the_comment_and_approving_again_publishes(g, admin) -> None:
    d = _next(admin)
    mid, ver = d["meaning_id"], int(d["version"])
    done = admin.approve("column_meaning", mid)
    assert _live(g, d)
    assert admin.undo_decisions([("column_meaning", mid, ver)]) == {"undone": 1, "kept": []}
    cur = items.get_current(g.store, "column_meaning", mid)
    assert cur["status"] == "proposed" and cur["reviewer"] is None
    assert cur["proposed_by"] == d["proposed_by"] and cur["confidence"] == d["confidence"]
    assert not _live(g, d)
    assert g.store.select("gaia_audit_log", {"entity_id": mid, "action": "undo"})
    publish_pending(g)  # the next sweep changes nothing
    assert not _live(g, d)
    again = admin.approve("column_meaning", mid)
    now = items.get_current(g.store, "column_meaning", mid)
    assert now["status"] == "published", again
    assert _live(g, d) == comment_text(g.cfg.publish.comment_template, now)
    assert int(done["version"]) < int(now["version"])


def test_undoing_an_edited_approval_brings_back_gaias_draft(g, admin) -> None:
    d = _next(admin)
    admin.approve("column_meaning", d["meaning_id"], edits={"description": "Mine."})
    assert "Mine." in str(_live(g, d))
    admin.undo_decisions([("column_meaning", d["meaning_id"], int(d["version"]))])
    cur = items.get_current(g.store, "column_meaning", d["meaning_id"])
    assert cur["description"] == d["description"] and cur["status"] == "proposed"
    assert not _live(g, d)


def test_undo_puts_back_the_text_published_before(g, admin) -> None:
    d = _next(admin)
    mid = d["meaning_id"]
    admin.approve("column_meaning", mid)
    first = _live(g, d)
    cur = items.get_current(g.store, "column_meaning", mid)
    draft = items.add_version(  # Gaia drafts it again later
        g.store,
        "column_meaning",
        cur,
        {
            **cur,
            "status": "proposed",
            "description": "A newer draft.",
            "published_hash": None,
            "reviewer": None,
        },
        actor="ai",
        actor_type="ai",
        action="propose",
    )
    admin.approve("column_meaning", mid)
    assert "A newer draft." in str(_live(g, d))
    admin.undo_decisions([("column_meaning", mid, int(draft["version"]))])
    assert _live(g, d) == first


def test_undoing_a_rejection(g, admin) -> None:
    d = _next(admin)
    admin.reject("column_meaning", d["meaning_id"], "wrong")
    assert admin.undo_decisions([("column_meaning", d["meaning_id"], int(d["version"]))])["undone"] == 1
    assert items.get_current(g.store, "column_meaning", d["meaning_id"])["status"] == "proposed"


def test_undo_is_only_for_your_own_fresh_decision(g, admin) -> None:
    d = _next(admin)
    key = ("column_meaning", d["meaning_id"], int(d["version"]))
    assert "changed since" in admin.undo_decisions([key])["kept"][0]  # not decided yet
    admin.approve(*key[:2])
    other = AppModel(g, Actor(name="data-engineers@crunchyfit.example"))
    assert "Only the person who decided" in other.undo_decisions([key])["kept"][0]
    viewer = AppModel(g, Actor(name="viewer@crunchyfit.example"))
    assert viewer.undo_decisions([key])["undone"] == 0
    g.store.update(
        "gaia_column_meanings",
        {"reviewed_at": items.now() - timedelta(hours=2)},
        {"meaning_id": d["meaning_id"]},
    )
    assert "The time to undo this has passed" in admin.undo_decisions([key])["kept"][0]
    assert _live(g, d)


def test_approve_all_can_be_undone_together(g, admin) -> None:
    before = {r["item_id"]: int(r["version"]) for r in admin.waiting(["column_meaning"])}
    res = admin.approve_confident("column_meaning")
    assert len(res.approved) > 1
    out = admin.undo_decisions([("column_meaning", i, before[i]) for i in res.approved])
    assert out == {"undone": len(res.approved), "kept": []}
    assert set(res.approved) <= {r["item_id"] for r in admin.waiting(["column_meaning"])}


def test_retired_then_reopened_then_approved_publishes_again(g, admin) -> None:
    d = _next(admin)
    admin.approve("column_meaning", d["meaning_id"])
    admin.retire_item("column_meaning", d["meaning_id"], "not used")
    assert not _live(g, d)
    admin.reopen_item("column_meaning", d["meaning_id"])
    admin.approve("column_meaning", d["meaning_id"])
    assert items.get_current(g.store, "column_meaning", d["meaning_id"])["status"] == "published"
    assert _live(g, d)


def test_search_finds_tables_columns_and_meanings(g, admin) -> None:
    from gaia.services.search import find

    index = admin.search_index()
    assert find(index, "mbr_addr")[0].ref == "table:gaia_demo.crm.mbr_addr"
    assert find(index, "crm.mbr_mstr.C_EML")[0].sub == "C_EML · crm.mbr_mstr"
    assert {h.kind for h in find(index, "email")} == {"column"}
    assert find(index, "email address member")  # words from the description
    assert find(index, "  ") == [] and find(index, "no such thing") == []
    assert len(find(index, "m", 3)) <= 3
