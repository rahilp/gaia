"""The join type a reviewer approves decides which rows stay (D-198), on the demo data with local Spark.

The order target reads sales (``txn_hdr``, the main table) and joins their location (``loc``). A row filter on
``loc`` narrows ``loc`` before the join, an approved inner join passes the row-count check, and a join type
Gaia doesn't build stops the code with words instead of being written as an inner join.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_propose
from gaia.services import items
from gaia.services.mapping.codegen import Plan, build_plan, validate
from gaia.services.mapping.filters import add_filter
from gaia.services.mapping.joins import revise_join
from gaia.services.mapping.project import Project, create_project, load_project
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Actor(name="gaia-admin@insightglobal.example")
TXN, LOC = "gaia_demo.pos.txn_hdr", "gaia_demo.erp.loc"
ON_NE = "JOIN `erp`.`loc` AS loc ON txn_hdr.LOC_NO = loc.LOC_NO AND (loc.REGION = 'NE')"


@pytest.fixture(scope="module")
def og(tmp_path_factory, demo_data):
    """The order project on a private copy of the demo data, its join and mappings approved as drafted."""
    import conftest

    data = tmp_path_factory.mktemp("review_choices_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    create_project(g, "crunchy_order", (ROOT / "demo/targets/order.yaml").read_text(), [TXN, LOC], "eng")
    job_propose(g)
    rv = ReviewService(g.store)
    for item_type, table, id_col in (
        ("map_join", "gaia_map_joins", "join_id"),
        ("mapping", "gaia_mappings", "mapping_id"),
    ):
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner"):
                rv.approve(item_type, r[id_col], ADMIN)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)  # point the shared Spark catalog back at the session's demo data


def _project(g) -> Project:
    return load_project(g, "crunchy_order")


def _plan(g, overrides: dict[str, dict[str, Any]] | None = None) -> Plan:
    plan = build_plan(g, _project(g), overrides)
    assert isinstance(plan, Plan), plan
    return plan


def _join(g) -> dict[str, Any]:
    return g.store.select("gaia_map_joins", {"project_id": _project(g).project_id, "is_current": True})[0]


def _set_join_type(g, jt: str) -> None:
    jid = _join(g)["join_id"]
    revised = revise_join(g, _project(g), jid, "eng", join_type=jt)
    assert revised["status"] == "proposed" and revised["join_type"] == jt
    ReviewService(g.store).approve("map_join", jid, ADMIN)


def _one(g, sql: str) -> dict[str, Any]:
    return dict(g.engine.sql(sql)[0])


def test_gaia_drafts_a_left_join_and_says_why(og) -> None:
    j = _join(og)
    assert j["join_type"] == "left"
    hist = items.history(og.store, "map_join", j["join_id"])
    drafted = min(hist, key=lambda r: int(r["version"]))
    assert drafted["rationale"].startswith("Left join: keep every txn_hdr row and bring in loc")
    assert (
        "Gaia recommends left, so no txn_hdr row is left out without anyone deciding it"
        in drafted["rationale"]
    )


def test_a_filter_on_the_joined_table_keeps_every_row_of_a_left_join(og) -> None:
    """The filter stood in the WHERE, so every sale outside the north-east was dropped: the left join its
    reviewer approved to keep every sale behaved as an inner join, and the row-count check then failed."""
    g = og
    before = _one(
        g,
        f"SELECT COUNT(*) AS n, SUM(CASE WHEN region = 'NE' THEN 1 ELSE 0 END) AS ne FROM ({_plan(g).select_sql}) t",
    )
    f = add_filter(g, _project(g), LOC, "REGION = 'NE'", "Only north-east locations", "eng")
    ReviewService(g.store).approve("map_filter", f["filter_id"], ADMIN)

    plan = _plan(g)
    assert "LEFT " + ON_NE in plan.select_sql
    assert "loc.REGION" not in plan.select_sql.split("WHERE", 1)[1]  # nothing about loc after the joins
    assert not plan.row_rules and not plan.main_rows_sql  # a left join leaves no main row out
    report = validate(g, plan)
    rows = report["checks"]["row_count"]
    assert report["status"] == "passed" and rows["ok"], report["checks"]
    assert "main_rows" not in rows

    got = _one(
        g,
        "SELECT COUNT(*) AS n, COUNT(location_name) AS named, COUNT(DISTINCT region) AS regions "
        f"FROM ({plan.select_sql}) t",
    )
    assert got["n"] == before["n"] == rows["target_rows"]  # every sale is still there
    assert 0 < before["ne"] < before["n"]
    assert got["named"] == before["ne"] and got["regions"] == 1  # the others have blanks for the location


def test_an_approved_inner_join_decides_which_rows_stay_and_passes_the_row_count(og) -> None:
    """Gaia's own check expected every main row, so it stopped the code of a join someone had approved as
    inner whenever more than 5% of rows had no match."""
    g = og
    kept_before = _one(g, f"SELECT COUNT(location_name) AS n FROM ({_plan(g).select_sql}) t")["n"]
    _set_join_type(g, "inner")

    plan = _plan(g)
    assert "INNER " + ON_NE in plan.select_sql
    assert plan.row_rules == ["the inner join to loc"]
    report = validate(g, plan)
    rows = report["checks"]["row_count"]
    assert report["status"] == "passed" and rows["ok"], report["checks"]
    assert rows["target_rows"] == kept_before  # only sales that have a north-east location
    main = _one(g, "SELECT COUNT(*) AS n FROM `pos`.`txn_hdr`")["n"]
    assert rows["main_rows"] == main
    assert rows["left_out_by_joins"] == main - rows["driving_rows"]
    assert (
        rows["left_out_by_joins"] > main * rows["tolerance"]
    )  # far more than the check tolerates unexplained
    assert rows["left_out_by"] == ["the inner join to loc"]
    blank = _one(g, f"SELECT COUNT(*) AS n FROM ({plan.select_sql}) t WHERE location_name IS NULL")["n"]
    assert blank == 0


def test_a_join_only_matters_when_its_type_or_a_column_needs_it(og) -> None:
    g = og
    loc_columns = {
        str(m["mapping_id"]): {"transform_type": "unmapped"}
        for m in g.store.select("gaia_mappings", {"is_current": True})
        if str(m["target_column"]) in ("location_name", "region")
    }
    assert len(loc_columns) == 2
    # inner means "only rows with a match", whether or not a column is read from the joined table
    inner = _plan(g, loc_columns)
    assert "INNER " + ON_NE in inner.select_sql
    kept = _one(g, f"SELECT COUNT(*) AS n FROM ({inner.select_sql}) t")["n"]

    _set_join_type(g, "left")
    left = _plan(g, loc_columns)
    assert "JOIN" not in left.select_sql  # nothing is read from loc, and a left join keeps every sale anyway
    assert any("Only north-east locations" in w and "changes nothing" in w for w in left.warnings)
    assert kept < _one(g, f"SELECT COUNT(*) AS n FROM ({left.select_sql}) t")["n"]


def test_a_stored_join_type_gaia_does_not_build_stops_the_code_in_words(og) -> None:
    """A join a reviewer had set to Right or Full was written as INNER JOIN without a word."""
    g = og
    j = _join(g)
    items.add_version(
        g.store,
        "map_join",
        j,
        {**j, "join_type": "right"},
        actor="before:d198",
        actor_type="service",
        action="edit",
    )
    problems = build_plan(g, _project(g))
    assert isinstance(problems, list) and "Gaia builds left and inner joins" in problems[0]
    back = ReviewService(g.store).change("map_join", j["join_id"], ADMIN, edits={"join_type": "left"})
    assert back["join_type"] == "left"
    assert "LEFT " + ON_NE in _plan(g).select_sql


def test_a_filter_that_reads_two_tables_stays_in_the_where_and_its_rows_are_meant(og) -> None:
    g = og
    f = add_filter(g, _project(g), LOC, "REGION IS NOT NULL", "North-east sales, or large ones", "eng")
    both = "loc.REGION = 'NE' OR txn_hdr.AMT > 130"
    ReviewService(g.store).approve("map_filter", f["filter_id"], ADMIN, edits={"filter_sql": both})

    plan = _plan(g)
    assert "LEFT " + ON_NE in plan.select_sql
    assert f"AND ({both})" in plan.select_sql.split("WHERE", 1)[1]
    assert plan.row_rules == ["the row filter North-east sales, or large ones"]
    report = validate(g, plan)
    rows = report["checks"]["row_count"]
    assert report["status"] == "passed" and rows["ok"], report["checks"]
    assert rows["left_out_by_joins"] > rows["main_rows"] * rows["tolerance"]
    assert rows["left_out_by"] == plan.row_rules
