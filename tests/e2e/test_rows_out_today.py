"""Rows that are left out are counted on today's data. The source can hold other rows than when the code was written,
code from before Gaia kept its reasons has them too, and a filter a person changed leaves out other rows than before."""

from __future__ import annotations

import dataclasses
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items, leftout
from gaia.services.mapping import filters
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import release
from gaia.services.pipelines.draft import draft, pipeline_id
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
TICKET, SHOP = "gaia_demo.tix.ticket", "gaia_demo.tix.shop"
TARGET = """target: paid_tickets
write_mode: table
columns:
  - {name: ticket_no, type: string, required: true, business_key: true}
  - {name: shop_name, type: string}
  - {name: paid, type: "decimal(18,2)"}
"""
READS = {
    "ticket_no": (TICKET, "TICKET_NO"),
    "shop_name": (SHOP, "SHOP_NAME"),
    "paid": (TICKET, "AMT"),
}
PAID = "{0}.AMT + {0}.TAX"
SHOPS = [
    {"SHOP_ID": f"S{i}", "SHOP_NAME": f"Shop {i}", "AREA": a}
    for i, a in enumerate(["EAST", "EAST", "WEST", "NORTH"])
]
# 40 tickets, ten in each shop; every value is written with two digits
ROWS = [
    {
        "TICKET_NO": f"T{i:03}",
        "SHOP_ID": f"S{i % 4}",
        "KIND": "SALE" if i % 8 else "VOID",
        "AMT": 0.1 * i,
        "TAX": 0.2,
    }
    for i in range(40)
]
PID = pipeline_id("General")


def _put(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


def _answer(ctx):
    short = {s["asset"]: s["alias"] for s in ctx["sources"]}
    return {
        "target_entity": ctx["target_entity"],
        "mappings": [
            {
                "target_column": c["name"],
                "source_refs": [
                    ".".join(READS[c["name"]]),
                    *([f"{TICKET}.TAX"] if c["name"] == "paid" else []),
                ],
                "transform_type": "derive" if c["name"] == "paid" else "direct",
                "transform_expr": PAID.format(short[TICKET])
                if c["name"] == "paid"
                else f"{short[READS[c['name']][0]]}.{READS[c['name']][1]}",
                "rationale": "The names agree.",
                "confidence": 0.9,
                "question_for_owner": None,
            }
            for c in ctx["columns"]
        ],
    }


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    import conftest

    data = tmp_path_factory.mktemp("tix_data")
    _put(data / "tix" / "ticket.parquet", ROWS)
    _put(data / "tix" / "shop.parquet", SHOPS)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include = ["gaia_demo.tix.*"]
    cfg.pipelines.prod_schema = "gaia_demo.curated_prod_tix"
    g = build_local(cfg, data)
    g = dataclasses.replace(
        g, llm_backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": _answer})
    )
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("mapping", "pipelines"):
        job_setup(g, m)
    create_project(g, "paid_tickets", TARGET, [TICKET, SHOP], "eng")
    assert not propose(g, ["paid_tickets"]).errors
    return g, data


def _approve(m, kind, iid, **kw):
    return leftout.agreeing(m.approve, kind, iid, **kw)


def _filter(g, asset, sql, words):
    return filters.add_filter(g, load_project(g, "paid_tickets"), asset, sql, words, "eng", rows=True)


def _build(g, m):
    """The code from what is approved now, and the pipeline with it, both approved."""
    pid = load_project(g, "paid_tickets").project_id
    for t in ("map_join", "mapping", "map_branch", "map_aggregation"):
        it = items.ITEM_TYPES[t]
        for r in g.store.select(it.table, {"project_id": pid, "is_current": True}):
            if r["status"] in items.WAITING:
                _approve(m, t, r[it.id_col])
    assert not (job_codegen(g).errors)
    _approve(m, "map_artifact", artifact_id(load_project(g, "paid_tickets")))
    assert not draft(g, ["paid_tickets"]).refused
    d = m.pipeline(PID)
    for r in d["expectations"]:
        if r["status"] in items.WAITING:
            _approve(m, "pipeline_expectation", r["expectation_id"])
    for r in d["sources"]:
        if r["status"] in items.WAITING:
            _approve(m, "pipeline_source", r["source_id"])
    if m.pipeline(PID)["row"]["status"] in items.WAITING:
        _approve(m, "pipeline", PID)
    _approve(m, "pipeline_artifact", f"{PID}:code")


def _change(g, m, fid, sql):
    try:
        return m.change_item("map_filter", fid, {"filter_sql": sql})
    except leftout.LookFirst as x:
        with x.agreed():
            return m.change_item("map_filter", fid, {"filter_sql": sql})


def test_a_changed_filter_is_counted_again(shop):
    g, _ = shop
    m = AppModel(g, ADMIN)
    f = _filter(g, TICKET, "KIND <> 'VOID'", "No void tickets")
    assert (f["rows_total"], f["rows_removed"]) == (40, 5)
    with pytest.raises(ValueError, match="doesn't work"):
        _approve(m, "map_filter", f["filter_id"], edits={"filter_sql": "NOT_THERE = 1"})
    _approve(m, "map_filter", f["filter_id"], edits={"filter_sql": "KIND <> 'VOID' AND SHOP_ID <> 'S1'"})
    row = items.get_current(g.store, "map_filter", f["filter_id"])
    assert row["status"] == "approved" and (row["rows_total"], row["rows_removed"]) == (40, 15)
    said = json.loads(row["evidence_json"])
    assert [x for x in said if x.startswith("leaves out ")] == ["leaves out 15 of 40 ticket rows (37.5%)"]
    assert filters.leaves_rows(row) and "ticket.KIND" in row["filter_sql"]
    _change(g, m, f["filter_id"], "KIND <> 'VOID'")
    row = items.get_current(g.store, "map_filter", f["filter_id"])
    assert row["rows_removed"] == 5 and "leaves out 5 of 40" in row["evidence_json"]


def test_a_filter_on_a_joined_table_shows_the_column_it_decides_by(shop):
    g, _ = shop
    m = AppModel(g, ADMIN)
    pid = load_project(g, "paid_tickets").project_id
    for r in g.store.select("gaia_map_joins", {"project_id": pid, "is_current": True}):
        if r["status"] in items.WAITING:
            _approve(m, "map_join", r["join_id"])
    f = _filter(g, SHOP, "AREA <> 'WEST'", "Not the west")
    with pytest.raises(leftout.LookFirst) as look:
        m.approve("map_filter", f["filter_id"])
    (part,) = look.value.parts
    assert part.total == 10 and next(iter(part.rows[0])) == "shop.AREA" and "TICKET_NO" in part.rows[0]
    assert part.common == "All of them have WEST in shop.AREA."
    with look.value.agreed():
        m.approve("map_filter", f["filter_id"])


def test_a_release_shows_rows_that_came_after_the_code(shop):
    g, data = shop
    m = AppModel(g, ADMIN)
    _build(g, m)
    art = items.get_current(g.store, "map_artifact", artifact_id(load_project(g, "paid_tickets")))
    fit = json.loads(art["validation_report_json"])["checks"]["values_fit"]
    assert fit["ok"], fit  # 0.1 * 3 is stored as 0.30000000000000004 and loses nothing
    assert release.deploy_dev(g, PID, timeout_s=120).ok
    assert release.promote(g, PID, ADMIN).ok and release.run_now(g, PID, ADMIN, timeout_s=120).ok
    check = next(
        r["expectation_id"] for r in m.pipeline(PID)["expectations"] if "ticket_no" in r["expectation_id"]
    )
    assert [x.total for x in m.rows_left_out("pipeline_expectation", check)] == [0]
    assert [x.total for _, _, seen in m.rows_by_code(PID) for x in seen] == [0]

    _put(data / "tix" / "ticket.parquet", [*ROWS, {**ROWS[1], "TICKET_NO": None}, ROWS[1]])
    g.engine.refresh()
    for _ in range(2):  # the second time as code that was written before Gaia kept its reasons
        (seen,) = m.rows_left_out("pipeline_expectation", check)
        assert seen.total == 1 and seen.rows and seen.rows[0]["ticket_no"] is None
        ((_, _, by_code),) = m.rows_by_code(PID)
        assert [x.total for x in by_code] == [1] and "another row has the same ticket_no" in by_code[0].why
        report = json.loads(art["validation_report_json"])
        report.pop("left_out", None)
        items.set_fields(
            g.store,
            "map_artifact",
            art,
            {"validation_report_json": json.dumps(report)},
            actor="t",
            action="t",
        )
        art = items.get_current(g.store, "map_artifact", art["artifact_id"])


def test_a_second_release_shows_the_rows_that_leave_production(shop):
    g, data = shop
    _put(data / "tix" / "ticket.parquet", ROWS)
    g.engine.refresh()
    m = AppModel(g, ADMIN)
    assert [x.total for x in m.rows_gone(PID)] == [0]
    f = next(
        r for r in g.store.select("gaia_map_filters", {"is_current": True}) if "AREA" in str(r["filter_sql"])
    )
    _change(g, m, f["filter_id"], "AREA = 'EAST'")
    _build(g, m)
    (gone,) = m.rows_gone(PID)
    want = [r for r in ROWS if r["SHOP_ID"] == "S3" and r["KIND"] == "SALE"]
    assert gone.total == len(want) and "in production now and won't be" in gone.why
    assert {r["ticket_no"] for r in gone.rows} == {r["TICKET_NO"] for r in want}
    assert "Shop 3" in {r["shop_name"] for r in gone.rows} or gone.masked


def test_only_digits_someone_wrote_count_as_lost(shop):
    g, _ = shop
    from gaia.services.mapping.codegen import _other_digits

    def lost(value: str) -> bool:
        return bool(
            g.engine.sql(f"SELECT {_other_digits(value, f'CAST({value} AS DECIMAL(18,2))', 2)} AS x")[0]["x"]
        )

    kept = [
        "0.1D + 0.2D",
        "1000.1D - 1000D",
        "CAST(12.34 AS FLOAT)",
        "123456789.12D + 0.01D",
        "12.30",
        "'7.5'",
    ]
    assert [v for v in kept if lost(v)] == []
    cut = [
        "0.123D",
        "12.345D",
        "10D / 3",
        "CAST(12.345 AS FLOAT)",
        "123456789.123D",
        "1.0000000001",
        "'7.505'",
    ]
    assert [v for v in cut if not lost(v)] == []
