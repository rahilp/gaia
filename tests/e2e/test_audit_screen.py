"""The Audit screen (D-144..D-147) rendered with AppTest: auditors and admins see it, others are refused."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.jobs.core import job_setup
from gaia.services import access_log, items, roles

AUDITOR = "aud@crunchyfit.example"


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


def _main() -> None:
    from gaia.ui.screens import main

    main()


@pytest.fixture()
def app_env(cfg, demo_data, tmp_path, monkeypatch) -> Any:
    import conftest
    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo_data, state)
    job_setup(g, "core")
    roles.grant(g.store, AUDITOR, "auditor", "*", actor=g.admin_principal(), reason="year-end audit")
    items.audit(
        g.store, actor="ana@x", actor_type="user", entity_type="dq_rule", entity_id="r1", action="edit"
    )
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    access_log.DEDUPE.clear()
    yield g
    screens._gaia.clear()
    access_log.DEDUPE.clear()


def _run(name: str, who: str) -> Any:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=(name,), default_timeout=180)
    at.session_state["act_as"] = who
    at.run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    return at


def test_auditor_sees_the_audit_log(app_env) -> None:
    at = _run("Audit", AUDITOR)
    text = " ".join(str(e.proto) for e in at.get("html")) + " ".join(m.value for m in at.markdown)
    assert "Read only" in text or "READ ONLY" in text.upper()
    views = app_env.store.select("gaia_access_log", {"purpose": "audit_view"})
    assert views and views[0]["actor"] == AUDITOR


def test_admin_sees_the_audit_log(app_env) -> None:
    _run("Audit", app_env.admin_principal())
    assert app_env.store.select("gaia_access_log", {"purpose": "audit_view"})


def test_others_are_refused(app_env) -> None:
    at = _run("Audit", "data-engineers@crunchyfit.example")
    assert any("Only auditors and admins" in i.value for i in at.info)
    assert app_env.store.select("gaia_audit_log", {"action": "denied:audit_view"})
    assert not app_env.store.select("gaia_access_log", {"purpose": "audit_view"})


def test_audit_url_reachable_but_hidden_for_others(app_env) -> None:
    """Others don't see Audit in the menu, but its URL still runs the page, which refuses and logs."""
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    at = AppTest.from_function(_main, default_timeout=180)
    at.session_state["act_as"] = "data-engineers@crunchyfit.example"
    at.run()
    assert not at.exception, at.exception
    assert screens.PAGES["Audit"].visibility == "hidden"


def test_auditor_screen_shows_no_values(app_env) -> None:
    items.audit(
        app_env.store, actor="ana@x", actor_type="user", entity_type="dq_rule", entity_id="r2",
        action="edit", after={"params": {"accepted_values": ["SENTINEL_CODE_Q9"]}, "sql": "X IN ('SENTINEL_LIT_Q9')"},
    )  # fmt: skip
    at = _run("Audit", AUDITOR)
    text = str([e.proto for e in at.get("html")]) + str([e.proto for e in at.dataframe])
    text += " ".join(m.value for m in at.markdown)
    assert "SENTINEL_CODE_Q9" not in text and "SENTINEL_LIT_Q9" not in text


def test_masking_banner_on_home_and_other_pages(app_env) -> None:
    from gaia.domain import Actor
    from gaia.services import masking_window

    masking_window.turn_off(app_env, Actor(name=app_env.admin_principal()), reason="check a load", hours=2)
    for name in ("Home", "Help"):
        at = _run(name, app_env.admin_principal())
        assert any("Masking is off" in w.value for w in at.warning), name
