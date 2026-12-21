"""One app process serves every user: nothing a session holds may reach another one (D-162)."""

from __future__ import annotations

from typing import Any

import pytest

ENGINEER = "data-engineers@crunchyfit.example"


@pytest.fixture()
def app_env(cfg, demo_data, tmp_path, monkeypatch) -> Any:
    import conftest
    from gaia.factory import build_local
    from gaia.jobs.core import job_setup
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo_data, state)
    job_setup(g, "core")
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    yield g
    screens._gaia.clear()


def _page(user: str) -> None:
    import streamlit as st

    from gaia.domain import Actor
    from gaia.ui import screens

    screens._actor = lambda g: Actor(name=user)
    if st.session_state.get("mid_run"):  # what a page or fragment does after main() set the model
        st.text(screens._model().actor.name)
        st.text(",".join(sorted(screens._pages())))
    else:
        screens.main()


def test_two_users_at_once_keep_their_own_identity_and_pages(app_env, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    monkeypatch.setattr(screens, "_actor", screens._actor)  # put back what _page replaces
    admin = app_env.admin_principal()
    sessions = {u: AppTest.from_function(_page, args=(u,), default_timeout=180) for u in (ENGINEER, admin)}
    for at in sessions.values():  # the admin's page load comes after the engineer's
        at.run()
        assert not at.exception, at.exception
    seen = {}
    for user, at in sessions.items():
        at.session_state["mid_run"] = True
        at.run()
        assert not at.exception, at.exception
        who, pages = (t.value for t in at.text)
        assert who == user
        seen[user] = pages.split(",")
    assert "Settings" in seen[admin] and "Settings" not in seen[ENGINEER]
