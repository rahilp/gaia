"""A table that leaves a pipeline and comes back, and what production does meanwhile: its checks keep their
decisions, what a page says about production is read from what runs there, and every row that is left out is shown."""

from __future__ import annotations

import shutil

import pyarrow.parquet as pq
import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.leftout import LookFirst
from gaia.services.mapping import copies
from gaia.services.mapping.codegen import artifact_id
from gaia.services.mapping.project import create_project, load_project, set_project_status
from gaia.services.mapping.propose import propose
from gaia.services.pipelines import release, requests
from gaia.services.pipelines.draft import draft, load_spec, pipeline_id, running_spec
from gaia.services.publish import auto_publish_hook
from gaia.services.quality.drafting import import_yaml
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
LINES = """target: back_lines
write_mode: table
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: order_no, type: string, required: true, business_key: true}
  - {name: line_no, type: int, required: true, business_key: true}
  - {name: qty, type: int}
"""
CUSTOMERS = """target: back_customers
write_mode: table
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: cust_no, type: string, required: true, business_key: true}
  - {name: cust_name, type: string}
"""
RULES = """asset: gaia_demo.curated.back_lines
rules:
  - {id: only_one_company, type: accepted_values, column: company_code, params: {values: [US01]}, severity: warn}
"""
CUST_NO = {"transform_expr": "cust_hdr.CUST_NO", "source_refs_json": '["gaia_demo.erp2.cust_hdr.CUST_NO"]'}
PID = pipeline_id("General")
CHECK = f"{PID}:back_lines:only_one_company"
BOTH = ["back_lines", "back_customers"]


@pytest.fixture(scope="module")
def two(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("pipe_returns")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    path = data / "erp2" / "ord_line.parquet"
    t = pq.read_table(path)
    rows = t.to_pylist()
    first = next(r for r in rows if r["COMPANY_CODE"] == "US01")
    pq.write_table(t.from_pylist([*rows, first], schema=t.schema), path)  # one line twice
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    cfg.pipelines.prod_schema = "gaia_demo.curated_prod_back"
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "pipelines"):
        job_setup(g, m)
    create_project(g, "back_lines", LINES, ["gaia_demo.erp2.ord_line"], "eng")
    create_project(g, "back_customers", CUSTOMERS, ["gaia_demo.erp2.cust_hdr"], "eng")
    assert not propose(g, BOTH).errors
    rs = ReviewService(g.store, on_approved=auto_publish_hook(g))
    for table, k, i in (
        ("gaia_map_joins", "map_join", "join_id"),
        ("gaia_mappings", "mapping", "mapping_id"),
    ):
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in items.WAITING and r.get("transform_type") != "unmapped":
                rs.approve(k, r[i], ADMIN, edits=CUST_NO if r.get("target_column") == "cust_no" else None)
    job_codegen(g)
    for name in BOTH:
        rs.approve("map_artifact", artifact_id(load_project(g, name)), ADMIN)
    assert import_yaml(g, RULES, "eng").proposed == 1
    rule = _rule(g)
    rs.approve("dq_rule", rule["rule_id"], ADMIN)
    draft(g, BOTH)
    m = AppModel(g, ADMIN)
    for r in m.pipeline(PID)["expectations"]:
        mine = r["expectation_id"] == CHECK
        rs.approve(
            "pipeline_expectation",
            r["expectation_id"],
            ADMIN,
            edits={"action": "quarantine"} if mine else None,
        )
    for r in m.pipeline(PID)["sources"]:
        rs.approve("pipeline_source", r["source_id"], ADMIN)
    rs.approve("pipeline", PID, ADMIN)
    draft(g, BOTH)  # with the action a person chose
    rs.approve("pipeline_artifact", f"{PID}:code", ADMIN)
    assert release.deploy_dev(g, PID, timeout_s=120).ok
    assert release.promote(g, PID, ADMIN).ok
    assert release.run_now(g, PID, ADMIN, timeout_s=120).ok
    g.engine.refresh()
    return g, rs


def _rule(g):
    return next(
        r
        for r in g.store.select("gaia_dq_rules", {"is_current": True})
        if r["rule_id"].endswith("only_one_company")
    )


def _checks(g):
    return {
        r["expectation_id"]: (r["status"], r["action"], r["reviewer"])
        for r in g.store.select("gaia_pipeline_expectations", {"pipeline_id": PID, "is_current": True})
        if r["dataset"].startswith("back_lines")
    }


def test_rows_that_repeat_a_key_are_shown_before_a_release(two) -> None:
    g, _ = two
    got = AppModel(g, ADMIN).rows_by_code(PID)
    (lines,) = [x for x in got if x[0].endswith("back_lines")]
    (seen,) = lines[2]
    assert seen.total == 1 and "another row has the same company_code + order_no + line_no" in seen.why
    assert len(seen.rows or []) == 1


def test_an_open_question_about_copies_is_named_and_does_not_stop_the_release(two) -> None:
    g, _ = two
    m = AppModel(g, ADMIN)
    assert m.open_copies(PID) == []
    project = load_project(g, "back_lines")
    assert copies.ask(g, project, "gaia_demo.erp2.ord_line")
    (asked,) = m.open_copies(PID)
    assert asked["rows_removed"] == 1 and asked["fills"] == "back_lines"
    m.reject("map_filter", asked["filter_id"], "each one counts")
    assert m.open_copies(PID) == []


def test_a_table_that_leaves_and_comes_back_keeps_its_checks(two) -> None:
    g, _ = two
    m = AppModel(g, ADMIN)
    before = _checks(g)
    assert before[CHECK][:2] == ("approved", "quarantine") and len(before) > 3
    (aside,) = m.rows_aside(PID, "prod")
    assert aside["seen"].total == 1458

    set_project_status(g, load_project(g, "back_lines").project_id, "archived", ADMIN.name)
    assert draft(g, ["back_customers"]).pipelines
    d = m.pipeline(PID)
    why = items.loads(d["artifact"]["change_reasons_json"], [])
    assert any(x.startswith("back_lines is no longer built") and "was archived by admin@" in x for x in why)
    assert {s for s, _, _ in _checks(g).values()} == {"retired"}
    assert [r["asset_id"] for r in d["sources"]] == ["gaia_demo.erp2.cust_hdr"]  # nothing reads ord_line now

    # production still runs the version before, whatever waits
    (still,) = m.rows_aside(PID, "prod")
    assert still["seen"].total == 1458
    assert "back_lines" in {r["dataset"] for r in m.running_tables(PID, "prod")}
    assert "back_lines" not in {x.name for x in load_spec(g, PID).datasets}
    assert [x[0] for x in m.leaves_production()[PID]] == ["back_lines"]
    # before the release: which table leaves, with its rows, and what is known about who reads it
    (gone,) = m.tables_going(PID)
    assert gone.table == "gaia_demo.curated_prod_back.back_lines" and gone.rows > 1458 and not gone.job
    assert "back_customers" not in gone.table and gone.days
    assert m.loads_until_released(load_project(g, "back_lines").project_id)["pipeline_id"] == PID
    assert release.full_refresh(g, PID, ["back_lines"], ADMIN, env="prod", timeout_s=120).ok
    requests.request(g, PID, "full_refresh", ADMIN, {"datasets": ["back_lines"], "env": "prod"})
    with pytest.raises(release.ReleaseError, match="doesn't build nothing_like_it"):
        release.full_refresh(g, PID, ["nothing_like_it"], ADMIN, env="prod")

    set_project_status(g, load_project(g, "back_lines").project_id, None, ADMIN.name)
    assert "gaia_general" in draft(g, BOTH).pipelines and _checks(g) == before
    assert {r["status"] for r in m.pipeline(PID)["sources"]} == {"approved"}
    code = {f"{PID}:{x.name}:{e.name}" for x in load_spec(g, PID).datasets for e in x.expectations}
    assert set(before) <= code and not m.pipeline(PID)["out_of_step"] and m.leaves_production() == {}


def test_a_check_missing_from_the_list_comes_back_although_the_code_is_the_same(two) -> None:
    g, _ = two
    before = _checks(g)
    row = items.get_current(g.store, "pipeline_expectation", CHECK)
    items.set_status(
        g.store,
        "pipeline_expectation",
        row,
        items.Status.RETIRED,
        actor="gaia:pipe-draft",
        actor_type="service",
        check=False,
    )
    assert draft(g, BOTH).pipelines == [] and _checks(g) == before


def test_a_check_a_person_retired_stays_out(two) -> None:
    g, rs = two
    row = next(k for k in _checks(g) if k.endswith("back_lines_key_check:business_key_unique"))
    rs.retire("pipeline_expectation", row, ADMIN, reason="not needed")
    draft(g, BOTH)
    assert _checks(g)[row][0] == "retired"
    assert "back_lines_key_check" not in {x.name for x in load_spec(g, PID).datasets}


def test_a_changed_rule_keeps_the_choice_and_shows_the_rows_that_would_load(two) -> None:
    g, rs = two
    m = AppModel(g, ADMIN)
    assert m.rows_back(PID) == []
    rs.change("dq_rule", _rule(g)["rule_id"], ADMIN, edits={"params_json": '{"values": ["US01", "CA01"]}'})
    draft(g, BOTH)
    assert _checks(g)[CHECK][:2] == ("proposed", "quarantine")  # asked again, with what the person chose
    why = items.loads(m.pipeline(PID)["artifact"]["change_reasons_json"], [])
    assert any("tests something else than before" in x for x in why), why
    (back,) = m.rows_back(PID)
    assert back["seen"].total == 1458 and back["of"].endswith("back_lines")
    assert running_spec(g, PID, "prod").dataset("back_lines").expectations


def test_values_that_change_in_every_row_are_counted_before_a_release(two) -> None:
    g, rs = two
    m = AppModel(g, ADMIN)
    assert m.values_changing(PID) == []
    name = next(
        r for r in g.store.select("gaia_mappings", {"is_current": True}) if r["target_column"] == "cust_name"
    )
    lower = {"transform_type": "derive", "transform_expr": "LOWER(cust_hdr.CUST_NAME)"}
    rs.change("mapping", name["mapping_id"], ADMIN, edits=lower)
    job_codegen(g)
    rs.approve("map_artifact", artifact_id(load_project(g, "back_customers")), ADMIN)
    draft(g, BOTH)
    for r in m.pipeline(PID)["expectations"]:
        if r["status"] in items.WAITING:
            rs.approve("pipeline_expectation", r["expectation_id"], ADMIN)
    draft(g, BOTH)
    rs.approve("pipeline_artifact", f"{PID}:code", ADMIN)
    assert release.deploy_dev(g, PID, timeout_s=120).ok
    g.engine.refresh()
    (x,) = m.values_changing(PID)
    assert (x.table, x.column) == ("back_customers", "cust_name") and x.rows == x.of > 0
    assert m.tables_going(PID) == []


def test_a_check_that_most_rows_fail_is_said_before_it_is_approved(two) -> None:
    g, _ = two
    m = AppModel(g, ADMIN)
    row = next(k for k in _checks(g) if ":back_lines:" in k and k != CHECK)
    asked = {"status": "proposed", "action": "warn"}

    def ask(sql: str) -> None:
        g.store.update(
            "gaia_pipeline_expectations",
            {**asked, "expectation_sql": sql},
            {"expectation_id": row, "is_current": True},
        )

    ask("company_code = 'nowhere'")
    with pytest.raises(LookFirst) as look:
        m.approve("pipeline_expectation", row)
    (seen,) = look.value.fails
    assert look.value.parts == [] and "every row fails this today" in seen.why and seen.rows
    with pytest.raises(LookFirst):  # and together with others
        m.approve_checks([(row, None)])
    with look.value.agreed():
        assert m.approve("pipeline_expectation", row)["status"] == "approved"
    ask("company_code = 'US01'")  # fewer than half fail: it is only counted, as before
    assert m.approve("pipeline_expectation", row)["status"] == "approved"
