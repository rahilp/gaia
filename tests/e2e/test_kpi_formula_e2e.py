"""A KPI formula a person wrote or changed is certified by someone else, and the certified formula stays in its
metric view until then (D-198). On the demo data with the fake LLM and a real local metric view.

The tests run in order on one state: each starts from what the one before left certified.
"""

from __future__ import annotations

import json
import shutil

import pytest
import yaml

from gaia.domain import Actor, AssetRef, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover as core_discover
from gaia.jobs.core import job_drift, job_infer, job_profile, job_setup
from gaia.jobs.semantics import job_discover
from gaia.services import items
from gaia.services.publish import auto_publish_hook
from gaia.services.review import PermissionDenied, ReviewService
from gaia.services.semantics.decide import KPIChoice, certify, define_kpi, fix_kpi, withdraw_kpi
from gaia.services.semantics.sql import measure_value, variant_sql
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

FINANCE = Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"])
CONTROLLER = Actor(name="controller@crunchyfit.example", groups=FINANCE.groups)
CRM = Actor(name="crm@crunchyfit.example", groups=["crm-stewards@crunchyfit.example"])
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ANALYST = "analyst@crunchyfit.example"
TXN = "gaia_demo.pos.txn_hdr"
REVENUE = f"{TXN}:revenue"
ACTIVE = "gaia_demo.crm.mbr_mstr:active_members"
GROSS, NET = f"{TXN}:gross_revenue", f"{TXN}:net_revenue"
VIEW = AssetRef.parse("gaia_demo.metrics.txn_hdr_metrics")
WITH_TAX = "SUM(AMT + TAX_AMT)"
LESS_TAX = "SUM(AMT - TAX_AMT)"
WAITING = ("proposed", "needs_owner")


def rv(g) -> ReviewService:
    return ReviewService(g.store, on_approved=auto_publish_hook(g))


def current(g, kpi_id: str) -> dict:
    row = items.get_current(g.store, "kpi", kpi_id)
    assert row is not None, kpi_id
    return row


def measures(g) -> dict[str, str]:
    """What the metric view holds now: measure name -> its formula."""
    return {m["name"]: m["expr"] for m in yaml.safe_load(g.publisher.get_metric_view(VIEW))["measures"]}


def edit_view(g, measure: str, expr: str, who: str) -> None:
    """Someone changes a measure in the metric view, outside Gaia."""
    spec = yaml.safe_load(g.publisher.get_metric_view(VIEW))
    for m in spec["measures"]:
        if m["name"] == measure:
            m["expr"] = expr
    g.extras["platform"].set_metric_view(VIEW.asset_id, yaml.safe_dump(spec), actor=who)


@pytest.fixture(scope="module")
def fg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("kpi_formula_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    state = tmp_path_factory.mktemp("kpi_formula_state") / "state.db"
    g = build_local(load_config(conftest.DEMO_CONFIG), data, state)
    job_setup(g, "core")
    core_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    job_discover(g)
    rows = certify(
        g,
        rv(g),
        REVENUE,
        FINANCE,
        [KPIChoice("Gross revenue", "v1"), KPIChoice("Net revenue", "v2", definition="Sales after refunds.")],
    )
    assert [r["status"] for r in rows] == ["published", "published"], [r.get("publish_error") for r in rows]
    g.extras["certified"] = {r["kpi_id"]: r["expression_sql"] for r in rows}
    g.extras["state_file"] = state
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


def test_a_changed_formula_waits_and_the_metric_view_keeps_the_certified_one(fg) -> None:
    """Edit in the KPI library approved the new formula at once and published it: one person redefined a
    number the company uses, and the audit log showed a single "fix"."""
    certified = fg.extras["certified"][GROSS]
    saved = fix_kpi(
        fg,
        rv(fg),
        GROSS,
        FINANCE,
        expression_sql=WITH_TAX,
        dimensions=["C_O_D"],
        definition="Sales before refunds, tax included.",
        note="tax included",
    )
    assert saved["status"] == "needs_owner" and saved["proposed_by"] == f"user:{FINANCE.name}"
    assert (
        saved["certified_at"] is None and saved["assigned_to"] is None and saved["expression_sql"] == WITH_TAX
    )
    assert measures(fg)["gross_revenue"] == certified
    # the library still lists the certified version, as the one in use
    lib = AppModel(fg, CONTROLLER).kpi_library()
    (kept,) = [k for k in lib["in_use"] if k["kpi_id"] == GROSS]
    assert (
        kept["expression_sql"] == certified and kept["change_waiting"] and kept["change_by"] == FINANCE.name
    )
    assert GROSS in {k["kpi_id"] for k in lib["publishing"]["published"]}
    # another KPI of the table publishes: the view is rebuilt, and the certified measure is still in it
    net = fix_kpi(
        fg,
        rv(fg),
        NET,
        FINANCE,
        expression_sql=fg.extras["certified"][NET],
        dimensions=["C_O_D"],
        definition="Sales after refunds, by order date.",
    )
    assert net["status"] == "published", net.get("publish_error")  # the meaning alone: still one step
    assert measures(fg)["gross_revenue"] == certified
    # the person who changed it can't approve it; someone else can, and then it publishes
    with pytest.raises(PermissionDenied, match="someone else"):
        rv(fg).approve("kpi", GROSS, FINANCE)
    rv(fg).approve("kpi", GROSS, CONTROLLER)
    done = current(fg, GROSS)
    assert done["status"] == "published", done.get("publish_error")
    assert done["certified_by"] == CONTROLLER.name and done["certified_at"]
    assert measures(fg)["gross_revenue"] == WITH_TAX
    assert fg.publisher.measure_value(VIEW, "gross_revenue") == pytest.approx(
        measure_value(fg, TXN, WITH_TAX)
    )
    assert not AppModel(fg, CONTROLLER).kpi_library()["in_use"]
    actions = [r["action"] for r in fg.store.select("gaia_audit_log", {"entity_id": GROSS})]
    assert "propose_formula" in actions and "denied:certify_kpi_same_person" in actions


def test_rejecting_a_changed_formula_puts_the_certified_one_back(fg) -> None:
    certified = fg.extras["certified"][NET]
    saved = rv(fg).change("kpi", NET, FINANCE, edits={"expression_sql": LESS_TAX}, note="without tax")
    assert saved["status"] == "needs_owner" and measures(fg)["net_revenue"] == certified
    rv(fg).reject("kpi", NET, CONTROLLER, reason="net revenue is after refunds, not tax")
    back = current(fg, NET)
    assert back["status"] == "published", back.get("publish_error")
    assert back["expression_sql"] == certified and back["certified_at"]
    assert back["review_note"] == "kept the certified formula: the change was rejected"
    assert measures(fg)["net_revenue"] == certified
    assert not AppModel(fg, FINANCE).kpi_library()["in_use"]


def test_an_outside_edit_is_found_while_a_change_waits(fg) -> None:
    """The drift check looked at current versions that are published, so a KPI with a waiting change wasn't
    checked. Rejecting the outside edit then has to restore the certified formula, not the waiting change."""
    certified = fg.extras["certified"][NET]
    rv(fg).change("kpi", NET, CONTROLLER, edits={"expression_sql": LESS_TAX})
    edit_view(fg, "net_revenue", "SUM(AMT) * 0.9", ANALYST)
    stats = job_drift(fg)
    assert stats.drifted == 1 and stats.events == [f"{VIEW.asset_id}#net_revenue"]
    question = current(fg, NET)
    assert question["proposed_by"] == f"drift:{ANALYST}" and question["expression_sql"] == "SUM(AMT) * 0.9"
    assert any("put aside" in line for line in json.loads(question["evidence_json"]))
    assert job_drift(fg).drifted == 0  # not raised twice
    rv(fg).reject("kpi", NET, FINANCE, reason="restore it")
    back = current(fg, NET)
    assert back["status"] == "published", back.get("publish_error")
    assert back["expression_sql"] == certified and measures(fg)["net_revenue"] == certified
    assert job_drift(fg).drifted == 0


def test_whoever_changed_the_metric_view_cannot_keep_their_own_change(fg) -> None:
    edit_view(fg, "net_revenue", LESS_TAX, FINANCE.name)
    assert job_drift(fg).drifted == 1
    question = current(fg, NET)
    assert question["proposed_by"] == f"drift:{FINANCE.name}"
    with pytest.raises(PermissionDenied, match="someone else"):
        rv(fg).approve("kpi", NET, FINANCE)
    with pytest.raises(ValueError, match="outside Gaia"):
        rv(fg).approve("kpi", NET, CONTROLLER, edits={"expression_sql": "SUM(AMT - 2 * TAX_AMT)"})
    rv(fg).approve("kpi", NET, CONTROLLER)
    kept = current(fg, NET)
    assert kept["status"] == "published", kept.get("publish_error")
    assert kept["expression_sql"] == LESS_TAX and measures(fg)["net_revenue"] == LESS_TAX


def test_changing_the_formula_on_the_review_page_is_not_an_approval(fg) -> None:
    row = AppModel(fg, ENGINEER).define_kpi("Average sale", TXN, "AVG(AMT)", "Average amount of a sale.", [])
    fin = AppModel(fg, FINANCE)
    saved = fin.approve("kpi", row["kpi_id"], edits={"expression_sql": "AVG(AMT - COALESCE(RFND_AMT, 0))"})
    assert saved["status"] in WAITING and saved["proposed_by"] == f"user:{FINANCE.name}"
    assert saved["certified_at"] is None
    with pytest.raises(PermissionError, match="someone else"):
        fin.approve("kpi", row["kpi_id"])
    done = AppModel(fg, CONTROLLER).approve("kpi", row["kpi_id"])
    assert done["status"] in ("approved", "published") and done["certified_by"] == CONTROLLER.name
    assert done["expression_sql"] == "AVG(AMT - COALESCE(RFND_AMT, 0))"


def test_a_changed_formula_is_checked_before_it_is_saved(fg) -> None:
    """Edit and approve took a column that isn't there, and it only failed when the job published it."""
    row = AppModel(fg, ENGINEER).define_kpi("Tax in all", TXN, "SUM(TAX_AMT)", "All tax.", [])
    m, kid = AppModel(fg, ADMIN), row["kpi_id"]
    for bad, said in (("SUM(TAX_AMTT) / COUNT(*)", "no column called TAX_AMTT"), ("TAX_AMT", "one number")):
        with pytest.raises(ValueError, match=said):
            m.approve("kpi", kid, edits={"expression_sql": bad})
    assert current(fg, kid)["version"] == row["version"] and current(fg, kid)["status"] in WAITING
    done = m.approve("kpi", kid)
    with pytest.raises(ValueError, match="no column called TAX_AMTT"):
        m.fix_kpi(kid, "SUM(TAX_AMTT)", [], "All tax.", "typo")
    with pytest.raises(ValueError, match="no column called TAX_AMTT"):
        m.review.change("kpi", kid, ADMIN, edits={"expression_sql": "SUM(TAX_AMTT)"})
    assert current(fg, kid)["version"] == done["version"]


def test_an_official_kpi_shows_today_and_where_it_is_used(fg) -> None:
    m = AppModel(fg, ADMIN)
    kpi = next(k for k in fg.store.select("gaia_kpis", {"is_current": True, "status": "published"}))
    got = m.kpis_today([kpi])[kpi["kpi_id"]]
    assert any(c.isdigit() for c in got["says"])
    assert m.item("kpi", kpi["kpi_id"])["today"]
    # an idea for a KPI that is official already isn't offered
    assert m.kpi_like(kpi["name"], kpi["source_asset"], kpi["expression_sql"])


def test_a_kpi_waiting_for_review_is_not_approved_through_the_edit_form(fg) -> None:
    """Fix wrote an approved version over whatever was current, so the author of a waiting KPI who may approve
    on the table could certify it alone."""
    own = define_kpi(
        fg,
        rv(fg),
        FINANCE,
        name="Tax collected",
        source_asset=TXN,
        expression_sql="SUM(TAX_AMT)",
        definition="Tax on sales.",
    )
    with pytest.raises(ValueError, match="waiting for review"):
        fix_kpi(
            fg,
            rv(fg),
            own["kpi_id"],
            FINANCE,
            expression_sql="SUM(TAX_AMT)",
            dimensions=[],
            definition="Tax on sales.",
        )
    with pytest.raises(ValueError, match="waiting for review"):
        withdraw_kpi(fg, rv(fg), own["kpi_id"], FINANCE, "changed my mind")
    assert current(fg, own["kpi_id"])["status"] == "proposed"
    rv(fg).reject("kpi", own["kpi_id"], FINANCE, reason="changed my mind")  # the author can take it back
    assert current(fg, own["kpi_id"])["status"] == "rejected"
    with pytest.raises(ValueError, match="Reopen it first"):
        fix_kpi(
            fg,
            rv(fg),
            own["kpi_id"],
            FINANCE,
            expression_sql="SUM(TAX_AMT)",
            dimensions=[],
            definition="Tax on sales.",
        )


def test_an_admin_who_saves_and_approves_gets_both(fg) -> None:
    """One admin may do every step alone: Save and approve only saved, and it waited for someone who isn't there."""
    m = AppModel(fg, ADMIN)
    assert m.alone()
    row = AppModel(fg, ENGINEER).define_kpi("Tax per sale", TXN, "AVG(TAX_AMT)", "Average tax of a sale.", [])
    new = "SUM(TAX_AMT) / COUNT(*)"
    done = m.approve("kpi", row["kpi_id"], edits={"expression_sql": new})
    assert done["status"] == "published" and done["expression_sql"] == new, done.get("publish_error")
    assert done["certified_by"] == ADMIN.name
    # the same from the library's Edit
    again = m.fix_kpi(row["kpi_id"], "AVG(TAX_AMT)", [], "Average tax of a sale.", "simpler")
    assert again["status"] == "published" and measures(fg)["tax_per_sale"] == "AVG(TAX_AMT)"
    log = fg.store.select("gaia_audit_log", {"entity_id": row["kpi_id"]})
    assert "propose_formula" in [r["action"] for r in log]  # still written down as their own formula
    assert any("same_person" in str(r) or "self_approval" in str(r) for r in log)


def test_your_own_formula_typed_while_deciding_a_candidate_waits(fg) -> None:
    """The command line takes NAME=SQL: a formula the owner typed there was certified and published at once."""
    cand = items.get_current(fg.store, "kpi_candidate", ACTIVE)
    own = "COUNT(DISTINCT CASE WHEN MBR_STS_CD IN ('A', 'F') THEN MBR_ID END)"
    (row,) = certify(fg, rv(fg), ACTIVE, CRM, [KPIChoice("Paying members", expression_sql=own)])
    assert row["status"] == "proposed" and row["proposed_by"] == f"user:{CRM.name}"
    assert row["certified_at"] is None and row["owner"] is None
    assert "written while deciding the candidate" in " ".join(json.loads(row["evidence_json"]))
    # nothing Gaia found was chosen, so the candidate still waits for its choice
    assert items.get_current(fg.store, "kpi_candidate", ACTIVE)["status"] == cand["status"] == "needs_owner"
    with pytest.raises(PermissionDenied, match="someone else"):
        rv(fg).approve("kpi", row["kpi_id"], CRM)
    # a version Gaia found, typed out, is still that version: certified in one step, as before
    v1 = json.loads(cand["variants_json"])[0]
    typed = variant_sql(v1["expression"], list(v1["filters"])).replace("COUNT", "count").replace(" ", "  ")
    (found,) = certify(fg, rv(fg), ACTIVE, CRM, [KPIChoice("Active members", expression_sql=typed)])
    assert found["status"] == "published", found.get("publish_error")
    assert found["certified_at"] and found["proposed_by"] == f"candidate:{ACTIVE}"
    assert "chosen: v1" in " ".join(json.loads(found["evidence_json"]))
    assert items.get_current(fg.store, "kpi_candidate", ACTIVE)["status"] == "approved"


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


def test_the_kpi_pages_show_the_certified_version_and_the_waiting_change(fg, monkeypatch) -> None:
    """The library row of a KPI with a waiting change, and the review page of that change, drawn by Streamlit."""
    from streamlit.testing.v1 import AppTest

    import conftest
    from gaia.ui import screens

    rv(fg).change("kpi", GROSS, FINANCE, edits={"expression_sql": "SUM(AMT)"}, note="back to before tax")
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(fg.engine.data_dir))
    monkeypatch.setenv("GAIA_STATE", str(fg.extras["state_file"]))
    screens._gaia.clear()
    try:
        page = AppTest.from_function(_screen, args=("KPI library",), default_timeout=180).run()
        assert not page.exception, page.exception
        assert not page.error, [x.value for x in page.error]
        shown = " ".join(str(x.value) for x in page.markdown)
        assert "Change waiting" in shown and "stays in use until it is decided" in shown
        assert WITH_TAX in " ".join(str(c.value) for c in page.code)  # the certified formula, still listed
        item = AppTest.from_function(_screen, args=("Review item",), default_timeout=180)
        item.session_state["item"] = ("kpi", GROSS)
        item.run()
        assert not item.exception, item.exception
        assert not item.error, [x.value for x in item.error]
    finally:
        screens._gaia.clear()
