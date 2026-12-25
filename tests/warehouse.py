"""A SQL warehouse for tests: Gaia's real Delta store sends its statements here, and SQLite answers them. Every
statement is kept with when it ran, so a test can say how many an action takes and how many wait for another."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gaia.adapters.databricks.state import DeltaStateStore

_NAME = re.compile(r"`c`\.`s`\.`(\w+)`")
_CAST = re.compile(r"CAST\((:\w+) AS [^)]*(?:\([^)]*\))?\)")
_GIVEN = re.compile(r"SELECT (?P<n>[^()]*) FROM VALUES (?P<v>.*) AS given\((?P=n)\) WHERE", re.S)


@dataclass
class Sent:
    what: str  # select, update, insert, describe, show, or what else was asked (a job, the customer's data)
    table: str
    sql: str
    params: dict[str, Any]
    began: float
    ended: float
    thread: str

    @property
    def aside(self) -> bool:
        """Sent by work the page doesn't wait for."""
        return self.thread.startswith(("gaia-publish", "gaia-withdraw", "gaia-log", "gaia-aside"))


class Warehouse:
    """``runner`` for ``DeltaStateStore`` over a SQLite file. ``wait``: how long each statement takes, one
    number or by what it is ("" for the rest)."""

    def __init__(
        self, path: str | Path, *, wait: float | Mapping[str, float] = 0.0, max_connections: int = 8
    ) -> None:
        self.max_connections, self.wait = max_connections, wait
        self.sent: list[Sent] = []
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._room = threading.BoundedSemaphore(max_connections)

    def timed(self, what: str, table: str, sql: str, params: Any, do: Any) -> Any:
        began = time.monotonic()
        try:
            time.sleep(
                self.wait.get(what, self.wait.get("", 0.0)) if isinstance(self.wait, Mapping) else self.wait
            )
            return do()
        finally:
            who = threading.current_thread().name
            self.sent.append(Sent(what, table, sql, dict(params or {}), began, time.monotonic(), who))

    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        table = m.group(1) if (m := _NAME.search(sql)) else ""
        what = sql.split(None, 1)[0].lower()
        with self._room:
            return self.timed(what, table, sql, params, lambda: self._answer(sql, dict(params or {})))

    def execute(self, sql: str, params: Mapping[str, Any] | None = None) -> int:
        rows = self.query(sql, params)
        return int(rows[0]["num_affected_rows"]) if rows and "num_affected_rows" in rows[0] else -1

    def _answer(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            if sql.startswith("DESCRIBE TABLE"):
                name = _NAME.search(sql)
                assert name
                got = self._db.execute(f"PRAGMA table_info({name.group(1)})").fetchall()
                if not got:
                    raise RuntimeError(f"[TABLE_OR_VIEW_NOT_FOUND] {name.group(1)}")
                return [{"col_name": r["name"], "data_type": r["type"] or "string"} for r in got]
            if sql.startswith("SHOW TABLES"):
                like = re.search(r"LIKE '(\w+)'", sql)
                got = self._db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
                return [{"tableName": r["name"]} for r in got if like is None or r["name"] == like.group(1)]
            text = _CAST.sub(r"\1", _NAME.sub(r"\1", sql)).replace(" <=> ", " IS ")
            text = _GIVEN.sub(
                r"SELECT \g<n> FROM (WITH g(\g<n>) AS (VALUES \g<v>) SELECT * FROM g) AS given WHERE", text
            )
            text = text.replace("CREATE OR REPLACE VIEW", "CREATE VIEW IF NOT EXISTS")
            cur = self._db.execute(text, params)
            if cur.description is None:
                return [{"num_affected_rows": cur.rowcount}]
            return [dict(r) for r in cur.fetchall()]

    # -- what was sent -----------------------------------------------------------------------------
    def waited_for(self, since: int = 0) -> list[Sent]:
        return [s for s in self.sent[since:] if not s.aside]

    def one_after_another(self, since: int = 0) -> int:
        """The longest row of statements that each began after the one before had ended."""
        row = 0
        at = -1.0
        for s in sorted(self.waited_for(since), key=lambda s: s.ended):
            if s.began >= at:
                row, at = row + 1, s.ended
        return row


def delta(path: str | Path, **kw: Any) -> tuple[DeltaStateStore, Warehouse]:
    w = Warehouse(path, **kw)
    return DeltaStateStore(w, "c", "s"), w
