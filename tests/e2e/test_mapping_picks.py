"""A table with several rows for one row of the new table: which value is taken, and what an approved count still counts
after Gaia plans the table another way."""

from __future__ import annotations

import dataclasses
import json

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items
from gaia.services.mapping import conditions
from gaia.services.mapping import propose as proposing
from gaia.services.mapping.codegen import build_plan
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.review import ReviewService, approvable_together
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
HDR, ADDR = "gaia_demo.erp2.cust_hdr", "gaia_demo.erp2.cust_addr"
TARGET = """target: customer_places
description: One row for each customer and company code.
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: customer_number, type: string, required: true, business_key: true}
  - {name: billing_city, type: string, description: City of the billing address}
  - {name: billing_state, type: string}
  - {name: address_count, type: bigint, description: How many addresses the customer has}
"""
READS = {
    "company_code": "COMPANY_CODE",
    "customer_number": "CUST_NO",
    "billing_city": "CITY",
    "shipping_city": "CITY",
    "city": "CITY",
    "billing_state": "STATE",
}
OF_HDR = {"customer_name": "CUST_NAME", "region": "REGION", "email": "EMAIL", "status_code": "STATUS_CD"}
MORE = "".join(f"  - {{name: {c}, type: string}}\n" for c in OF_HDR)


@pytest.fixture(scope="module")
def pk(tmp_path_factory, demo_data):
    import shutil

    import conftest

    data = tmp_path_factory.mktemp("picks_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)

    def answer(ctx):
        """What the live model said: a plain copy of the address table's column, and very sure."""
        main = ctx["driving_source"]
        out = []
        for c in ctx["columns"]:
            col = READS.get(c["name"]) or OF_HDR.get(c["name"])
            asset = main if c["business_key"] else HDR if c["name"] in OF_HDR else ADDR
            short = next(s["alias"] for s in ctx["sources"] if s["asset"] == asset)
            out.append(
                {
                    "target_column": c["name"],
                    "source_refs": [f"{asset}.{col}"] if col else [],
                    "transform_type": "direct" if col else "unmapped",
                    "transform_expr": f"{short}.{col}" if col else None,
                    "rationale": "It is the city." if col else "No column holds it.",
                    "confidence": 0.94 if col else 0.3,
                    "question_for_owner": None,
                }
            )
        return {"target_entity": ctx["target_entity"], "mappings": out}

    g = dataclasses.replace(g, llm_backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": answer}))
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    return g


def _maps(g, pid: str) -> dict[str, dict]:
    rows = g.store.select("gaia_mappings", {"project_id": pid, "is_current": True})
    return {r["target_column"]: r for r in rows if r["status"] != "superseded"}


def _approve_all(g, pid: str) -> None:
    rs = ReviewService(g.store)
    for t in ("map_join", "mapping", "map_branch", "map_aggregation"):
        for r in g.store.select(items.ITEM_TYPES[t].table, {"project_id": pid, "is_current": True}):
            if r["status"] in items.WAITING:
                rs.approve(t, r[items.ITEM_TYPES[t].id_col], ADMIN)


def test_a_billing_city_comes_from_the_billing_address(pk):
    p = create_project(pk, "places", TARGET, [ADDR], "eng")
    stats = propose(pk, ["places"])
    assert not stats.errors, stats.errors
    maps = _maps(pk, p.project_id)
    for name, col in (("billing_city", "CITY"), ("billing_state", "STATE")):
        r = maps[name]
        assert r["transform_expr"] == f"MAX(CASE WHEN cust_addr.ADDR_TYPE = 'BIL' THEN cust_addr.{col} END)"
        assert "several different values" in r["question_for_owner"]
        assert "ADDR_TYPE is BIL" in r["question_for_owner"] and "stay empty" in r["question_for_owner"]
        assert not approvable_together("mapping", r, 0.0) and r["status"] in items.WAITING
    _approve_all(pk, p.project_id)
    plan = build_plan(pk, load_project(pk, "places"))
    assert not isinstance(plan, list), plan
    off = pk.engine.sql(
        f"SELECT SUM(CASE WHEN t.billing_city <=> b.CITY AND t.billing_state <=> b.STATE THEN 0 ELSE 1 END) AS off, "
        f"SUM(t.address_count) AS a FROM ({plan.select_sql}) t LEFT JOIN `erp2`.`cust_addr` b "
        "ON b.CUST_NO = t.customer_number AND b.COMPANY_CODE = t.company_code AND b.ADDR_TYPE = 'BIL'"
    )[0]
    every = pk.engine.sql("SELECT COUNT(*) AS n FROM `erp2`.`cust_addr`")[0]["n"]
    assert int(off["off"]) == 0 and int(off["a"]) == int(every)


def test_without_a_word_for_it_every_column_takes_the_same_row(pk):
    text = (
        TARGET.replace("billing_city", "city")
        .replace("of the billing address", "")
        .replace("  - {name: billing_state, type: string}\n", "")
    )
    p = create_project(pk, "any place", text, [ADDR], "eng")
    assert not propose(pk, ["any place"]).errors
    r = _maps(pk, p.project_id)["city"]
    assert (
        "ADDR_TYPE = 'PRI'" in r["transform_expr"] and r["confidence"] <= 0.65
    )  # the main one, as a question
    assert "Gaia recommends the row where ADDR_TYPE is PRI" in r["question_for_owner"]


def test_the_same_column_twice_is_not_the_same_row_twice(pk):
    text = TARGET.replace("billing_state, type", "shipping_city, type")
    p = create_project(pk, "one table two kinds", text, [ADDR], "eng")
    assert not propose(pk, ["one table two kinds"]).errors
    maps = _maps(pk, p.project_id)
    assert "'BIL'" in maps["billing_city"]["transform_expr"]
    assert "'BIL'" not in maps["shipping_city"]["transform_expr"]
    assert maps["shipping_city"]["question_for_owner"]


def test_an_approved_count_that_would_count_other_rows_is_asked_again(pk, monkeypatch):
    """The first plan started from the addresses, the second from the customers with only the billing address."""
    p = create_project(pk, "recount", TARGET, [ADDR], "eng")
    propose(pk, ["recount"])
    _approve_all(pk, p.project_id)
    first = _maps(pk, p.project_id)
    assert first["address_count"]["status"] == "approved"
    create_project(pk, "recount", TARGET + MORE, [HDR, ADDR], "eng")
    for name in ("company_code", "customer_number"):  # someone changed where the key comes from
        r = first[name]
        edit = {"status": "superseded"}
        pk.store.update("gaia_mappings", edit, {"mapping_id": r["mapping_id"], "version": r["version"]})
    monkeypatch.setattr(proposing, "driving_source", lambda *_a, **_k: HDR)
    stats = propose(pk, ["recount"])
    assert not stats.errors, stats.errors
    maps = _maps(pk, p.project_id)
    joins = pk.store.select("gaia_map_joins", {"project_id": p.project_id, "is_current": True})
    assert maps["company_code"]["transform_expr"].startswith("cust_hdr.")
    r = maps["address_count"]
    assert r["status"] in items.WAITING and "You approved address_count" in r["question_for_owner"]
    assert not approvable_together("mapping", r, 0.0)
    said = " ".join(str(j["row_impact_json"]) for j in joins)
    assert (
        "Changes what you approved: " in said
        and "address_count, which gets another value in 468 of 800" in said
    )


def test_a_change_from_a_new_filter_is_on_its_card(pk):
    from gaia.services.mapping.filters import add_filter

    p = create_project(pk, "fewer", TARGET, [ADDR], "eng")
    propose(pk, ["fewer"])
    _approve_all(pk, p.project_id)
    row = add_filter(pk, load_project(pk, "fewer"), ADDR, "ADDR_TYPE = 'PRI'", "Only main addresses", "eng")
    said = [x for x in json.loads(row["evidence_json"]) if x.startswith("Changes what you approved: ")]
    assert said and "address_count, which gets another value in 468 of 800 rows" in said[0]


def test_every_condition_of_the_purpose_is_a_filter_or_a_line(pk):
    """ "Leave out receipts paid any other way" gave no filter, and nothing said so."""
    say = "purpose: Where customers are. Use only BIL addresses. Leave out customers who paid late.\n"
    p = create_project(pk, "asked", TARGET + say, [ADDR], "eng")
    stats = propose(pk, ["asked"])
    assert not stats.errors, stats.errors
    rows = pk.store.select("gaia_map_filters", {"project_id": p.project_id, "is_current": True})
    mine = [r for r in rows if "BIL" in str(r["filter_sql"])]
    assert len(mine) == 1 and mine[0]["status"] in items.WAITING and int(mine[0]["rows_removed"]) == 800
    assert "The purpose says: Use only BIL addresses" in mine[0]["rationale"]
    assert not approvable_together("map_filter", mine[0], 0.9)
    m = AppModel(pk, ADMIN)
    left = m.open_conditions(p.project_id)
    assert [x["words"] for x in left] == ["Leave out customers who paid late"]
    assert left[0]["why"] == "Gaia found no column that marks these rows."
    m.settle_condition(p.project_id, left[0]["words"])
    assert m.open_conditions(p.project_id) == []
    propose(pk, ["asked"])  # what was answered isn't asked again, and the filter isn't drafted twice
    assert m.open_conditions(p.project_id) == []
    rows = pk.store.select("gaia_map_filters", {"project_id": p.project_id, "is_current": True})
    assert len([r for r in rows if "BIL" in str(r["filter_sql"])]) == 1


def test_a_condition_the_model_passes_over_is_still_said(pk):
    quiet = {
        **DEFAULT_RESPONDERS,
        **pk.llm_backend.responders,
        "purpose_conditions": lambda _c: {"conditions": []},
    }
    g = dataclasses.replace(pk, llm_backend=FakeBackend(responders=quiet))
    say = "purpose: Where customers are. Leave out anyone abroad.\n"
    p = create_project(g, "passed over", TARGET + say, [ADDR], "eng")
    propose(g, ["passed over"])
    assert [x["words"] for x in AppModel(g, ADMIN).open_conditions(p.project_id)] == [
        "Leave out anyone abroad"
    ]


def _with(pk, fn):
    said = {**DEFAULT_RESPONDERS, **pk.llm_backend.responders, "purpose_conditions": fn}
    return dataclasses.replace(pk, llm_backend=FakeBackend(responders=said))


def test_a_line_stays_until_a_person_answers_it_whatever_the_model_says_next(pk):
    say = "purpose: Where customers are. The count is for customers that pay on time.\n"
    p = create_project(pk, "stays", TARGET + say, [ADDR], "eng")
    c = {"words": "customers that pay on time", "confidence": 0.8, "reason": "No column says it."}

    def down(_c):
        raise RuntimeError("model down")

    def lines(answer) -> list[str]:
        g = _with(pk, answer)
        propose(g, ["stays"])
        return [x["words"] for x in AppModel(g, ADMIN).open_conditions(p.project_id)]

    assert lines(lambda _c: {"conditions": [c]}) == ["customers that pay on time"]
    assert lines(down) == ["customers that pay on time"]
    assert lines(lambda _c: {"conditions": []}) == ["customers that pay on time"]
    AppModel(pk, ADMIN).settle_condition(p.project_id, "customers that pay on time")
    longer = {**c, "words": "The count is for customers that pay on time"}
    assert lines(lambda _c: {"conditions": [longer]}) == []
    assert not conditions.same("receipts paid in EUR", "receipts paid in USD")


def test_a_condition_that_other_filters_cover_is_not_asked_again(pk):
    from gaia.services.mapping.filters import add_filter

    p = create_project(pk, "twin", TARGET + "purpose: Use only BIL addresses.\n", [ADDR], "eng")
    r = add_filter(pk, load_project(pk, "twin"), ADDR, "ADDR_TYPE IN ('BIL')", "Main ones", "eng")
    ReviewService(pk.store).approve("map_filter", r["filter_id"], ADMIN)
    c = {"words": "Use only BIL addresses", "confidence": 0.8, "reason": "x", "asset_id": ADDR}
    c |= {"filter_sql": "ADDR_TYPE = 'BIL'", "description": "only BIL"}
    g = _with(pk, lambda _c: {"conditions": [c]})
    propose(g, ["twin"])
    rows = pk.store.select("gaia_map_filters", {"project_id": p.project_id})
    assert [x["filter_sql"] for x in rows if "BIL" in x["filter_sql"] and x["is_current"]] == [
        r["filter_sql"]
    ]
    assert AppModel(g, ADMIN).open_conditions(p.project_id) == []


def test_generate_code_waits_for_this_table_and_not_for_another_run(pk, monkeypatch):
    p = create_project(pk, "steps", TARGET, [ADDR], "eng")
    propose(pk, ["steps"])
    m = AppModel(pk, ADMIN)
    other = [{"run_id": "9", "job": "gaia-map-codegen", "state": "running", "params": {"project": "another"}}]
    monkeypatch.setattr("gaia.services.job_state.active", lambda *_a, **_k: other)
    code = next(s for s in m.steps("mapping", p.project_id) if s.key == "code")
    assert "Not run yet" in str(code) and "Running" not in str(code)


def test_a_part_of_a_name_finds_the_one_table(pk):
    m = AppModel(pk, ADMIN)
    assert m.find_table("cust_addr") == ADDR and m.find_table(" main.new.table ") == "main.new.table"
    with pytest.raises(ValueError, match="tables have “gaia_demo” in their name"):
        m.find_table("gaia_demo")
    with pytest.raises(ValueError, match="knows no table with"):
        m.find_table("zzz_nothing")


def test_tables_gaia_built_are_marked_and_come_last(pk, monkeypatch):
    monkeypatch.setattr(AppModel, "built_by_gaia", lambda _s: {ADDR.lower()})
    got = AppModel(pk, ADMIN).mapping_source_options()
    assert got[-1]["asset_id"] == ADDR and [o["asset_id"] for o in got if o["built_by_gaia"]] == [ADDR]
