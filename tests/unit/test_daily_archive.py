"""Daily archive (D-151): sealed rows to JSONL files with a hashed manifest; verify; purge waits for it."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain import evidence
from gaia.jobs.core import job_setup
from gaia.services import archive, audit_chain, history, items


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _sealed(g: Any) -> Any:
    """Three rows written three hours ago, sealed up to the last full hour (rows written after a seal are
    later than its window, as with the real lag)."""
    real = items.now
    then = real() - timedelta(hours=3)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(items, "now", lambda: then)
        for i in range(3):
            items.audit(
                g.store, actor="x@x", actor_type="user", entity_type="t", entity_id=str(i), action="edit"
            )
    now = real()
    assert audit_chain.seal(g.store, actor="test", lag=timedelta(0), now=now)
    return now


def test_archive_writes_files_manifest_and_log(g, tmp_path: Path) -> None:
    now = _sealed(g)
    res = archive.run(g, actor="test", root=tmp_path, now=now)
    assert res.manifest_path and res.archived["gaia_audit_log"] >= 3
    m = json.loads(Path(res.manifest_path).read_bytes())
    assert m["format"] == archive.FORMAT and m["seal"]["seal_hash"] == res.seal_hash
    assert evidence.sha256(Path(res.manifest_path).read_bytes()) == res.manifest_sha256
    log_rows = g.store.select(archive.LOG, {"batch_id": res.batch_id})
    assert {r["table_name"] for r in log_rows} >= {"gaia_audit_log", "gaia_audit_seals"}
    for r in log_rows:
        assert r["row_hash"] == evidence.row_hash(archive.LOG, r)
    assert g.store.select("gaia_audit_log", {"action": "daily_archive"})
    assert archive.watermark(g.store, "gaia_audit_log")
    assert archive.verify_archive(tmp_path, g.store)["ok"]

    again = archive.run(g, actor="test", root=tmp_path, now=now + timedelta(minutes=5))
    assert again.archived.get("gaia_audit_log", 0) == 0  # nothing newly sealed


def test_the_log_names_each_file_when_the_first_table_has_none(g, tmp_path: Path) -> None:
    """Found on the live workspace the night after a reset: nothing was sealed yet, so the first table had no
    file. The log lost the path and checksum of the others, and the audit check called them changed."""
    now = items.now()
    g.store.insert(
        "gaia_profile_history",
        [
            {
                "snapshot_id": "p1",
                "asset_id": "c.s.t",
                "column_name": "x",
                "recorded_at": now - timedelta(hours=3),
            }
        ],
    )
    res = archive.run(g, actor="test", root=tmp_path, now=now)
    rows = {r["table_name"]: r for r in g.store.select(archive.LOG, order_by="archived_at")}
    assert not rows["gaia_audit_seals"]["file_path"] and res.archived["gaia_profile_history"] == 1
    assert rows["gaia_profile_history"]["file_path"] and rows["gaia_profile_history"]["file_sha256"]
    assert all(r["row_hash"] == evidence.row_hash(archive.LOG, r) for r in rows.values())
    assert archive.verify_archive(tmp_path, g.store)["ok"]


def test_verify_finds_a_changed_file(g, tmp_path: Path) -> None:
    res = archive.run(g, actor="test", root=tmp_path, now=_sealed(g))
    m = json.loads(Path(res.manifest_path or "").read_bytes())
    f = next(t for t in m["tables"] if t["table"] == "gaia_audit_log")
    path = tmp_path / f["file"]
    path.write_text(path.read_text().replace('"edit"', '"approve"'))
    out = archive.verify_archive(tmp_path, g.store)
    assert not out["ok"] and any("gaia_audit_log" in p for p in out["problems"])


def test_count_mismatch_fails_and_is_logged(g, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = _sealed(g)
    real = archive._rows_after

    def short(store: Any, table: str, *a: Any) -> list[Any]:
        rows = real(store, table, *a)
        return rows[1:] if table == "gaia_audit_log" else rows

    monkeypatch.setattr(archive, "_rows_after", short)
    with pytest.raises(archive.ArchiveFailed, match="count_mismatch"):
        archive.run(g, actor="test", root=tmp_path, now=now)
    (failed,) = g.store.select(archive.LOG, {"status": "failed"})
    assert "count_mismatch" in failed["error"]
    assert g.store.select("gaia_audit_log", {"action": "daily_archive_failed"})
    assert archive.watermark(g.store, "gaia_audit_log") is None


def test_purge_waits_for_the_archive(g, tmp_path: Path) -> None:
    now = items.now()
    old = now - timedelta(days=g.cfg.audit.history_retention_days + 10)
    for snap, at in (("old1", old), ("old2", old + timedelta(days=1)), ("new", now)):
        history.append_profile(
            g,
            [
                {
                    "asset_id": "a.b.c",
                    "column_name": "A",
                    "data_type": "string",
                    "profile_json": "{}",
                    "profiled_at": at,
                    "run_id": "r",
                }
            ],
            snapshot_id=snap,
        )
    counts = history.purge(g, now)
    assert counts[history.PROFILES] == 0 and counts[f"{history.PROFILES}:kept_unarchived"] >= 2
    archive.run(g, actor="test", root=tmp_path, now=now + timedelta(hours=2))
    assert history.purge(g, now)[history.PROFILES] == 2


def test_archive_job_runs(g, tmp_path: Path) -> None:
    from gaia.jobs.core import job_audit_archive

    out = job_audit_archive(g, root=tmp_path, now=_sealed(g))
    assert g.store.select("gaia_runs", {"job": "gaia-core-audit-archive"})
    assert out
