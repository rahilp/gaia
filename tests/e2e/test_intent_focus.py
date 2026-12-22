"""Focus lens: a display filter that always says what it hides; bulk approval touches only what's shown."""

from __future__ import annotations

from pathlib import Path

import pytest

from gaia.domain import Actor
from gaia.domain.intent import Goal, GoalType
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services.intent import goals
from gaia.services.intent.catalog import build_catalog
from gaia.ui.model import AppModel

ROOT = Path(__file__).resolve().parents[2]
IN, OUT = "gaia_demo.crm.mbr_mstr", "gaia_demo.erp.cust"
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])


def _waiting(g, asset):
    return [
        r
        for r in g.store.select("gaia_column_meanings", {"asset_id": asset, "is_current": True})
        if r["status"] == "proposed"
    ]


def test_bulk_approve_in_focus_leaves_hidden_items_alone(gaia_local) -> None:
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g, assets=[IN, OUT])
    job_infer(g, assets=[IN, OUT])
    before_out = len(_waiting(g, OUT))
    assert before_out and _waiting(g, IN)
    AppModel(g, ENGINEER).approve_confident("column_meaning", assets={IN})
    assert len(_waiting(g, OUT)) == before_out


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.mark.spark
def test_queue_shows_the_focus_and_a_way_out(gaia_local, tmp_path, monkeypatch, cfg) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    data = gaia_local.engine.data_dir
    g = build_local(cfg, data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g, assets=[IN, OUT])
    job_infer(g, assets=[IN, OUT])
    cat = build_catalog(g)
    gid = goals.save(g.store, Goal(GoalType.DESCRIBE, [cat.get(f"table:{IN}")], title="Members"), "eng")
    monkeypatch.setenv("GAIA_CONFIG", str(ROOT / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    monkeypatch.setenv("GAIA_MENTION_INPUT", "off")  # drive the plain fallback box
    screens._gaia.clear()
    try:
        at = AppTest.from_function(_screen, args=("Review queue",), default_timeout=180)
        at.session_state["focus_goal_id"] = gid
        at.session_state["act_as"] = "data-engineers@crunchyfit.example"
        at.run()
        assert not at.exception, at.exception
        banner = " ".join(str(e.proto) for e in at.markdown)
        assert "Focused on" in banner and "elsewhere" in banner
        next(b for b in at.button if b.label == "Show everything").click().run()
        assert not at.exception
        assert at.session_state["lens_off"] is True
        assert "Focused on" not in " ".join(str(e.proto) for e in at.markdown)
    finally:
        screens._gaia.clear()
