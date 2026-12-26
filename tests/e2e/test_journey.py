"""D-218: one path from the first table to numbers people agree on."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.ui.model import AppModel

ESSENTIAL = ("models", "sensitive", "scope")


def admin(g: Any) -> AppModel:
    return AppModel(g, Actor(name=g.admin_principal()))


def later(steps: list[dict[str, Any]]) -> set[str]:
    return {s["key"] for s in steps if s.get("later")}


@pytest.fixture()
def fresh(gaia_local: Any) -> Any:
    """A new install: nothing approved, no tables chosen, nobody named."""
    cfg = gaia_local.cfg
    cfg.llm.models_approved = cfg.privacy.phi_store_acknowledged = False
    cfg.scope.include, cfg.ownership.domains = [], []
    job_setup(gaia_local, "core")
    return gaia_local


def test_a_new_admin_has_one_list_and_only_the_essentials_hold_it_up(fresh: Any) -> None:
    steps = admin(fresh).get_started()
    assert [s["key"] for s in steps] == ["models", "sensitive", "scope", "owners", "modules", "start"]
    assert later(steps) == {"owners", "modules"} and not any(s["done"] for s in steps)
    # nobody else is asked to set Gaia up
    assert AppModel(fresh, Actor(name="someone@acme.example")).get_started() == []


def test_the_list_goes_away_once_tables_are_read_even_if_nobody_is_named(fresh: Any) -> None:
    cfg = fresh.cfg
    cfg.llm.models_approved = cfg.privacy.phi_store_acknowledged = True
    cfg.scope.include = ["gaia_demo.crm.*"]
    m = admin(fresh)
    steps = {s["key"]: s["done"] for s in m.get_started()}
    assert all(steps[k] for k in ESSENTIAL) and not steps["start"]
    job_discover(fresh)
    m = admin(fresh)
    assert m.get_started() == []
    # what could wait is now on the to-do list, below the drafts
    titles = [x["title"] for x in m.needs_you(m.command())]
    assert "Say who knows the data" in titles and "Pick what you want help with" in titles


def test_the_path_has_one_current_step_and_says_what_is_off(gaia_local: Any) -> None:
    g = gaia_local
    for mod in ("core", "quality"):
        job_setup(g, mod)
    m = admin(g)
    path = m.journey(m.command())
    assert [s["key"] for s in path if s["state"] == "now"] == ["data"]
    job_discover(g)
    job_profile(g)
    job_infer(g)
    m = admin(g)
    path = {s["key"]: s for s in m.journey(m.command())}
    assert path["data"]["state"] == "done" and path["quality"]["state"] == "todo"
    assert path["semantics"]["state"] == "off" and path["semantics"]["line"] == "Not turned on"
    assert "governance" not in path  # off by default, and not needed to reach the numbers
    assert [s["key"] for s in path.values() if s["state"] == "now"] == ["core"]
    assert "columns approved" in path["core"]["line"]


def test_home_counts_questions_not_the_columns_they_are_about(gaia_local: Any) -> None:
    from gaia.domain import questions as q

    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    m = admin(g)
    table = "gaia_demo.crm.mbr_mstr"
    rows = g.store.select("gaia_column_meanings", {"is_current": True, "asset_id": table})[:3]
    for r in g.store.select("gaia_column_meanings", {"is_current": True}):
        g.store.update("gaia_column_meanings", {"question_for_owner": None}, {"meaning_id": r["meaning_id"]})
    for r in rows:
        g.store.update(
            "gaia_column_meanings",
            {"question_for_owner": q.HIDDEN_QUESTION, "status": "needs_owner", "assigned_to": m.actor.name},
            {"meaning_id": r["meaning_id"]},
        )
    m = admin(g)
    line = next(x for x in m.needs_you(m.command()) if x["title"].startswith("Gaia has"))
    assert line["title"] == "Gaia has 1 question about 3 columns" and line["button"] == "Answer"


def test_a_pipeline_opens_with_what_it_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.ui.control import loads_what

    d: dict[str, Any] = {
        "row": {"schedule": "0 30 2 * * ?", "timezone": "UTC"},
        "sources": [{"asset_id": "c.crm.members"}, {"asset_id": "c.erp.cust"}],
        "datasets": [
            {"dataset": "stage", "kind": "materialized_view", "layer": "silver", "target_object": None},
            {"dataset": "customer", "kind": "materialized_view", "layer": "gold", "target_object": "c.g.customer"},
        ],
    }  # fmt: skip
    said = loads_what(d)
    assert said.startswith("Fills customer from ") and "members and " in said
    assert said.endswith("Runs every day, 02:30 UTC.")
    d["row"], d["sources"] = {"schedule": ""}, []
    assert loads_what(d) == "Fills customer. Runs when someone starts it."


def _main() -> None:
    from gaia.ui.screens import main

    main()


def test_home_on_a_new_install_shows_the_list_and_nothing_else(
    tmp_path: Path, demo_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    config = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
    raw = yaml.safe_load(config.read_text())
    raw["scope"]["include"] = []
    raw.setdefault("llm", {})["models_approved"] = False
    raw.setdefault("privacy", {})["phi_store_acknowledged"] = False
    raw.pop("ownership", None)
    (tmp_path / "gaia.yaml").write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("GAIA_CONFIG", str(tmp_path / "gaia.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(tmp_path / "state.db"))
    screens._gaia.clear()
    try:
        job_setup(screens._gaia(), "core")
        at = AppTest.from_function(_main, default_timeout=180)
        at.session_state["act_as"] = screens._gaia().admin_principal()
        at.run()
        assert not at.exception, at.exception
        page = " ".join(str(x.value) for x in [*at.markdown, *at.caption])
        assert "Approve the AI models" in page and "Your way through" not in page
        assert "Waiting for you" not in page
    finally:
        screens._gaia.clear()


def test_a_plan_turns_its_module_on_before_it_sends_anyone_there(gaia_local: Any) -> None:
    from gaia.domain.intent import Goal, GoalType
    from gaia.services.intent.catalog import build_catalog
    from gaia.services.intent.plan import build_plan

    g = gaia_local
    job_setup(g, "core")
    for gt in (GoalType.CONNECT, GoalType.PROTECT, GoalType.MATCH):
        steps = build_plan(g, build_catalog(g), Goal(gt, [], text="x", title="x")).steps
        on = [s for s in steps if s.id.startswith("module_")]
        rest = [s for s in steps if s not in on]
        assert on and steps[0] is on[0] and all(s.title.startswith("Turn on ") for s in on)
        assert not [s.id for s in rest if s.state == "ready"], gt


def plan_of(g: Any, gt: Any, text: str) -> dict[str, Any]:
    from gaia.domain.intent import Goal
    from gaia.services.intent.catalog import build_catalog
    from gaia.services.intent.plan import build_plan

    return {s.id: s for s in build_plan(g, build_catalog(g), Goal(gt, [], text=text, title="x")).steps}


def test_approvals_taken_back_are_a_line_on_home_not_a_new_install(gaia_local: Any) -> None:
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    g.cfg.llm.models_approved = False
    m = admin(g)
    assert m.get_started() == []
    first = m.needs_you(m.command())[0]
    assert first["title"] == "Approve the AI models" and first["ctx"]["approve"] == "models"


def test_a_stage_with_a_problem_is_the_current_one(gaia_local: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.ui import journey, screens

    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    m = admin(g)
    c = m.command()
    core = next(x for x in c["modules"] if x["key"] == "core")
    core["state"], core["line"] = "alert", "Last job failed"
    out: list[str] = []
    monkeypatch.setattr(journey.st, "html", lambda h, **k: out.append(h))
    monkeypatch.setattr(screens, "_menu", lambda _: set())
    journey.path(m, c)
    said = "".join(out)  # the title, then a row per step
    assert "Every step you use is done" not in said and said.count('aria-current="step"') == 1


def test_a_connect_plan_finds_the_system_it_is_about(gaia_local: Any) -> None:
    from gaia.domain.intent import GoalType

    g = gaia_local
    for mod in ("core", "mapping", "pipelines"):
        job_setup(g, mod)
    row = {"connector": "team", "landing_json": "[]", "status": "approved", "version": 1, "is_current": True}
    for i, name in enumerate(("Workday HR", "Billing system")):
        g.store.insert(
            "gaia_source_systems",
            [{**row, "system_id": f"s{i}", "name": name, "system": name, "lands_in": f"gaia_demo.s{i}", "proposed_at": f"2026-01-0{i + 1}"}],
        )  # fmt: skip
    said = {
        "Connect a system": "Billing system",  # the one described last
        "Connect our billing app": "Billing system",
        "Connect Workday": "Workday HR",
    }
    for text, name in said.items():
        step = plan_of(g, GoalType.CONNECT, text)["sys_describe"]
        assert step.done and step.detail.startswith(name), text
    assert not plan_of(g, GoalType.CONNECT, "Connect our Zorblax")["sys_describe"].done


def test_plans_end_when_there_is_nothing_to_do(gaia_local: Any) -> None:
    from gaia.domain.intent import GoalType
    from gaia.services.intent.plan import can_do

    g = gaia_local
    for mod in ("core", "mapping", "governance"):
        job_setup(g, mod)
    g.store.insert(
        "gaia_gov_controls",
        [{"control_id": "a", "asset_id": "x", "status": "rejected", "version": 1, "is_current": True}],
    )
    steps = plan_of(g, GoalType.PROTECT, "x")
    assert steps["gov_find"].state == "ready"  # every change was turned down, so there is one to choose again
    # an admin alone has nobody to ask, and the page this step opens lets them approve
    assert can_do(steps["gov_approve"], {"admin"}) and can_do(steps["gov_approve"], {"security"})
    assert not can_do(steps["gov_approve"], {"engineer"})
    g.store.insert(
        "gaia_match_things", [{"thing_id": "t", "name": "parts", "tables_json": "[]", "outcome": "one_table"}]
    )
    steps = plan_of(g, GoalType.MATCH, "x")
    assert steps["match_find"].done and "found nothing to match" in steps["match_find"].detail
    assert all(s.done or s.state == "optional" for k, s in steps.items() if k.startswith("match_"))


def test_a_second_combined_table_never_takes_the_first_ones_name() -> None:
    from gaia.ui.screens import _free_name

    assert _free_name("One table of parts", []) == "One table of parts"
    taken = ["one table of parts", "One table of parts 2"]
    assert _free_name("One table of parts", taken) == "One table of parts 3"
    assert len(_free_name("x" * 90, ["x" * 80])) <= 80


def test_arrived_tables_are_not_looked_for_on_every_click(gaia_local: Any, monkeypatch: Any) -> None:
    from gaia.services.pipelines import connect

    asked: list[int] = []
    monkeypatch.setattr(connect, "arrived", lambda g, r: (asked.append(1), (3, 4))[1])
    row = {"lands_in": "a.b", "landing_json": '["a.b.c"]'}
    assert [connect.arrived_lately(gaia_local, row) for _ in range(3)] == [3, 3, 3] and len(asked) == 1


def test_without_access_the_list_leads_to_the_script_not_to_a_job_that_fails(
    fresh: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gaia.services import settings
    from gaia.ui import job_status, journey

    cfg = fresh.cfg
    cfg.llm.models_approved = cfg.privacy.phi_store_acknowledged = True
    cfg.scope.include, cfg.scope.exclude = ["gaia_demo.crm.*"], []
    settings.set_waiting(fresh.store, ["gaia_demo.crm"], "admin")
    m = admin(fresh)
    start = m.get_started()[-1]
    assert start["locked"] == ["gaia_demo.crm"] and "runs a script first" in start["detail"]
    assert "GRANT USE SCHEMA, SELECT ON SCHEMA `gaia_demo`.`crm`" in m.grant_script(["gaia_demo.crm.*"])
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(journey.st, "button", lambda x, **k: bool(shown.append((x, k["type"]))))
    monkeypatch.setattr(job_status, "button", lambda m, j, x, **k: bool(shown.append((x, k["type"]))))
    journey._reading(m, True, True)
    assert shown == [("Get the script", "primary"), ("Try again", "secondary")]
