"""A value added up in a table of its own first, and that table joined to the others: Gaia recommends it, so it has to
work from the first button to the join, whatever the new table calls its key."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gaia.domain import Actor, load_config
from gaia.domain.mapping import load_target_model
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items, leftout
from gaia.services.mapping import origins
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
SLIP, LINE, SHOP, BIN = (f"gaia_demo.till.{t}" for t in ("slip", "slip_line", "shop", "bin"))
UNITS = "gaia_demo.curated.units_by_slip"
READS = {
    "slip_no": (SLIP, "SLIP_NO"),
    "paid": (SLIP, "AMT"),
    "shop_name": (SHOP, "SHOP_NAME"),
    "units": (LINE, "QTY"),
    "pieces": (LINE, "QTY"),
    "receipt": (LINE, "SLIP_NO"),
    "bin_label": (BIN, "LABEL"),
}
HEAD = "  - {name: slip_no, type: string, required: true, business_key: true}\n"
FIRST = f"target: slips\nwrite_mode: table\ncolumns:\n{HEAD}  - {{name: units, type: bigint}}\n"
SUMMED = """target: units_by_slip
write_mode: table
columns:
  - {name: receipt, type: string, required: true, business_key: true}
  - {name: units, type: bigint, description: Units added up over the lines}
"""
WHOLE = f"target: slip_units\nwrite_mode: table\ncolumns:\n{HEAD}  - {{name: shop_name, type: string}}\n  - {{name: units, type: bigint}}\n"
DATA = {
    "slip": [{"SLIP_NO": f"R{i:03}", "SHOP_ID": f"S{i % 4}", "AMT": float(i)} for i in range(30)],
    "slip_line": [
        {
            "SLIP_NO": f"R{i // 2:03}",
            "LINE_NO": i % 2 + 1,
            "QTY": i % 5 + 1,
            "LOAD_TS": datetime(2026, 1, 1) + timedelta(minutes=i),
        }
        for i in range(60)
    ],
    "shop": [{"SHOP_ID": f"S{i}", "SHOP_NAME": f"Shop {i}"} for i in range(4)],
    "bin": [{"STAND": f"S{i}" if i < 3 else f"Z{i}", "LABEL": f"Bin {i}"} for i in range(12)],
}


def _answer(ctx):
    short = {s["asset"]: s["alias"] for s in ctx["sources"]}
    out = []
    for c in ctx["columns"]:
        asset, col = READS[c["name"]]
        if c["name"] == "units" and UNITS in short:
            asset, col = UNITS, "units"
        found = asset in short
        out.append(
            {
                "target_column": c["name"],
                "source_refs": [f"{asset}.{col}"] if found else [],
                "transform_type": "direct" if found else "unmapped",
                "transform_expr": f"{short[asset]}.{col}" if found else None,
                "rationale": "The names agree.",
                "confidence": 0.9 if found else 0.2,
                "question_for_owner": None,
            }
        )
    return {"target_entity": ctx["target_entity"], "mappings": out}


@pytest.fixture(scope="module")
def till(tmp_path_factory):
    import conftest

    data = tmp_path_factory.mktemp("till_data")
    (data / "till").mkdir()
    for name, rows in DATA.items():
        pq.write_table(pa.Table.from_pylist(rows), data / "till" / f"{name}.parquet")
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include = ["gaia_demo.till.*"]
    g = build_local(cfg, data)
    g = dataclasses.replace(
        g, llm_backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": _answer})
    )
    job_setup(g, "core")
    _read(g)
    job_setup(g, "mapping")
    return g


def _read(g):
    job_discover(g)
    job_profile(g)
    job_infer(g)


def _live(g, table, pid):
    rows = g.store.select(table, {"project_id": pid, "is_current": True})
    return [r for r in rows if r["status"] in (*items.WAITING, "approved", "published")]


def _build(g, m, name):
    pid = load_project(g, name).project_id
    for t in ("map_join", "mapping", "map_branch", "map_aggregation"):
        for r in _live(g, items.ITEM_TYPES[t].table, pid):
            if r["status"] in items.WAITING:
                leftout.agreeing(m.approve, t, r[items.ITEM_TYPES[t].id_col])
    assert not job_codegen(g).errors
    leftout.agreeing(m.approve, "map_artifact", artifact_id(load_project(g, name)))


def test_the_advice_to_add_up_first_has_a_button_that_drafts_the_table(till):
    g = till
    p = create_project(g, "slips", FIRST, [SLIP, LINE], "eng")
    assert not propose(g, ["slips"]).errors
    m = AppModel(g, ADMIN)
    (units,) = [r for r in _live(g, "gaia_mappings", p.project_id) if r["target_column"] == "units"]
    assert "Gaia recommends adding QTY up in a table made from slip_line first" in units["question_for_owner"]
    made = m.add_up_first(units["mapping_id"])
    new = load_project(g, made["name"])
    assert new.sources == [LINE] and new.model.target == "units_by_slip_no"
    # its key keeps the name it has, so the table joins where slip_line did
    assert [(c.name, c.business_key) for c in new.model.columns] == [("slip_no", True), ("units", False)]
    assert m.add_up_first(units["mapping_id"])["project_id"] == made["project_id"]  # opened, not written over


def test_the_table_that_adds_up_leaves_out_what_was_left_out_here(till):
    """Lines a person had left out of the join were in the total, and a rejected join could give its key."""
    from gaia.services.mapping import filters, summed
    from gaia.services.mapping.joins import current_joins

    g = till
    p = create_project(g, "slips again", FIRST.replace("units", "pieces"), [SLIP, LINE], "eng")
    propose(g, ["slips again"])
    (j,) = [x for x in current_joins(g, p) if x["right_asset"] == LINE]
    own = {"join_filter_sql": "slip_line.QTY > 1", "fix_json": "{}"}
    g.store.update("gaia_map_joins", own, {"join_id": j["join_id"]})
    f = filters.add_filter(g, p, LINE, "LINE_NO < 9", "No extra lines", "eng")
    g.store.update("gaia_map_filters", {"status": "approved"}, {"filter_id": f["filter_id"]})
    (row,) = [r for r in _live(g, "gaia_mappings", p.project_id) if r["target_column"] == "pieces"]
    advice = items.dumps({"add_up_first": {"table": LINE, "column": "QTY"}})
    g.store.update("gaia_mappings", {"validation_json": advice}, {"mapping_id": row["mapping_id"]})
    made = AppModel(g, ADMIN).add_up_first(row["mapping_id"])
    drafts = _live(g, "gaia_map_filters", made["project_id"])
    assert {r["filter_sql"] for r in drafts} >= {"slip_line.QTY > 1", "slip_line.LINE_NO < 9"}
    assert made["filters"] == 2 and all(r["status"] in items.WAITING for r in drafts)
    g.store.update("gaia_map_joins", {"status": "rejected"}, {"join_id": j["join_id"]})
    with pytest.raises(ValueError, match="which column"):
        summed.described(g, p, {**row, "validation_json": advice})


def test_a_built_table_joins_by_what_its_key_was_made_from(till):
    g = till
    m = AppModel(g, ADMIN)
    create_project(g, "units_by_slip", SUMMED, [LINE], "eng")
    assert not propose(g, ["units_by_slip"]).errors
    _build(g, m, "units_by_slip")
    _read(g)
    assert load_target_model(SUMMED).business_keys[0].name == "receipt"
    assert origins.made_from(g, UNITS)["receipt"] == [(LINE, "SLIP_NO")]
    (link,) = origins.links(g, [SLIP, SHOP, UNITS])
    assert (link.left, link.right, link.pairs) == (UNITS, SLIP, [("receipt", "SLIP_NO")])

    p = create_project(g, "slip_units", WHOLE, [SLIP, SHOP, UNITS], "eng")
    assert not propose(g, ["slip_units"]).errors
    joins = {j["right_asset"]: j for j in _live(g, "gaia_map_joins", p.project_id)}
    assert set(joins) == {SHOP, UNITS} and {j["left_asset"] for j in joins.values()} == {SLIP}
    assert joins[UNITS]["condition_sql"] == "slip.SLIP_NO = units_by_slip.receipt"
    assert "receipt of units_by_slip was made from slip_line.SLIP_NO" in joins[UNITS]["evidence_json"]
    assert m.tables_without_join(p.project_id) == (SLIP, [])


def test_a_table_nothing_links_to_is_named_and_can_be_joined_by_hand(till):
    g = till
    m = AppModel(g, ADMIN)
    text = WHOLE.replace("slip_units", "slip_bins").replace("units, type: bigint", "bin_label, type: string")
    p = create_project(g, "slip_bins", text, [SLIP, SHOP, BIN], "eng")
    assert not propose(g, ["slip_bins"]).errors
    (before,) = _live(g, "gaia_map_joins", p.project_id)
    assert m.tables_without_join(p.project_id) == (SLIP, [BIN])
    with pytest.raises(ValueError, match="finds a match"):
        m.add_join(p.project_id, SLIP, BIN, [("SLIP_NO", "STAND")])
    with pytest.raises(ValueError, match="no column NOPE"):
        m.add_join(p.project_id, SLIP, BIN, [("NOPE", "STAND")])
    with pytest.raises(ValueError, match="joined already"):
        m.add_join(p.project_id, SLIP, SHOP, [("SHOP_ID", "SHOP_ID")])
    row = m.add_join(p.project_id, SHOP, BIN, [("SHOP_ID", "STAND")])
    assert row["status"] in items.WAITING and row["expected_match_rate"] == 0.75
    assert row["proposed_by"] == f"user:{ADMIN.name}" and m.tables_without_join(p.project_id)[1] == []
    assert not propose(g, ["slip_bins"]).errors  # drafting again keeps it, and fills the column from it
    joins = {j["join_id"]: j for j in _live(g, "gaia_map_joins", p.project_id)}
    assert set(joins) == {before["join_id"], row["join_id"]}
    (label,) = [r for r in _live(g, "gaia_mappings", p.project_id) if r["target_column"] == "bin_label"]
    assert label["transform_expr"] == "bin.LABEL" and '"error"' not in str(label["validation_json"])


def test_another_source_never_takes_a_join_back_without_a_word(till):
    g = till
    p = create_project(g, "slip_moves", WHOLE, [SLIP, SHOP], "eng")
    assert not propose(g, ["slip_moves"]).errors
    (was,) = _live(g, "gaia_map_joins", p.project_id)
    # a table nothing links to, with a column that looks like the key
    create_project(g, "slip_moves", WHOLE.replace("slip_no", "label"), [BIN, SLIP, SHOP], "eng")
    READS["label"] = (BIN, "LABEL")
    assert not propose(g, ["slip_moves"]).errors
    (now,) = _live(g, "gaia_map_joins", p.project_id)
    assert now["join_id"] == was["join_id"]
    main, alone = AppModel(g, ADMIN).tables_without_join(p.project_id)
    assert alone == ([BIN] if main == SLIP else [SLIP, SHOP])


def test_a_formula_that_does_not_run_cannot_be_approved(till):
    g = till
    p = create_project(
        g, "slips_again", FIRST.replace("target: slips", "target: slips_two"), [SLIP, LINE], "eng"
    )
    assert not propose(g, ["slips_again"]).errors
    m = AppModel(g, ADMIN)
    (key,) = [r for r in _live(g, "gaia_mappings", p.project_id) if r["target_column"] == "slip_no"]
    bad = {"compiled": False, "error": "it went wrong"}

    def store(sql):
        row = items.get_current(g.store, "mapping", key["mapping_id"])
        new = {"transform_expr": sql, "validation_json": items.dumps(bad)}
        items.set_fields(g.store, "mapping", row, new, actor="t", action="t")

    store("slip.NOT_THERE")
    with pytest.raises(ValueError, match="slip_no on your data again and it doesn't run"):
        m.approve("mapping", key["mapping_id"])
    assert items.get_current(g.store, "mapping", key["mapping_id"])["status"] in items.WAITING
    store("slip.SLIP_NO")  # what was missing is there now: approved, and its page doesn't say it fails
    m.approve("mapping", key["mapping_id"])
    row = items.get_current(g.store, "mapping", key["mapping_id"])
    assert row["status"] == "approved" and '"compiled": true' in row["validation_json"]
    assert "it went wrong" not in row["validation_json"]
