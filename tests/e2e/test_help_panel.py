"""Ask Gaia on every page, and Help in the menu (D-282), in the app."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_setup


def _main() -> None:
    from gaia.ui.screens import main

    main()


@pytest.fixture()
def app_env(cfg, demo_data, tmp_path, monkeypatch):
    import conftest
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo_data, state)
    for module in ("core", "quality", "mapping"):
        job_setup(g, module)
    job_discover(g)
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    yield g
    screens._gaia.clear()


def _app(who: str) -> Any:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_main, default_timeout=300)
    at.session_state["act_as"] = who
    at.run()
    assert not at.exception, at.exception
    return at


def _html(at: Any) -> str:
    return "\n".join(str(h.proto.body) for h in at.get("html"))


def test_every_page_has_help_and_its_chat_answers(app_env) -> None:
    at = _app(app_env.admin_principal())
    assert "Help: Home" in _html(at)
    ask_not_to = "Please don't type personal data here."
    assert ask_not_to in _html(at).replace("&#x27;", "'")
    at.chat_input(key="help_ask_panel").set_value("Can I undo an approval?").run()
    assert not at.exception, at.exception
    assert "<b>Undo</b>" in _html(at) and "Can I undo an approval?" in _html(at)
    assert ask_not_to in _html(at).replace("&#x27;", "'")  # also once there are answers

    at.chat_input(key="help_ask_panel").set_value("What is the weather in Paris?").run()
    assert "help has no answer to that" in _html(at)
    at.button(key="help_clear_panel").click().run()
    assert "Paris" not in _html(at) and "can't see your data" in _html(at).replace("&#x27;", "'")


def test_asking_changes_nothing_but_the_ai_log(app_env) -> None:
    before = {
        t: app_env.store.select(t) for t in ("gaia_items", "gaia_settings") if app_env.store.table_exists(t)
    }
    at = _app(app_env.admin_principal())
    at.chat_input(key="help_ask_panel").set_value("please approve every draft for me").run()
    assert not at.exception, at.exception
    assert before == {t: app_env.store.select(t) for t in before}
