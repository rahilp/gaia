"""Which value of several is taken, and which rows a filter leaves out, on small tables where the right answer is
known."""

from __future__ import annotations

import dataclasses
import datetime as dt
import random
from types import SimpleNamespace

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_profile, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items, leftout
from gaia.services.mapping import affected, filters, picks
from gaia.services.mapping.codegen import build_plan
from gaia.services.mapping.export import document
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.review import ReviewService
from gaia.ui import screens
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ASSIGN, ADDR = "gaia_demo.hr.assign", "gaia_demo.erp.addr"
ORDERS, CUST = "gaia_demo.ops.orders", "gaia_demo.ops.cust"
READS = {
    "driver_id": "DRIVER_ID",
    "state_name": "STATE_NAME",
    "end_date": "END_DATE",
    "customer_no": "CUST_NO",
    "billing_city": "CITY",
    "zip": "ZIP",
    "flag_id": "FLAG_ID",
    "region": "REGION",
    "order_id": "ORDER_ID",
    "city": "CITY",
}
KEY = "  - {name: %s, type: string, required: true, business_key: true}\n"


def _text(target: str, key: str, *columns: tuple[str, str]) -> str:
    more = "".join(f"  - {{name: {n}, type: {t}}}\n" for n, t in columns)
    return f"target: {target}\ndescription: One row for each {key}.\ncolumns:\n{KEY % key}{more}"


@pytest.fixture(scope="module")
def small(tmp_path_factory):
    import pyarrow as pa
    import pyarrow.parquet as pq

    import conftest

    data = tmp_path_factory.mktemp("values_data")

    def table(schema: str, name: str, rows: list[dict]) -> None:
        (data / schema).mkdir(exist_ok=True)
        pq.write_table(pa.Table.from_pylist(rows), data / schema / f"{name}.parquet")

    old, new = dt.date(2024, 1, 1), dt.date(2025, 1, 1)
    table(
        "hr",
        "assign",
        [
            r
            for i in range(200)
            for r in (
                {"ASSIGN_ID": f"A{i}1", "DRIVER_ID": f"D{i}", "STATE_NAME": "left", "START_DATE": old}
                | {"END_DATE": dt.date(2024, 6, 1)},
                {"ASSIGN_ID": f"A{i}2", "DRIVER_ID": f"D{i}", "STATE_NAME": "driving", "START_DATE": new}
                | {"END_DATE": None if i < 150 else dt.date(2025, 6, 1)},
            )
        ],
    )
    kinds = ("BIL", "SHP", "PRI")
    table(
        "erp",
        "addr",
        [
            {
                "ADDR_ID": f"{i}{k}",
                "CUST_NO": f"C{i}",
                "ADDR_TYPE": k,
                "CITY": f"{k}city{i}",
                "ZIP": f"{k}{i}",
            }
            for i in range(200)
            for k in kinds
        ],
    )
    table("ops", "orders", [{"ORDER_ID": f"O{i}", "CUST_NO": f"C{i % 250}"} for i in range(1000)])
    table(
        "ops",
        "cust",
        [{"CUST_NO": f"C{i}", "KIND": "TEST" if i < 5 else "REAL", "CITY": f"city{i}"} for i in range(200)],
    )
    table(
        "ops",
        "flagged",
        [
            {"FLAG_ID": f"F{i}", "IS_TEST": "N" if i % 20 else "Y", "REGION": "EAST" if i % 3 else "WEST"}
            for i in range(400)
        ],
    )
    draw = random.Random(1)
    trips = [
        {"TRIP_ID": f"T{i}", "CUST_NO": f"C{i % 30}", "AMT": round(draw.uniform(1, 900), 2)}
        for i in range(30000)
    ]
    table("ops", "trips", trips)
    draw.shuffle(trips)
    table("ops", "bills", [{"TRIP_ID": x["TRIP_ID"]} for x in trips])
    table("ops", "bills_short", [{"TRIP_ID": x["TRIP_ID"]} for x in trips if x["TRIP_ID"] != "T7"])
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include = ["gaia_demo.*"]
    g = build_local(cfg, data)

    def answer(ctx):
        alias = {s["asset"]: s["alias"] for s in ctx["sources"]}

        def at(name: str) -> str:
            return CUST if name == "city" else ctx["driving_source"]

        return {
            "target_entity": ctx["target_entity"],
            "mappings": [
                {
                    "target_column": c["name"],
                    "source_refs": [f"{at(c['name'])}.{READS[c['name']]}"],
                    "transform_type": "direct",
                    "transform_expr": f"{alias[at(c['name'])]}.{READS[c['name']]}",
                    "rationale": "It holds it.",
                    "confidence": 0.94,
                    "question_for_owner": None,
                }
                for c in ctx["columns"]
            ],
        }

    g = dataclasses.replace(g, llm_backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": answer}))
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_setup(g, "mapping")
    return g


def _maps(g, pid: str) -> dict[str, dict]:
    rows = g.store.select("gaia_mappings", {"project_id": pid, "is_current": True})
    return {r["target_column"]: r for r in rows if r["status"] != "superseded"}


def _approve(g, pid: str, *types: str) -> None:
    for t in types or ("map_join", "mapping", "map_branch", "map_aggregation"):
        for r in g.store.select(items.ITEM_TYPES[t].table, {"project_id": pid, "is_current": True}):
            if r["status"] in items.WAITING:
                ReviewService(g.store).approve(t, r[items.ITEM_TYPES[t].id_col], ADMIN)


def _rows(g, name: str) -> list[dict]:
    plan = build_plan(g, load_project(g, name))
    assert not isinstance(plan, list), plan
    return g.engine.sql(plan.select_sql)


def test_a_blank_in_the_newest_row_is_not_filled_from_an_older_row(small):
    """Every driver was "driving", with the end date of the assignment before."""
    text = _text("driver_now", "driver_id", ("state_name", "string"), ("end_date", "date"))
    p = create_project(small, "drivers", text, [ASSIGN], "eng")
    assert not propose(small, ["drivers"]).errors
    r = _maps(small, p.project_id)["end_date"]
    assert r["transform_expr"].startswith("MAX_BY(assign.END_DATE, STRUCT(assign.START_DATE")
    said = r["question_for_owner"]
    assert "or a value in one row and a blank in another" in said and "leaves 150 rows empty" in said
    _approve(small, p.project_id)
    got = {(x["state_name"], str(x["end_date"])) for x in _rows(small, "drivers")}
    assert got == {("driving", "None"), ("driving", "2025-06-01")}


def test_an_open_column_keeps_to_the_row_of_an_approved_one(small):
    """After billing_city was approved, the zip came from the main address and the city from the billing one."""
    p = create_project(
        small,
        "custs",
        _text("cust_place", "customer_no", ("billing_city", "string"), ("zip", "string")),
        [ADDR],
        "eng",
    )
    assert not propose(small, ["custs"]).errors
    first = _maps(small, p.project_id)
    assert "'BIL'" in first["zip"]["transform_expr"]
    ReviewService(small.store).approve("mapping", first["billing_city"]["mapping_id"], ADMIN)
    assert not propose(small, ["custs"]).errors
    r = _maps(small, p.project_id)["zip"]
    assert r["transform_expr"] == first["zip"]["transform_expr"] and r["status"] in items.WAITING
    _approve(small, p.project_id)
    rows = _rows(small, "custs")
    assert len(rows) == 200
    assert all(x["billing_city"].replace("city", "") == x["zip"] for x in rows)


def test_an_open_column_keeps_to_the_newest_row_of_an_approved_one(small):
    """A person chose the oldest row for the state: the end date beside it is the one of that row."""
    text = _text("driver_first", "driver_id", ("state_name", "string"), ("end_date", "date"))
    p = create_project(small, "firsts", text, [ASSIGN], "eng")
    assert not propose(small, ["firsts"]).errors
    r = _maps(small, p.project_id)["state_name"]
    oldest = "MAX_BY(assign.STATE_NAME, -DATEDIFF(assign.START_DATE, DATE'2000-01-01'))"
    ReviewService(small.store).approve("mapping", r["mapping_id"], ADMIN, edits={"transform_expr": oldest})
    assert not propose(small, ["firsts"]).errors
    r = _maps(small, p.project_id)["end_date"]
    assert (
        "DATEDIFF" in r["transform_expr"] and "the row that state_name comes from" in r["question_for_owner"]
    )
    _approve(small, p.project_id)
    assert {(x["state_name"], str(x["end_date"])) for x in _rows(small, "firsts")} == {("left", "2024-06-01")}


FLAGGED = "gaia_demo.ops.flagged"


def _filters(g, pid: str) -> dict[str, tuple]:
    rows = g.store.select("gaia_map_filters", {"project_id": pid, "is_current": True})
    return {r["filter_id"]: (r["filter_sql"], r["proposed_by"], r["status"]) for r in rows}


def test_a_draft_never_takes_the_place_of_another_filter(small):
    """Gaia numbered its drafts from 1 in each run, and the filter a person had typed was gone."""
    p = create_project(small, "flags", _text("flags", "flag_id", ("region", "string")), [FLAGGED], "eng")
    project = load_project(small, "flags")
    typed = filters.add_filter(small, project, FLAGGED, "REGION = 'EAST'", "Only the east", "eng", rows=True)
    assert typed["filter_id"].endswith(":filter1")
    assert not propose(small, ["flags"]).errors
    now = _filters(small, p.project_id)
    assert now[typed["filter_id"]] == ("flagged.REGION = 'EAST'", "user:eng", "proposed")
    test = [i for i, (sql, *_) in now.items() if "IS_TEST" in sql]
    assert test == [f"{typed['filter_id'][:-1]}2"]
    assert not propose(small, ["flags"]).errors  # the same draft again keeps its id
    assert _filters(small, p.project_id) == now
    ReviewService(small.store).reject("map_filter", test[0], ADMIN, reason="They count.")
    assert not propose(small, ["flags"]).errors
    assert set(_filters(small, p.project_id)) == set(now)
    # every id is one filter: no version of another one stands under it
    rows = small.store.select("gaia_map_filters", {"project_id": p.project_id})
    assert len({(r["filter_id"], r["filter_sql"]) for r in rows}) == len(now)


TRIPS, BILLS, SHORT = "gaia_demo.ops.trips", "gaia_demo.ops.bills", "gaia_demo.ops.bills_short"


def test_a_total_with_other_last_digits_is_the_same_total(small):
    """After another join Spark adds the rows up in another order, and nearly every total "got another value"."""
    text = _text("totals", "customer_no", ("zip", "string"))
    create_project(small, "totals", text, [TRIPS, BILLS, SHORT], "eng")
    p = load_project(small, "totals")

    def after(right: str) -> affected.Plan:
        name = right.rsplit(".", 1)[1]
        j = {"left_asset": TRIPS, "right_asset": right, "join_type": "inner", "status": "approved"}
        j |= {"condition_sql": f"trips.TRIP_ID = {name}.TRIP_ID", "keys_json": '[["TRIP_ID","TRIP_ID"]]'}
        return affected.Plan(TRIPS, [{**j, "fix_json": "{}", "fan_out": False}], ["trips.CUST_NO"])

    before = affected.Plan(TRIPS, [], ["trips.CUST_NO"])
    conf = small.engine.spark.conf
    was = conf.get("spark.sql.autoBroadcastJoinThreshold")
    conf.set("spark.sql.autoBroadcastJoinThreshold", "-1")
    try:
        apart = small.engine.sql(
            "SELECT COUNT(*) AS n FROM (SELECT CUST_NO, SUM(AMT) AS s FROM ops.trips GROUP BY 1) a JOIN "
            "(SELECT t.CUST_NO, SUM(t.AMT) AS s FROM ops.trips t JOIN ops.bills b ON t.TRIP_ID = b.TRIP_ID "
            "GROUP BY 1) b ON a.CUST_NO = b.CUST_NO WHERE a.s <> b.s"
        )[0]["n"]
        assert int(apart) > 0  # the last digits do differ here
        for sql in ("SUM(trips.AMT)", "AVG(trips.AMT)", "COUNT(*)"):
            assert affected.compare(small, p, before, after(BILLS), sql) == (0, 30), sql
            assert affected.compare(small, p, before, after(SHORT), sql) == (1, 30), sql  # one row less
        # one cent in a total of a hundred million is another total, and so is one more in a large count
        for one, other, differ in (
            ("SUM(trips.AMT) + 1e8", "SUM(trips.AMT) + 1e8 + 0.01", 30),
            ("COUNT(*) + 900000000000000000", "COUNT(*) + 900000000000000001", 30),
        ):
            assert affected.compare(small, p, before, before, one, other)[0] == differ, one
    finally:
        conf.set("spark.sql.autoBroadcastJoinThreshold", was)


def _orders(g, name: str):
    create_project(g, name, _text("orders_of", "order_id", ("city", "string")), [ORDERS, CUST], "eng")
    p = load_project(g, name)
    assert not propose(g, [name]).errors
    return p


def _left(g, name: str) -> int:
    return len(_rows(g, name))


def test_a_filter_that_takes_something_out_keeps_the_rows_without_a_match(small):
    """ "Leave out orders of test customers" left out 200 orders without a customer too, and nothing said so."""
    p = _orders(small, "no match")
    _approve(small, p.project_id)
    assert _left(small, "no match") == 1000
    row = filters.add_filter(
        small, p, CUST, "KIND <> 'TEST'", "Leave out orders of test customers", "eng", rows=True
    )
    assert (int(row["rows_removed"]), int(row["rows_total"])) == (20, 1000)
    assert row["filter_sql"] == "cust.CUST_NO IS NULL OR (cust.KIND <> 'TEST')"
    said = "200 orders rows have no match in cust, so they stay in the new table"
    assert filters.no_match(row) == (said, True)
    m = AppModel(small, ADMIN)
    card = str(
        screens._card_parts(next(r for r in m.waiting(["map_filter"]) if r["item_id"] == row["filter_id"]))
    )
    assert "Leaves out 20 of 1,000 orders rows" in card and said in card

    out = m.set_no_match(row["filter_id"], False)  # a person wants them gone
    assert (out["filter_id"], int(out["version"])) == (row["filter_id"], int(row["version"]) + 1)
    assert int(out["rows_removed"]) == 220 and filters.no_match(out)[1] is False
    assert leftout.signature("map_filter", "x", out) != leftout.signature("map_filter", "x", row)
    back = m.set_no_match(row["filter_id"], True)
    assert back["filter_sql"] == row["filter_sql"] and int(back["rows_removed"]) == 20
    with pytest.raises(leftout.LookFirst) as look:
        m.approve("map_filter", row["filter_id"])
    assert [x.total for x in look.value.parts] == [20]
    with look.value.agreed():
        m.approve("map_filter", row["filter_id"])
    assert _left(small, "no match") == 980
    with pytest.raises(ValueError, match="waiting for review"):  # approved: it never changes by itself
        m.set_no_match(row["filter_id"], False)
    assert not propose(small, ["no match"]).errors
    kept = items.get_current(small.store, "map_filter", row["filter_id"])
    assert kept["status"] == "approved" and kept["filter_sql"] == row["filter_sql"]


def test_a_filter_that_keeps_only_some_leaves_the_rows_without_a_match_out(small):
    p = _orders(small, "only some")
    _approve(small, p.project_id)
    row = filters.add_filter(
        small, p, CUST, "COALESCE(KIND, 'REAL') = 'REAL'", "Only real customers", "eng", rows=True
    )
    assert int(row["rows_removed"]) == 220
    assert filters.no_match(row) == (
        "200 orders rows have no match in cust, and this filter leaves them out too",
        False,
    )
    m = AppModel(small, ADMIN)
    with pytest.raises(leftout.LookFirst) as look:
        m.approve("map_filter", row["filter_id"])
    assert [x.total for x in look.value.parts] == [220]
    with look.value.agreed():
        m.approve("map_filter", row["filter_id"])
    assert _left(small, "only some") == 780
    said = {x["Why"]: x["What it does"] for x in document(small, "only some")["Filters"]}[
        "Only real customers"
    ]
    assert said.startswith("Leaves the rows out; 200 orders rows have no match in cust")


def test_only_the_rows_with_nothing_there_keeps_those_without_a_match(small):
    """ "Only orders without a customer kind" left out every order without a customer."""
    p = _orders(small, "nothing there")
    _approve(small, p.project_id)
    row = filters.add_filter(
        small, p, CUST, "KIND IS NULL", "Only orders with no known customer kind", "eng", rows=True
    )
    assert int(row["rows_removed"]) == 800 and "IS NOT NULL" not in row["filter_sql"]
    assert filters.no_match(row) == (
        "200 orders rows have no match in cust, so they stay in the new table",
        True,
    )
    gone = AppModel(small, ADMIN).set_no_match(row["filter_id"], False)  # a person can still change it
    assert int(gone["rows_removed"]) == 1000 and filters.no_match(gone)[1] is False


def test_a_changed_filter_says_again_what_becomes_of_the_rows_without_a_match(small):
    p = _orders(small, "changed")
    _approve(small, p.project_id)
    row = filters.add_filter(small, p, CUST, "KIND <> 'TEST'", "Leave out test customers", "eng", rows=True)
    assert filters.no_match(row)[1] is True
    m = AppModel(small, ADMIN)
    edits = {"filter_sql": "KIND = 'REAL'"}
    leftout.agreeing(m.approve, "map_filter", row["filter_id"], edits=edits)
    now = items.get_current(small.store, "map_filter", row["filter_id"])
    assert int(now["rows_removed"]) == 220 and "stay in the new table" not in now["evidence_json"]
    assert filters.no_match(now)[1] is False


def test_a_waiting_filter_from_before_says_it_after_the_next_run_and_an_approved_one_stays(small):
    p = _orders(small, "from before")
    _approve(small, p.project_id)
    ids = []
    for words in ("Leave out test customers", "Leave out the test ones"):
        row = filters.add_filter(small, p, CUST, "KIND <> 'TEST'", words, "eng", rows=True)
        old = {"filter_sql": "cust.KIND <> 'TEST'", "rows_removed": 220}
        old["evidence_json"] = items.dumps(
            ["leaves out 220 of 1,000 orders rows (22.0%)", filters.LEAVES_ROWS]
        )
        small.store.update("gaia_map_filters", old, {"filter_id": row["filter_id"]})
        ids.append(row["filter_id"])
    done = {"status": "approved"}
    small.store.update("gaia_map_filters", done, {"filter_id": ids[0]})
    filters.tell_no_match(small, p)
    first, second = (items.get_current(small.store, "map_filter", i) for i in ids)
    assert first["filter_sql"] == "cust.KIND <> 'TEST'" and filters.no_match(first) is None
    assert second["filter_sql"].startswith("cust.CUST_NO IS NULL OR (") and filters.no_match(second)[1]
    filters.tell_no_match(small, p)  # once
    assert items.get_current(small.store, "map_filter", ids[1])["version"] == second["version"]


@pytest.mark.parametrize(
    ("words", "out"),
    [
        ("Leave out test customers", True),
        ("Active members only", False),
        ("Leave out customers that only browse", True),
        ("Only customers that are not closed", False),
        ("Leave out all but the active ones", False),
        ("Customers in the east", None),
    ],
)
def test_the_words_say_whether_a_filter_takes_out_or_keeps_only(words, out):
    assert filters.takes_out(words) is out


@pytest.mark.parametrize(
    ("sql", "out"),
    [
        ("a.KIND <> 'TEST'", True),
        ("NOT a.KIND IN ('TEST', 'OLD') AND (a.STATE <> 'NY')", True),
        ("a.KIND NOT LIKE 'T%'", True),
        ("a.KIND = 'REAL' AND a.STATE <> 'NY'", None),
        ("COALESCE(a.KIND, 'x') = 'REAL'", None),
    ],
)
def test_without_words_the_condition_says_it(sql, out):
    assert filters._names_what_goes(sql) is out


def test_only_code_columns_are_read_to_tell_rows_apart(small, monkeypatch):
    """Each text column cost a scan of the whole table, though its profile says it holds an id."""
    seen: list[str] = []
    real = small.engine.sql
    monkeypatch.setattr(small.engine, "sql", lambda q, *a, **k: (seen.append(q), real(q, *a, **k))[1])
    plain = SimpleNamespace(verdict=lambda *_a, **_k: SimpleNamespace(sensitive=False))
    monkeypatch.setattr(
        picks, "Sensitivity", lambda _g: plain
    )  # no meanings here, so all else looks personal
    text = _text("place_scans", "customer_no", ("billing_city", "string"))
    create_project(small, "scans", text, [ADDR], "eng")
    assert not propose(small, ["scans"]).errors
    scans = [q for q in seen if "MAX(d) AS d FROM" in q]
    assert len(scans) == 1 and "ADDR_TYPE" in scans[0]
