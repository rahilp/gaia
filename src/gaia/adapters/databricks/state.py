"""GAIA's own tables as Delta tables in ``<catalog>.<schema>`` (spec 8.3, Appendix B)."""

from __future__ import annotations

import json
import random
import re
import threading
import time
from collections.abc import Callable, Collection, Sequence
from datetime import date, datetime
from enum import Enum
from typing import Any

from gaia.adapters.base import NTH, ById, Row, without_nth
from gaia.adapters.databricks.sql import SqlRunner, plain_ident, quote_name, split_statements
from gaia.domain.evidence import ARCHIVE_INFIX

# Rows per INSERT statement; keeps statements and parameter lists a sensible size.
INSERT_BATCH = 200
# Table schemas are cached this long, so a running app sees columns a newer setup added (D-111).
TYPES_TTL_S = 600.0
_TABLE_REF = re.compile(r"\$\{catalog\}\.\$\{schema\}\.(\w+)")
_ADD_COLUMNS = re.compile(r"\s*ALTER TABLE (\S+) ADD COLUMNS \(([^()]*)\)\s*", re.I)
# What Delta answers when a statement that read the table lost to another writer's commit. Nothing of the
# statement was written, so it is run again and then sees what the other one wrote (D-242).
_LOST_TO_ANOTHER = re.compile(
    r"DELTA_CONCURRENT_(APPEND|DELETE_READ|DELETE_DELETE|WRITE)|DELTA_(METADATA|PROTOCOL)_CHANGED|"
    r"Concurrent(Append|DeleteRead|DeleteDelete|Write)Exception|(Metadata|Protocol)ChangedException"
)
# Delta checks a statement that has a subquery against everything written to its table meanwhile, not row by
# row, so two jobs that save different items into one table at once keep meeting. Each waits longer every
# time, about a quarter of a minute in all, before the clash is passed on.
CONFLICT_TRIES = 12
CONFLICT_WAIT_S = 0.1  # at most, before the second try; doubles up to CONFLICT_WAIT_MAX_S
CONFLICT_WAIT_MAX_S = 2.0


def _to_param(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict | list):
        return json.dumps(value, default=str)
    return value


class DeltaStateStore:
    dialect = "databricks"

    def __init__(
        self,
        runner: SqlRunner,
        catalog: str,
        schema: str,
        *,
        audit_schema: tuple[str, str] | None = None,
        routed: Collection[str] = (),
        audit_owner: str = "",
    ) -> None:
        """``audit_schema``: where the ``routed`` tables (append-only evidence) and purge archives live (D-105)."""
        self.runner = runner
        self.catalog = catalog
        self.schema = schema
        self.audit_schema = audit_schema
        self.routed = {t.lower() for t in routed}
        self.audit_owner = audit_owner
        self._types: dict[str, dict[str, str]] = {}
        self._types_at: dict[str, float] = {}
        self._exists: set[str] = set()
        self._lock = threading.RLock()
        # How many reads may run at once (D-204): a Spark session takes one at a time.
        self.parallel_reads = int(getattr(runner, "max_connections", 1))

    # -- helpers -----------------------------------------------------------------------------------
    def _home(self, name: str) -> tuple[str, str]:
        key = name.lower()
        if self.audit_schema and (key in self.routed or ARCHIVE_INFIX in key):
            return self.audit_schema
        return self.catalog, self.schema

    def is_routed(self, name: str) -> bool:
        return self._home(name) != (self.catalog, self.schema)

    def qualified(self, name: str) -> str:
        return quote_name(*self._home(name), plain_ident(name))

    def column_types(self, table: str) -> dict[str, str]:
        """Column name (lower case) -> SQL type, read once per table and again after ``TYPES_TTL_S``."""
        key = table.lower()
        with self._lock:
            if key in self._types and time.monotonic() - self._types_at.get(key, 0.0) <= TYPES_TTL_S:
                return self._types[key]
        # Asked outside the lock, so reads of different tables don't wait for each other
        types: dict[str, str] = {}
        for r in self.runner.query(f"DESCRIBE TABLE {self.qualified(table)}"):
            name = str(r.get("col_name") or "")
            if not name or name.startswith("#"):
                break  # partition / detail sections follow a blank or '#' row
            types[name.lower()] = str(r.get("data_type") or "string")
        with self._lock:
            self._types[key] = types
            self._types_at[key] = time.monotonic()
        return types

    def _cast(self, table: str, col: str, pname: str) -> str:
        t = self.column_types(table).get(col.lower())
        if t is None:
            raise KeyError(f"{table} has no column {col}")
        if t.lower() == "string":
            return f"CAST(:{pname} AS STRING)"
        return f"CAST(:{pname} AS {t})"

    def _where(self, table: str, where: Row | None, params: dict[str, Any]) -> str:
        if not where:
            return ""
        clauses = []
        for col, val in where.items():
            plain_ident(col)
            if isinstance(val, list | tuple | set | frozenset):
                vals = list(val)
                if not vals:
                    clauses.append("1 = 0")
                    continue
                names = []
                for v in vals:
                    p = f"w{len(params)}"
                    params[p] = _to_param(v)
                    names.append(self._cast(table, col, p))
                clauses.append(f"{col} IN ({', '.join(names)})")
            elif val is None:
                clauses.append(f"{col} IS NULL")
            else:
                p = f"w{len(params)}"
                params[p] = _to_param(val)
                clauses.append(f"{col} = {self._cast(table, col, p)}")
        return " WHERE " + " AND ".join(clauses)

    def _settled(self, run: Callable[[], int]) -> int:
        """``run``, and again while another writer's commit keeps coming first. Only for a statement that
        reads the table (UPDATE, DELETE, an INSERT with a condition): Delta refuses those whole."""
        tries = 0
        while True:
            tries += 1
            try:
                return run()
            except Exception as e:
                if tries >= CONFLICT_TRIES or not _LOST_TO_ANOTHER.search(str(e)):
                    raise
            time.sleep(
                random.uniform(0.5, 1.0) * min(CONFLICT_WAIT_MAX_S, CONFLICT_WAIT_S * 2 ** (tries - 1))
            )

    # -- StateStore --------------------------------------------------------------------------------
    def execute_script(self, sql: str) -> None:
        # Each table goes to its home schema (audit tables may live elsewhere), then any other placeholder.
        text = _TABLE_REF.sub(lambda m: self.qualified(m.group(1)), sql)
        text = text.replace("${catalog}", f"`{self.catalog}`").replace("${schema}", f"`{self.schema}`")
        for stmt in split_statements(text):
            try:
                self.runner.execute(stmt)
            except Exception as e:
                self._add_missing(stmt, e)
        with self._lock:
            self._types.clear()
            self._exists.clear()

    def _add_missing(self, stmt: str, error: Exception) -> None:
        """A script that was interrupted runs again from its start, and then ADD COLUMNS fails on the columns that
        are there. Adds the ones that aren't. Anything else that went wrong is raised as it was."""
        m = _ADD_COLUMNS.fullmatch(stmt)
        if m is None:
            raise error
        want = dict(c.split(None, 1) for c in (p.strip() for p in m.group(2).split(",")) if " " in c)
        have: dict[str, str] = {}
        try:
            for r in self.runner.query(f"DESCRIBE TABLE {m.group(1)}"):
                name = str(r.get("col_name") or "")
                if not name or name.startswith("#"):
                    break
                have[name.lower()] = str(r.get("data_type") or "").lower()
        except Exception:
            raise error from None
        there = {c for c in want if c.lower() in have}
        if not there or any(have[c.lower()] != want[c].strip().lower() for c in there):
            raise error
        if missing := [f"{c} {t}" for c, t in want.items() if c not in there]:
            self.runner.execute(f"ALTER TABLE {m.group(1)} ADD COLUMNS ({', '.join(missing)})")

    def insert(self, table: str, rows: Sequence[Row]) -> None:
        if not rows:
            return
        cols = list(dict.fromkeys(c for r in rows for c in r))  # a row may leave out what it has no value for
        for c in cols:
            plain_ident(c)
        for start in range(0, len(rows), INSERT_BATCH):
            params: dict[str, Any] = {}
            tuples = []
            for i, r in enumerate(rows[start : start + INSERT_BATCH]):
                vals = []
                for j, c in enumerate(cols):
                    p = f"p{i}_{j}"
                    params[p] = _to_param(r.get(c))
                    vals.append(self._cast(table, c, p))
                tuples.append(f"({', '.join(vals)})")
            self.runner.execute(
                f"INSERT INTO {self.qualified(table)} ({', '.join(cols)}) VALUES {', '.join(tuples)}", params
            )

    def insert_if_absent(self, table: str, row: Row, key: Sequence[str]) -> bool:
        """One statement that reads the table and inserts. A plain INSERT never conflicts with another, which
        is how one item version came to be in its table twice. Delta refuses the later of two of these that
        commit at the same moment, and run again it finds the other's row and inserts nothing (D-242)."""
        cols = list(row)
        if any(row.get(k) is None for k in key):
            raise ValueError(f"{table}: a key column has no value")
        params: dict[str, Any] = {}
        vals = []
        for j, c in enumerate(cols):
            plain_ident(c)
            params[f"p{j}"] = _to_param(row[c])
            vals.append(self._cast(table, c, f"p{j}"))
        there = self._where(table, {k: row[k] for k in key}, params)
        name = self.qualified(table)
        sql = (
            f"INSERT INTO {name} ({', '.join(cols)}) SELECT {', '.join(vals)} "
            f"WHERE NOT EXISTS (SELECT 1 FROM {name}{there})"
        )
        n = self._settled(lambda: self.runner.execute(sql, params))
        if n >= 0:
            return n > 0
        return self._holds(
            table, row
        )  # the engine didn't say how many rows went in (Spark outside Databricks)

    def _holds(self, table: str, row: Row) -> bool:
        """A row that holds everything ``row`` does is there."""
        same: dict[str, Any] = {}
        held = []
        for j, c in enumerate(row):
            same[f"s{j}"] = _to_param(row[c])
            held.append(f"{plain_ident(c)} <=> {self._cast(table, c, f's{j}')}")
        sql = f"SELECT 1 FROM {self.qualified(table)} WHERE {' AND '.join(held)} LIMIT 1"
        return bool(self.runner.query(sql, same))

    def insert_absent(self, table: str, rows: Sequence[Row], key: Sequence[str]) -> list[bool]:
        """One statement per batch, refused and run again as a whole like ``insert_if_absent``. Only when fewer
        rows went in than were given is each one looked up, to say which."""
        if any(r.get(k) is None for r in rows for k in key):
            raise ValueError(f"{table}: a key column has no value")
        if len({tuple(str(r[k]) for k in key) for r in rows}) < len(rows):
            raise ValueError(f"{table}: two rows have the same key")
        cols = list(dict.fromkeys(c for r in rows for c in r))
        name, names = self.qualified(table), ", ".join(plain_ident(c) for c in cols)
        same = " AND ".join(f"there.{plain_ident(k)} = given.{k}" for k in key)
        out: list[bool] = []
        for start in range(0, len(rows), INSERT_BATCH):
            batch = [{c: r.get(c) for c in cols} for r in rows[start : start + INSERT_BATCH]]
            params: dict[str, Any] = {}
            tuples = []
            for i, r in enumerate(batch):
                vals = []
                for j, c in enumerate(cols):
                    params[f"p{i}_{j}"] = _to_param(r[c])
                    vals.append(self._cast(table, c, f"p{i}_{j}"))
                tuples.append(f"({', '.join(vals)})")
            sql = (
                f"INSERT INTO {name} ({names}) SELECT {names} FROM VALUES {', '.join(tuples)} "
                f"AS given({names}) WHERE NOT EXISTS (SELECT 1 FROM {name} AS there WHERE {same})"
            )
            n = self._settled(lambda sql=sql, params=params: self.runner.execute(sql, params))  # type: ignore[misc]
            out += [True] * len(batch) if n == len(batch) else [self._holds(table, r) for r in batch]
        return out

    def select(
        self,
        table: str,
        where: Row | None = None,
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        params: dict[str, Any] = {}
        sql = f"SELECT * FROM {self.qualified(table)}{self._where(table, where, params)}"
        if order_by:
            for part in order_by.split(","):
                bits = part.strip().split()
                plain_ident(bits[0])
                if len(bits) > 1 and bits[1].upper() not in ("ASC", "DESC"):
                    raise ValueError(order_by)
            sql += f" ORDER BY {order_by}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return self.runner.query(sql, params or None)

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
        """Rows with ``since <= column < until`` (either bound optional), compared as timestamps."""
        plain_ident(column)
        params: dict[str, Any] = {}
        clause = self._where(table, where, params)
        conds = []
        for op, v in ((">=", since), ("<", until)):
            if v is None or v == "":
                continue
            p = f"t{len(params)}"
            params[p] = _to_param(v)
            conds.append(f"{column} {op} CAST(:{p} AS TIMESTAMP)")
        if conds:
            clause = (clause + " AND " if clause else " WHERE ") + " AND ".join(conds)
        sql = f"SELECT * FROM {self.qualified(table)}{clause}"
        if newest_per:  # only the latest row by ``column`` of each
            by = ", ".join(plain_ident(c) for c in newest_per)
            sql = (
                f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {by} ORDER BY {column} DESC) AS {NTH} "
                f"FROM {self.qualified(table)}{clause}) AS numbered WHERE {NTH} = 1"
            )
        if order_by:
            for part in order_by.split(","):
                bits = part.strip().split()
                plain_ident(bits[0])
                if len(bits) > 1 and bits[1].upper() not in ("ASC", "DESC"):
                    raise ValueError(order_by)
            sql += f" ORDER BY {order_by}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
        return without_nth(self.runner.query(sql, params or None))

    def update(self, table: str, values: Row, where: Row) -> int:
        params: dict[str, Any] = {}
        sets = []
        for c, v in values.items():
            plain_ident(c)
            if isinstance(v, ById):
                whens = []
                for k, x in v.values.items():
                    pk, px = f"k{len(params)}", f"v{len(params) + 1}"
                    params[pk], params[px] = _to_param(k), _to_param(x)
                    whens.append(f"WHEN {self._cast(table, v.column, pk)} THEN {self._cast(table, c, px)}")
                sets.append(f"{c} = CASE {plain_ident(v.column)} {' '.join(whens)} END")
                continue
            p = f"v{len(params)}"
            params[p] = _to_param(v)
            sets.append(f"{c} = {self._cast(table, c, p)}")
        clause = self._where(table, where, params)
        sql = f"UPDATE {self.qualified(table)} SET {', '.join(sets)}{clause}"
        return self._settled(lambda: self.runner.execute(sql, params))

    def delete(self, table: str, where: Row) -> int:
        params: dict[str, Any] = {}
        clause = self._where(table, where, params)
        sql = f"DELETE FROM {self.qualified(table)}{clause}"
        return self._settled(lambda: self.runner.execute(sql, params or None))

    def create_or_replace_view(self, name: str, select_sql: str) -> None:
        self.runner.execute(f"CREATE OR REPLACE VIEW {self.qualified(name)} AS {select_sql}")
        with self._lock:
            self._exists.add(name.lower())

    def table_exists(self, name: str) -> bool:
        key = name.lower()
        with self._lock:
            if key in self._exists:
                return True
        try:
            rows = self.runner.query(
                f"SHOW TABLES IN {quote_name(*self._home(name))} LIKE '{plain_ident(name)}'"
            )
        except Exception as e:  # schema not created yet
            if "SCHEMA_NOT_FOUND" in str(e) or "not found" in str(e).lower():
                return False
            raise
        found = any(str(r.get("tableName", "")).lower() == key for r in rows)
        if found:
            with self._lock:
                self._exists.add(key)
        return found

    def look_up_tables(self) -> None:
        """Learn which of GAIA's tables exist with one statement per schema, not one per table (D-204)."""
        homes = {(self.catalog, self.schema), *([self.audit_schema] if self.audit_schema else [])}
        for home in sorted(homes):
            rows = self.runner.query(f"SHOW TABLES IN {quote_name(*home)}")
            names = {str(r.get("tableName", "")).lower() for r in rows}
            with self._lock:
                self._exists |= {n for n in names if n and self._home(n) == home}

    def forget_tables(self) -> None:
        """Look again at which tables exist: a demo reset replaced them while this process was running."""
        with self._lock:
            self._exists.clear()

    def ensure_schema(self) -> None:
        self.runner.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_name(self.catalog, self.schema)}")

    def audit_schema_ready(self) -> bool:
        """False when audit.audit_schema is set but the admin hasn't created it yet (grant script, section 1b)."""
        if not self.audit_schema:
            return True
        cat, sch = self.audit_schema
        rows = self.runner.query(f"SHOW SCHEMAS IN {quote_name(cat)} LIKE '{plain_ident(sch)}'")
        return any(str(next(iter(r.values()), "")).lower() == sch.lower() for r in rows)

    def table_history(self, name: str) -> list[Row]:
        """``DESCRIBE HISTORY``: every commit with its operation and parameters (audit verify, D-104)."""
        return self.runner.query(f"DESCRIBE HISTORY {self.qualified(name)}")

    def table_properties(self, name: str) -> dict[str, str]:
        """``SHOW TBLPROPERTIES``: key -> value (audit verify checks append-only and retention, D-104)."""
        return {
            str(r.get("key")): str(r.get("value"))
            for r in self.runner.query(f"SHOW TBLPROPERTIES {self.qualified(name)}")
        }

    def table_owner(self, name: str) -> str | None:
        for r in self.runner.query(f"DESCRIBE TABLE EXTENDED {self.qualified(name)}"):
            if str(r.get("col_name") or "").strip() == "Owner":
                return str(r.get("data_type") or "").strip() or None
        return None
