"""Profile and KPI-observation history (D-138): what GAIA saw when it drafted something.

``gaia_profiles`` and ``gaia_kpi_observations`` stay the current view (latest run); every write is also
appended here with a snapshot id, the run and when it was taken. History is not append-only evidence: re-masking
(D-119) updates it, and ``purge`` deletes rows older than ``audit.history_retention_days``, always keeping
the latest one per asset or observation, and never while a legal hold is on.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.enums import ActorType
from gaia.domain.evidence import canonical_time
from gaia.services import items
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

PROFILES = "gaia_profile_history"
OBSERVATIONS = "gaia_kpi_observation_history"
SERVICE = "gaia:history"


def _has(g: Gaia, table: str) -> bool:
    try:
        return bool(g.store.table_exists(table))
    except Exception:
        return False


def append_profile(g: Gaia, rows: list[Row], *, snapshot_id: str, schema_hash: str | None = None) -> int:
    """One history row per profiled column (the rows just written to ``gaia_profiles``, already masked)."""
    if not rows or not _has(g, PROFILES):
        return 0
    now = items.now()
    out = [
        items.existing(
            g.store,
            PROFILES,
            {
                "snapshot_id": snapshot_id,
                "asset_id": r["asset_id"],
                "column_name": r["column_name"],
                "data_type": r.get("data_type"),
                "profile_json": r.get("profile_json"),
                "taken_at": r.get("profiled_at") or now,
                "run_id": r.get("run_id"),
                "schema_hash": schema_hash,
                "recorded_at": now,
            },
        )
        for r in rows
    ]
    g.store.insert(PROFILES, out)
    return len(out)


def append_observations(g: Gaia, rows: list[Row]) -> int:
    """KPI observations just written to the current table (with ``snapshot_id``, ``run_id``, ``taken_at``)."""
    if not rows or not _has(g, OBSERVATIONS):
        return 0
    now = items.now()
    out = [items.existing(g.store, OBSERVATIONS, {**r, "recorded_at": now}) for r in rows]
    g.store.insert(OBSERVATIONS, out)
    return len(out)


def profile_evidence(g: Gaia, asset_ids: list[str]) -> dict[str, Any]:
    """What a prompt drew its profile statistics from, for the AI call manifest: the current snapshot of each
    asset (id, when it was taken, the run). Names and times only."""
    out: dict[str, dict[str, Any]] = {}
    for a in asset_ids:
        try:
            rows = g.store.select("gaia_profiles", {"asset_id": a}, limit=1)
        except Exception:
            rows = []
        if rows:
            r = rows[0]
            out[a] = {
                "snapshot_id": r.get("snapshot_id"),
                "taken_at": canonical_time(r.get("profiled_at")),
                "run_id": r.get("run_id"),
            }
    return {"profiles": out} if out else {}


def snapshots(g: Gaia, asset_id: str) -> list[dict[str, Any]]:
    """The asset's profile snapshots, newest first: id, when, run and column count."""
    if not _has(g, PROFILES):
        return []
    by: dict[str, dict[str, Any]] = {}
    for r in g.store.select(PROFILES, {"asset_id": asset_id}):
        s = by.setdefault(
            str(r["snapshot_id"]),
            {
                "snapshot_id": r["snapshot_id"],
                "taken_at": r.get("taken_at"),
                "run_id": r.get("run_id"),
                "columns": 0,
            },
        )
        s["columns"] += 1
    return sorted(by.values(), key=lambda s: canonical_time(s["taken_at"]) or "", reverse=True)


def baseline(g: Gaia) -> int:
    """Core setup: current profiles with no history snapshot become one snapshot each (``run_id`` baseline)."""
    if not _has(g, PROFILES) or not _has(g, "gaia_profiles"):
        return 0
    seen = {str(r["asset_id"]) for r in g.store.select(PROFILES)}
    by: dict[str, list[Row]] = {}
    for r in g.store.select("gaia_profiles"):
        if str(r["asset_id"]) not in seen:
            by.setdefault(str(r["asset_id"]), []).append(r)
    n = 0
    for asset, rows in by.items():
        sid = items.new_id()
        try:
            g.store.update("gaia_profiles", {"snapshot_id": sid}, {"asset_id": asset})
        except Exception as e:  # before migration core/0012 the column isn't there
            log.warning("profile snapshot id of %s: %s", asset, e)
        n += append_profile(g, [{**r, "run_id": "baseline"} for r in rows], snapshot_id=sid)
    return n


def _latest(rows: list[Row], key: str) -> set[tuple[str, str]]:
    """(snapshot_id, key) of the newest row per key."""
    best: dict[str, tuple[str, str]] = {}
    for r in rows:
        k, t = str(r.get(key)), canonical_time(r.get("taken_at")) or ""
        if k not in best or t > best[k][0]:
            best[k] = (t, str(r["snapshot_id"]))
    return {(sid, k) for k, (_, sid) in best.items()}


def purge(g: Gaia, now: datetime | None = None) -> dict[str, int]:
    """Delete history rows older than the retention setting, keeping the latest row per column of an asset
    (profiles) and per observation; refused while a legal hold is on. Rows go one by one, not whole snapshots:
    a KPI snapshot covers a whole run, and one still-latest observation mustn't keep the rest of it. One
    ``history_purge`` audit row with the counts. Only rows the daily archive has copied are deleted (D-151):
    older ones not yet archived are kept and counted as ``<table>:kept_unarchived``."""
    from gaia.services import archive
    from gaia.services.retention import legal_hold_on

    if legal_hold_on(g):
        raise PermissionError("A legal hold is on: history is kept.")
    now = now or items.now()
    cutoff = canonical_time(now - timedelta(days=g.cfg.audit.history_retention_days)) or ""
    counts: dict[str, int] = {}
    for table, key in ((PROFILES, "asset_id"), (OBSERVATIONS, "obs_id")):
        if not _has(g, table):
            continue
        archived_to = archive.watermark(g.store, table) or ""
        rows = g.store.select(table)
        keep = _latest(rows, key)
        kept_unarchived = 0
        by_snap: dict[str, list[Row]] = {}
        for r in rows:
            by_snap.setdefault(str(r["snapshot_id"]), []).append(r)
        n = 0
        for sid, snap in sorted(by_snap.items()):
            due = [
                r
                for r in snap
                if (canonical_time(r.get("taken_at")) or "") < cutoff and (sid, str(r.get(key))) not in keep
            ]
            old = [
                r for r in due if archived_to and (canonical_time(r.get("recorded_at")) or "") <= archived_to
            ]
            kept_unarchived += len(due) - len(old)
            if not old:
                continue
            if len(old) == len(snap):
                n += int(g.store.delete(table, {"snapshot_id": sid}) or 0)
                continue
            for k in sorted({str(r.get(key)) for r in old}):
                n += int(g.store.delete(table, {"snapshot_id": sid, key: k}) or 0)
        counts[table] = n
        if kept_unarchived:
            counts[f"{table}:kept_unarchived"] = kept_unarchived
    if any(counts.values()):
        items.audit(
            g.store,
            actor=SERVICE,
            actor_type=ActorType.SERVICE,
            entity_type="history",
            entity_id="retention",
            action="history_purge",
            after={"deleted": counts, "older_than": cutoff, "days": g.cfg.audit.history_retention_days},
        )
    return counts
