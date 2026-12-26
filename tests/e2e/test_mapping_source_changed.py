"""Where a column comes from is picked, kept as a plain copy, and what was said about the old source goes with it. A
formula shows what it changed. A source column with the target's own name is found. An archived project asks nothing."""

from __future__ import annotations

import json
import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items
from gaia.services.mapping.codegen import CodegenStats, generate_project
from gaia.services.mapping.grain import aggregation_id, branch_id, recount
from gaia.services.mapping.project import create_project, load_project, set_project_status
from gaia.services.mapping.propose import propose
from gaia.services.mapping.reads import with_source
from gaia.ui.build import _compared
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
TXN = "gaia_demo.pos.txn_hdr"
TICKETS = """target: tickets
columns:
  - {name: ticket, type: string, required: true, business_key: true}
  - {name: amt, type: "decimal(14,2)"}
  - {name: loc_no, type: int}
"""


@pytest.fixture(scope="module")
def m(tmp_path_factory, demo_data) -> AppModel:
    import conftest

    data = tmp_path_factory.mktemp("source_changed")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    create_project(g, "tickets", TICKETS, [TXN], "eng")
    assert not propose(g, ["tickets"]).errors
    return AppModel(g, ADMIN)


def _mapping(m: AppModel, column: str) -> dict:
    pid = load_project(m.g, "tickets").project_id
    rows = m.g.store.select("gaia_mappings", {"project_id": pid, "is_current": True})
    return next(r for r in rows if r["target_column"] == column)


def _wrong_key(m: AppModel) -> None:
    """As if Gaia had drafted the key from the member's number, and counted by it."""
    row = _mapping(m, "ticket")
    items.set_fields(
        m.g.store,
        "mapping",
        row,
        {
            "source_refs_json": json.dumps([f"{TXN}.MBR_ID"]),
            "transform_type": "direct",
            "transform_expr": "txn_hdr.MBR_ID",
            "confidence": 0.53,
            "rationale": "Member ID is the best match.",
            "question_for_owner": f"ticket: {TXN}.MBR_ID or {TXN}.TXN_ID?",
            "evidence_json": '["source meaning: Member ID (identifier)"]',
        },
        actor="test",
        action="test",
    )
    recount(m.g, load_project(m.g, "tickets"))


def test_a_source_column_with_the_same_name_is_taken(m: AppModel) -> None:
    for column, source in (("amt", "txn_hdr.AMT"), ("loc_no", "txn_hdr.LOC_NO")):
        row = _mapping(m, column)
        assert (row["transform_expr"], row["transform_type"]) == (source, "direct"), row


def test_the_question_offers_the_other_column_and_the_old_words_go(m: AppModel) -> None:
    _wrong_key(m)
    p = load_project(m.g, "tickets")
    agg = items.get_current(m.g.store, "map_aggregation", aggregation_id(p))
    assert agg is not None and "group the rows by MBR_ID" in agg["rationale"]
    row = _mapping(m, "ticket")
    got = m.source_choices(row)
    assert got["recommends"] == "txn_hdr.MBR_ID"
    assert got["others"] == [{"column": "txn_hdr.TXN_ID", "sql": "txn_hdr.TXN_ID"}]

    m.approve("mapping", row["mapping_id"], edits={"transform_expr": got["others"][0]["sql"]})
    now = _mapping(m, "ticket")
    assert now["status"] == "approved" and now["transform_type"] == "direct"  # still a plain copy
    assert json.loads(now["source_refs_json"]) == [f"{TXN}.TXN_ID"]
    assert now["confidence"] is None and now["rationale"] is None and now["question_for_owner"] is None
    assert "Member" not in now["evidence_json"]
    agg = items.get_current(m.g.store, "map_aggregation", aggregation_id(p))
    assert agg is not None and agg["status"] == "superseded"  # each row has its own key now
    branch = items.get_current(m.g.store, "map_branch", branch_id(p))
    assert branch is not None
    assert "8,040 txn_hdr rows for 8,000 target keys (TXN_ID)" in branch["evidence_json"]
    assert "MBR_ID" not in branch["evidence_json"] + branch["rationale"]

    # taken back, the draft and what was counted for it are back too
    m.undo_decisions([("mapping", str(row["mapping_id"]), int(row["version"]))])
    agg = items.get_current(m.g.store, "map_aggregation", aggregation_id(p))
    assert agg is not None and agg["status"] == "proposed" and "MBR_ID" in agg["rationale"]
    m.approve("mapping", row["mapping_id"], edits={"transform_expr": "txn_hdr.TXN_ID"})


def test_picking_a_column_writes_the_sql() -> None:
    assert with_source("txn_hdr.MBR_ID", "txn_hdr.TXN_ID") == "txn_hdr.TXN_ID"
    assert with_source("", "txn_hdr.TXN_ID") == "txn_hdr.TXN_ID"
    assert with_source("COALESCE(t.A, 0) + t.A", "t.B") == "COALESCE(t.B, 0) + t.B"
    assert with_source("t.A || t.C", "t.B") == "t.B"
    assert with_source("CAST(t.a.b.c AS DATE)", "t.`odd name`") == "CAST(t.`odd name` AS DATE)"


def test_the_page_picks_the_source_from_a_list(m: AppModel) -> None:
    row = _mapping(m, "amt")
    columns = m.mapping_columns(row)
    assert "txn_hdr.TAX_AMT" in columns and not any(c.startswith("loc.") for c in columns)


def test_a_formula_shows_what_it_added(m: AppModel) -> None:
    for r in m.g.store.select("gaia_map_branches", {"is_current": True}):
        m.review.approve("map_branch", r["branch_id"], ADMIN)
    for column in ("amt", "loc_no"):
        edits = {"transform_expr": "COALESCE(txn_hdr.AMT, 0) + 1"} if column == "amt" else None
        m.approve("mapping", _mapping(m, column)["mapping_id"], edits=edits)
    p = load_project(m.g, "tickets")
    row = generate_project(m.g, p, stats := CodegenStats())
    assert row is not None, stats
    checks = json.loads(row["validation_report_json"])["checks"]
    (raw,) = checks["reconciliation"]["raw"]
    assert raw["source_column"] == "AMT" and raw["target"] == pytest.approx(raw["source"] + 8000)
    line = next(x for x in _compared(checks) if "before its formula" in x[0])
    assert "The formula adds 8,000.00" in line[3]


def test_an_archived_project_leaves_nothing_waiting(m: AppModel) -> None:
    p = create_project(m.g, "by member", TICKETS.replace("tickets", "by_member"), [TXN], "eng")
    assert not propose(m.g, ["by member"]).errors
    tables = ("gaia_mappings", "gaia_map_branches", "gaia_map_filters", "gaia_map_aggregations")

    def waiting() -> list[tuple[str, int]]:
        found = [
            (t, m.g.store.select(t, {"project_id": p.project_id, "is_current": True, "status": s}))
            for t in tables
            for s in ("proposed", "needs_owner")
        ]
        return [(t, len(rows)) for t, rows in found if rows]

    before = waiting()
    assert {"gaia_mappings", "gaia_map_branches"} <= {t for t, _ in before}
    set_project_status(m.g, p.project_id, "archived", "eng")
    assert waiting() == []
    set_project_status(m.g, p.project_id, None, "eng")
    assert waiting() == before
