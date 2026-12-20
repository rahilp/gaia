"""Drift attribution (D-137): who changed a published value and when, from platform history; tag drift."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from slice2_fakes import gaia, proposed_meaning

from gaia.adapters.local.context import LocalPublisher
from gaia.adapters.local.platform import LocalPlatform
from gaia.domain.enums import Status
from gaia.services import items
from gaia.services.drift import attribute, detect_drift
from gaia.services.publish import publish_column_meaning, resolve_drift

MSTR = "gaia_demo.crm.mbr_mstr"


def _published(tmp_path: Path, store: Any, **cfg: Any) -> tuple[Any, LocalPlatform, dict[str, Any]]:
    g = gaia(store, **cfg)
    platform = LocalPlatform(tmp_path)
    g.publisher = LocalPublisher(platform, principal="gaia-sp")
    row = proposed_meaning(store, col="ZIP")
    row = items.set_status(store, "column_meaning", row, Status.APPROVED, actor="eve@x")
    row = publish_column_meaning(g, row)
    assert row["status"] == Status.PUBLISHED.value
    return g, platform, row


def _events(store: Any) -> list[dict[str, Any]]:
    return store.select("gaia_drift_events")


def test_publish_is_a_platform_write(tmp_path: Path, store: Any) -> None:
    _published(tmp_path, store)
    outcomes = [
        r["outcome"] for r in store.select("gaia_audit_log", {"action": "platform:set_column_comment"})
    ]
    assert sorted(outcomes) == ["attempt", "done"]


def test_comment_drift_names_who_and_when(tmp_path: Path, store: Any) -> None:
    g, platform, _ = _published(tmp_path, store)
    platform.set_comment(f"{MSTR}.ZIP", "Zip: hand edited", actor="jane@x")
    assert detect_drift(g).drifted == 1
    (ev,) = _events(store)
    assert ev["changed_by"] == "jane@x" and ev["changed_at"]
    assert ev["changed_by_source"] == "local_audit" and ev["drift_kind"] == "comment"
    prop = items.get_current(store, "column_meaning", ev["entity_id"])
    assert prop is not None and prop["proposed_by"] == "drift:jane@x"


def test_attribution_unknown_without_history(store: Any) -> None:
    class NoHistory:
        def last_changed_by(self, *a: Any) -> None:
            return None

    g = gaia(store)
    g.publisher = NoHistory()
    from gaia.domain.assets import AssetRef

    assert attribute(g, AssetRef.parse(MSTR), "ZIP") == {
        "changed_by": None,
        "changed_at": None,
        "changed_by_source": "unknown",
    }


def test_tag_drift_is_detected_and_proposed(tmp_path: Path, store: Any) -> None:
    g, platform, row = _published(tmp_path, store, publish__write_tags=True)
    assert json.loads(row["published_tags_json"]) == {"gaia_semantic_type": "other", "gaia_pii": "none"}
    tags = [r["outcome"] for r in store.select("gaia_audit_log", {"action": "platform:set_column_tags"})]
    assert sorted(tags) == ["attempt", "done"]
    platform.set_tag(f"{MSTR}.ZIP", "gaia_pii", "indirect", actor="tom@x")
    assert detect_drift(g).drifted == 1
    (ev,) = _events(store)
    assert ev["drift_kind"] == "tags" and ev["changed_by"] == "tom@x"
    prop = items.get_current(store, "column_meaning", ev["entity_id"])
    assert prop is not None and prop["pii"] == "indirect" and prop["status"] == Status.PROPOSED.value


def test_resolution_keeps_who_changed_it(tmp_path: Path, store: Any) -> None:
    g, platform, row = _published(tmp_path, store)
    platform.set_comment(f"{MSTR}.ZIP", "Zip: hand edited", actor="jane@x")
    detect_drift(g)
    assert resolve_drift(g, row["meaning_id"], "olive@x", resolution="kept") == 1
    (ev,) = _events(store)
    assert ev["status"] == "resolved" and ev["changed_by"] == "jane@x"
    assert ev["resolved_by"] == "olive@x" and ev["resolution"] == "kept" and ev["resolved_at"]
    (a,) = store.select("gaia_audit_log", {"entity_type": "drift_event", "action": "resolved"})
    assert json.loads(a["before_json"])["status"] == "open"


def test_gaias_own_changes_are_never_blamed(tmp_path: Path, store: Any) -> None:
    g, platform, _ = _published(tmp_path, store)
    platform.set_comment(f"{MSTR}.ZIP", "Zip: written by another gaia process", actor="gaia-sp")
    detect_drift(g)
    (ev,) = _events(store)
    assert ev["changed_by"] is None and ev["changed_by_source"] == "unknown"
