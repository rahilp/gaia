"""The one-page brief for a KPI with several versions (D-207), on tables of odd shapes rather than the demo's."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import time

import pytest

from gaia.domain import Actor, AssetRef, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_setup
from gaia.services import items
from gaia.services.access import PermissionDenied
from gaia.services.semantics import brief
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
NOBODY = Actor(name="new.person@crunchyfit.example")
T = "gaia_demo.pos.odd_shapes"


def month_back(n: int) -> dt.date:
    first = dt.date.today().replace(day=1)
    for _ in range(n):
        first = (first - dt.timedelta(days=1)).replace(day=1)
    return first


@pytest.fixture(scope="module")
def g(tmp_path_factory, demo_data):
    import conftest
    from gaia.adapters.local.engine import LocalSparkEngine

    data = tmp_path_factory.mktemp("kpi_brief")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_setup(g, "semantics")
    two, three = month_back(2), month_back(3)
    rows = [  # Lot No, Units Made, scrap, made on, shipped on, email, Kind
        ("a", 100, 10, three, two, "ana@x.example", "P"),
        ("b", 50, None, two, two, "bo@x.example", "P"),
        ("c", 30, 5, two, dt.date.today(), "cy@x.example", "Q"),
        ("d", 20, 0, dt.date(9999, 12, 31), None, "di@x.example", None),
        ("e", 0, 0, dt.date.today(), None, "ed@x.example", "P"),
    ]
    schema = (
        "`Lot No` string, `Units Made` int, scrap int, `made on` date, `shipped on` date, "
        "email string, Kind string"
    )
    g.engine.spark.createDataFrame(rows, schema).createOrReplaceTempView("odd_rows")
    yield g
    LocalSparkEngine(demo_data)


@pytest.fixture()
def odd(g, monkeypatch):
    """The odd table, as the app's engine and collector see it."""
    from gaia.domain.assets import ColumnSchema, TableSchema

    real_name, real_describe = g.engine.table_name, g.collector.describe
    cols = [(f.name, f.dataType.simpleString()) for f in g.engine.spark.table("odd_rows").schema.fields]
    schema = TableSchema(
        asset=AssetRef.parse(T),
        columns=[ColumnSchema(name=n, data_type=t, ordinal=i) for i, (n, t) in enumerate(cols)],
    )
    monkeypatch.setattr(
        g.engine, "table_name", lambda a: "odd_rows" if a.asset_id == T else real_name(a), raising=False
    )
    monkeypatch.setattr(
        g.collector, "describe", lambda a: schema if a.asset_id == T else real_describe(a), raising=False
    )
    return g


def v(vid: str, expression: str, *, uses: int = 5, date: str | None = None, filters=(), **more) -> dict:
    return {
        "variant_id": vid,
        "expression": expression,
        "filters": list(filters),
        "time_column": date,
        "usage_count": uses,
        "users": 2,
        "sql": expression,
        **more,
    }


def cand(g, *variants: dict, rec: str = "v1", name: str = "Output") -> dict:
    cid = f"{T}:{name.lower()}"
    row = {
        "candidate_id": cid,
        "kpi_name": name,
        "source_asset": T,
        "variants_json": json.dumps(list(variants)),
        "recommended_variant": rec,
        "status": "needs_owner",
        "assigned_role": "owner",
        "proposed_by": "ai:test",
        "proposed_at": items.now(),
    }
    current = items.get_current(g.store, "kpi_candidate", cid)
    return items.add_version(
        g.store, "kpi_candidate", current, row, actor="ai:test", actor_type="ai", action="propose"
    )


def test_a_date_choice_shows_in_the_month_and_not_in_the_total(odd) -> None:
    c = cand(
        odd,
        v("v1", "SUM(`Units Made`)", uses=9, date="made on"),
        v("v2", "SUM(`Units Made`)", uses=3, date="shipped on"),
    )
    n = brief.work_out(odd, c)
    assert n["why"] == {} and n["all"] == {"v1": 200, "v2": 200} and n["rows"] == 5
    # a date in 9999 and a running month are not the latest full month
    assert n["month"] == month_back(2).isoformat() and n["month_values"] == {"v1": 80, "v2": 150}
    b = brief.build(c, json.loads(c["variants_json"]), {}, n)
    assert [x["all"]["diff"] for x in b["versions"]] == [None, "Same"]
    assert b["versions"][1]["month"]["diff"] == "+70 (+87.5%)"
    assert any("same result today. They differ by month." in x for x in b["notes"])


def test_what_cant_be_worked_out_says_why_and_costs_only_itself(odd, monkeypatch) -> None:
    monkeypatch.setattr(brief, "MAX_VERSIONS", 8)
    c = cand(
        odd,
        v("v1", "SUM(`Units Made`)", uses=9),
        v("v2", "SUM(`Units Made`)", filters=["email = '<masked>'"]),
        v("v3", "SUM(`Units Made`)", filters=["plants.region = 'EU'"]),
        v("v4", "SUM(gone)"),
        v("v5", "SUM(CAST(`Lot No` AS DATE))"),
        v("v6", "SUM(scrap) / SUM(`Units Made`)"),
        v("v7", "MAX(`Lot No`)"),
        v("v8", "SUM(`Units Made`)", filters=["Kind = 'nothing has this'"]),
    )
    n = brief.work_out(odd, c)
    assert n["why"]["v2"] == brief.HIDDEN_CONDITION and n["why"]["v3"] == brief.OTHER_TABLE
    assert "gone" in n["why"]["v4"] and n["why"]["v5"].startswith("The calculation failed")
    assert set(n["all"]) == {"v1", "v6", "v7", "v8"} and n["all"]["v6"] == pytest.approx(0.075)
    assert n["month"] is None and "no month to compare" in n["month_note"]
    b = {x["id"]: x["all"] for x in brief.build(c, json.loads(c["variants_json"]), {}, n)["versions"]}
    assert b["v6"]["value"] == "0.075" and b["v7"]["diff"] == "Different"
    assert b["v8"] == {"value": "No result", "base": False, "diff": "Can't compare"}
    assert brief.cell(b["v2"]) == ("Not known", brief.HIDDEN_CONDITION)


def test_an_unreadable_table_gives_reasons_not_numbers(odd, monkeypatch) -> None:
    c = cand(odd, v("v1", "COUNT(*)"), v("v2", "COUNT(DISTINCT `Lot No`)"))

    def no(_):
        raise RuntimeError("PERMISSION_DENIED")

    monkeypatch.setattr(odd.collector, "describe", no)
    n = brief.work_out(odd, c)
    assert n["all"] == {} and set(n["why"].values()) == {brief.NO_TABLE}


def test_who_may_see_results(odd) -> None:
    c = cand(
        odd,
        v(
            "v1",
            "COUNT(*)",
            used_by=[{"kind": "person", "name": "ana@x", "uses": 5}],
            used_by_counts={"person": 1},
        ),
        v("v2", "COUNT(DISTINCT email)", used_by=[], used_by_counts={}),
    )
    cid = c["candidate_id"]
    eng, other = AppModel(odd, ENGINEER), AppModel(odd, NOBODY)
    numbers = eng.kpi_numbers(cid)
    b = eng.kpi_brief(cid, numbers)
    assert b["has_values"] and "ana@x" in b["versions"][0]["who"]
    assert b["versions"][1]["who"] == "Gaia couldn't see who."
    assert [x["all"]["value"] for x in b["versions"]] == [
        "5",
        "5",
    ]  # counting a private column shows none of it
    seen = odd.store.select("gaia_access_log", {"entity_id": cid, "purpose": "kpi_results"})
    assert len(seen) == 1 and seen[0]["actor"] == ENGINEER.name
    with pytest.raises(PermissionDenied):
        other.kpi_numbers(cid)
    b = other.kpi_brief(cid, numbers)  # someone else's numbers don't help either
    assert not b["has_values"] and "ana@x" not in json.dumps(b) and "1 person" in b["versions"][0]["who"]
    assert b"ana@x" not in other.download_kpi_brief(cid, numbers)
    page = eng.download_kpi_brief(cid, numbers, "today").decode()
    assert "Over all rows" not in page and "Result over all rows" in page and "ana@x" in page


def test_a_private_column_gives_percentages_only(odd) -> None:
    from gaia.services.masking_window import refresh

    assert refresh(odd).on
    c = cand(odd, v("v1", "COUNT(*)", uses=9), v("v2", "SUM(LENGTH(email))"), name="Letters")
    m = AppModel(odd, ENGINEER)
    n = m.kpi_numbers(c["candidate_id"])
    b = m.kpi_brief(c["candidate_id"], n)
    assert [x["all"]["value"] for x in b["versions"]] == [None, None]
    assert b["versions"][1]["all"]["diff"].endswith("%") and any("email" in x for x in b["notes"])
    # versions found again since: the old numbers are not shown for them
    cand(odd, v("v1", "COUNT(*)"), v("v2", "MIN(email)"), name="Letters")
    assert not m.kpi_brief(c["candidate_id"], n)["has_values"]


def test_a_long_tail_still_fits_a_page_and_is_counted(odd) -> None:
    many = [v(f"v{i}", f"SUM(scrap + {i})", uses=40 - i) for i in range(1, 21)]
    c = cand(odd, *many, rec="v20")
    b = brief.build(c, many, {}, brief.work_out(odd, c))
    ids = [x["id"] for x in b["versions"]]
    assert len(ids) == brief.MAX_VERSIONS and "v20" in ids
    assert any(x.startswith("14 less used versions are left out") for x in b["notes"])


def _screen() -> None:
    from gaia.ui.screens import render

    render("KPI library")


def test_the_page_compares_the_versions(tmp_path_factory, demo_data, monkeypatch) -> None:
    """The real page on a state file: work the results out, and see them."""
    from streamlit.testing.v1 import AppTest

    import conftest
    from gaia.jobs.core import job_discover
    from gaia.jobs.semantics import job_discover as kpi_discover
    from gaia.ui import screens

    data = tmp_path_factory.mktemp("kpi_brief_app")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data, data / "state.db")
    job_setup(g, "core")
    job_discover(g)
    job_setup(g, "semantics")
    kpi_discover(g)
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(data / "state.db"))
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")
    screens._gaia.clear()
    try:
        at = AppTest.from_function(_screen, default_timeout=100)
        at.session_state["act_as"] = "data-engineers@crunchyfit.example"
        at.session_state["step_semantics"] = "choose"
        at.run()
        assert not at.exception, at.exception
        go = next(b for b in at.button if b.label == "Work out the results")
        go.click().run()
        for _ in range(30):
            if any("Over all rows" in x.value for x in at.markdown):
                break
            time.sleep(1)
            at.run()
        assert not at.exception, at.exception
        assert any("Over all rows" in x.value and "Version 1" in x.value for x in at.markdown)
    finally:
        screens._gaia.clear()
