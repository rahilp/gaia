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


def test_a_condition_on_a_list_is_drafted_and_one_that_fails_stops_no_other(pk, monkeypatch):
    from gaia.services.mapping import filters

    say = "purpose: Count addresses that are not on the closed list. Use only BIL addresses.\n"
    p = create_project(pk, "listed", TARGET + say, [ADDR], "eng")
    c = {"confidence": 0.8, "reason": "x", "asset_id": ADDR}
    both = [
        {**c, "words": "Count addresses that are not on the closed list", "filter_sql": "STATE <> 'NY'"},
        {**c, "words": "Use only BIL addresses", "filter_sql": "ADDR_TYPE = 'BIL'"},
    ]
    g = _with(pk, lambda _c: {"conditions": both})
    add = filters.add_filter

    def fails(g_, p_, aid, sql, *a, **kw):
        if "NY" in sql:
            raise ValueError("That filter doesn't work: read failed.")
        return add(g_, p_, aid, sql, *a, **kw)

    def drafted() -> list[str]:
        rows = pk.store.select("gaia_map_filters", {"project_id": p.project_id, "is_current": True})
        return [k for k in ("NY", "BIL") if any(k in r["filter_sql"] for r in rows)]

    with monkeypatch.context() as mp:
        mp.setattr(filters, "add_filter", fails)
        assert not propose(g, ["listed"]).errors
    assert drafted() == ["BIL"]
    left = AppModel(g, ADMIN).open_conditions(p.project_id)
    assert [x["words"] for x in left] == [both[0]["words"]] and "couldn't measure" in left[0]["why"]
    propose(g, ["listed"])
    assert drafted() == ["NY", "BIL"] and AppModel(g, ADMIN).open_conditions(p.project_id) == []


def test_words_that_can_keep_rows_or_choose_them_stay_open(pk):
    say = "purpose: Count orders whose address is not in the address list.\n"
    p = create_project(pk, "either", TARGET + say, [ADDR], "eng")
    c = {"words": "Count orders whose address is not in the address list", "confidence": 0.8, "reason": "x"}
    g = _with(pk, lambda _c: {"conditions": [{**c, "asset_id": ADDR, "filter_sql": "CITY IS NULL"}]})
    for answers in (g, _with(pk, lambda _c: {"conditions": []})):  # until a person answers it
        propose(answers, ["either"])
        assert [x["why"] for x in AppModel(g, ADMIN).open_conditions(p.project_id)] == [conditions.EITHER]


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


TXN, LINES, LOC = "gaia_demo.pos.txn_hdr", "gaia_demo.pos.txn_dtl", "gaia_demo.erp.loc"


def _from(pk, monkeypatch, main: str, columns: dict[str, tuple[str, str]]):
    """Gaia with a plan that starts from ``main`` and a model that copies each column from the place given."""

    def answer(ctx):
        short = {s["asset"]: s["alias"] for s in ctx["sources"]}
        return {
            "target_entity": ctx["target_entity"],
            "mappings": [
                {
                    "target_column": c["name"],
                    "source_refs": [".".join(columns[c["name"]])],
                    "transform_type": "direct",
                    "transform_expr": f"{short[columns[c['name']][0]]}.{columns[c['name']][1]}",
                    "rationale": "It holds it.",
                    "confidence": 0.94,
                    "question_for_owner": None,
                }
                for c in ctx["columns"]
            ],
        }

    monkeypatch.setattr(proposing, "driving_source", lambda *_a, **_k: main)
    said = {**DEFAULT_RESPONDERS, **pk.llm_backend.responders, "mappings": answer}
    return dataclasses.replace(pk, llm_backend=FakeBackend(responders=said))


def test_a_looked_up_value_goes_by_the_same_order_as_the_other_columns(pk, monkeypatch):
    """The home region went by the store that opened last, and the payment type by the member's newest order."""
    text = """target: member_latest
description: One row for each member.
columns:
  - {name: member_id, type: string, required: true, business_key: true}
  - {name: payment_type, type: string}
  - {name: home_region, type: string}
  - {name: location_name, type: string}
"""
    places = {
        "member_id": (TXN, "MBR_ID"),
        "payment_type": (TXN, "PMT_TYP"),
        "home_region": (LOC, "REGION"),
        "location_name": (LOC, "LOC_NM"),
    }
    g = _from(pk, monkeypatch, TXN, places)
    p = create_project(g, "latest", text, [TXN, LOC], "eng")
    assert not propose(g, ["latest"]).errors
    maps = _maps(g, p.project_id)
    order = {n: maps[n]["transform_expr"].split(", STRUCT", 1)[1] for n in places if n != "member_id"}
    assert len(set(order.values())) == 1 and "txn_hdr." in order["home_region"], order
    assert "loc." not in order["home_region"]
    asked = maps["home_region"]["question_for_owner"]
    assert "the one of the txn_hdr row with the newest" in asked


def test_a_quantity_behind_a_one_row_join_says_what_it_leaves_uncounted(pk, monkeypatch):
    text = """target: order_facts
description: One row for each order.
columns:
  - {name: order_id, type: string, required: true, business_key: true}
  - {name: qty, type: bigint, description: Quantity sold}
"""
    g = _from(pk, monkeypatch, TXN, {"order_id": (TXN, "TXN_ID"), "qty": (LINES, "QTY")})
    p = create_project(g, "order facts", text, [TXN, LINES], "eng")
    assert not propose(g, ["order facts"]).errors
    join = g.store.select("gaia_map_joins", {"project_id": p.project_id, "is_current": True})[0]
    assert not join["fan_out"] and json.loads(join["fix_json"])["applied"]
    r = _maps(g, p.project_id)["qty"]
    n = g.engine.sql("SELECT COUNT(*) AS n, COUNT(DISTINCT TXN_ID) AS d FROM `pos`.`txn_dtl`")[0]
    assert f"{int(n['n']) - int(n['d']):,} of {int(n['n']):,} txn_dtl rows aren't counted in qty" in str(
        r["question_for_owner"]
    )
    assert not approvable_together("mapping", r, 0.9) and r["status"] in items.WAITING


def _built(pk, name: str) -> int:
    plan = build_plan(pk, load_project(pk, name))
    assert not isinstance(plan, list), plan
    return int(pk.engine.sql(f"SELECT COUNT(*) AS n FROM ({plan.select_sql}) t")[0]["n"])


def _two_tables(pk, monkeypatch, name: str, purpose: str = ""):
    monkeypatch.setattr(proposing, "driving_source", lambda *_a, **_k: HDR)
    # without the count of a customer's addresses: a filter on those would say which ones count
    text = "".join(x for x in TARGET.splitlines(True) if "address_count" not in x)
    p = create_project(pk, name, text + MORE + purpose, [HDR, ADDR], "eng")
    stats = propose(pk, [name])
    assert not stats.errors, stats.errors
    return p


def test_a_condition_of_the_purpose_leaves_rows_out_through_a_join_too(pk, monkeypatch):
    """ "Active members only" was approved, and every order stayed with blanks."""
    from gaia.services import leftout
    from gaia.services.mapping import filters

    c = {"words": "Use only NY customers", "confidence": 0.8, "reason": "STATE says it.", "asset_id": ADDR}
    g = _with(pk, lambda _c: {"conditions": [{**c, "filter_sql": "STATE = 'NY'", "description": "only NY"}]})
    p = _two_tables(g, monkeypatch, "through", "purpose: Use only NY customers.\n")
    row = next(
        r
        for r in g.store.select("gaia_map_filters", {"project_id": p.project_id, "is_current": True})
        if "NY" in r["filter_sql"]
    )
    assert filters.leaves_rows(row) and int(row["rows_total"]) == 800, row["evidence_json"]
    m = AppModel(g, ADMIN)
    assert (
        m.waiting(["map_filter"])
        and next(r for r in m.waiting(["map_filter"]) if r["item_id"] == row["filter_id"])["only_blanks"]
        is None
    )
    _approve_all(g, p.project_id)
    before = _built(g, "through")
    with pytest.raises(leftout.LookFirst) as said:
        m.approve("map_filter", row["filter_id"])
    out = int(row["rows_removed"])
    assert 0 < out < 800 and [x.total for x in said.value.parts] == [out]
    assert "Rows of cust_hdr" in said.value.parts[0].why and not said.value.parts[0].blanks
    with said.value.agreed():
        m.approve("map_filter", row["filter_id"])
    assert _built(g, "through") == before - out


def test_a_filter_that_only_blanks_joined_values_says_so_and_never_changes_by_itself(pk, monkeypatch):
    from gaia.services import leftout
    from gaia.services.mapping import filters
    from gaia.ui import asks, leaving, screens

    p = _two_tables(pk, monkeypatch, "blanks")
    old = filters.add_filter(pk, load_project(pk, "blanks"), ADDR, "STATE = 'NY'", "Only NY", "eng")
    _approve_all(pk, p.project_id)
    m = AppModel(pk, ADMIN)
    shown = next(r for r in m.waiting(["map_filter"]) if r["item_id"] == old["filter_id"])
    assert shown["only_blanks"] == "cust_hdr"
    assert "It leaves no row of cust_hdr out" in str(asks.ask_for("map_filter", shown))
    card = str(screens._card_parts(shown))
    assert "Every row of cust_hdr stays" in card and "Leaves out" not in card
    before = _built(pk, "blanks")
    with pytest.raises(leftout.LookFirst) as said:
        m.approve("map_filter", old["filter_id"])
    assert said.value.parts[0].blanks == "cust_hdr"
    assert "stays in the new table" in leaving.blank_words("cust_hdr")
    with said.value.agreed():
        m.approve("map_filter", old["filter_id"])
    assert _built(pk, "blanks") == before
    row = items.get_current(pk.store, "map_filter", old["filter_id"])
    assert filters.take_rows(
        pk, load_project(pk, "blanks"), row
    )  # the purpose asks for it: a new one, to approve
    assert not filters.take_rows(pk, load_project(pk, "blanks"), row)  # once
    assert _built(pk, "blanks") == before
    new = [
        r
        for r in pk.store.select("gaia_map_filters", {"project_id": p.project_id, "is_current": True})
        if r["filter_id"] != old["filter_id"] and "NY" in r["filter_sql"]
    ]
    assert len(new) == 1 and new[0]["status"] in items.WAITING and filters.leaves_rows(new[0])
    assert leftout.signature("map_filter", "x", new[0]) != leftout.signature("map_filter", "x", row)


def test_a_filter_for_half_a_sentence_leaves_the_other_half_open(pk):
    c = {"words": "Use only BIL addresses, with their sales since 2025", "confidence": 0.8, "reason": "x"}
    c |= {"asset_id": ADDR, "filter_sql": "ADDR_TYPE = 'BIL'", "description": "only BIL"}
    g = _with(pk, lambda _c: {"conditions": [c]})
    say = "purpose: Use only BIL addresses, with their sales since 2025.\n"
    p = create_project(g, "halves", TARGET + say, [ADDR], "eng")
    propose(g, ["halves"])
    m = AppModel(g, ADMIN)
    assert [x["words"] for x in m.open_conditions(p.project_id)] == ["with their sales since 2025"]
    m.settle_condition(p.project_id, "Use only BIL addresses", "filter")
    assert [x["words"] for x in m.open_conditions(p.project_id)] == ["with their sales since 2025"]


def test_a_key_from_a_joined_table_is_read_where_it_is_grouped_by(pk, monkeypatch):
    """The key came from the customers and the rows from their addresses. Grouping by a table that wasn't read stopped
    the whole proposal, and no column was mapped."""
    of_hdr = {"company_code": (HDR, "COMPANY_CODE"), "customer_number": (ADDR, "CUST_NO")}
    places = {**of_hdr, "billing_city": (ADDR, "CITY"), "billing_state": (ADDR, "STATE")}
    text = "".join(x for x in TARGET.splitlines(True) if "address_count" not in x)
    g = _from(pk, monkeypatch, ADDR, places)
    p = create_project(g, "key elsewhere", text, [ADDR, HDR], "eng")
    stats = propose(g, ["key elsewhere"])
    assert not stats.errors, stats.errors
    maps = _maps(g, p.project_id)
    assert maps["company_code"]["transform_expr"].startswith("cust_hdr.")
    assert "'BIL'" in maps["billing_city"]["transform_expr"]
    assert "several different values" in maps["billing_city"]["question_for_owner"]


@pytest.mark.parametrize("fails", ["_of_table", "_other_kind", "_settle"])
def test_a_failed_look_at_the_data_is_a_question_on_its_columns(pk, monkeypatch, fails):
    from gaia.services.mapping import picks

    def down(*_a, **_k):
        raise RuntimeError("[UNRESOLVED_COLUMN] no such column 'secret value'")

    monkeypatch.setattr(picks, fails, down)
    p = create_project(pk, f"half {fails}", TARGET, [ADDR], "eng")
    stats = propose(pk, [f"half {fails}"])
    maps = _maps(pk, p.project_id)
    assert set(maps) == {c.name for c in load_project(pk, f"half {fails}").model.columns}, stats.errors
    assert "secret value" not in str(maps)
    if fails != "_other_kind":  # that one only looks at approved rows of another kind
        r = maps["billing_state"]
        assert r["status"] in items.WAITING and r["transform_expr"] and r["confidence"] <= 0.4
        assert "reading the data failed" in r["question_for_owner"]
    assert not maps["customer_number"]["question_for_owner"]


def test_one_part_that_fails_stops_no_other_part(pk, monkeypatch):
    def down(*_a, **_k):
        raise RuntimeError("the warehouse is gone")

    monkeypatch.setattr("gaia.services.mapping.filters.propose_filters", down)
    monkeypatch.setattr(conditions, "follow_up", down)
    monkeypatch.setattr(proposing, "counted_beside", down)
    p = create_project(pk, "parts", TARGET, [ADDR], "eng")
    stats = propose(pk, ["parts"])
    maps = _maps(pk, p.project_id)
    assert len(maps) == 5 and "reading the data failed" in maps["address_count"]["question_for_owner"]
    assert any("filters were not proposed: the warehouse is gone" in e for e in stats.errors)
    assert any("conditions in the purpose were not checked" in e for e in stats.errors)
    assert pk.store.select("gaia_map_aggregations", {"project_id": p.project_id, "is_current": True})


def _ran(g, pid: str, errors: list[str]) -> None:
    """A propose run somebody asked for in the app, as its job records it."""
    from gaia.domain.enums import ActorType

    asked = {"actor": "eng", "actor_type": ActorType.USER, "entity_type": "map_project", "entity_id": pid}
    items.audit(g.store, **asked, action="propose_requested", after={"run_id": "77"})
    row = {"run_id": f"run-{pid}", "job": "gaia-map-propose", "module": "mapping", "status": "succeeded"}
    row |= {
        "started_at": items.now(),
        "ended_at": items.now(),
        "stats_json": items.dumps({"errors": errors}),
    }
    g.store.insert("gaia_runs", [row])


def test_a_run_that_matched_nothing_says_why(pk):
    p = create_project(pk, "no luck", TARGET, [ADDR], "eng")
    _ran(pk, p.project_id, ["another table: it is somewhere else", "no luck: the warehouse is gone"])
    m = AppModel(pk, ADMIN)
    assert m.propose_status(p.project_id)["problems"] == ["the warehouse is gone"]
    step = next(s for s in m.steps("mapping", p.project_id) if s.key == "propose")
    assert not step.done and step.status == "Couldn't finish"


def test_a_key_that_is_not_one_is_said_before_it_is_saved(pk):
    m = AppModel(pk, ADMIN)
    # several addresses of one customer: no other column of the key makes them one row
    p = create_project(pk, "wrong key", TARGET + MORE, [HDR, ADDR], "eng")
    propose(pk, ["wrong key"])
    said = m.key_shares(p.project_id, ("customer_number",))
    assert said.startswith("1,268 rows of cust_addr share 500 values of customer_number.")
    # the same number for customers of two companies: Gaia names the missing part
    keys = TARGET.split("  - {name: billing_city")[0]
    p = create_project(pk, "wrong key of customers", keys + MORE, [HDR], "eng")
    propose(pk, ["wrong key of customers"])
    assert m.key_shares(p.project_id, ("company_code", "customer_number")) == ""
    said = m.key_shares(p.project_id, ("customer_number",))
    assert "doesn't tell the rows apart" in said and "company_code identifies a row too" in said


LINE_TARGET = """target: order_units
description: One row for each order.
columns:
  - {name: order_id, type: string, required: true, business_key: true}
  - {name: total_units, type: bigint}
"""


def _order_units(pk, monkeypatch, name: str):
    """A table with one row for each order, made from its lines, whose model found nothing for the units."""
    g = _from(pk, monkeypatch, LINES, {"order_id": (LINES, "TXN_ID"), "total_units": (LINES, "QTY")})
    base = g.llm_backend.responders["mappings"]

    def answer(ctx):
        out = base(ctx)
        for x in out["mappings"]:
            if x["target_column"] == "total_units":
                x |= {"source_refs": [], "transform_type": "unmapped", "transform_expr": None}
        return out

    g = dataclasses.replace(
        g, llm_backend=FakeBackend(responders={**g.llm_backend.responders, "mappings": answer})
    )
    p = create_project(g, name, LINE_TARGET, [LINES], "eng")
    stats = propose(g, [name])
    assert not stats.errors, stats.errors
    return g, p


def test_a_quantity_mapped_by_hand_is_added_up_for_a_group(pk, monkeypatch):
    from gaia.services.mapping.regroup import NotGrouped

    g, p = _order_units(pk, monkeypatch, "units by hand")
    m = AppModel(g, ADMIN)
    mid = _maps(g, p.project_id)["total_units"]["mapping_id"]
    with pytest.raises(NotGrouped) as x:
        m.approve("mapping", mid, edits={"transform_expr": "txn_dtl.QTY"})
    assert [c.sql for c in x.value.fix.changes] == ["SUM(txn_dtl.QTY)"]


def test_approving_the_grouping_asks_about_a_mapping_it_has_no_place_for(pk, monkeypatch):
    from gaia.services.mapping.regroup import NotGrouped

    g, p = _order_units(pk, monkeypatch, "units before")
    mid = _maps(g, p.project_id)["total_units"]["mapping_id"]
    ReviewService(g.store).approve(
        "mapping", mid, ADMIN, edits={"transform_expr": "txn_dtl.QTY", "transform_type": "derive"}
    )
    m = AppModel(g, ADMIN)
    agg = g.store.select("gaia_map_aggregations", {"project_id": p.project_id, "is_current": True})[0]
    with pytest.raises(NotGrouped) as x:
        m.approve("map_aggregation", agg["aggregation_id"])
    with x.value.agreed():
        out = m.approve("map_aggregation", agg["aggregation_id"])
    assert out["status"] == "approved" and "SUM(txn_dtl.QTY)" in out["aggregates_json"]


def test_the_text_of_a_column_follows_its_new_source_or_goes_to_review(pk):
    from gaia.domain.assets import AssetRef
    from gaia.services.mapping import texts
    from gaia.services.mapping.writer import flow_back_meanings

    text = """target: customer_regions
description: One row for each customer and company code.
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: customer_number, type: string, required: true, business_key: true}
  - {name: region, type: string, description: Sales region of the customer}
"""
    p = create_project(pk, "texts", text, [HDR], "eng")
    assert not propose(pk, ["texts"]).errors
    _approve_all(pk, p.project_id)
    m = AppModel(pk, ADMIN)
    mid = _maps(pk, p.project_id)["region"]["mapping_id"]
    m.change_item("mapping", mid, {"transform_expr": "cust_hdr.STATUS_CD"}, "The status is meant")
    assert "written for its old source" in m.after_note
    project, target = load_project(pk, "texts"), AssetRef.parse("gaia_demo.erp2.customer_regions")
    assert texts.moved(pk, project)["region"].now is None

    def comment() -> str | None:
        plan = build_plan(pk, project)
        assert not isinstance(plan, list), plan
        return next(d for n, _, d in plan.columns if n == "region")

    assert not comment()
    rows = {r["column_name"]: r for r in flow_back_meanings(pk, p.project_id, target, "eng")}
    assert rows["region"]["status"] == "proposed" and rows["region"]["reviewer"] is None
    assert "Does it still fit?" in rows["region"]["question_for_owner"]
    assert rows["company_code"]["status"] == "approved"
    assert not flow_back_meanings(pk, p.project_id, target, "eng")  # asked once
    status = pk.store.select(
        "gaia_column_meanings", {"asset_id": HDR, "column_name": "STATUS_CD", "is_current": True}
    )[0]
    was = {k: status[k] for k in ("status", "description")}
    key = {"asset_id": HDR, "column_name": "STATUS_CD", "version": status["version"]}
    pk.store.update(
        "gaia_column_meanings", {"status": "approved", "description": "Whether the customer is active"}, key
    )
    try:
        assert comment() == "Whether the customer is active"
        (row,) = flow_back_meanings(pk, p.project_id, target, "eng")
        assert row["description"] == "Whether the customer is active" and row["status"] == "approved"
        assert m.texts_to_check(p.project_id)
        new = text.replace("Sales region of the customer", "The status of the customer")
        create_project(pk, "texts", new, [HDR], "eng")
        project = load_project(pk, "texts")
        assert not texts.moved(pk, project) and comment() == "The status of the customer"
    finally:
        pk.store.update("gaia_column_meanings", was, key)
