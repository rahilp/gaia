"""D-204: the first screen asks the state store little, and asks it side by side."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gaia.jobs.core import job_setup
from gaia.services import snapshot
from gaia.services.snapshot import SnapshotStore, _key
from gaia.ui import first_reads

MODULES = ("quality", "mapping", "semantics", "pipelines", "governance")


def _main() -> None:
    from gaia.ui.screens import main

    main()


@pytest.fixture()
def opened(demo_data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from gaia.domain.config import load_config
    from gaia.factory import build_local
    from gaia.ui import screens

    config = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
    g = build_local(load_config(config), demo_data, tmp_path / "state.db")
    for m in ("core", *MODULES):
        job_setup(g, m)
    monkeypatch.setenv("GAIA_CONFIG", str(config))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(tmp_path / "state.db"))
    screens._gaia.clear()
    yield screens
    screens._gaia.clear()


def _open(who: str) -> Any:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_main, default_timeout=180)
    at.session_state["act_as"] = who
    at.run()
    assert not at.exception, at.exception
    return at


def test_home_reads_what_is_written_down_and_nothing_twice(opened: Any, monkeypatch: Any) -> None:
    who = "data-engineers@crunchyfit.example"
    _open(who)
    store = opened._gaia().store
    assert isinstance(store, SnapshotStore)
    frame, home = first_reads.frame(), first_reads.home(["core", *MODULES])
    for part, usual, before in (("frame",), frame, []), (("Home", who), home, frame):
        reads = {_key(*r): r for r in store._usual[part] if r[0] != "table_exists"}
        known = {_key(*r) for r in [*usual, *before]}
        missing = [r for k, r in reads.items() if k not in known]
        assert len(missing) <= 3, f"add these to gaia.ui.first_reads: {missing}"
        wasted = {_key(*r) for r in usual} - set(reads)
        assert len(wasted) <= 12, f"{part[0]} no longer reads these: {wasted}"

    asked: list[Any] = []
    real = store.inner.select
    monkeypatch.setattr(
        store.inner, "select", lambda t, w=None, **k: asked.append(_key("select", t, w, k)) or real(t, w, **k)
    )
    at = _open(who)
    asked.clear()
    at.run()  # within the minute, so without the look for the next job
    assert asked and len(asked) == len(set(asked))


def test_home_is_drawn_before_gaia_looks_for_the_next_job(opened: Any, monkeypatch: Any) -> None:
    from gaia.ui.model import AppModel

    order: list[str] = []
    command = AppModel.command
    todo = [["gaia-dq-draft"], []]
    monkeypatch.setattr(AppModel, "command", lambda m: order.append("draw") or command(m))
    monkeypatch.setattr(AppModel, "start_due_drafts", lambda m: order.append("look") or todo.pop(0))
    at = _open("data-engineers@crunchyfit.example")
    assert order == ["draw", "look", "draw"]  # it started one, so Home says so
    assert any("Gaia started" in t.value for t in at.toast)
    at.run()
    assert order[3:] == ["draw"] and not at.toast  # said once


@pytest.mark.parametrize(
    ("page", "title"),
    [
        ("column-meanings", "Meanings"),
        ("quality", "Data quality"),
        ("kpi-library", "KPIs"),
        ("pipelines", "Pipelines"),
        ("governance", "Governance"),
    ],
)
def test_a_page_looks_for_the_next_job_last_and_its_list_fits(
    opened: Any, monkeypatch: Any, page: str, title: str
) -> None:
    from streamlit.testing.v1 import AppTest
    from streamlit.util import calc_hash

    from gaia.ui.model import AppModel

    looked: list[set[Any]] = []
    todo = [["gaia-dq-draft"], []]
    who = "data-engineers@crunchyfit.example"

    def look(m: AppModel) -> list[str]:
        drawn = snapshot._PAGE.get()
        assert drawn is not None and drawn.part == (title, who)
        looked.append(set(drawn.asked))
        return todo.pop(0)

    monkeypatch.setattr(AppModel, "start_due_drafts", look)
    at = AppTest.from_function(_main, default_timeout=180)
    at.session_state["act_as"] = who
    at._page_hash = calc_hash(page)
    at.run()
    assert not at.exception, at.exception
    assert len(looked) == 1  # after the page, at most once a minute
    assert any("Gaia started" in t.value for t in at.toast)  # and the page is drawn again to say so
    wasted = {_key(*r) for r in first_reads.screen(title, MODULES)} - looked[0]
    assert len(wasted) <= 1, f"{title} no longer reads these: {wasted}"
