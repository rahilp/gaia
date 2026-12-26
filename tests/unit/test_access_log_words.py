"""The audit log names what was really done, and says when someone approved their own work (D-259)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from slice2_fakes import gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.keys import UNTIL_FIXED
from gaia.jobs.core import job_setup
from gaia.services import items, separation
from gaia.ui import audit_page
from gaia.ui.model import AppModel

ADMIN = Actor(name="gaia-admin@insightglobal.example")


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


@pytest.mark.parametrize(
    ("row", "says"),
    [
        (
            {
                "action": "platform:governance_mask",
                "entity_type": "gov_control",
                "outcome": "done",
                "after": {"target": {"kind": "mask", "operation": "remove"}},
            },
            "Took a mask off a column",
        ),
        (
            {"action": "platform:governance_mask", "outcome": "done", "after": {"target": {"kind": "mask"}}},
            "Set a mask on a column",
        ),
        (
            {"action": "status:proposed", "entity_type": "business_rule", "approval_kind": "rule_statement"},
            "Approved the wording of a business rule",
        ),
        ({"action": "status:proposed", "entity_type": "dq_rule"}, "Sent back to review: a quality rule"),
        ({"action": "status:paused", "entity_type": "column_meaning"}, "Put on hold: a meaning"),
        ({"action": "status:paused_owner", "entity_type": "dq_rule"}, "Put on hold: a quality rule"),
        (
            {
                "action": "status:proposed",
                "entity_type": "dq_rule",
                "before": {"status": "paused", "version": 1},
            },
            "Took off hold: a quality rule",
        ),
        (
            {
                "action": "status:needs_owner",
                "entity_type": "column_meaning",
                "outcome": "attempt",
                "before": json.dumps({"status": "paused_owner", "version": 2}),
            },
            "Took off hold: a meaning (started)",
        ),
        (
            {
                "action": "status:needs_owner",
                "entity_type": "column_meaning",
                "before": {"status": "proposed"},
            },
            "Asked the business owner about a meaning",
        ),
        ({"action": "withdraw", "entity_type": "gov_control"}, "Withdrew an access change"),
        (
            {
                "action": "update",
                "entity_type": "settings",
                "before": json.dumps({}),
                "after": json.dumps({"two_people": True}),
            },
            "Turned two-person approval on",
        ),
        (
            {"action": "update", "entity_type": "settings", "before": {}, "after": {"x": 1}},
            "Changed settings",
        ),
    ],
)
def test_the_log_names_what_was_done(row: dict[str, Any], says: str) -> None:
    assert audit_page.said(row) == says


def _own(g: Any, col: str) -> dict[str, Any]:
    row = proposed_meaning(g.store, col=col)
    g.store.update(
        "gaia_column_meanings", {"proposed_by": f"user:{ADMIN.name}"}, {"meaning_id": row["meaning_id"]}
    )
    return row


def test_approving_your_own_work_is_flagged_and_turning_it_down_is_withdrawing(g) -> None:
    m = AppModel(g, ADMIN)
    m.review.on_approved = None  # nothing to publish to here
    mine, theirs, gone = _own(g, "ZIP"), proposed_meaning(g.store, col="CITY"), _own(g, "STATE")
    m.approve("column_meaning", mine["meaning_id"])
    m.approve("column_meaning", theirs["meaning_id"])
    m.reject("column_meaning", gone["meaning_id"], "not needed")
    flagged = {
        r["entity_id"] for r in separation.exceptions(g.store) if "self_approval" in r["sod_exception"]
    }
    assert flagged == {mine["meaning_id"]}
    assert g.store.select("gaia_audit_log", {"action": "withdraw", "entity_id": gone["meaning_id"]})
    assert items.get_current(g.store, "column_meaning", gone["meaning_id"])["status"] == "rejected"


def test_security_reads_the_log(g) -> None:
    AppModel(g, ADMIN).set_roles("sec@x", [("security", "*")], "runs access")
    sec, eng = AppModel(g, Actor(name="sec@x")), AppModel(g, Actor(name="nobody@x"))
    assert sec.can_audit() and "Audit" in sec.screens() and "Settings" not in sec.screens()
    assert not eng.can_audit() and "Audit" not in eng.screens()


def test_a_key_set_aside_comes_back_once_the_data_allows_it(g, monkeypatch) -> None:
    from gaia.services import table_keys as tk

    bad = {"columns": ["ID"], "rows": 10, "blank_rows": 2, "repeated_rows": 0}
    good = {**bad, "blank_rows": 0}
    for note, back in ((UNTIL_FIXED, True), ("Not the key", False)):
        cur = {
            "key_id": "x",
            "status": "rejected",
            "review_note": note,
            "proposed_by": tk.KEYS,
            "columns_json": '["ID"]',
            "checks_json": json.dumps(bad),
        }
        monkeypatch.setattr(tk.items, "get_current", lambda *a, _cur=cur: _cur)
        assert tk._draft(g, tk.PRIMARY, "c.s.t", bad, [], 0.4) is None
        assert (tk._draft(g, tk.PRIMARY, "c.s.t", good, [], 0.9) is not None) is back


def test_a_group_nobody_has_is_refused(g) -> None:
    from types import SimpleNamespace

    known = [SimpleNamespace(display_name="hr")]

    def find(filter: str = "", **_: Any) -> list[Any]:
        return known if not filter or '"hr"' in filter else []

    m = AppModel(g, ADMIN)
    g.extras["workspace"] = SimpleNamespace(groups=SimpleNamespace(list=find))
    m._real_groups("mask", {"groups": ["hr"]})
    m._real_groups("grant", {"group": "gone", "remove": True})
    with pytest.raises(ValueError, match="no group called hrr"):
        m._real_groups("mask", {"groups": ["hr", "hrr"]})
    known.clear()  # no permission to look at groups: Gaia can't tell, so it doesn't refuse
    m._real_groups("mask", {"groups": ["hrr"]})
