"""Saved goals (D-094, D-095): shared, creator or admin edits, audited, focus restored for a day."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from gaia.domain.intent import Goal, GoalType
from gaia.jobs.core import job_discover, job_setup
from gaia.services.intent import goals
from gaia.services.intent.catalog import build_catalog

TABLE = "gaia_demo.crm.mbr_mstr"


@pytest.fixture()
def g(gaia_local):
    job_setup(gaia_local, "core")
    job_discover(gaia_local)
    return gaia_local


def test_save_share_edit_archive_and_audit(g) -> None:
    cat = build_catalog(g)
    goal = Goal(
        GoalType.DESCRIBE, [cat.get(f"table:{TABLE}")], text="Document <b>members</b>", source="slash"
    )
    gid = goals.save(g.store, goal, "ana@x.com")
    rows = goals.list_goals(g.store)
    assert [r["goal_id"] for r in rows] == [gid] and rows[0]["owner"] == "ana@x.com"
    back, gone = goals.to_goal(rows[0], cat)
    assert back.goal_type is GoalType.DESCRIBE and [o.id for o in back.objects] == [TABLE] and not gone
    goal.goal_id, goal.title = gid, "Members documented"
    with pytest.raises(PermissionError):
        goals.save(g.store, goal, "bob@x.com")  # everyone sees it; only the creator edits
    goals.save(g.store, goal, "bob@x.com", admin=True)
    assert goals.get(g.store, gid)["owner"] == "ana@x.com"
    with pytest.raises(PermissionError):
        goals.archive(g.store, gid, "bob@x.com")
    goals.archive(g.store, gid, "ana@x.com")
    assert goals.list_goals(g.store) == []
    actions = [r["action"] for r in g.store.select("gaia_audit_log", {"entity_type": "goal"})]
    assert sorted(actions) == ["archive", "create", "denied:change_goal", "denied:change_goal", "update"]


def test_focus_comes_back_for_a_day(g) -> None:
    gid = goals.save(g.store, Goal(GoalType.KPI, text="net revenue"), "ana@x.com")
    goals.touch_focus(g.store, gid, "ana@x.com")
    assert goals.last_focus(g.store, "ana@x.com") == gid
    assert goals.last_focus(g.store, "bob@x.com") is None  # focus is per person
    later = datetime.now(UTC) + timedelta(hours=25)
    assert goals.last_focus(g.store, "ana@x.com", now=later) is None
    goals.touch_focus(g.store, None, "ana@x.com")
    assert goals.last_focus(g.store, "ana@x.com") is None


def test_missing_table_means_unsaved_goals(g) -> None:
    g.store.execute_script("DROP TABLE gaia_goals")
    assert not goals.available(g.store) and goals.list_goals(g.store) == []
    with pytest.raises(goals.GoalsUnavailable):
        goals.save(g.store, Goal(GoalType.KPI), "ana@x.com")


def test_out_of_scope_kept_and_archived_goal_not_revived(g) -> None:
    from gaia.domain.intent import ObjRef

    cat = build_catalog(g)
    outside = ObjRef("table", "hr.staff.people", "hr.staff.people", in_scope=False)
    goal = Goal(GoalType.QUALITY, [cat.get(f"table:{TABLE}")], text="check", out_of_scope=[outside])
    gid = goals.save(g.store, goal, "ana@x.com")
    back, _ = goals.to_goal(goals.get(g.store, gid), cat)
    assert [o.id for o in back.out_of_scope] == ["hr.staff.people"]
    goals.archive(g.store, gid, "ana@x.com")
    goal.goal_id = gid
    with pytest.raises(ValueError):
        goals.save(g.store, goal, "ana@x.com")
    assert goals.get(g.store, gid)["status"] == "archived"
