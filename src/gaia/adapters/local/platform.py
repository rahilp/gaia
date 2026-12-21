"""A tiny stand-in for Unity Catalog metadata: comments, tags, owners, lineage and query history.

Backed by SQLite so publish and drift behave like they would against a real catalog, including
"someone changed this outside GAIA" (``set_column_comment(..., actor=...)``).
"""

from __future__ import annotations

import fnmatch
import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_DDL = """
CREATE TABLE IF NOT EXISTS uc_comments (object_key TEXT PRIMARY KEY, text TEXT, changed_by TEXT, changed_at TEXT);
CREATE TABLE IF NOT EXISTS uc_tags (object_key TEXT, tag_key TEXT, tag_value TEXT, changed_by TEXT,
  changed_at TEXT, PRIMARY KEY (object_key, tag_key));
CREATE TABLE IF NOT EXISTS uc_audit (object_key TEXT, action TEXT, actor TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS uc_metric_views (object_key TEXT PRIMARY KEY, yaml_text TEXT, changed_by TEXT,
  changed_at TEXT);
CREATE TABLE IF NOT EXISTS uc_governance (object_key TEXT PRIMARY KEY, state_json TEXT);
"""


class LocalPlatform:
    def __init__(self, data_dir: str | Path, db_path: str | Path = ":memory:") -> None:
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._db.executescript(_DDL)
        meta_path = self.data_dir / "platform_metadata.json"
        self.meta: dict[str, Any] = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        lineage_path = self.data_dir / "lineage.json"
        self.lineage: dict[str, Any] = (
            json.loads(lineage_path.read_text())
            if lineage_path.exists()
            else {"table_edges": [], "column_edges": []}
        )
        # informational primary keys (asset id -> columns), like Unity Catalog's PRIMARY KEY constraints
        self.primary_keys: dict[str, list[str]] = {
            k.lower(): v for k, v in self.meta.get("primary_keys", {}).items()
        }
        qh = self.data_dir / "query_history.json"
        self.query_history: list[dict[str, str]] = json.loads(qh.read_text()) if qh.exists() else []
        self._seed()

    def _seed(self) -> None:
        if self._db.execute("SELECT COUNT(*) FROM uc_audit").fetchone()[0]:
            return
        for key, text in self.meta.get("column_comments", {}).items():
            self.set_comment(key, text, actor="customer-admin@crunchyfit.example")
        for key, tags in self.meta.get("column_tags", {}).items():
            for k, v in tags.items():
                self.set_tag(key, k, v, actor="customer-admin@crunchyfit.example")

    # comments -----------------------------------------------------------------------------------
    def set_comment(self, key: str, text: str | None, *, actor: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._db.execute(
                "INSERT INTO uc_comments VALUES (?,?,?,?) ON CONFLICT(object_key) DO UPDATE SET "
                "text=excluded.text, changed_by=excluded.changed_by, changed_at=excluded.changed_at",
                [key.lower(), text, actor, now],
            )
            self._db.execute("INSERT INTO uc_audit VALUES (?,?,?,?)", [key.lower(), "comment", actor, now])

    def get_comment(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT text FROM uc_comments WHERE object_key = ?", [key.lower()]
            ).fetchone()
        return row[0] if row else None

    # tags ---------------------------------------------------------------------------------------
    def set_tag(self, key: str, tag: str, value: str, *, actor: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._db.execute(
                "INSERT INTO uc_tags VALUES (?,?,?,?,?) ON CONFLICT(object_key, tag_key) DO UPDATE SET "
                "tag_value=excluded.tag_value, changed_by=excluded.changed_by, changed_at=excluded.changed_at",
                [key.lower(), tag, value, actor, now],
            )
            self._db.execute("INSERT INTO uc_audit VALUES (?,?,?,?)", [key.lower(), "tag", actor, now])

    def get_tags(self, key: str) -> dict[str, str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT tag_key, tag_value FROM uc_tags WHERE object_key = ?", [key.lower()]
            ).fetchall()
        return {k: v for k, v in rows}

    def last_actor(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT actor FROM uc_audit WHERE object_key = ? ORDER BY rowid DESC LIMIT 1", [key.lower()]
            ).fetchone()
        return row[0] if row else None

    def history(self, key: str, limit: int = 50) -> list[tuple[str, str, str]]:
        """(action, actor, at) for the object, newest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT action, actor, at FROM uc_audit WHERE object_key = ? ORDER BY rowid DESC LIMIT ?",
                [key.lower(), limit],
            ).fetchall()
        return [(str(a), str(b), str(c)) for a, b, c in rows]

    # metric views -------------------------------------------------------------------------------
    def set_metric_view(self, key: str, yaml_text: str, *, actor: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._db.execute(
                "INSERT INTO uc_metric_views VALUES (?,?,?,?) ON CONFLICT(object_key) DO UPDATE SET "
                "yaml_text=excluded.yaml_text, changed_by=excluded.changed_by, changed_at=excluded.changed_at",
                [key.lower(), yaml_text, actor, now],
            )
            self._db.execute(
                "INSERT INTO uc_audit VALUES (?,?,?,?)", [key.lower(), "metric_view", actor, now]
            )

    def get_metric_view(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT yaml_text FROM uc_metric_views WHERE object_key = ?", [key.lower()]
            ).fetchone()
        return row[0] if row else None

    def drop_metric_view(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM uc_metric_views WHERE object_key = ?", [key.lower()])

    def list_metric_views(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._db.execute("SELECT object_key FROM uc_metric_views ORDER BY 1")]

    # masks, row filters, grants, owner changes (Governance, D-170) --------------------------------
    def governance(self, asset_id: str) -> dict[str, Any]:
        """{masks, row_filter, grants, owner} of a table; grants start from the demo metadata."""
        with self._lock:
            row = self._db.execute(
                "SELECT state_json FROM uc_governance WHERE object_key = ?", [asset_id.lower()]
            ).fetchone()
        if row:
            return dict(json.loads(row[0]))
        seeded = [
            g
            for pattern, gs in self.meta.get("grants", {}).items()
            if fnmatch.fnmatch(asset_id.lower(), pattern.lower())
            for g in gs
        ]
        return {"grants": seeded}

    def set_governance(self, asset_id: str, state: dict[str, Any], *, actor: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._db.execute(
                "INSERT INTO uc_governance VALUES (?,?) ON CONFLICT(object_key) DO UPDATE SET "
                "state_json=excluded.state_json",
                [asset_id.lower(), json.dumps(state)],
            )
            self._db.execute(
                "INSERT INTO uc_audit VALUES (?,?,?,?)", [asset_id.lower(), "governance", actor, now]
            )

    def unset_tag(self, key: str, tag: str, *, actor: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._db.execute("DELETE FROM uc_tags WHERE object_key = ? AND tag_key = ?", [key.lower(), tag])
            self._db.execute("INSERT INTO uc_audit VALUES (?,?,?,?)", [key.lower(), "tag", actor, now])

    # owners -------------------------------------------------------------------------------------
    def owner_of(self, asset_id: str) -> str | None:
        for pattern, owner in self.meta.get("owners", {}).items():
            if fnmatch.fnmatch(asset_id.lower(), pattern.lower()):
                return str(owner)
        return None
