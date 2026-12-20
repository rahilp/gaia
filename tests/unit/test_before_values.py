"""Before values on every in-place change (D-136): status changes, field updates, mapping project versions."""

from __future__ import annotations

import json
from typing import Any

from slice2_fakes import gaia, proposed_meaning

from gaia.domain.enums import Status
from gaia.services import items

MSTR = "gaia_demo.crm.mbr_mstr"
TARGET = "target: member\ncolumns:\n  - { name: member_id, type: string, business_key: true }\n"
TARGET2 = TARGET + "  - { name: zip, type: string, description: Postal code }\n"


def _last(store: Any, entity_id: str, action: str) -> dict[str, Any]:
    rows = [r for r in store.select("gaia_audit_log", {"entity_id": entity_id, "action": action})]
    return sorted(rows, key=lambda r: str(r["event_at"]))[-1]


def test_status_change_records_every_overwritten_field(store: Any) -> None:
    row = proposed_meaning(store)
    items.set_status(
        store,
        "column_meaning",
        row,
        Status.APPROVED,
        actor="eve@x",
        extra={"reviewer": "eve@x", "review_note": "ok"},
    )
    a = _last(store, row["meaning_id"], "status:approved")
    before, after = json.loads(a["before_json"]), json.loads(a["after_json"])
    assert before["status"] == "proposed" and before["reviewer"] is None and "review_note" in before
    assert after["reviewer"] == "eve@x" and after["review_note"] == "ok"


def test_set_fields_logs_before_and_after_and_skips_no_ops(store: Any) -> None:
    row = proposed_meaning(store)
    out = items.set_fields(
        store,
        "column_meaning",
        row,
        {"publish_error": "comment exists"},
        actor="gaia:x",
        action="publish_error",
    )
    assert out["publish_error"] == "comment exists"
    a = _last(store, row["meaning_id"], "publish_error")
    assert json.loads(a["before_json"])["publish_error"] is None
    assert json.loads(a["after_json"])["publish_error"] == "comment exists"
    items.set_fields(
        store, "column_meaning", out, {"publish_error": "comment exists"}, actor="x", action="again"
    )
    assert not store.select("gaia_audit_log", {"action": "again"})
    (cur,) = store.select("gaia_column_meanings", {"meaning_id": row["meaning_id"]})
    assert cur["publish_error"] == "comment exists"


def _assets(store: Any) -> None:
    store.insert("gaia_assets", [{"asset_id": MSTR, "in_scope": True}])


def test_mapping_project_versions(store: Any) -> None:
    from gaia.services.mapping.project import create_project, set_project_status

    g = gaia(store)
    _assets(store)
    p = create_project(g, "members", TARGET, [MSTR], "ana@x")
    create_project(g, "members", TARGET2, [MSTR], "bob@x", ai_call_id="c9")
    (proj,) = store.select("gaia_map_projects", {"project_id": p.project_id})
    assert proj["created_by"] == "ana@x" and proj["updated_by"] == "bob@x" and int(proj["version"]) == 2
    vers = sorted(
        store.select("gaia_map_project_versions", {"project_id": p.project_id}), key=lambda r: r["version"]
    )
    assert [(int(v["version"]), v["action"], v["changed_by"]) for v in vers] == [
        (1, "create", "ana@x"),
        (2, "update", "bob@x"),
    ]
    assert vers[1]["ai_call_id"] == "c9"
    upd = _last(store, p.project_id, "update")
    before, after = json.loads(upd["before_json"]), json.loads(upd["after_json"])
    assert [c["target_column"] for c in before["target_columns"]] == ["member_id"]
    assert sorted(c["target_column"] for c in after["target_columns"]) == ["member_id", "zip"]
    assert upd["ai_call_id"] == "c9"

    set_project_status(g, p.project_id, "archived", "ana@x")
    arch = _last(store, p.project_id, "archive")
    assert json.loads(arch["before_json"]) == {"status": None, "version": 2}
    assert json.loads(arch["after_json"])["status"] == "archived"
    set_project_status(g, p.project_id, None, "ana@x")  # restore
    vers = sorted(
        store.select("gaia_map_project_versions", {"project_id": p.project_id}), key=lambda r: r["version"]
    )
    assert [(int(v["version"]), v["action"], v["status"]) for v in vers[2:]] == [
        (3, "archive", "archived"),
        (4, "restore", None),
    ]
    (proj,) = store.select("gaia_map_projects", {"project_id": p.project_id})
    assert int(proj["version"]) == 4 and proj["status"] is None


def test_projects_from_before_versioning_get_a_baseline(store: Any) -> None:
    from gaia.services.mapping.project import baseline_versions

    g = gaia(store)
    store.insert(
        "gaia_map_projects",
        [
            {
                "project_id": "p0",
                "name": "old",
                "target_model_yaml": TARGET,
                "sources_json": json.dumps([MSTR]),
            }
        ],
    )
    assert baseline_versions(g, actor="gaia:setup") == 1
    assert baseline_versions(g, actor="gaia:setup") == 0
    (v,) = store.select("gaia_map_project_versions")
    assert (int(v["version"]), v["action"]) == (1, "baseline")
    (p,) = store.select("gaia_map_projects")
    assert int(p["version"]) == 1
