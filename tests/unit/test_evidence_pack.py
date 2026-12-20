"""Per-item evidence pack (D-147): one zip with history, events, AI, access, hashes and a manifest; no values."""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia, proposed_meaning

from gaia.domain import Actor, evidence
from gaia.jobs.core import job_setup
from gaia.services import access_log, evidence_pack, items

ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])


@pytest.fixture()
def g(store) -> Any:
    access_log.DEDUPE.clear()
    gg = gaia(store)
    job_setup(gg, "core")
    yield gg
    access_log.DEDUPE.clear()


def _files(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n.split("/", 1)[1]: z.read(n) for n in z.namelist()}


def test_pack_contents_and_manifest(g) -> None:
    m = proposed_meaning(g.store, col="ZIP")
    items.audit(
        g.store,
        actor="eng@x",
        actor_type="user",
        entity_type="column_meaning",
        entity_id=m["meaning_id"],
        action="edit",
        before={"samples": ["30301"]},
        after={"samples": ["30302"]},
    )
    res = evidence_pack.build(g, "column_meaning", m["meaning_id"], actor=ADMIN.name)
    files = _files(res.data)
    assert {"manifest.json", "item/versions.jsonl", "events/audit_log.jsonl", "README.txt"} <= set(files)
    assert {"verify/row_hashes.json", "verify/status.json", "ai/calls.jsonl"} <= set(files)
    manifest = json.loads(files["manifest.json"])
    assert manifest["format"] == evidence_pack.FORMAT and manifest["values_included"] is False
    assert manifest["item"]["id"] == m["meaning_id"]
    for f in manifest["files"]:
        assert evidence.sha256(files[f["path"]]) == f["sha256"]
    assert manifest["row_hash_summary"]["mismatched"] == 0
    blob = b"".join(files.values())
    assert b"30301" not in blob and b"30302" not in blob
    assert res.sha256 == evidence.sha256(res.data)
    again = evidence_pack.build(g, "column_meaning", m["meaning_id"], actor=ADMIN.name, now=None)
    assert set(_files(again.data)) == set(files)


def test_unknown_item_refused(g) -> None:
    with pytest.raises(KeyError):
        evidence_pack.build(g, "column_meaning", "nope", actor=ADMIN.name)
    with pytest.raises(KeyError):
        evidence_pack.build(g, "no_such_type", "x", actor=ADMIN.name)


def test_pack_from_the_app_is_logged_and_guarded(g) -> None:
    from gaia.ui.model import AppModel

    m = proposed_meaning(g.store, col="ZIP")
    data = AppModel(g, ADMIN, session_id="s").evidence_pack("column_meaning", m["meaning_id"])
    (row,) = g.store.select("gaia_export_log", {"what": "evidence_pack"})
    assert row["sha256"] == evidence.sha256(data) and row["includes_values"] == 0
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER, session_id="s").evidence_pack("column_meaning", m["meaning_id"])
    assert g.store.select("gaia_audit_log", {"action": "denied:evidence_pack"})
