"""What a first customer misread on Home, Audit, Jobs and in the address, found in the live app."""

from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest
from test_intent_review_fixes import _cat, _facts
from test_job_state import NOW, record, run
from test_job_state import g as jobs_g  # noqa: F401

from gaia.domain.intent import Goal, GoalType
from gaia.domain.scrub import scrub_error
from gaia.services import job_state, platform_audit
from gaia.services.intent.plan import Plan, _Planner
from gaia.ui import audit_page, screens, theme


def _status(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    return {"action": "status:approved", "entity_type": "table_key", "before": before, "after": after}


def test_a_key_that_is_written_again_is_not_a_new_approval() -> None:
    row = _status({"status": "published", "version": 5}, {"status": "approved", "version": 5})
    assert audit_page.said(row) == "Will write to the catalog again: a key"
    row = _status({"status": "proposed", "version": 5}, {"status": "approved", "version": 5})
    assert audit_page.said(row) == "Approved a key"


def test_a_reason_stands_once_among_the_exceptions() -> None:
    row = {"action": "status:rejected", "entity_type": "kpi", "reason": "Not ours", "sod_exception": "x"}
    cells = [cell(row) for name, cell in audit_page.SHOWN["exceptions"] if name in ("What", "Reason listed")]
    assert "".join(cells).count("Not ours") == 1


def test_a_cut_off_change_is_told_in_words() -> None:
    detail = (
        "gaia:publisher started status:published on column_meaning 378d at 2026-12-26 13:00:36+00:00, and no "
        "outcome was recorded. It landed: version 1 holds what it wrote."
    )
    m: Any = SimpleNamespace(audit_item_names=lambda rows: {("column_meaning", "378d"): "arrival_time"})
    many = (
        "gaia:publisher started status:published on 4 column_meaning items between 2026-12-26 13:00:36+00:00 and "
        "2026-12-26 13:01:00+00:00, and no outcome was recorded. They didn't land: each item still holds what it held "
        "before. They are a, b, c and 1 more."
    )
    says, more, other = audit_page._notices(m, [{"detail": x} for x in (detail, many, "a <b>")])
    assert "4 times, from " in more and "The change wasn't saved. Make it again if you still need it" in more
    shown = re.sub(r"<[^>]+>", "", says)
    assert shown.startswith("Gaia: published a meaning, arrival_time, ")
    assert "The change was saved" in shown and other == "a &lt;b&gt;"
    for word in ("gaia:publisher", "status:published", "column_meaning", "378d", "landed"):
        assert word not in shown
    assert "378d" in says  # the whole text is there on hover


@pytest.mark.parametrize("commits", [{}, {"c.s.a": [("2026-12-26T10:00:00+00:00", "VACUUM")]}])
def test_the_notice_about_table_maintenance_loses_no_words(commits: dict[str, Any]) -> None:
    at = "2026-12-26T10:00:00+00:00"
    f = platform_audit._waiting("f33cfed3-aaaa", {"c.s.a": [at], "c.s.b": [at]}, commits)
    assert "<value>" not in scrub_error(f.detail) and "principal" not in f.detail


def test_a_run_gaia_has_recorded_is_not_queued_any_more(jobs_g: Any) -> None:  # noqa: F811
    job = "gaia-dq-run"
    record(jobs_g, job, "running", NOW + timedelta(minutes=1), pid="7")
    jobs_g.runtime.active = [run(job, "queued", "7")]
    s = job_state.states(jobs_g, [job])[job]
    assert s.state == job_state.RUNNING and not s.waits and s.at == NOW + timedelta(minutes=1)
    jobs_g.runtime.active = [run(job, "queued", "8")]  # another one, behind it
    job_state.forget(jobs_g)
    assert job_state.states(jobs_g, [job])[job].state == job_state.QUEUED


def test_no_candidates_is_not_told_as_something_found() -> None:
    goal = Goal(GoalType.KPI, [], text="Test: which facilities make our trucks wait the longest")
    p = _Planner(None, _cat(), goal, _facts(kpis={"c.crm.customer": Counter({"published": 1})}))
    p.t = ["c.crm.customer"]
    find = p.kpi()[0]
    assert find.detail == "Nothing new found. These tables have 1 KPI already"
    assert Plan(goal, p.kpi(), p.t).is_question  # also behind a word and a colon
    for text in ("Average wait by facility", "Add revenue. Do not count refunds"):
        assert not Plan(Goal(GoalType.KPI, [], text=text), [], []).is_question


def _first_table() -> None:
    import streamlit as st

    from gaia.ui.browse import _back_and_forth

    st.session_state["first"] = _back_and_forth(["a", "b"])
    st.session_state["_page_drawn"] = "asset"


def test_the_table_someone_comes_to_is_named_once() -> None:
    at = AppTest.from_function(_first_table)
    at.session_state["asset_pick"] = "b"  # as the search leaves it
    assert at.run().session_state["first"] and at.session_state["asset_pick"] == "b"
    at.query_params["table"] = "b"  # the browser wrote it, without a step for Back
    assert not at.run().session_state["first"] and at.session_state["asset_pick"] == "b"


def _item() -> None:
    import streamlit as st

    from gaia.ui import address

    address.opened("review-item", lambda: {"id": st.session_state["at"]})
    address.update(quiet=True)
    st.session_state["_page_drawn"] = "review-item"


def test_opening_an_item_adds_no_second_step_to_back() -> None:
    at = AppTest.from_function(_item)
    at.session_state["at"], at.session_state["_page_drawn"] = "abc", "home"
    at.run()
    assert "id" not in at.query_params and "replaceState" in str(at.get("html")[0].proto)
    at.query_params["id"] = "abc"
    at.run()
    assert "replaceState" not in str(at.get("html")[0].proto if at.get("html") else "")
    at.session_state["at"] = "next"  # another item is a step
    at.run()
    assert at.query_params["id"] in ("next", ["next"])


def test_only_a_draft_nothing_else_is_said_about_counts_as_a_guess() -> None:
    row = {"item_type": "column_meaning", "confidence": 0.6, "status": "proposed", "proposed_by": "ai:x"}
    assert screens.a_guess(row)
    assert not screens.a_guess({**row, "confidence": 0.7})
    assert not screens.a_guess({**row, "second_opinion": {"verdict": "unsure"}})
    assert not screens.a_guess({**row, "status": "needs_owner", "question_for_owner": "What is it?"})


def test_a_main_link_button_is_readable() -> None:
    css = " ".join(str(v) for v in vars(theme).values() if isinstance(v, str))
    assert '.stLinkButton a[data-testid="stBaseLinkButton-primary"]' in css
