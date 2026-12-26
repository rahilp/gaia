"""D-065: approving a KPI in the app certifies it, and the KPI page shows what is waiting to publish."""

from __future__ import annotations

import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover as core_discover
from gaia.jobs.core import job_infer, job_profile, job_setup
from gaia.jobs.semantics import job_discover
from gaia.services import items
from gaia.services.semantics.decide import KPIChoice
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

FINANCE = Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"])
CRM = Actor(name="crm@crunchyfit.example", groups=["crm-stewards@crunchyfit.example"])
REVENUE = "gaia_demo.pos.txn_hdr:revenue"
ACTIVE = "gaia_demo.crm.mbr_mstr:active_members"


@pytest.fixture(scope="module")
def kg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("kpi_app_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    core_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    job_discover(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


def test_approving_a_found_kpi_certifies_its_recommended_version(kg) -> None:
    m = AppModel(kg, FINANCE)
    cand = items.get_current(kg.store, "kpi_candidate", REVENUE)
    m.approve("kpi_candidate", REVENUE)
    kpis = [k for k in kg.store.select("gaia_kpis", {"is_current": True}) if k["name"] == cand["kpi_name"]]
    assert len(kpis) == 1 and kpis[0]["status"] in ("approved", "published")
    pub = m.kpi_library()["publishing"]
    assert not pub["blocked"]
    assert kpis[0]["kpi_id"] in {k["kpi_id"] for k in pub["waiting"] + pub["published"]}
    assert pub["views"][kpis[0]["source_asset"]] == "gaia_demo.metrics.txn_hdr_metrics"


def test_an_approval_without_a_version_can_still_be_certified(kg) -> None:
    # how the first test workspace got stuck: the candidate approved directly, so no KPI came of it
    m = AppModel(kg, CRM)
    m.review.approve("kpi_candidate", ACTIVE, CRM)
    assert [c["candidate_id"] for c in m.unfinished_candidates()] == [ACTIVE]
    assert ACTIVE in {c["candidate_id"] for c in m.kpi_library()["candidates"]}
    assert not {s.key: s.done for s in m.steps("semantics")}["choose"]
    m.certify(ACTIVE, [KPIChoice("Active members", "v1")])
    assert m.unfinished_candidates() == []
    assert any(k["name"] == "Active members" for k in kg.store.select("gaia_kpis", {"is_current": True}))


def test_missing_metric_view_schema_says_what_to_set(kg) -> None:
    sem = kg.cfg.semantics.model_copy(update={"metric_view_schema": None})
    kg.cfg = kg.cfg.model_copy(update={"semantics": sem})
    try:
        pub = AppModel(kg, FINANCE).kpi_publishing()
        assert "Publish metric views to" in pub["blocked"] and "Settings" in pub["blocked"]
    finally:
        kg.cfg = kg.cfg.model_copy(
            update={"semantics": sem.model_copy(update={"metric_view_schema": "gaia_demo.metrics"})}
        )


def test_model_dimension_notes_resolve_and_junk_is_dropped(kg) -> None:
    """The test workspace's Revenue view failed on a dimension the model wrote as "C_O_D (order date)"."""
    from gaia.services.semantics.decide import clean_dimensions

    dims = clean_dimensions(
        kg,
        "gaia_demo.pos.txn_hdr",
        ["C_O_D (order date)", "not a column at all", "c_o_d", "DATE_TRUNC('month', C_O_D)"],
    )
    exprs = [d["expr"] for d in dims]
    assert exprs[0] == "C_O_D" and "not a column at all" not in exprs
    # an expression is stored as it was typed, the unit in small letters too, and that is what runs (D-196)
    assert "DATE_TRUNC('month', C_O_D)" in exprs and exprs.count("C_O_D") == 1


def test_a_kpi_that_failed_to_publish_can_be_fixed_or_removed(kg) -> None:
    from gaia.services.semantics.metricview import publish_kpi

    m = AppModel(kg, FINANCE)
    kpi = next(
        k for k in kg.store.select("gaia_kpis", {"is_current": True}) if k["source_asset"].endswith("txn_hdr")
    )
    bad = {
        **kpi,
        "dimensions_json": items.dumps([{"name": "c_o_d_order_date", "expr": "C_O_D (order date)"}]),
    }
    kg.store.update(
        "gaia_kpis",
        {"dimensions_json": bad["dimensions_json"], "status": "approved"},
        {"kpi_id": kpi["kpi_id"], "version": kpi["version"]},
    )
    error = (
        "[PARSE_SYNTAX_ERROR] Syntax error at or near 'date': extra input 'date'. SQLSTATE: 42601\n"
        "== SQL of METRIC VIEW gaia_demo.metrics.txn_hdr_metrics [dimensions.`c_o_d_order_date`.expr] ==\n"
        "C_O_D (order date)\n"
        "JVM stacktrace: ..."
    )
    kg.store.update(
        "gaia_kpis", {"publish_error": error}, {"kpi_id": kpi["kpi_id"], "version": kpi["version"]}
    )
    failed = m.kpi_library()["publishing"]["failed"]
    assert (
        failed
        and "dimension “C_O_D (order date)”" in failed[0]["reason"]
        and "SQLSTATE" not in failed[0]["reason"]
    )
    # publishing again cleans the stored dimension instead of failing on it
    row = publish_kpi(kg, items.get_current(kg.store, "kpi", kpi["kpi_id"]))
    assert not row.get("publish_error"), row.get("publish_error")
    # Fix: a new version with checked SQL and real columns
    fixed = m.fix_kpi(
        kpi["kpi_id"], str(kpi["expression_sql"]), ["C_O_D", "junk"], "Revenue after refunds", "fix"
    )
    assert int(fixed["version"]) > int(kpi["version"]) and fixed["publish_error"] in (None, "")
    assert [d["expr"] for d in items.loads(fixed["dimensions_json"], [])] == ["C_O_D"]
    with pytest.raises(ValueError):
        m.fix_kpi(kpi["kpi_id"], "C_O_D", [], "")  # not an aggregate
    with pytest.raises(PermissionError):
        AppModel(kg, CRM).fix_kpi(kpi["kpi_id"], str(kpi["expression_sql"]), [], "")
    current = items.get_current(kg.store, "kpi", kpi["kpi_id"])
    if current["status"] == "published":
        with pytest.raises(ValueError, match="published"):
            m.withdraw_kpi(kpi["kpi_id"], "not needed")
    else:
        assert m.withdraw_kpi(kpi["kpi_id"], "not needed")["status"] == "rejected"


def test_a_published_kpi_can_be_edited_from_the_library(kg) -> None:
    from gaia.services.semantics.discover import GAIA_MARK
    from gaia.services.semantics.metricview import VIEW_COMMENT, publish_kpi

    m = AppModel(kg, FINANCE)
    if items.get_current(kg.store, "kpi_candidate", REVENUE)["status"] in ("proposed", "needs_owner"):
        m.approve("kpi_candidate", REVENUE)
    kpi = next(
        k
        for k in m.kpi_library()["kpis"]
        if k["status"] in ("approved", "published") and k["source_asset"].endswith("txn_hdr")
    )
    if kpi["status"] == "approved":
        publish_kpi(kg, items.get_current(kg.store, "kpi", kpi["kpi_id"]))
    assert items.get_current(kg.store, "kpi", kpi["kpi_id"])["status"] == "published"
    edited = m.fix_kpi(kpi["kpi_id"], str(kpi["expression_sql"]), [], "Edited from the library", "clarify")
    assert int(edited["version"]) > int(kpi["version"])
    assert edited["business_definition"] == "Edited from the library"
    current = items.get_current(kg.store, "kpi", kpi["kpi_id"])
    if current["status"] == "approved":
        current = publish_kpi(kg, current)
    assert current["status"] == "published" and not current.get("publish_error")
    assert GAIA_MARK in VIEW_COMMENT.lower() and GAIA_MARK in "KPIs Certified in GAIA".lower()


@pytest.mark.parametrize(
    ("rest", "note"),
    [(" (order date)", True), (" (location) – optional", True), ("", True), (" + 1", False), (" - 1", False)],
)
def test_text_after_a_column_name_is_a_note_only_when_it_looks_like_one(rest, note) -> None:
    from gaia.services.semantics.decide import _is_note

    assert _is_note(rest) is note


ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
TXN = "gaia_demo.pos.txn_hdr"


def test_a_kpi_written_by_hand(kg) -> None:
    eng = AppModel(kg, ENGINEER)
    with pytest.raises(ValueError):
        eng.define_kpi("Gross sales", TXN, "AMT", "Sales before refunds.", [])  # not an aggregate
    row = eng.define_kpi("Gross sales", TXN, "SUM(AMT)", "Sales before refunds.", ["C_O_D"])
    assert row["status"] == "proposed" and row["assigned_role"] == "owner"  # waits for the owner
    again = eng.define_kpi("Gross sales", TXN, "SUM(AMT)", "Sales before refunds and returns.", [])
    assert again["status"] == "proposed" and int(again["version"]) == 2  # the author fixes their draft
    with pytest.raises(ValueError):
        AppModel(kg, FINANCE).define_kpi("Gross sales", TXN, "SUM(AMT)", "someone else's", [])
    with pytest.raises(PermissionError):
        AppModel(kg, CRM).define_kpi("Basket", TXN, "SUM(AMT)", "not their table", [])
    assert TXN not in AppModel(kg, CRM).kpi_tables()
    fin = AppModel(kg, FINANCE)
    done = fin.approve("kpi", row["kpi_id"])
    assert (
        done["status"] in ("approved", "published") and done["certified_at"] and done["owner"] == FINANCE.name
    )
    own = fin.define_kpi("Refunds", TXN, "SUM(RFND_AMT)", "Money given back.", [])
    assert own["status"] == "proposed"  # its author can't certify it, even as the owner (D-135)
    with pytest.raises(PermissionError):
        fin.approve("kpi", own["kpi_id"])
    denied = kg.store.select("gaia_audit_log", {"action": "denied:certify_kpi_same_person"})
    assert denied and denied[-1]["entity_id"] == own["kpi_id"]
    other = Actor(name="cfo2@crunchyfit.example", groups=FINANCE.groups)
    done = AppModel(kg, other).approve("kpi", own["kpi_id"])
    assert done["status"] in ("approved", "published") and done["owner"] == other.name


def test_a_found_kpi_can_be_turned_down(kg) -> None:
    m = AppModel(kg, CRM)
    base = kg.store.select("gaia_kpi_candidates", {"candidate_id": ACTIVE, "is_current": True})[0]
    cid = "gaia_demo.crm.mbr_mstr:one_off_count"
    kg.store.insert(
        "gaia_kpi_candidates",
        [{**base, "candidate_id": cid, "kpi_name": "One-off count", "status": "proposed", "version": 1}],
    )
    assert cid in {c["candidate_id"] for c in m.kpi_library()["candidates"]}
    m.reject("kpi_candidate", cid, "a one-off analysis, not a KPI")
    lib = m.kpi_library()
    assert cid not in {c["candidate_id"] for c in lib["candidates"]}
    assert cid in {c["candidate_id"] for c in lib["turned_down"]}
    m.reopen_item("kpi_candidate", cid, "reopened")
    assert cid in {c["candidate_id"] for c in m.kpi_library()["candidates"]}


def test_cancel_a_running_job(kg) -> None:
    kg.store.insert(
        "gaia_runs",
        [{"run_id": "r-stuck", "module": "core", "job": "gaia-core-profile", "status": "running",
          "started_at": items.now(), "ended_at": None, "stats_json": None, "error": None}],
    )  # fmt: skip
    viewer = AppModel(kg, Actor(name="someone@x.example"))
    with pytest.raises(PermissionError):
        viewer.cancel_job("gaia-core-profile")
    eng = AppModel(kg, ENGINEER)
    assert "gaia-core-profile" in {r["job"] for r in eng.running_jobs()}
    eng.cancel_job("gaia-core-profile")
    assert kg.runtime.cancelled[-1] == "gaia-core-discover"  # the platform job that runs profiling
    assert not eng.running_jobs()
    row = kg.store.select("gaia_runs", {"run_id": "r-stuck"})[0]
    assert row["status"] == "cancelled" and "eng@" in row["error"]


def test_cancel_meanings_tries_its_own_job_then_discovery(kg) -> None:
    kg.store.insert(
        "gaia_runs",
        [{"run_id": "r-infer", "module": "core", "job": "gaia-core-infer-meanings", "status": "running",
          "started_at": items.now(), "ended_at": None, "stats_json": None, "error": None}],
    )  # fmt: skip
    before = len(getattr(kg.runtime, "cancelled", []))
    AppModel(kg, ENGINEER).cancel_job("gaia-core-infer-meanings")
    assert kg.runtime.cancelled[before:] == ["gaia-core-infer-meanings", "gaia-core-discover"]
    assert kg.store.select("gaia_runs", {"run_id": "r-infer"})[0]["status"] == "cancelled"


def test_a_kpi_i_wrote_waits_for_someone_else(kg) -> None:
    """D-227: it isn't in its author's list, it says who approves it, and it never reads as "Sure"."""
    from gaia.ui import asks, screens

    author, other = (
        AppModel(kg, FINANCE),
        AppModel(kg, Actor(name="cfo2@crunchyfit.example", groups=FINANCE.groups)),
    )
    row = author.define_kpi(
        "Money given back", "gaia_demo.pos.txn_hdr", "SUM(RFND_AMT)", "Money given back.", []
    )
    kid = row["kpi_id"]
    assert author.wrote("kpi", row) and not other.wrote("kpi", row)
    assert kid not in {r["item_id"] for r in author.queue(mine=True)}
    assert kid in {r["item_id"] for r in other.queue(mine=True)}
    waiting = next(r for r in other.waiting(["kpi"]) if r["item_id"] == kid)
    card = screens._card(waiting)
    assert "SUM(RFND_AMT)" in card and "Written by a person" in card and "Sure" not in card
    assert "someone else has to approve it" in asks.yours(row)


def test_who_agreed_is_on_the_kpi() -> None:
    from gaia.ui.build import _agreed

    k = {
        "reviewer": "cfo@crunchyfit.example",
        "reviewed_at": "2026-12-24 17:53:00",
        "review_note": "Before tax",
    }
    assert _agreed(k).startswith("Made official by cfo@crunchyfit.example, ") and "Before tax" in _agreed(k)
    assert "certified:" not in _agreed({**k, "review_note": "certified: Revenue = v1"})
    assert _agreed({"reviewer": None}) == ""


def test_who_may_do_it_is_said_by_name() -> None:
    from gaia.services.review import PermissionDenied
    from gaia.ui.screens import _err

    said = "You can't approve this. It takes the business owner of this table: cfo@crunchyfit.example."
    assert _err(PermissionDenied(said)) == said


def test_an_official_version_can_be_taken_back_and_picked_again(kg) -> None:
    """D-258: Undo after "Make it official", and Reopen on a retired KPI, bring every version back to pick from."""
    m = AppModel(kg, FINANCE)

    def state() -> tuple[str, set[str]]:
        made = kg.store.select("gaia_kpis", {"is_current": True, "proposed_by": f"candidate:{REVENUE}"})
        return items.get_current(kg.store, "kpi_candidate", REVENUE)["status"], {k["status"] for k in made}

    if state()[0] != "approved":
        m.approve("kpi_candidate", REVENUE)
    assert m.undo_decisions([("kpi_candidate", REVENUE, 1)]) == {"undone": 1, "kept": []}
    assert state() == ("needs_owner", {"retired"})
    assert REVENUE in {c["candidate_id"] for c in m.kpi_library()["candidates"]}
    first = kg.store.select("gaia_kpi_candidates", {"candidate_id": REVENUE}, order_by="version")[0]
    other = next(
        v["variant_id"]
        for v in items.loads(first["variants_json"], [])
        if v["variant_id"] != first["recommended_variant"]
    )
    made = m.certify(REVENUE, [KPIChoice(name="Revenue twice", variant=other)])[0]
    m.undo_decisions([("kpi_candidate", REVENUE, 1)])
    # the version Gaia suggested, with its words, and not the one that was picked (D-261)
    now = items.get_current(kg.store, "kpi_candidate", REVENUE)
    assert now["recommended_variant"] == first["recommended_variant"]
    # Gaia took it out of the metric view itself, so making it official again asks nothing
    made = m.certify(REVENUE, [KPIChoice(name="Revenue twice", variant=other)])[0]
    assert not str(items.get_current(kg.store, "kpi", made["kpi_id"])["proposed_by"]).startswith("drift:")
    assert items.get_current(kg.store, "kpi", made["kpi_id"])["status"] == "published"
    m.undo_decisions([("kpi_candidate", REVENUE, 1)])
    made = m.certify(REVENUE, [KPIChoice(name="Revenue again", variant="v1")])[0]
    m.retire_item("kpi", made["kpi_id"], "Wrong version")
    m.reopen_kpi("kpi", made["kpi_id"])
    assert state()[0] == "needs_owner"
    with pytest.raises(ValueError, match="nothing to take back"):
        m.choose_again(REVENUE)
