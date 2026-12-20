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
