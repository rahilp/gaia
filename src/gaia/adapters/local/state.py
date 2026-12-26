"""SQLite state store for local runs and tests."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from gaia.adapters.base import NTH, ById, Row, without_nth

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


_ADD_COLUMN = re.compile(r"^ALTER TABLE (\w+) ADD COLUMN (\w+) (\w+);", re.M | re.I)


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad identifier {name!r}")
    return name


def _to_db(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, dict | list):
        return json.dumps(value, default=str)
    return value


class SQLiteStateStore:
    dialect = "sqlite"

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._types: dict[str, dict[str, str]] = {}
        self._tx = 0  # transaction() depth; insert() then runs inside it
        self._conn.execute(
            "PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA foreign_keys=OFF"
        )

    # -- helpers -----------------------------------------------------------------------------------
    @staticmethod
    def _where(where: Row | None) -> tuple[str, list[Any]]:
        if not where:
            return "", []
        clauses, params = [], []
        for col, val in where.items():
            _ident(col)
            if isinstance(val, list | tuple | set | frozenset):
                vals = [_to_db(v) for v in val]
                if not vals:
                    clauses.append("1 = 0")
                    continue
                clauses.append(f"{col} IN ({', '.join('?' for _ in vals)})")
                params.extend(vals)
            elif val is None:
                clauses.append(f"{col} IS NULL")
            else:
                clauses.append(f"{col} = ?")
                params.append(_to_db(val))
        return " WHERE " + " AND ".join(clauses), params

    # -- StateStore --------------------------------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One transaction for the block (re-entrant): an item change and its audit row commit together."""
        with self._lock:
            if self._tx:
                self._tx += 1
                try:
                    yield
                finally:
                    self._tx -= 1
                return
            self._conn.execute("BEGIN")
            self._tx = 1
            try:
                yield
            except BaseException:
                self._tx = 0
                self._conn.execute("ROLLBACK")
                raise
            self._tx = 0
            self._conn.execute("COMMIT")

    def execute_script(self, sql: str) -> None:
        with self._lock:
            assert not self._tx, "execute_script commits implicitly; not inside transaction()"
            now = _ADD_COLUMN.sub(self._unless_there, sql)
            while True:
                try:
                    self._conn.executescript(now)
                    break
                except sqlite3.OperationalError as e:
                    # another process added the column between the look and the script: look again, without it
                    left = _ADD_COLUMN.sub(self._unless_there, sql)
                    if "duplicate column" not in str(e) or left == now:
                        raise
                    now = left
            self._types.clear()

    def _unless_there(self, m: re.Match[str]) -> str:
        """An ADD COLUMN for a column that is there is left out: the script was interrupted and runs again."""
        have = {
            str(r["name"]).lower(): str(r["type"] or "").lower()
            for r in self._conn.execute(f"PRAGMA table_info({_ident(m.group(1))})")
        }
        return "" if have.get(m.group(2).lower()) == m.group(3).lower() else m.group(0)

    def column_types(self, table: str) -> dict[str, str]:
        """Column name (lower case) -> declared type, read once per table."""
        key = _ident(table).lower()
        with self._lock:
            if key in self._types:
                return self._types[key]
            rows = self._conn.execute(f"PRAGMA table_info({key})").fetchall()
            types = {str(r["name"]).lower(): str(r["type"] or "") for r in rows}
            if types:  # a table another connection creates later is read again
                self._types[key] = types
            return types

    def insert(self, table: str, rows: Sequence[Row]) -> None:
        if not rows:
            return
        _ident(table)
        cols = list(dict.fromkeys(c for r in rows for c in r))  # a row may leave out what it has no value for
        for c in cols:
            _ident(c)
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        with self._lock:
            if self._tx:
                self._conn.executemany(sql, [[_to_db(r.get(c)) for c in cols] for r in rows])
                return
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(sql, [[_to_db(r.get(c)) for c in cols] for r in rows])
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def insert_if_absent(self, table: str, row: Row, key: Sequence[str]) -> bool:
        """One statement, so no other writer's row can arrive between the look and the insert."""
        _ident(table)
        cols = [_ident(c) for c in row]
        if any(row.get(k) is None for k in key):
            raise ValueError(f"{table}: a key column has no value")
        there = " AND ".join(f"{_ident(k)} = ?" for k in key)
        sql = (
            f"INSERT INTO {table} ({', '.join(cols)}) SELECT {', '.join('?' for _ in cols)} "
            f"WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE {there})"
        )
        params = [_to_db(row[c]) for c in cols] + [_to_db(row[k]) for k in key]
        with self._lock:
            return self._conn.execute(sql, params).rowcount == 1

    def insert_absent(self, table: str, rows: Sequence[Row], key: Sequence[str]) -> list[bool]:
        with self.transaction():
            return [self.insert_if_absent(table, r, key) for r in rows]

    def select(
        self,
        table: str,
        where: Row | None = None,
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        _ident(table)
        clause, params = self._where(where)
        sql = f"SELECT * FROM {table}{clause}"
        if order_by:
            for part in order_by.split(","):
                bits = part.strip().split()
                _ident(bits[0])
                if len(bits) > 1 and bits[1].upper() not in ("ASC", "DESC"):
                    raise ValueError(order_by)
            sql += f" ORDER BY {order_by}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def select_window(
        self,
        table: str,
        where: Row | None = None,
        *,
        column: str,
        since: Any = None,
        until: Any = None,
        order_by: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        newest_per: Sequence[str] = (),
    ) -> list[Row]:
        """Rows with ``since <= column < until`` (either bound optional). Times are compared as instants
        (stored ISO text varies in form), with an exact check after SQLite's millisecond-precision filter."""
        from gaia.domain.evidence import canonical_time

        _ident(table)
        _ident(column)
        clause, params = self._where(where)
        conds = []
        lo, hi = canonical_time(since), canonical_time(until)
        if lo:
            conds.append(f"julianday({column}) >= julianday(?) - 0.00002")
            params.append(lo)
        if hi:
            conds.append(f"julianday({column}) < julianday(?) + 0.00002")
            params.append(hi)
        if conds:
            clause = (clause + " AND " if clause else " WHERE ") + " AND ".join(conds)
        sql = f"SELECT * FROM {table}{clause}"
        if newest_per:  # only the latest row by ``column`` of each
            by = ", ".join(_ident(c) for c in newest_per)
            sql = (
                f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {by} ORDER BY {column} DESC) AS {NTH} "
                f"FROM {table}{clause}) AS numbered WHERE {NTH} = 1"
            )
        if order_by:
            for part in order_by.split(","):
                bits = part.strip().split()
                _ident(bits[0])
                if len(bits) > 1 and bits[1].upper() not in ("ASC", "DESC"):
                    raise ValueError(order_by)
            sql += f" ORDER BY {order_by}"
        with self._lock:
            rows = without_nth([dict(r) for r in self._conn.execute(sql, params).fetchall()])
        if lo or hi:
            rows = [
                r
                for r in rows
                if (t := canonical_time(r.get(column))) is not None
                and (not lo or t >= lo)
                and (not hi or t < hi)
            ]
        start = int(offset or 0)
        return rows[start : start + int(limit)] if limit is not None else rows[start:]

    def update(self, table: str, values: Row, where: Row) -> int:
        _ident(table)
        sets, given = [], []
        for c, v in values.items():
            if isinstance(v, ById):
                whens = " ".join("WHEN ? THEN ?" for _ in v.values)
                sets.append(f"{_ident(c)} = CASE {_ident(v.column)} {whens} END")
                given += [_to_db(x) for pair in v.values.items() for x in pair]
            else:
                sets.append(f"{_ident(c)} = ?")
                given.append(_to_db(v))
        clause, params = self._where(where)
        with self._lock:
            cur = self._conn.execute(f"UPDATE {table} SET {', '.join(sets)}{clause}", given + params)
            return cur.rowcount

    def delete(self, table: str, where: Row) -> int:
        _ident(table)
        clause, params = self._where(where)
        with self._lock:
            return self._conn.execute(f"DELETE FROM {table}{clause}", params).rowcount

    def create_or_replace_view(self, name: str, select_sql: str) -> None:
        _ident(name)
        with self._lock:
            assert not self._tx, "executescript commits implicitly; not inside transaction()"
            self._conn.executescript(f"DROP VIEW IF EXISTS {name}; CREATE VIEW {name} AS {select_sql};")

    def table_exists(self, name: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", [name]
            ).fetchone()
        return row is not None

    def qualified(self, name: str) -> str:
        return _ident(name)

    def raw_query(self, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        """Local-only escape hatch for tests and the demo report."""
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, list(params)).fetchall()]
