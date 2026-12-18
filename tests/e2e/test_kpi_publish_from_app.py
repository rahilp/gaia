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
        assert "metric_view_schema" in pub["blocked"] and "Settings" in pub["blocked"]
    finally:
        kg.cfg = kg.cfg.model_copy(
            update={"semantics": sem.model_copy(update={"metric_view_schema": "gaia_demo.metrics"})}
        )
