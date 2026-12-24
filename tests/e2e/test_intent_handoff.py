"""Plan steps pre-fill their screen once, validated by the screen (spec 7.3). Nothing runs or saves."""

from __future__ import annotations

from pathlib import Path

import pytest

from gaia.jobs.core import job_discover, job_setup

ROOT = Path(__file__).resolve().parents[2]
TABLE = "gaia_demo.crm.mbr_mstr"


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.fixture()
def app_env(gaia_local, tmp_path, monkeypatch, cfg):
    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    data = gaia_local.engine.data_dir
    g = build_local(cfg, data, state)
    for mod in ("core", "quality", "mapping"):
        job_setup(g, mod)
    job_discover(g)
    monkeypatch.setenv("GAIA_CONFIG", str(ROOT / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    yield g
    screens._gaia.clear()


def _open(name: str, payload: dict, *, actor: str | None = None):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=(name,), default_timeout=180)
    at.session_state["_handoff"] = {"screen": name, "kw": payload, "goal": None}
    if actor:
        at.session_state["act_as"] = actor
    at.run()
    assert not at.exception, at.exception
    return at


@pytest.mark.spark
def test_new_mapping_project_is_prefilled_with_known_sources_only(app_env) -> None:
    at = _open(
        "Mapping workbench",
        {
            "new_project": True,
            "sources": [TABLE, "made.up.table"],
            "name": "Customers",
            "goal": "clean customers",
        },
        actor="data-engineers@crunchyfit.example",
    )
    assert at.session_state["np_sources"] == [TABLE]
    assert at.session_state["np_name"] == "Customers"
    assert "_handoff" not in at.session_state
    assert app_env.store.select("gaia_map_projects") == []


@pytest.mark.spark
def test_quality_opens_the_step_and_lists_the_goal_tables(app_env) -> None:
    at = _open("Quality", {"step": "run", "asset": TABLE, "assets": [TABLE, "nope.nope.nope"]})
    assert at.session_state["wizard_quality"] == 2
    assert at.session_state["_goal_ctx_Quality"]["assets"] == [TABLE]
    assert any("From your goal: 1 table" in str(c.value) for c in at.caption)
    assert app_env.runtime.triggered == []


@pytest.mark.spark
def test_settings_adds_scope_patterns_without_saving(app_env) -> None:
    admin = app_env.admin_principal()
    before = app_env.store.select("gaia_settings")
    at = _open("Settings", {"section": "scope", "include": ["gaia_demo.erp2.*"]}, actor=admin)
    assert "gaia_demo.erp2.*" in at.session_state["scope_inc"]
    assert app_env.store.select("gaia_settings") == before


@pytest.mark.spark
def test_handoff_for_another_screen_is_left_alone(app_env) -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=("Quality",), default_timeout=180)
    at.session_state["_handoff"] = {"screen": "Pipelines", "kw": {"step": "draft"}, "goal": None}
    at.run()
    assert not at.exception
    assert at.session_state["_handoff"]["screen"] == "Pipelines"


@pytest.mark.spark
def test_a_list_in_a_source_can_be_chosen_for_the_rows(app_env) -> None:
    """D-215: the choice shows only when a chosen table has a list, and reaches the saved target."""
    from datetime import UTC, datetime

    payload = {"new_project": True, "sources": [TABLE], "name": "Lines", "goal": "lines"}
    at = _open("Mapping workbench", payload, actor="data-engineers@crunchyfit.example")
    assert not [s for s in at.selectbox if s.key == "np_list"]
    app_env.store.insert(
        "gaia_profiles",
        [{"asset_id": TABLE, "column_name": "calls", "data_type": "array<struct<at:string>>",
          "run_id": "r", "profiled_at": datetime.now(UTC)}],
    )  # fmt: skip
    at = _open("Mapping workbench", payload, actor="data-engineers@crunchyfit.example")
    box = next(s for s in at.selectbox if s.key == "np_list")
    assert list(box.options) == ["mbr_mstr.calls"]
    box.select_index(0).run()
    assert not at.exception, at.exception
    assert at.session_state["np_list"] == f"{TABLE}.calls"


def _either() -> None:
    import streamlit as st

    from gaia.ui.screens import render

    render(st.session_state.get("which", "Mapping workbench"))


@pytest.mark.spark
def test_a_new_table_keeps_what_was_typed_while_another_page_is_open(app_env) -> None:
    """Drafting its columns takes a while and says you can leave: what you typed is there when you come back."""
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_either, default_timeout=180)
    at.session_state["act_as"] = "data-engineers@crunchyfit.example"
    at.session_state["np_open"] = True
    at.session_state["wizard_mapping"] = 0
    at.run()
    assert not at.exception, at.exception
    at.text_input(key="np_name").input("Sales by store")
    at.text_input(key="np_target").input("daily_store_sales")
    at.text_input(key="np_desc").input("One store on one day")
    at.multiselect(key="np_sources").select(TABLE)
    at.run()
    at.session_state["which"] = "Review queue"
    at.run()
    assert not at.exception and "np_name" not in at.session_state
    at.session_state["which"] = "Mapping workbench"
    at.run()
    assert not at.exception, at.exception
    assert at.text_input(key="np_name").value == "Sales by store"
    assert at.text_input(key="np_target").value == "daily_store_sales"
    assert at.text_input(key="np_desc").value == "One store on one day"
    assert at.multiselect(key="np_sources").value == [TABLE]
