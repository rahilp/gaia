"""D-101: table business names are drafted with the column meanings and lead on the review cards."""

from __future__ import annotations

from test_core_e2e import ENGINEER, run_core

from gaia.domain import Actor
from gaia.jobs.core import job_infer
from gaia.services import items
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel
from gaia.ui.screens import _card

ADMIN = Actor(name="admin@crunchyfit.example", groups=["gaia-admin@crunchyfit.example"])
MBR = "gaia_demo.crm.mbr_mstr"


def test_tables_get_a_reviewable_business_name(gaia_local) -> None:
    g = gaia_local
    run_core(g)
    cur = items.get_current(g.store, "table_meaning", MBR)
    assert cur and cur["business_name"] == "Members" and cur["status"] in ("proposed", "needs_owner")
    assert cur["description"]
    # an approved (edited) name is never replaced, even by a forced rerun
    ReviewService(g.store).approve("table_meaning", MBR, ENGINEER, edits={"business_name": "Gym Members"})
    job_infer(g, force=True, assets=[MBR])
    cur = items.get_current(g.store, "table_meaning", MBR)
    assert cur["business_name"] == "Gym Members" and cur["status"] == "approved"


def test_a_name_that_is_taken_is_told_apart(gaia_local) -> None:
    """Gaia was 90% sure of a fifth table called Customers."""
    g = gaia_local
    run_core(g)
    cust = "gaia_demo.erp.cust"
    g.store.update("gaia_table_meanings", {"business_name": "Members"}, {"asset_id": cust})
    job_infer(g, force=True, assets=[MBR])
    cur = items.get_current(g.store, "table_meaning", MBR)
    assert cur["business_name"] == "Members (CRM)" and float(cur["confidence"]) <= 0.8
    assert "erp.cust is called Members too" in cur["evidence_json"]
    m = AppModel(g, ADMIN)
    assert m.tables_called(MBR, "members") == ([cust], "members (CRM)")
    assert m.tables_called(MBR, "Gym members") == ([], "Gym members")


def _names_list() -> None:
    from gaia.ui import screens, workbench

    screens._run().clear()
    workbench.review(screens._model(), ["table_meaning"], "t")


def test_the_name_is_changed_on_its_card(gaia_local, monkeypatch) -> None:
    """The card asked whether the name is right, and only the description could be changed."""
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    g = gaia_local
    run_core(g)
    g.store.update("gaia_table_meanings", {"business_name": "Members"}, {"asset_id": "gaia_demo.erp.cust"})
    g.store.update("gaia_table_meanings", {"confidence": 0.8}, {"asset_id": MBR})  # so it is asked by itself

    def get():
        return g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(_names_list, default_timeout=180)
    at.session_state["act_as"] = ENGINEER.groups[0]
    at.session_state["t_sel"] = MBR + "table_meaning"
    at.run()
    assert not at.exception, at.exception
    name = next(x for x in at.text_input if x.label == "Name")
    assert name.value == "Members"
    assert "erp.cust also uses this name" in " ".join(x.value for x in at.markdown)
    next(b for b in at.button if b.label == "Use “Members (CRM)”").click().run()
    assert next(x for x in at.text_input if x.label == "Name").value == "Members (CRM)"
    next(x for x in at.text_input if x.label == "Name").set_value("Gym Members").run()
    next(b for b in at.button if b.label == "Save and approve").click().run()
    assert not at.exception, at.exception
    cur = items.get_current(g.store, "table_meaning", MBR)
    assert cur["business_name"] == "Gym Members" and cur["status"] == "approved"


def test_tables_described_before_the_upgrade_get_named_once(gaia_local) -> None:
    g = gaia_local
    run_core(g)
    g.store.delete("gaia_table_meanings", {})
    stats = job_infer(g)
    assert stats.llm_calls == 6 and len(g.store.select("gaia_column_meanings", {"is_current": True}))
    assert items.get_current(g.store, "table_meaning", MBR)
    assert job_infer(g).llm_calls == 0


def test_cards_lead_with_business_names(gaia_local) -> None:
    g = gaia_local
    run_core(g)
    rv = ReviewService(g.store)
    rv.approve("table_meaning", MBR, ENGINEER)
    m = items.get_current(g.store, "column_meaning", f"{MBR}.MBR_ID") or next(
        r
        for r in g.store.select("gaia_column_meanings", {"asset_id": MBR, "is_current": True})
        if r["column_name"] == "MBR_ID"
    )
    rv.approve("column_meaning", m["meaning_id"], ENGINEER, edits={"business_name": "Member ID"})
    row = {
        "item_type": "dq_rule",
        "asset_id": MBR,
        "column_name": "MBR_ID",
        "rule_type": "not_null",
        "description": "Member ID is never empty.",
    }
    model = AppModel(g, ADMIN)
    row["column_label"] = model.approved_names({MBR})[(MBR, "mbr_id")]
    row["table_label"] = model.table_names({MBR})[MBR]
    html = _card(row)
    assert html.index("Member ID in Members") < html.index("MBR_ID · crm.mbr_mstr")
