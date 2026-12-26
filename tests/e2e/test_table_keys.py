"""D-166: primary keys and relationships are worked out from the data, approved by people, then declared."""

from __future__ import annotations

import json
import re

import pytest
from test_core_e2e import ENGINEER, run_core

from gaia.domain import Actor, AssetRef
from gaia.jobs.core import job_drift, job_infer, job_publish
from gaia.services import items
from gaia.services.publish import auto_publish_hook
from gaia.services.review import PermissionDenied, ReviewService
from gaia.services.table_keys import fk_id, pk_id
from gaia.ui.model import AppModel

MBR, ADDR = "gaia_demo.crm.mbr_mstr", "gaia_demo.crm.mbr_addr"
CUST, LOC = "gaia_demo.erp.cust", "gaia_demo.erp.loc"
HDR, DTL = "gaia_demo.pos.txn_hdr", "gaia_demo.pos.txn_dtl"
HDR_LOC = fk_id(HDR, ["LOC_NO"], LOC)


@pytest.fixture()
def core(gaia_local):
    run_core(gaia_local)
    return gaia_local


def _review(g) -> ReviewService:
    return ReviewService(g.store, on_approved=auto_publish_hook(g))


def _key(g, key_id: str) -> dict:
    return items.get_current(g.store, "table_key", key_id)


def _approve(g, key_id: str, **kw) -> dict:
    _review(g).approve("table_key", key_id, ENGINEER, **kw)
    return _key(g, key_id)


def _platform_ops(g) -> list[str]:
    rows = g.store.select(
        "gaia_audit_log", {"entity_type": "table_key", "outcome": "done"}, order_by="event_at"
    )
    return [str(r["action"]) for r in rows if str(r["action"]).startswith("platform:")]


def test_proposals_match_the_data(core) -> None:
    g = core
    rows = {r["key_id"]: r for r in g.store.select("gaia_table_keys", {"is_current": True})}
    assert set(rows) == {
        *(pk_id(t) for t in (MBR, ADDR, CUST, LOC, HDR, DTL)),
        fk_id(MBR, ["CUST_NO"], CUST),
        HDR_LOC,
    }
    assert json.loads(rows[pk_id(DTL)]["columns_json"]) == ["TXN_ID", "LN_NO"]  # one column isn't enough
    # the demo's planted blanks and repeats are found, and said in words
    assert "10 rows have no value" in rows[pk_id(MBR)]["rationale"]
    assert "40 rows repeat" in rows[pk_id(HDR)]["rationale"]
    assert rows[pk_id(LOC)]["rationale"] is None
    assert json.loads(rows[HDR_LOC]["checks_json"])["orphan_rows"] == 80
    queue = ReviewService(g.store).queue(module="core")
    assert sum(r["item_type"] == "table_key" for r in queue) == len(rows)


def test_unchanged_tables_are_not_counted_again(core, monkeypatch) -> None:
    g = core
    from gaia.services import table_keys

    def boom(*a, **k):
        raise AssertionError("counted again")

    monkeypatch.setattr(table_keys, "check_primary", boom)
    monkeypatch.setattr(table_keys, "check_foreign", boom)
    again = job_infer(g)
    assert (again.keys_proposed, again.relationships_proposed) == (0, 0) and not again.errors


def test_a_key_the_data_contradicts_cannot_be_approved(core) -> None:
    g = core
    with pytest.raises(ValueError, match="40 rows repeat"):
        _approve(g, pk_id(HDR))
    # other columns weren't counted yet, so they're counted at publish, and refused there
    cur = _approve(g, pk_id(HDR), edits={"columns_json": '["LOC_NO"]'})
    assert cur["status"] == "approved" and "can't be the primary key yet" in cur["publish_error"]
    with pytest.raises(ValueError, match="List the key columns"):
        _approve(g, pk_id(MBR), edits={"columns_json": "MBR_ID"})
    assert g.collector.primary_key(AssetRef.parse(HDR)) == [] and not _platform_ops(g)


def test_approving_declares_the_key_then_the_relationship(core) -> None:
    g = core
    waiting = _approve(g, HDR_LOC)
    assert waiting["status"] == "approved" and "Waiting for loc's primary key" in waiting["publish_error"]
    assert g.collector.foreign_keys(AssetRef.parse(HDR)) == []
    done = _approve(g, pk_id(LOC))
    assert done["status"] == "published" and json.loads(done["not_null_set_json"]) == ["LOC_NO"]
    assert g.collector.primary_key(AssetRef.parse(LOC)) == ["LOC_NO"]
    # the relationship that waited follows on its own
    assert _key(g, HDR_LOC)["status"] == "published" and _key(g, HDR_LOC)["publish_error"] is None
    ((_, cols, ref, ref_cols),) = g.collector.foreign_keys(AssetRef.parse(HDR))
    assert (cols, ref, ref_cols) == (["LOC_NO"], LOC, ["LOC_NO"])
    assert _platform_ops(g) == ["platform:add_primary_key", "platform:add_foreign_key"]
    assert job_publish(g).published == 0
    # the step counts what the page under it lists: keys and descriptions too, not only columns
    m = AppModel(g, ENGINEER)
    n = len(m.to_catalog()["published"])
    step = next(x for x in m.steps("core") if x.key == "publish")
    assert n >= 2 and step.status.startswith(f"{n} published")


def test_retiring_takes_it_off_again(core) -> None:
    g = core
    _approve(g, HDR_LOC)
    _approve(g, pk_id(LOC))
    review = _review(g)
    review.retire("table_key", pk_id(LOC), ENGINEER, reason="wrong")
    stats = job_publish(g)  # the relationship still points at it: nothing cascades
    assert stats.withdrawn == 0 and "still references" in stats.errors[0]
    review.retire("table_key", HDR_LOC, ENGINEER, reason="wrong")
    assert job_publish(g).withdrawn == 2
    assert g.collector.primary_key(AssetRef.parse(LOC)) == []
    assert not g.publisher.platform.is_not_null(f"{LOC}.LOC_NO")  # blanks are accepted again
    assert job_publish(g).withdrawn == 0


def test_a_customer_key_is_kept(core) -> None:
    g = core
    g.publisher.platform.primary_keys[CUST.lower()] = ["CUST_NO"]
    cur = _approve(g, pk_id(CUST))
    assert cur["status"] == "approved" and "already declares a primary key" in cur["publish_error"]
    # and relationships may point at it
    assert _approve(g, fk_id(MBR, ["CUST_NO"], CUST))["status"] == "published"


def test_a_key_that_disappears_goes_back_to_review(core) -> None:
    g = core
    _approve(g, pk_id(LOC))
    assert job_drift(g).drifted == 0
    g.publisher.platform.drop_constraint(LOC, "gaia_pk_loc")
    assert pk_id(LOC) in job_drift(g).events
    cur = _key(g, pk_id(LOC))
    assert cur["status"] == "proposed" and "no longer on the table" in cur["evidence_json"]
    assert _approve(g, pk_id(LOC))["status"] == "published"
    g.publisher.platform.drop_constraint(LOC, "gaia_pk_loc")
    job_drift(g)
    _review(g).reject("table_key", pk_id(LOC), ENGINEER, reason="leave it off")
    job_publish(g)
    assert g.collector.primary_key(AssetRef.parse(LOC)) == []


def test_a_refused_write_is_explained_and_retried(core, monkeypatch) -> None:
    g = core

    def refuse(*a):
        raise RuntimeError("PERMISSION_DENIED: needs MANAGE")

    with monkeypatch.context() as mp:
        mp.setattr(g.publisher, "add_primary_key", refuse)
        cur = _approve(g, pk_id(LOC))
    assert cur["status"] == "approved" and "PERMISSION_DENIED" in cur["publish_error"]
    assert json.loads(cur["not_null_set_json"]) == ["LOC_NO"]  # known, so a retirement can undo it
    assert job_publish(g).published == 1
    assert json.loads(_key(g, pk_id(LOC))["not_null_set_json"]) == ["LOC_NO"]


def test_settings_roles_and_bulk(core) -> None:
    g = core
    with pytest.raises(PermissionDenied):
        _review(g).approve("table_key", pk_id(LOC), Actor(name="someone@x.example"))
    skipped = _review(g).bulk_approve(
        "table_key", [pk_id(MBR), pk_id(HDR)], ENGINEER
    )  # the data contradicts them
    assert skipped.approved == [] and len(skipped.skipped) == 2
    detail = AppModel(g, ENGINEER).item("table_key", pk_id(HDR))
    assert detail["key"]["columns"] == ["TXN_ID"] and "40 rows" in detail["key"]["problem"]
    g.cfg.keys.write_to_catalog = False
    assert _approve(g, pk_id(LOC))["status"] == "approved"
    assert g.collector.primary_key(AssetRef.parse(LOC)) == []


def test_a_key_that_has_to_wait_says_what_to_do_and_shows_its_rows(core) -> None:
    """It explained an Approve that wasn't there, and didn't say which rows were meant."""
    from gaia.ui import asks

    m = AppModel(core, ENGINEER)
    ask = asks.ask_for("table_key", _key(core, pk_id(HDR)))
    assert ask and ask.yes == "Set aside for now" and "Gaia recommends setting it aside" in ask.why
    assert "Approve" not in asks.outcome(ask)
    (part,) = m.key_rows(pk_id(HDR))
    assert part["got"]["samples"] and all(int(r["n"]) > 1 for r in part["got"]["samples"])
    (blank,) = m.key_rows(pk_id(MBR))
    assert blank["title"] == "Rows without a value in MBR_ID" and blank["got"]["rows_failed"] == 10
    seen = core.store.select("gaia_access_log", {"entity_id": pk_id(HDR)})
    assert seen and seen[0]["entity_type"] == "table_key"
    stranger = AppModel(core, Actor(name="someone@x.example"))
    assert all(not p["got"].get("samples") for p in stranger.key_rows(pk_id(HDR)))
    # a key that is fine has its Approve
    ok = asks.ask_for("table_key", _key(core, pk_id(LOC)))
    assert ok and ok.yes == "Approve"


def test_the_card_of_a_key_that_has_to_wait(core, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def get():
        return core

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(_keys_list, default_timeout=180)
    at.session_state["act_as"] = ENGINEER.groups[0]
    at.session_state["t_find"] = "TXN_ID"
    at.session_state["t_sel"] = pk_id(HDR) + "table_key"
    at.run()
    assert not at.exception, at.exception
    said = " ".join(x.value for x in at.markdown)
    assert said.count("40 rows repeat a value") <= 2  # in the list and in the card, not again as a reason
    at.toggle(key=f"t_rows_{pk_id(HDR)}").set_value(True).run()
    assert not at.exception, at.exception
    assert "Values that more than one row has" in " ".join(x.value for x in at.markdown)


def test_what_a_published_key_says_after_it_was_put_back(core) -> None:
    g = core
    _approve(g, pk_id(LOC))
    g.publisher.platform.drop_constraint(LOC, "gaia_pk_loc")
    job_drift(g)
    m = AppModel(g, ENGINEER)
    assert "no longer on the table" in str(m.item("table_key", pk_id(LOC))["evidence"])
    _approve(g, pk_id(LOC))
    assert "no longer on the table" not in str(m.item("table_key", pk_id(LOC))["evidence"])


def test_a_key_just_approved_can_be_taken_back(core) -> None:
    """D-265: there was no Undo, only a hint to look for it on another page and retire it there."""
    from gaia.ui.model import AppModel

    g = core
    m = AppModel(g, ENGINEER)
    before = int(_key(g, pk_id(LOC))["version"])
    m.approve("table_key", pk_id(LOC))
    job_publish(g)
    assert g.collector.primary_key(AssetRef.parse(LOC)) == ["LOC_NO"]
    other = AppModel(g, Actor(name="other@x.example", groups=ENGINEER.groups))
    said = other.undo_decisions([("table_key", pk_id(LOC), before)])
    assert said["undone"] == 0 and "Only the person" in said["kept"][0]
    assert m.undo_decisions([("table_key", pk_id(LOC), before)]) == {"undone": 1, "kept": []}
    # it waits for a decision again, and the catalog no longer has it
    assert _key(g, pk_id(LOC))["status"] in ("proposed", "needs_owner")
    assert pk_id(LOC) in {str(r["item_id"]) for r in m.waiting(["table_key"])}
    assert g.collector.primary_key(AssetRef.parse(LOC)) == []


def _keys_list() -> None:
    from gaia.ui import screens, workbench

    screens._run().clear()
    workbench.review(screens._model(), ["table_meaning", "table_description", "table_key"], "t")


def test_the_sure_keys_are_all_shown_before_one_approval(core, monkeypatch) -> None:
    """D-272: 48 names and keys had to be approved one by one, each with the same sentence."""
    import time

    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def get():
        return core

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(_keys_list, default_timeout=180)
    at.session_state["act_as"] = ENGINEER.groups[0]  # the role comes from the group
    at.run()
    assert not at.exception, at.exception
    next(b for b in at.button if b.label.startswith("Approve all")).click().run()
    assert not at.exception, at.exception
    said = " ".join(x.value for x in at.markdown)
    assert "Gaia recommends approving these" in said and "erp.loc" in said
    assert "rows has its own value, and none is blank" in said
    if others := re.search(
        r"([\\d,]+) other drafts? it is sure about", said
    ):  # by name too, not only counted
        names = said.split("**The other draft", 1)[1].split("</ul>")[0]
        assert names.count("<li><b>") == int(others[1].replace(",", ""))
    assert "a load that leaves a key blank fails" in " ".join(x.value for x in at.info)
    assert _key(core, pk_id(LOC))["status"] == "proposed"  # seeing them isn't a yes
    next(b for b in at.button if b.key == "t_keys_ok").click().run()
    for _ in range(60):
        if _key(core, pk_id(LOC))["status"] != "proposed":
            break
        time.sleep(1)
    assert _key(core, pk_id(LOC))["status"] in ("approved", "published")
    assert _key(core, pk_id(MBR))["status"] == "proposed"  # its rows have blanks, so it waits
    job_publish(core)  # a key that was taken back and approved again is in the catalog again
    assert core.collector.primary_key(AssetRef.parse(LOC)) == ["LOC_NO"]
