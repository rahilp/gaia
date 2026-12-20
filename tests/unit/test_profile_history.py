"""Profile and KPI-observation history (D-138): appended per run, baselined, purged by retention, re-masked."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.services import history, items

ASSET = "gaia_demo.crm.mbr_mstr"


def _profile(col: str, at: Any, **kw: Any) -> dict[str, Any]:
    return {
        "asset_id": ASSET,
        "column_name": col,
        "data_type": "string",
        "profile_json": json.dumps({"null_ratio": 0.1, **kw}),
        "profiled_at": at,
        "run_id": "r1",
    }


def test_each_run_is_one_snapshot(store: Any) -> None:
    g = gaia(store)
    now = items.now()
    history.append_profile(g, [_profile("A", now), _profile("B", now)], snapshot_id="s1", schema_hash="h")
    history.append_profile(g, [_profile("A", now + timedelta(days=1))], snapshot_id="s2")
    snaps = history.snapshots(g, ASSET)
    assert [s["snapshot_id"] for s in snaps] == ["s2", "s1"]
    assert [s["columns"] for s in snaps] == [1, 2]


def test_baseline_snapshots_current_profiles_once(store: Any) -> None:
    g = gaia(store)
    store.insert("gaia_profiles", [_profile("A", items.now())])
    assert history.baseline(g) == 1
    assert history.baseline(g) == 0  # idempotent
    (h,) = store.select("gaia_profile_history")
    assert h["run_id"] == "baseline"
    (p,) = store.select("gaia_profiles")
    assert p["snapshot_id"] == h["snapshot_id"]
    ev = history.profile_evidence(g, [ASSET])
    assert ev["profiles"][ASSET]["snapshot_id"] == h["snapshot_id"]


def test_purge_keeps_the_latest_and_recent(store: Any, tmp_path: Any) -> None:
    from gaia.services import archive

    g = gaia(store)
    now = items.now()
    old = now - timedelta(days=g.cfg.audit.history_retention_days + 10)
    history.append_profile(g, [_profile("A", old)], snapshot_id="old1")
    history.append_profile(g, [_profile("A", old + timedelta(days=1))], snapshot_id="old2")
    history.append_profile(g, [_profile("A", now)], snapshot_id="new")
    archive.run(g, actor="test", root=tmp_path, now=now + timedelta(hours=2))  # only archived rows are purged
    counts = history.purge(g, now)
    assert counts[history.PROFILES] == 2
    assert {r["snapshot_id"] for r in store.select(history.PROFILES)} == {"new"}
    (a,) = store.select("gaia_audit_log", {"action": "history_purge"})
    assert json.loads(a["after_json"])["deleted"][history.PROFILES] == 2


def test_purge_never_deletes_an_assets_only_snapshot(store: Any) -> None:
    g = gaia(store)
    old = items.now() - timedelta(days=g.cfg.audit.history_retention_days + 10)
    history.append_profile(g, [_profile("A", old)], snapshot_id="only")
    assert history.purge(g)[history.PROFILES] == 0
    assert store.select(history.PROFILES)


def test_purge_refused_under_legal_hold(store: Any) -> None:
    g = gaia(store)
    g.cfg.audit.legal_hold = True
    with pytest.raises(PermissionError):
        history.purge(g)


def test_observation_history(store: Any) -> None:
    g = gaia(store)
    row = {
        "obs_id": "o1",
        "source_type": "query_history",
        "raw_name": "members",
        "usage_count": 3,
        "snapshot_id": "k1",
        "run_id": "r1",
        "taken_at": items.now(),
    }
    assert history.append_observations(g, [row]) == 1
    (h,) = store.select(history.OBSERVATIONS)
    assert h["snapshot_id"] == "k1" and h["recorded_at"]


def test_history_table_is_retention_configured() -> None:
    from gaia.domain.config import AuditConfig

    assert AuditConfig().history_retention_days == 2190  # 6 years
