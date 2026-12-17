"""Semantics module end to end on the demo data with the fake LLM (spec 11.8 acceptance criteria)."""

from __future__ import annotations

import json
import shutil

import pytest
import yaml

from evaluate import score_kpis
from gaia.domain import Actor, AssetRef, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover as core_discover
from gaia.jobs.core import job_drift, job_infer, job_profile, job_setup
from gaia.jobs.semantics import job_discover
from gaia.services import items
from gaia.services.publish import auto_publish_hook
from gaia.services.review import PermissionDenied, ReviewService
from gaia.services.semantics.decide import KPIChoice, certify
from gaia.services.semantics.glossary import GLOSSARY_VIEW, import_glossary
from gaia.services.semantics.sql import SQLCheckError, measure_value

pytestmark = pytest.mark.spark

FINANCE = Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"])
CRM = Actor(name="crm@crunchyfit.example", groups=["crm-stewards@crunchyfit.example"])
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
REVENUE = "gaia_demo.pos.txn_hdr:revenue"
ACTIVE = "gaia_demo.crm.mbr_mstr:active_members"
VIEW = AssetRef.parse("gaia_demo.metrics.txn_hdr_metrics")


@pytest.fixture(scope="module")
def sg(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("kpi_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    core_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    g.extras["discover_stats"] = job_discover(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


def rv(g) -> ReviewService:
    return ReviewService(g.store, on_approved=auto_publish_hook(g))


def candidates(g) -> list[dict]:
    return g.store.select("gaia_kpi_candidates", {"is_current": True})


def test_discovery_finds_planted_variants(sg) -> None:
    stats = sg.extras["discover_stats"]
    assert stats.candidates == 2 and stats.llm_calls == 2 and not stats.invalid_sql
    score = score_kpis(candidates(sg))
    assert score.recall >= 0.85, score.as_dict()
    # housekeeping COUNT(*) without a name is not a KPI
    assert all("COUNT(*)" not in json.dumps(c["variants_json"]) for c in candidates(sg))


def test_diff_summaries_state_the_planted_differences(sg) -> None:
    score = score_kpis(candidates(sg))
    assert not score.summaries_missing, score.as_dict()
    for c in candidates(sg):
        assert c["status"] == "needs_owner" and c["assigned_role"] == "owner"
        assert len(json.loads(c["evidence_json"])) >= 2
    rev = items.get_current(sg.store, "kpi_candidate", REVENUE)
    assert rev["assigned_to"] == "finance-stewards@crunchyfit.example"
    # usage counts are shown so owners see which version most people use
    assert [v["usage_count"] for v in json.loads(rev["variants_json"])] == [30, 20, 12, 8]


def test_only_the_owner_certifies(sg) -> None:
    with pytest.raises(PermissionDenied):
        certify(sg, rv(sg), REVENUE, ENGINEER, [KPIChoice("Gross revenue", "v1")])
    with pytest.raises(SQLCheckError):
        certify(sg, rv(sg), REVENUE, FINANCE, [KPIChoice("Bad", expression_sql="SUM(NOPE)")])
    assert items.get_current(sg.store, "kpi_candidate", REVENUE)["status"] == "needs_owner"
    assert sg.publisher.get_metric_view(VIEW) is None  # nothing published before certification


def test_split_certify_publishes_metric_view_with_same_values(sg) -> None:
    rows = certify(
        sg,
        rv(sg),
        REVENUE,
        FINANCE,
        [
            KPIChoice("Gross revenue", "v1"),
            KPIChoice("Net revenue", "v2", definition="Transaction amount minus refunds, by order date."),
        ],
    )
    assert [r["status"] for r in rows] == ["published", "published"], [r.get("publish_error") for r in rows]
    assert items.get_current(sg.store, "kpi_candidate", REVENUE)["status"] == "approved"
    spec = yaml.safe_load(sg.publisher.get_metric_view(VIEW))
    assert spec["version"] == 1.1 and spec["source"] == "gaia_demo.pos.txn_hdr"
    assert {m["name"] for m in spec["measures"]} == {"gross_revenue", "net_revenue"}
    assert any(d["expr"] == "C_O_D" for d in spec["dimensions"])
    for r in rows:
        name = r["name"].lower().replace(" ", "_")
        got = sg.publisher.measure_value(VIEW, name)
        assert got == pytest.approx(measure_value(sg, "gaia_demo.pos.txn_hdr", r["expression_sql"]))
    pubs = sg.store.select("gaia_kpi_publications")
    assert {p["object_ref"] for p in pubs} == {
        f"{VIEW.asset_id}#gross_revenue",
        f"{VIEW.asset_id}#net_revenue",
    }
    active = certify(sg, rv(sg), ACTIVE, CRM, [KPIChoice("Active members", "v1")])
    assert active[0]["status"] == "published"
    assert "FILTER (WHERE MBR_STS_CD = 'A')" in active[0]["expression_sql"]


def test_rediscovery_keeps_certified_candidates(sg) -> None:
    stats = job_discover(sg)
    assert stats.kept == 2 and stats.llm_calls == 2  # the model still explains; certified rows are kept


def test_outside_edit_drifts_and_owner_decides(sg) -> None:
    spec = yaml.safe_load(sg.publisher.get_metric_view(VIEW))
    for m in spec["measures"]:
        if m["name"] == "net_revenue":
            m["expr"] = "SUM(AMT - TAX_AMT)"
    sg.extras["platform"].set_metric_view(
        VIEW.asset_id, yaml.safe_dump(spec), actor="analyst@crunchyfit.example"
    )
    stats = job_drift(sg)
    assert stats.drifted == 1 and stats.events == [f"{VIEW.asset_id}#net_revenue"]
    net = items.get_current(sg.store, "kpi", "gaia_demo.pos.txn_hdr:net_revenue")
    assert net["status"] == "proposed" and net["expression_sql"] == "SUM(AMT - TAX_AMT)"
    assert net["assigned_to"] == FINANCE.name and net["proposed_by"] == "drift:analyst@crunchyfit.example"
    # a second drift run doesn't raise it again
    assert job_drift(sg).drifted == 0
    # the owner restores the certified definition: GAIA republishes it
    rv(sg).reject("kpi", net["kpi_id"], FINANCE, reason="tax is not part of net revenue")
    restored = items.get_current(sg.store, "kpi", net["kpi_id"])
    assert (
        restored["status"] == "published" and restored["expression_sql"] == "SUM(AMT - COALESCE(RFND_AMT, 0))"
    )
    live = {m["name"]: m for m in yaml.safe_load(sg.publisher.get_metric_view(VIEW))["measures"]}
    assert live["net_revenue"]["expr"] == "SUM(AMT - COALESCE(RFND_AMT, 0))"
    assert job_drift(sg).drifted == 0


def test_glossary_lists_kpis_and_imported_terms(sg) -> None:
    n = import_glossary(
        sg,
        "term,definition,synonyms\nFrozen member,A member whose plan is paused,freeze;paused\n",
        actor="admin",
    )
    assert n == 1
    rows = sg.store.select(GLOSSARY_VIEW, order_by="term")
    kinds = {(r["term"], r["kind"]) for r in rows}
    assert {("Gross revenue", "kpi"), ("Net revenue", "kpi"), ("Frozen member", "glossary")} <= kinds
