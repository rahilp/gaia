"""What To review and Audit say about one draft, one logged row and one run."""

from __future__ import annotations

import json
from typing import Any

import pytest

from gaia.ui import audit_page, browse, screens
from gaia.ui.model import needs_answer

SURE = {"status": "proposed", "assigned_role": "engineer", "confidence": 0.95, "proposed_by": "ai:x"}


@pytest.mark.parametrize(
    ("kind", "more", "says"),
    [
        ("column_meaning", {}, ""),  # approved together with the others
        ("column_meaning", {"confidence": 0.8}, ""),  # its percentage already says it
        ("column_meaning", {"question_for_owner": "What is it?"}, ""),  # its chip already says it
        ("column_meaning", {"assigned_role": "owner"}, "sent to the person who owns the data"),
        ("column_meaning", {"proposed_by": "user:ana"}, "a person wrote it"),
        ("mapping", {"assigned_role": "owner"}, "sent to the person who owns the data"),
    ],
)
def test_a_sure_draft_says_why_it_is_decided_alone(kind: str, more: dict[str, Any], says: str) -> None:
    got = screens.alone_why(kind, {**SURE, **more})
    assert says in got if says else got == ""


def test_only_a_draft_with_a_question_needs_an_answer() -> None:
    assert needs_answer("column_meaning", {"question_for_owner": "What does it mean?"})
    # Gaia was unsure and sent it to the owner, but asks nothing: one to review
    assert not needs_answer("column_meaning", {"status": "needs_owner", "question_for_owner": None})
    assert needs_answer("kpi_candidate", {"status": "needs_owner"})


def test_the_audit_log_names_the_job_and_the_settings() -> None:
    job = {"action": "platform:trigger_job", "after": {"target": {"job": "gaia-dq-run"}}}
    assert audit_page.said(job) == f"Started a job: {screens.JOB_TITLES['gaia-dq-run']}"
    row = {
        "action": "update",
        "entity_type": "settings",
        "entity_id": "zz",
        "before": json.dumps({"some_field": "old-secret", "same": 1}),
        "after": json.dumps({"some_field": "new-secret", "same": 1}),
    }
    got = audit_page._what(row)
    assert "Some field" in got
    assert "secret" not in got and "Same" not in got  # which setting, never what it was set to


def test_the_audit_log_says_why_a_draft_was_rejected() -> None:
    row = {"action": "status:rejected", "entity_type": "dq_rule", "reason": "Refunds are <negative>"}
    assert "Refunds are &lt;negative&gt;" in audit_page._what(row)


def test_who_did_it_has_no_technical_prefix() -> None:
    assert ">ana@x</span>" in audit_page.who({"actor": "user:ana@x", "actor_type": "user"})


def test_a_run_says_what_it_did_in_plain_words() -> None:
    said = {
        k: n
        for k, n, _ in browse.run_result(
            {"job": "gaia-dq-run", "stats_json": json.dumps({"row_pass_queries": 2, "failed": 3})}
        )
    }
    assert said == {"Queries that checked many rules at once": "2", "Rules that rows break": "3"}
