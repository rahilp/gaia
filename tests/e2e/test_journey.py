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
