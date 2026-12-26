"""D-263: small lines that said something other than what was so."""

from __future__ import annotations

from gaia.services.review import rows_break_it
from gaia.ui import audit_page
from gaia.ui import settings_page as sp


def test_a_rule_that_passes_today_is_not_counted_as_one_that_breaks() -> None:
    assert not rows_break_it({"dryrun_rows_failed": 0, "dryrun_fail_rate": 0.0})
    assert rows_break_it({"dryrun_rows_failed": 1, "dryrun_fail_rate": 0.0})
    assert rows_break_it({"dryrun_rows_failed": 1204, "dryrun_fail_rate": 0.042})
    assert not rows_break_it({}) and not rows_break_it({"dryrun_rows_failed": None})


def test_history_says_what_came_into_a_list_and_what_went_out() -> None:
    had = ["a.*", "b.*", "c.*", "d.*"]
    row = {"section": "scope", "field": "include", "before": had, "after": [*had[1:], "e.*"]}
    before, after = sp._change(row)
    assert before == "4 in the list" and "Added e.*" in after and "Took out a.*" in after


def test_a_schedule_nobody_changed_before_was_as_installed() -> None:
    row = {"section": "schedules", "field": "x", "before": None, "after": {"cron": "0 0 6 * * ?", "timezone": "UTC"}}  # fmt: skip
    assert sp._change(row)[0] == "As installed"


def test_history_says_only_what_changed_in_the_business_areas() -> None:
    sales = {"name": "Sales", "tables": ["a.*"], "owner": "Kim", "owner_email": None, "stewards": ["kim@x"]}
    ops = {**sales, "name": "Ops", "owner": "Lee"}
    row = {"section": "ownership", "field": "domains", "before": [sales], "after": [sales, ops]}
    assert sp._change(row) == ("1 area", "2 areas. Added Ops (Lee, with kim@x)")
    row = {**row, "before": [sales, ops], "after": [{**sales, "owner": "Ana"}]}
    assert sp._change(row) == ("2 areas", "1 area. Took out Ops. Sales: owner Ana, was Kim")


def test_history_says_points_and_what_a_paused_job_did() -> None:
    assert sp._value("review", "close_alternative_gap", 0.14) == "14 points"
    six = {"paused": True, "cron": "0 0 */6 * * ?", "timezone": "UTC"}
    assert sp._value("schedules", "x", six) == "Paused (Every 6 hours)"


def test_the_log_tells_asking_for_drafts_from_a_draft() -> None:
    row = {"action": "draft:workshop_notes", "entity_type": "business_rule", "entity_id": "*"}
    assert audit_page.said(row) == "Asked Gaia to draft business rules"
    assert audit_page.said({**row, "entity_id": "active-member", "action": "propose"}).startswith("Suggested")
    key = {"action": "reject", "entity_type": "table_key", "reason": audit_page.UNTIL_FIXED}
    assert audit_page.said(key) == "Set aside a key until the data is fixed"
