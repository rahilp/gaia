"""The plan follows real state (spec 3, 10): steps tick off as the demo moves through its stages."""

from __future__ import annotations

from pathlib import Path

import pytest

from gaia.domain import Actor
from gaia.domain.intent import Goal, GoalType
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.intent.catalog import build_catalog
from gaia.services.intent.plan import build_plan, can_do
from gaia.services.mapping.project import create_project
from gaia.services.review import ReviewService

ROOT = Path(__file__).resolve().parents[2]
TABLE = "gaia_demo.crm.mbr_mstr"
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])


def plan(g, goal_type, *refs):
    cat = build_catalog(g)
    goal = Goal(goal_type, [cat.get(r) for r in refs], text="clean customers", title="Customers")
    return build_plan(g, cat, goal)


def state(p, step):
    return next(s for s in p.steps if s.id == step).state


@pytest.fixture()
def g(gaia_local):
    job_setup(gaia_local, "core")
    job_discover(gaia_local)
    return gaia_local


def test_describe_plan_advances_with_the_work(g) -> None:
    p = plan(g, GoalType.DESCRIBE, f"table:{TABLE}")
    assert p.tables == [TABLE]
    assert state(p, "scope") == "done"
    assert state(p, "meanings_approve") == "needs"
    job_profile(g, assets=[TABLE])
    assert state(plan(g, GoalType.DESCRIBE, f"table:{TABLE}"), "profile") == "done"
    job_infer(g, assets=[TABLE])
    p = plan(g, GoalType.DESCRIBE, f"table:{TABLE}")
    assert state(p, "meanings_draft") == "done" and state(p, "meanings_approve") == "waiting"
    rv = ReviewService(g.store)
    for item in rv.queue(module="core"):
        # keys are reviewed separately: this table's is blocked by blank ids, and the plan doesn't wait for it
        if item["asset"] == TABLE and item["item_type"] != "table_key":
            rv.approve(item["item_type"], item["item_id"], Actor(name=g.admin_principal()))
    p = plan(g, GoalType.DESCRIBE, f"table:{TABLE}")
    assert state(p, "meanings_approve") == "done"
    assert state(p, "publish") in ("ready", "done")


def test_no_step_is_a_dead_end_and_roles_decide_buttons(g) -> None:
    for gt in GoalType:
        if gt is GoalType.UNCLEAR:
            continue
        p = plan(g, gt, f"schema:{TABLE.rsplit('.', 1)[0]}")
        for s in p.steps:
            if s.state in ("needs", "ready") and s.id != "scope":
                assert s.action is not None, (gt, s.id)  # "needs" offers a way in, never just a wall
    step = next(s for s in plan(g, GoalType.DESCRIBE, f"table:{TABLE}").steps if s.id == "owners")
    assert not can_do(step, {"engineer"}) and can_do(step, {"admin"})
    assert not can_do(next(iter(plan(g, GoalType.DESCRIBE, f"table:{TABLE}").steps)), {"viewer"})


def test_build_plan_offers_a_project_then_follows_it(g) -> None:
    job_setup(g, "mapping")
    p = plan(g, GoalType.BUILD, f"table:{TABLE}", "table:gaia_demo.erp.cust")
    step = next(s for s in p.steps if s.id == "project")
    assert step.state == "ready" and step.action and step.action.handoff["new_project"]
    assert step.action.handoff["sources"] == ["gaia_demo.crm.mbr_mstr", "gaia_demo.erp.cust"]
    create_project(
        g, "c", (ROOT / "demo/targets/customer.yaml").read_text(), [TABLE, "gaia_demo.erp.cust"], "eng"
    )
    p = plan(g, GoalType.BUILD, f"table:{TABLE}", "table:gaia_demo.erp.cust")
    assert state(p, "project") == "done" and state(p, "propose") == "ready"
    assert state(p, "code") == "needs"


def test_missing_module_and_out_of_scope(g) -> None:
    cat = build_catalog(g)
    t = cat.get(f"table:{TABLE}")
    gone = type(t)("table", "gaia_demo.hr.staff", "hr.staff", "gaia_demo.hr", in_scope=False)
    p = build_plan(g, cat, Goal(GoalType.QUALITY, [t], out_of_scope=[gone]))
    assert state(p, "scope") == "ready" and "hr.staff" in p.steps[0].detail
    assert p.steps[0].action.handoff == {"section": "scope", "include": ["gaia_demo.hr.staff"]}
    assert state(p, "module_quality") == "ready"
