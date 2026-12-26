"""The Home intent box with AppTest: type a goal, see the plan, save it for the team."""

from __future__ import annotations

from pathlib import Path

import pytest

from gaia.jobs.core import job_discover, job_setup

ROOT = Path(__file__).resolve().parents[2]


def _home() -> None:
    from gaia.ui.screens import render

    render("Home")


def _text(at) -> str:
    return " ".join(str(e.value) for e in at.markdown) + " ".join(str(e.proto) for e in at.get("html"))


@pytest.mark.spark
def test_type_a_goal_see_the_plan_and_save_it(gaia_local, tmp_path, monkeypatch, cfg) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    data = gaia_local.engine.data_dir
    g = build_local(cfg, data, state)
    job_setup(g, "core")
    job_discover(g)
    monkeypatch.setenv("GAIA_CONFIG", str(ROOT / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")  # drive the plain fallback box
    screens._gaia.clear()
    try:
        at = AppTest.from_function(_home, default_timeout=180).run()
        assert not at.exception
        assert at.text_input(key="intent_text").placeholder == "What do you want to get done?"
        at.text_input(key="intent_text").input("Document what the tables in @crm mean")
        next(b for b in at.button if b.label == "Plan it").click().run()
        assert not at.exception, at.exception
        page = _text(at)
        assert "How Gaia read your goal" in page and "The plan" in page
        assert "<script" not in page
        next(b for b in at.button if b.label == "Save as team goal").click().run()
        assert not at.exception, at.exception
        rows = g.store.select("gaia_goals", {"status": "active"})
        assert len(rows) == 1 and rows[0]["goal_type"] == "describe"
        assert "schema" in rows[0]["objects_json"]
    finally:
        screens._gaia.clear()


@pytest.mark.spark
def test_markup_in_a_goal_is_shown_as_text(gaia_local, tmp_path, monkeypatch, cfg) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    data = gaia_local.engine.data_dir
    g = build_local(cfg, data, state)
    job_setup(g, "core")
    job_discover(g)
    monkeypatch.setenv("GAIA_CONFIG", str(ROOT / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")  # drive the plain fallback box
    screens._gaia.clear()
    try:
        at = AppTest.from_function(_home, default_timeout=180).run()
        at.text_input(key="intent_text").input("/describe <img src=x onerror=alert(1)> @crm")
        next(b for b in at.button if b.label == "Plan it").click().run()
        assert not at.exception, at.exception
        assert "<img src=x" not in _text(at)
    finally:
        screens._gaia.clear()


@pytest.mark.spark
def test_a_goal_gaia_is_not_sure_about_still_gets_a_plan(gaia_local, tmp_path, monkeypatch, cfg) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    data = gaia_local.engine.data_dir
    g = build_local(cfg, data, state)
    job_setup(g, "core")
    job_discover(g)
    monkeypatch.setenv("GAIA_CONFIG", str(ROOT / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")  # drive the plain fallback box
    screens._gaia.clear()
    try:
        at = AppTest.from_function(_home, default_timeout=180).run()
        # D-272: it used to ask what kind of goal this is, with no plan
        at.text_input(key="intent_text").input("Which members give the most each month")
        next(b for b in at.button if b.label == "Plan it").click().run()
        assert not at.exception, at.exception
        page = _text(at)  # it asks something, so the steps only help
        assert "Steps that can help" in page and "What Gaia has for your question" in page
        assert "All done" not in page and "Gaia’s best guess is" in " ".join(i.value for i in at.info)
        kind = next(x for x in at.selectbox if x.label == "Kind of goal")
        assert kind.value is not None and len(next(x for x in at.multiselect).options) > 1
        assert not [r for r in at.radio if "month" in r.label]
        kind.select("quality" if kind.value != "quality" else "describe").run()  # easy to change
        assert not at.exception, at.exception
        assert "The plan" in _text(at) and not [i for i in at.info if "best guess" in i.value]
    finally:
        screens._gaia.clear()
