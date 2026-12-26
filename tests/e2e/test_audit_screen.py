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
    assert any("Only auditors, admins and people with the security role" in i.value for i in at.info)
    assert app_env.store.select("gaia_audit_log", {"action": "denied:audit_view"})
    assert not app_env.store.select("gaia_access_log", {"purpose": "audit_view"})


def test_audit_url_reachable_but_hidden_for_others(app_env) -> None:
    """Others don't see Audit in the menu, but its URL still runs the page, which refuses and logs."""
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_main, default_timeout=180)
    at.session_state["act_as"] = "data-engineers@crunchyfit.example"
    at.run()
    assert not at.exception, at.exception
    assert at.session_state["_gaia_pages"]["Audit"].visibility == "hidden"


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


def _integrity(who: str) -> Any:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=("Audit",), default_timeout=180)
    at.session_state["act_as"] = who
    at.session_state["logtab"] = "Is the log intact?"
    at.run()
    assert not at.exception, at.exception
    return at


def test_admin_runs_audit_jobs_and_accepts_findings_in_the_app(app_env, tmp_path) -> None:
    from datetime import timedelta

    from gaia.jobs.core import job_audit_verify
    from gaia.services.audit_chain import AuditVerifyFailed
    from gaia.ui import screens

    old = items.now() - timedelta(days=2)
    row = {"event_id": "e-old", "event_at": old, "actor": "x", "actor_type": "user", "entity_type": "dq_rule"}
    app_env.store.insert("gaia_audit_log", [{**row, "entity_id": "r9", "action": "edit"}])
    job_audit_verify(app_env)
    app_env.store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    app_env.store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = 'e-old'")
    with pytest.raises(AuditVerifyFailed):
        job_audit_verify(app_env)
    at = _integrity(app_env.admin_principal())
    labels = [b.label for b in at.button]
    assert "Check the log now" in labels and "Archive now" in labels
    at.button(key="btn_gaia-core-audit-verify").click().run()
    assert screens._gaia().runtime.triggered[-1] == ("gaia-core-audit-verify", None)
    at.button(key="ack_go").click().run()  # no reason yet: it says so, and accepts nothing
    assert any("Say why first" in w.value for w in at.warning) and not at.toast
    at.text_area(key="ack_reason").input("Deleted by a test; ticket 7").run()
    at.button(key="ack_go").click().run()
    assert not at.exception, at.exception
    assert app_env.store.select("gaia_audit_log", {"action": "acknowledge"})


def _broken_archive_rows(g: Any) -> None:
    """Two archive rows saved without their file, as an old save bug left them (D-225)."""
    from datetime import timedelta

    from gaia.domain import evidence

    for t in ("gaia_profile_history", "gaia_kpi_observation_history"):
        row = {"archive_id": f"a-{t}", "archived_at": items.now() - timedelta(days=1), "table_name": t}
        row |= {"batch_id": "b", "row_count": 3, "file_path": f"/x/{t}", "status": "done", "actor": "x"}
        row = evidence.stamp(g.store, "gaia_archive_log", row)
        g.store.insert("gaia_archive_log", [{k: v for k, v in row.items() if k != "file_path"}])


def test_an_accepted_finding_leaves_the_list_and_the_last_one_starts_the_check(app_env, monkeypatch) -> None:
    from gaia.jobs.core import job_audit_verify
    from gaia.services.audit_chain import AuditVerifyFailed
    from gaia.ui import screens

    def says(at: Any) -> str:
        return " ".join(x.value for x in at.markdown)

    def started() -> list[Any]:
        return [x for x in screens._gaia().runtime.triggered if x[0] == "gaia-core-audit-verify"]

    _broken_archive_rows(app_env)
    with pytest.raises(AuditVerifyFailed):
        job_audit_verify(app_env)
    at = _integrity(app_env.admin_principal())
    names = at.selectbox(key="ack_pick").options
    assert len(set(names)) == 2 and all("the archive of gaia_" in n for n in names), names
    at.text_area(key="ack_reason").input("Known save bug").run()
    at.button(key="ack_go").click().run()
    assert not at.exception, at.exception
    assert at.selectbox(key="ack_pick").options == names[1:]  # the first is gone without another check
    assert [t.value for t in at.toast] == ["Accepted. 1 left to look at."] and not started()
    assert "found 2 problems" in says(at) and "1 is accepted since" in says(at)

    assert at.text_area(key="ack_reason").value == ""
    at.text_area(key="ack_reason").input("The same bug").run()
    at.button(key="ack_go").click().run()
    assert not at.exception, at.exception
    assert len(started()) == 1  # nobody has to press Check the log now
    assert "Gaia is checking the whole log now" in at.toast[0].value
    assert "All are accepted now. Once the next check passes, Gaia seals what is due." in says(at)
    assert "The log matches its seals" not in says(at) and "The log is intact" not in says(at)
    assert not [b for b in at.button if b.key == "ack_go"]
    assert len(app_env.store.select("gaia_audit_log", {"action": "acknowledge"})) == 2

    job_audit_verify(app_env)  # passes now, and seals
    (seal,) = app_env.store.select("gaia_audit_seals")
    at = _integrity(app_env.admin_principal())
    assert "apart from 2 accepted findings" in says(at)
    assert seal["seal_hash"][:12] in says(at)  # the seal this check wrote, not the one it began from


def test_when_the_check_cant_start_the_page_says_what_to_press(app_env, monkeypatch) -> None:
    from gaia.jobs.core import job_audit_verify
    from gaia.services.audit_chain import AuditVerifyFailed
    from gaia.ui.model import AppModel

    _broken_archive_rows(app_env)
    with pytest.raises(AuditVerifyFailed):
        job_audit_verify(app_env)

    def refuse(*_a: Any, **_k: Any) -> None:
        raise ValueError("no jobs here")

    monkeypatch.setattr(AppModel, "start_job", refuse)
    at = _integrity(app_env.admin_principal())
    at.text_area(key="ack_reason").input("Known save bug").run()
    at.button(key="ack_go").click().run()
    at.text_area(key="ack_reason").input("The same bug").run()
    at.button(key="ack_go").click().run()
    assert not at.exception, at.exception
    assert at.toast[0].value == "Accepted. Press Check the log now to check the whole log again."
    assert len(app_env.store.select("gaia_audit_log", {"action": "acknowledge"})) == 2


def test_auditor_sees_no_admin_actions_but_can_check_and_download(app_env) -> None:
    from gaia.jobs.core import job_audit_archive, job_audit_verify

    job_audit_verify(app_env)
    job_audit_archive(app_env)
    at = _integrity(AUDITOR)
    labels = [b.label for b in at.button]
    assert "Check the log now" not in labels and "Accept finding" not in labels
    at.button(key="arch_check").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert any("every file matches" in s.value for s in at.success)
    row = app_env.store.select("gaia_audit_log", {"action": "archive_verify"})[-1]
    assert row["outcome"] == "ok" and row["actor"] == AUDITOR
    assert any(b.label == "Download everything" for b in at.get("download_button"))


def test_an_item_changed_behind_the_log_is_listed_with_the_last_check(app_env) -> None:
    """The check reports it as a notice (D-196). The screen showed findings and never notices."""
    from datetime import timedelta

    from gaia.jobs.core import job_audit_verify

    row = {
        "asset_id": "gaia_demo.crm.mbr_mstr", "column_name": "ZIP", "business_name": "Postal code",
        "description": "Where the member lives", "semantic_type": "other", "pii": "none", "status": "proposed",
        "confidence": 0.9, "proposed_by": "ai:test", "proposed_at": items.now(), "assigned_role": "engineer",
    }  # fmt: skip
    made = items.add_version(
        app_env.store, "column_meaning", None, row, actor="gaia-job", actor_type="service", action="propose"
    )
    app_env.store.update("gaia_column_meanings", {"status": "approved"}, {"meaning_id": made["meaning_id"]})
    # three hours on: within an hour of an item's last audit row a change may still be landing
    out = job_audit_verify(app_env, seal=False, now=items.now() + timedelta(hours=3))
    assert [n["kind"] for n in out["notices"]] == ["item_changed"] and out["checks"]["item_values"] == "ok"
    at = _integrity(AUDITOR)
    assert not at.error, [e.value for e in at.error]
    page = " ".join(str(m.value) for m in at.markdown)
    assert "Notices from the last check" in page and "Item changed" in page
    assert "column_meaning:" in page  # the id after it is shown scrubbed, like every finding's
    assert "no longer holds what the audit log recorded for status" in page


def test_a_page_that_is_not_in_someones_gaia_says_why(app_env) -> None:
    """It used to say that the page doesn't exist."""
    from streamlit.testing.v1 import AppTest

    def closed(name: str) -> None:
        import streamlit as st

        from gaia.domain import Actor
        from gaia.ui import screens
        from gaia.ui.model import AppModel

        m = AppModel(screens._gaia(), Actor(name=st.session_state["who"]), session_id="s")
        screens.closed_page(m, name)

    def said(name: str, who: str) -> str:
        at = AppTest.from_function(closed, args=(name,), default_timeout=180)
        at.session_state["who"] = who
        at.run()
        assert not at.exception, at.exception
        return at.info[0].value + at.button(key="closed_home").label

    eng = "data-engineers@crunchyfit.example"
    assert "Only an admin can" in said("Settings", eng) and "Go to Home" in said("Settings", eng)
    assert "Go to Audit" in said("Settings", AUDITOR)
    assert "is turned off in this Gaia. An admin can" in said("Governance", eng)
    assert "You can turn it on" in said("Governance", app_env.admin_principal())


def test_a_question_goes_only_to_someone_who_can_answer_it(app_env) -> None:
    from streamlit.testing.v1 import AppTest

    def ask() -> None:
        from gaia.domain import Actor
        from gaia.ui import screens
        from gaia.ui.model import AppModel

        g = screens._gaia()
        m = AppModel(g, Actor(name=g.admin_principal()), session_id="s")
        screens.ask_form(m, "q", ["gaia_demo.crm.mbr_mstr"])

    roles.grant(app_env.store, "vera@x.example", "viewer", "*", actor="installer@x", reason="reads")

    def typed(who: str = "") -> Any:
        at = AppTest.from_function(ask, default_timeout=180)
        if who:
            at.session_state["q_who"] = who
        at.run()
        assert not at.exception, at.exception
        return at

    offered = typed().selectbox(key="q_who").options
    assert "vera@x.example" in offered
    assert AUDITOR not in offered and app_env.admin_principal() not in offered

    at = typed("vera")  # part of a name and Enter
    assert any("goes to vera@x.example" in c.value for c in at.caption)
    assert not at.button(key="q_send").disabled
    at = typed(AUDITOR)
    assert any("is an auditor" in w.value for w in at.warning) and at.button(key="q_send").disabled
    assert any("stranger@x.example" in w.value for w in typed("stranger@x.example").warning)
