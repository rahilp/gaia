"""Gaia fixes a join that multiplies rows before a person sees it (D-160)."""

from __future__ import annotations

import dataclasses
import json
import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services.mapping.joinfix import fix_edges, fix_join
from gaia.services.mapping.joins import _edge_from_row, plan, revise_join, write_joins
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import propose
from gaia.services.mapping.sqlbuild import from_clause
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
HDR, ADDR = "gaia_demo.erp2.cust_hdr", "gaia_demo.erp2.cust_addr"
TARGET = """target: customer_account
description: One row per ERP2 customer account.
grain: one row per company and customer number
columns:
  - {name: company_code, type: string, required: true, business_key: true}
  - {name: customer_no, type: string, required: true, business_key: true}
  - {name: customer_name, type: string}
  - {name: city, type: string}
"""


class _Stats:
    joins_kept = 0
    joins_proposed = 0
    llm_calls = 0


@pytest.fixture(scope="module")
def base(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("joinfix_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include.append("gaia_demo.erp2.*")
    g = build_local(cfg, data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    return g


def _with(g, answer):
    """The same Gaia with a scripted join_fix answer (a dict, a list of dicts in order, or an exception)."""
    script = list(answer) if isinstance(answer, list) else None

    def respond(ctx):
        a = script.pop(0) if script is not None else answer
        if isinstance(a, Exception):
            raise a
        return a

    return dataclasses.replace(
        g, llm_backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "join_fix": respond})
    )


def _project(g, name, target=TARGET):
    create_project(g, name, target, [HDR, ADDR], "eng")
    return load_project(g, name)


def _run(g, project):
    edges, _ = plan(g, project, HDR)
    gw = g.gateway(run_id=None, module="mapping")
    return write_joins(
        g, project, fix_edges(g, gw, project, edges, _Stats()), "owner@crunchyfit.example", _Stats()
    )[0]


def _count(g, project, row):
    return g.engine.sql(f"SELECT COUNT(*) AS n {from_clause(g, project, HDR, [row])}")[0]["n"]


def test_the_proposal_run_leaves_a_fixed_join_to_approve(base):
    more = "  - {name: email, type: string}\n  - {name: region, type: string}\n"  # cust_hdr drives
    _project(base, "fix_run", TARGET + more)
    stats = propose(base, ["fix_run"])
    assert not stats.errors
    p = load_project(base, "fix_run")
    row = base.store.select("gaia_map_joins", {"project_id": p.project_id, "is_current": True})[0]
    assert not row["fan_out"] and row["join_filter_sql"] == "cust_addr.ADDR_TYPE = 'PRI'"
    assert row["proposed_by"] == "ai:fake:join_fix.v1" and row["confidence"] <= 0.85
    fix = json.loads(row["fix_json"])
    assert fix["applied"] == "filter" and fix["rows_before"] > 800
    assert _count(base, p, row) == 800
    ReviewService(base.store).approve("map_join", row["join_id"], ENGINEER)


def test_the_models_own_filter_is_measured_and_retried(base):
    g = _with(
        base,
        [
            {"choice": "filter", "filter_sql": "cust_addr.NOPE = 1", "rationale": "x", "confidence": 0.9},
            {
                "choice": "filter",
                "filter_sql": "cust_addr.ADDR_TYPE <> 'X'",
                "rationale": "x",
                "confidence": 0.9,
            },
            {
                "choice": "filter",
                "filter_sql": "UPPER(ADDR_TYPE) = 'PRI'",
                "rationale": "Primary address.",
                "confidence": 0.99,
            },
        ],
    )
    p = _project(g, "fix_retry")
    row = _run(g, p)
    assert not row["fan_out"] and "UPPER(cust_addr.ADDR_TYPE) = 'PRI'" in row["join_filter_sql"]
    assert row["confidence"] <= 0.85 and _count(g, p, row) == 800
    last = [c for c in g.llm_backend.calls if c["purpose"] == "join_fix"][-1]["context"]["already_tried"]
    assert (
        len(last) == 2 and "unknown column" in last[0]["result"] and "still multiplies" in last[1]["result"]
    )


def test_a_fix_that_loses_matches_is_less_confident(base):
    edges, _ = plan(base, _project(base, "fix_probe"), HDR)
    bil = next(o for o in edges[0].fixes if "'BIL'" in o["summary"])
    g = _with(base, {"choice": "option", "option_id": bil["id"], "rationale": "Billing.", "confidence": 0.9})
    row = _run(g, _project(g, "fix_lossy"))
    assert not row["fan_out"] and row["confidence"] <= 0.6
    assert "no longer find a match" in row["evidence_json"]


def test_model_down_uses_the_lossless_filter(base):
    g = _with(base, {"not": "the schema"})
    row = _run(g, _project(g, "fix_down"))
    assert row["proposed_by"] == "rule:join-fix" and "'PRI'" in row["join_filter_sql"]


def test_no_samples_means_no_model_call(base):
    cfg = base.cfg.model_copy(deep=True)
    cfg.privacy.send_samples = False
    g = dataclasses.replace(_with(base, AssertionError("called")), cfg=cfg)
    row = _run(g, _project(g, "fix_private"))
    assert row["proposed_by"] == "rule:join-fix"
    assert not [c for c in g.llm_backend.calls if c["purpose"] == "join_fix"]


def test_unfixed_join_stays_blocked_then_the_button_fixes_it(base):
    none = {"choice": "none", "rationale": "The target needs every address.", "confidence": 0.7}
    g = _with(base, none)
    p = _project(g, "fix_none")
    row = _run(g, p)
    assert row["fan_out"] and "needs every address" in row["rationale"]
    with pytest.raises(ValueError, match="multiplies rows"):
        ReviewService(g.store).approve("map_join", row["join_id"], ENGINEER)
    with pytest.raises(ValueError, match="needs every address"):
        fix_join(g, p, row["join_id"])
    fixed = fix_join(base, p, row["join_id"])
    assert not fixed["fan_out"] and fixed["version"] == row["version"] + 1


def test_a_rejected_fix_is_not_proposed_again(base):
    p = _project(base, "fix_rejected")
    row = _run(base, p)
    ReviewService(base.store).reject("map_join", row["join_id"], ENGINEER, reason="We ship to billing")
    again = _run(base, p)
    assert "'PRI'" not in (again["join_filter_sql"] or "")
    ctx = [c for c in base.llm_backend.calls if c["purpose"] == "join_fix"][-1]["context"]
    assert ctx["rejected_before"][0]["reason"] == "We ship to billing"


def test_newest_row_per_key_and_join_type_change_keeps_it(base):
    p = _project(base, "fix_latest")
    row = _run(base, p)
    fix = json.loads(row["fix_json"])
    latest = {**row, "join_filter_sql": None}
    latest["fix_json"] = json.dumps({**fix, "applied": "dedupe", "order_by": "CITY"})
    sql = from_clause(base, p, HDR, [latest])
    assert "ORDER BY `CITY` DESC NULLS LAST" in sql and _count(base, p, latest) == 800
    top = base.engine.sql(
        f"SELECT COUNT(*) AS n FROM (SELECT cust_addr.CITY AS c, MAX(a.CITY) AS m {sql} "
        f"JOIN {base.engine.table_name(_ref(ADDR))} a ON a.CUST_NO = cust_addr.CUST_NO "
        "AND a.COMPANY_CODE = cust_addr.COMPANY_CODE GROUP BY cust_hdr.CUST_NO, cust_hdr.COMPANY_CODE, "
        "cust_addr.CITY) WHERE c <> m"
    )[0]["n"]
    assert top == 0
    revise_join(base, p, row["join_id"], ENGINEER.name, fix="dedupe")
    inner = revise_join(base, p, row["join_id"], ENGINEER.name, join_type="inner", join_filter_sql="")
    assert not inner["fan_out"] and json.loads(inner["fix_json"])["applied"] == "dedupe"
    assert _edge_from_row(inner).join_filter is None


def test_row_filter_from_plain_words(base):
    m = AppModel(base, ENGINEER)
    p = _project(base, "words")
    row = m.draft_row_filter(p.project_id, HDR, "Leave out test customers")
    assert row["filter_sql"] == "COALESCE(cust_hdr.IS_TEST, 'N') <> 'Y'" and row["rows_removed"] > 0
    assert row["status"] == "proposed" and row["proposed_by"] == "ai:fake:row_filter_draft.v2"
    assert row["confidence"] == 0.8  # the model's, so it isn't bulk approved as a person's own would be
    with pytest.raises(ValueError, match="Which column"):
        m.draft_row_filter(p.project_id, HDR, "Leave out the unhappy ones")
    answers = iter(["NOPE = 1", "CUST_NO = 'zz'", "IS_TEST <> 'Y'"])

    def respond(ctx):
        return {"filter_sql": next(answers), "description": "Leave out deleted", "confidence": 0.8}

    g = dataclasses.replace(
        base, llm_backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "row_filter_draft": respond})
    )
    assert "IS_TEST" in AppModel(g, ENGINEER).draft_row_filter(p.project_id, HDR, "tests")["filter_sql"]
    assert len(g.llm_backend.calls[-1]["context"]["already_tried"]) == 2


def _ref(asset):
    from gaia.domain.assets import AssetRef

    return AssetRef.parse(asset)


def test_a_persons_join_filter_and_a_fix_work_together(base):
    """ "Fix it for me" and "Keep one row" dropped the filter without a word, and a filter dropped the fix."""
    from gaia.services import leftout

    none = {"choice": "none", "rationale": "The target needs every address.", "confidence": 0.7}
    p = _project(base, "fix_and_filter")
    jid = _run(_with(base, none), p)["join_id"]
    mine = "cust_addr.STATE <> 'NY'"

    def kept(row) -> None:
        assert mine in row["join_filter_sql"] and not row["fan_out"] and mine in row["rationale"]
        assert _count(base, p, row) == 800
        used = base.engine.sql(
            f"SELECT SUM(CASE WHEN cust_addr.STATE = 'NY' THEN 1 ELSE 0 END) AS ny, COUNT(cust_addr.CUST_NO) AS n "
            f"{from_clause(base, p, HDR, [row])}"
        )[0]
        assert int(used["ny"]) == 0
        assert int(used["n"]) == json.loads(row["row_impact_json"])["matched_rows"]

    blocked = revise_join(base, p, jid, ENGINEER.name, join_filter_sql=mine)
    assert blocked["fan_out"]
    one = revise_join(base, p, jid, ENGINEER.name, fix="dedupe")
    kept(one)
    assert json.loads(one["fix_json"])["applied"] == "dedupe"
    assert [int(leftout.look(base, x)[0]) > 0 for x in leftout.parts(base, "map_join", one)] == [True, True]
    other = revise_join(base, p, jid, ENGINEER.name, join_filter_sql="cust_addr.STATE = 'NY'")
    assert json.loads(other["fix_json"])["applied"] == "dedupe" and not other["fan_out"]
    q = _project(base, "fix_and_filter_ai")
    jid = _run(_with(base, none), q)["join_id"]
    revise_join(base, q, jid, ENGINEER.name, join_filter_sql=mine)
    p = q
    fixed = fix_join(base, q, jid)
    kept(fixed)
    again = revise_join(base, q, jid, ENGINEER.name, fix="dedupe")  # Gaia's own part goes, the person's stays
    kept(again)
    assert again["join_filter_sql"] == mine
