from __future__ import annotations

import pytest

from gaia.domain import Actor
from gaia.domain.enums import Role
from gaia.services import items
from gaia.services.review import PermissionDenied, ReviewService

ENG = Actor(name="eng@x", groups=["engineers@x"])
OWNER = Actor(name="steward@x")
NOBODY = Actor(name="viewer@x")


def _meaning(store, *, status="proposed", role="engineer", conf=0.95, asset="cat.crm.t", col="C1"):
    row = {
        "asset_id": asset,
        "column_name": col,
        "data_type": "string",
        "business_name": "Name",
        "description": "Desc",
        "semantic_type": "code",
        "unit": None,
        "pii": "none",
        "alternatives_json": "[]",
        "question_for_owner": None,
        "status": status,
        "confidence": conf,
        "evidence_json": '["a","b"]',
        "rationale": None,
        "proposed_by": "ai:fake",
        "proposed_at": items.now(),
        "assigned_role": role,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    return items.add_version(
        store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose"
    )


@pytest.fixture()
def rv(store):
    store.insert(
        "gaia_roles",
        [
            {
                "principal": "engineers@x",
                "principal_type": "group",
                "role": "engineer",
                "scope_pattern": "cat.*",
                "created_by": "t",
                "created_at": items.now(),
            },
            {
                "principal": "steward@x",
                "principal_type": "user",
                "role": "owner",
                "scope_pattern": "cat.crm.*",
                "created_by": "t",
                "created_at": items.now(),
            },
        ],
    )
    return ReviewService(store)


def test_queue_shows_pending(store, rv) -> None:
    _meaning(store)
    _meaning(store, status="needs_owner", role="owner", col="C2", conf=0.4)
    q = rv.queue()
    assert [r["title"] for r in q] == ["C1", "C2"]  # sorted by confidence
    assert rv.queue(role="owner")[0]["title"] == "C2"


def test_engineer_approves_engineer_items_only(store, rv) -> None:
    m = _meaning(store)
    o = _meaning(store, status="needs_owner", role="owner", col="C2")
    with pytest.raises(PermissionDenied):
        rv.approve("column_meaning", o["meaning_id"], ENG)
    with pytest.raises(PermissionDenied):
        rv.approve("column_meaning", m["meaning_id"], NOBODY)
    with pytest.raises(PermissionDenied):
        rv.approve("column_meaning", m["meaning_id"], OWNER)
    assert rv.approve("column_meaning", m["meaning_id"], ENG)["status"] == "approved"
    assert rv.approve("column_meaning", o["meaning_id"], OWNER)["status"] == "approved"


def test_owner_scope_is_enforced(store, rv) -> None:
    o = _meaning(store, status="needs_owner", role="owner", asset="cat.pos.t")
    with pytest.raises(PermissionDenied):
        rv.approve("column_meaning", o["meaning_id"], OWNER)


def test_edit_creates_new_version_and_keeps_ai_original(store, rv) -> None:
    m = _meaning(store)
    new = rv.approve("column_meaning", m["meaning_id"], ENG, edits={"business_name": "Better Name"})
    hist = items.history(store, "column_meaning", m["meaning_id"])
    assert [(h["version"], h["is_current"], h["business_name"]) for h in hist] == [
        (1, 0, "Name"),
        (2, 1, "Better Name"),
    ]
    assert new["status"] == "approved" and new["proposed_by"] == "user:eng@x"
    with pytest.raises(ValueError):
        rv.approve("column_meaning", _meaning(store, col="C9")["meaning_id"], ENG, edits={"status": "x"})


def test_reject_needs_reason_and_is_audited(store, rv) -> None:
    m = _meaning(store)
    with pytest.raises(ValueError):
        rv.reject("column_meaning", m["meaning_id"], ENG, reason=" ")
    rv.reject("column_meaning", m["meaning_id"], ENG, reason="wrong table")
    actions = [a["action"] for a in store.select("gaia_audit_log", {"entity_id": m["meaning_id"]})]
    assert actions == ["propose", "status:rejected"]


def test_send_to_owner_and_note(store, rv) -> None:
    m = _meaning(store)
    r = rv.send_to_owner("column_meaning", m["meaning_id"], ENG, owner="steward@x", note="order or ship?")
    assert r["status"] == "needs_owner" and r["assigned_to"] == "steward@x"
    r = rv.add_note("column_meaning", m["meaning_id"], OWNER, note="ship date")
    assert "ship date" in r["review_note"]


def test_bulk_approve_rules(store, rv) -> None:
    hi = _meaning(store, conf=0.95)
    lo = _meaning(store, conf=0.8, col="C2")
    own = _meaning(store, status="needs_owner", role="owner", conf=0.95, col="C3")
    res = rv.bulk_approve("column_meaning", [hi["meaning_id"], lo["meaning_id"], own["meaning_id"]], ENG)
    assert res.approved == [hi["meaning_id"]]
    assert set(res.skipped) == {lo["meaning_id"], own["meaning_id"]}
    res = rv.bulk_approve("column_meaning", [_meaning(store, col="C4")["meaning_id"]], OWNER)
    assert res.approved == []


def test_bulk_approve_reports_progress(store, rv) -> None:
    """The approve-all bar shows approved vs still to go after every item, never a frozen spinner."""
    ids = [_meaning(store, conf=0.95, col=f"P{i}")["meaning_id"] for i in range(3)]
    ids.append(_meaning(store, conf=0.8, col="P_low")["meaning_id"])
    seen: list[tuple[int, int, int]] = []
    rv.bulk_approve(
        "column_meaning", ids, ENG, progress=lambda r, n: seen.append((len(r.approved), len(r.skipped), n))
    )
    assert seen == [(0, 0, 4), (1, 0, 4), (2, 0, 4), (3, 0, 4), (3, 1, 4)]


def test_bulk_progress_text() -> None:
    from gaia.ui.screens import _bulk_progress_text

    assert (
        _bulk_progress_text(12, 0, 66, "column meanings")
        == "Approved 12 of 66 column meanings · 54 still to go"
    )
    assert _bulk_progress_text(60, 6, 66, "column meanings").endswith("6 skipped · finishing up…")


def test_queue_view_only_includes_installed_modules(store) -> None:
    items.refresh_queue_view(store, ["core"])
    assert "gaia_dq_rules" not in items.queue_view_sql(store, ["core"])
    with pytest.raises(ValueError):
        items.queue_view_sql(store, [])


def test_queue_view_skips_module_tables_not_created_yet(store) -> None:
    # Core setup can run before a module's upgrade adds its new tables.
    class Partial:
        def __getattr__(self, name):
            return getattr(store, name)

        def table_exists(self, name: str) -> bool:
            return name != "gaia_map_branches" and store.table_exists(name)

    sql = items.queue_view_sql(Partial(), ["core", "mapping"])
    assert "gaia_map_branches" not in sql and "gaia_map_joins" in sql


def test_an_owner_can_pass_an_item_to_another_owner_but_not_one_that_is_not_theirs(store) -> None:
    from gaia.services.access import PermissionDenied

    store.insert(
        "gaia_roles",
        [{"principal": p, "principal_type": "user", "role": "owner", "scope_pattern": s, "created_by": "t",
          "created_at": items.now()} for p, s in (("crm@x", "cat.crm.*"), ("erp@x", "cat.erp.*"))],
    )  # fmt: skip
    row = {
        "asset_id": "cat.crm.t", "column_name": "ZIP", "data_type": "string", "business_name": "Zip",
        "description": "D", "pii": "none", "alternatives_json": "[]", "status": "needs_owner", "confidence": 0.5,
        "evidence_json": "[]", "proposed_by": "ai:fake", "proposed_at": items.now(), "assigned_role": "owner",
        "assigned_to": "crm@x",
    }  # fmt: skip
    new = items.add_version(store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose")
    rv, iid = ReviewService(store), str(new["meaning_id"])
    with pytest.raises(PermissionDenied):
        rv.reassign("column_meaning", iid, Actor(name="erp@x"), assigned_to="erp@x", role=Role.OWNER)
    with pytest.raises(PermissionDenied):
        rv.reassign("column_meaning", iid, Actor(name="crm@x"), assigned_to="eng@x", role=Role.ENGINEER)
    assert (
        rv.reassign("column_meaning", iid, Actor(name="crm@x"), assigned_to="b@x", role=Role.OWNER)[
            "assigned_to"
        ]
        == "b@x"
    )
