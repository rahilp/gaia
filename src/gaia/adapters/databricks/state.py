"""GAIA's own tables as Delta tables in ``<catalog>.<schema>`` (spec 8.3, Appendix B)."""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from datetime import date, datetime
from enum import Enum
from typing import Any

from gaia.adapters.base import Row
from gaia.adapters.databricks.sql import SqlRunner, plain_ident, quote_name, split_statements

# Rows per INSERT statement; keeps statements and parameter lists a sensible size.
INSERT_BATCH = 200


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

    def __init__(self, runner: SqlRunner, catalog: str, schema: str) -> None:
        self.runner = runner
        self.catalog = catalog
        self.schema = schema
        self._types: dict[str, dict[str, str]] = {}
        self._exists: set[str] = set()
        self._lock = threading.RLock()

    # -- helpers -----------------------------------------------------------------------------------
    def qualified(self, name: str) -> str:
        return quote_name(self.catalog, self.schema, plain_ident(name))

    def column_types(self, table: str) -> dict[str, str]:
        """Column name (lower case) -> SQL type, read once per table."""
        key = table.lower()
        with self._lock:
            if key not in self._types:
                rows = self.runner.query(f"DESCRIBE TABLE {self.qualified(table)}")
                types: dict[str, str] = {}
                for r in rows:
                    name = str(r.get("col_name") or "")
                    if not name or name.startswith("#"):
                        break  # partition / detail sections follow a blank or '#' row
                    types[name.lower()] = str(r.get("data_type") or "string")
                self._types[key] = types
            return self._types[key]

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

    # -- StateStore --------------------------------------------------------------------------------
    def execute_script(self, sql: str) -> None:
        text = sql.replace("${catalog}", f"`{self.catalog}`").replace("${schema}", f"`{self.schema}`")
        for stmt in split_statements(text):
            self.runner.execute(stmt)
        with self._lock:
            self._types.clear()
            self._exists.clear()

    def insert(self, table: str, rows: Sequence[Row]) -> None:
        if not rows:
            return
        cols = list(rows[0].keys())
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

    def update(self, table: str, values: Row, where: Row) -> int:
        params: dict[str, Any] = {}
        sets = []
        for c, v in values.items():
            plain_ident(c)
            p = f"v{len(params)}"
            params[p] = _to_param(v)
            sets.append(f"{c} = {self._cast(table, c, p)}")
        clause = self._where(table, where, params)
        return self.runner.execute(f"UPDATE {self.qualified(table)} SET {', '.join(sets)}{clause}", params)

    def delete(self, table: str, where: Row) -> int:
        params: dict[str, Any] = {}
        clause = self._where(table, where, params)
        return self.runner.execute(f"DELETE FROM {self.qualified(table)}{clause}", params or None)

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
                f"SHOW TABLES IN {quote_name(self.catalog, self.schema)} LIKE '{plain_ident(name)}'"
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

    def ensure_schema(self) -> None:
        self.runner.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_name(self.catalog, self.schema)}")
