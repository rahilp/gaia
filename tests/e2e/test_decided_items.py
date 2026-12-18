"""After a decision (D-075): approved items can be changed or retired, rejected or retired ones reopened."""

from __future__ import annotations

import shutil

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef
from gaia.domain.config import load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items
from gaia.services.publish import comment_text
from gaia.services.review import PermissionDenied
from gaia.ui.model import AppModel

VIEWER = Actor(name="viewer@crunchyfit.example")


@pytest.fixture(scope="module")
def g(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("decided_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


@pytest.fixture(scope="module")
def admin(g):
    return AppModel(g, Actor(name=g.admin_principal()))


def _meaning(admin: AppModel) -> dict:
    r = next(
        r for r in admin.review.queue() if r["item_type"] == "column_meaning" and r["status"] == "proposed"
    )
    return admin.approve("column_meaning", r["item_id"])


def test_an_approved_meaning_can_be_changed_and_republished(g, admin) -> None:
    row = _meaning(admin)
    assert items.get_current(g.store, "column_meaning", row["meaning_id"])["status"] == "published"
    new = admin.change_item("column_meaning", row["meaning_id"], {"business_name": "Changed Name"}, "clearer")
    assert int(new["version"]) == int(row["version"]) + 1
    cur = items.get_current(g.store, "column_meaning", row["meaning_id"])
    assert cur["status"] == "published" and cur["business_name"] == "Changed Name"
    live = g.publisher.get_column_comment(AssetRef.parse(cur["asset_id"]), cur["column_name"])
    assert live == comment_text(g.cfg.publish.comment_template, cur)
    with pytest.raises(ValueError, match="Nothing changed"):
        admin.change_item("column_meaning", row["meaning_id"], {"business_name": "Changed Name"})
    with pytest.raises(ValueError, match="can't be changed"):
        admin.change_item("column_meaning", row["meaning_id"], {"asset_id": "x"})


def test_retiring_clears_the_catalog_comment_and_reopen_brings_it_back(g, admin) -> None:
    row = _meaning(admin)
    asset = AssetRef.parse(row["asset_id"])
    assert g.publisher.get_column_comment(asset, row["column_name"])
    with pytest.raises(ValueError, match="why"):
        admin.retire_item("column_meaning", row["meaning_id"], " ")
    retired = admin.retire_item("column_meaning", row["meaning_id"], "not used any more")
    assert retired["status"] == "retired"
    assert not g.publisher.get_column_comment(asset, row["column_name"])
    back = admin.reopen_item("column_meaning", row["meaning_id"], "needed after all")
    assert back["status"] in ("proposed", "needs_owner")
    assert any(r["item_id"] == row["meaning_id"] for r in admin.review.queue())


def test_a_rejected_item_can_be_reopened_and_only_decided_items_change(g, admin) -> None:
    r = next(
        r for r in admin.review.queue() if r["item_type"] == "column_meaning" and r["status"] == "proposed"
    )
    with pytest.raises(ValueError, match="Only approved or published"):
        admin.change_item("column_meaning", r["item_id"], {"business_name": "x"})
    admin.reject("column_meaning", r["item_id"], "wrong")
    with pytest.raises(PermissionDenied):
        AppModel(g, VIEWER).reopen_item("column_meaning", r["item_id"])
    assert admin.reopen_item("column_meaning", r["item_id"])["status"] in ("proposed", "needs_owner")


def test_a_retired_kpi_leaves_its_metric_view(tmp_path, demo_data) -> None:
    import conftest
    from gaia.jobs.semantics import job_discover as kpi_discover

    data = tmp_path / "d"
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    kpi_discover(g)
    fin = AppModel(g, Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"]))
    cand = next(
        c for c in fin.review.queue() if c["item_type"] == "kpi_candidate" and "pos" in str(c["asset"])
    )
    fin.approve("kpi_candidate", cand["item_id"])
    kpi = next(
        k for k in g.store.select("gaia_kpis", {"is_current": True}) if k["source_asset"] == cand["asset"]
    )
    from gaia.services.semantics.metricview import live_measures, measure_name, view_ref

    view = view_ref(g, str(kpi["source_asset"]))
    assert measure_name(str(kpi["name"])) in (live_measures(g, view) or {})
    fin.retire_item("kpi", kpi["kpi_id"], "replaced by a better KPI")
    assert measure_name(str(kpi["name"])) not in (live_measures(g, view) or {})
    LocalSparkEngine = __import__(
        "gaia.adapters.local.engine", fromlist=["LocalSparkEngine"]
    ).LocalSparkEngine
    LocalSparkEngine(demo_data)


def test_glossary_terms_can_be_added_imported_and_removed(tmp_path, demo_data) -> None:
    import conftest

    data = tmp_path / "d"
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_setup(g, "semantics")
    admin = AppModel(g, Actor(name=g.admin_principal()))
    assert "Glossary" in admin.screens()
    admin.save_term(
        "Active Member", "A member with a visit in the last 30 days", "active;engaged", "Priya Shah"
    )
    n = admin.import_glossary("term,definition\nChurn,Members who cancel in a month\n,missing term\n")
    assert n == 1
    terms = {r["term"]: r for r in admin.glossary()}
    assert terms["Active Member"]["kind"] == "glossary" and "Churn" in terms
    with pytest.raises(ValueError, match="needs 'term' and 'definition'"):
        admin.import_glossary("name,meaning\nx,y\n")
    with pytest.raises(ValueError, match="name and a definition"):
        admin.save_term("x", " ")
    with pytest.raises(PermissionError):
        AppModel(g, VIEWER).save_term("x", "y")
    admin.delete_term("Churn")
    assert "Churn" not in {r["term"] for r in admin.glossary()}
