"""Customer data access on Databricks: read-only SQL plus the one approved write (mapping targets)."""

from __future__ import annotations

import json
import logging
from typing import Any

from gaia.adapters.base import Row, WriteResult
from gaia.adapters.databricks.sql import SqlRunner, quote_name, string_literal
from gaia.domain.assets import AssetRef

log = logging.getLogger(__name__)


def _int(v: Any) -> int | None:
    try:
        return None if v in (None, "") else int(v)
    except (TypeError, ValueError):
        return None


class DatabricksEngine:
    def __init__(self, runner: SqlRunner) -> None:
        self.runner = runner

    def sql(self, query: str) -> list[Row]:
        return self.runner.query(query)

    def table_name(self, asset: AssetRef) -> str:
        return quote_name(asset.catalog, asset.schema_, asset.table)

    def table_exists(self, asset: AssetRef) -> bool:
        try:
            rows = self.runner.query(
                f"SHOW TABLES IN {quote_name(asset.catalog, asset.schema_)} LIKE {string_literal(asset.table)}"
            )
        except Exception as e:
            msg = str(e)
            if "NOT_FOUND" in msg or "not found" in msg.lower():
                return False
            raise
        return any(str(r.get("tableName", "")).lower() == asset.table.lower() for r in rows)

    def write_target(
        self,
        target: AssetRef,
        select_sql: str,
        mode: str,
        keys: list[str],
        *,
        columns: list[str] | None = None,
        create_columns: list[str] | None = None,
    ) -> WriteResult:
        """Spec 10.4: a view, a table (CREATE OR REPLACE ... AS), a Delta MERGE on the business keys, or an
        append. ``columns`` lists what's written, so an existing table can have more columns. A table with an
        identity column is created first and then loaded, since CTAS can't declare one."""
        name = self.table_name(target)
        self.runner.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_name(target.catalog, target.schema_)}")
        if mode == "view":
            self.runner.execute(f"CREATE OR REPLACE VIEW {name} AS {select_sql}")
            return WriteResult(mode="view")
        if mode not in ("table", "merge", "append"):
            raise ValueError(f"unknown write mode {mode}")
        cols = [quote_name(c) for c in columns or []]
        exists = self.table_exists(target)
        existed = exists
        before = self._last_commit(name) if exists else None
        asked = mode
        if create_columns and (mode == "table" or not exists):
            verb = "CREATE OR REPLACE TABLE" if mode == "table" else "CREATE TABLE IF NOT EXISTS"
            self.runner.execute(f"{verb} {name} ({', '.join(create_columns)})")
            exists = True
            if mode == "table":
                mode = "append"
        if not exists or mode == "table":
            self.runner.execute(f"CREATE OR REPLACE TABLE {name} AS {select_sql}")
        elif mode == "append":
            target_cols = f" ({', '.join(cols)})" if cols else ""
            self.runner.execute(f"INSERT INTO {name}{target_cols} {select_sql}")
        else:
            if not keys:
                raise ValueError("merge needs business keys")
            on = " AND ".join(f"t.{quote_name(k)} <=> s.{quote_name(k)}" for k in keys)
            if cols:
                keyset = {quote_name(k) for k in keys}
                upd = ", ".join(f"t.{c} = s.{c}" for c in cols if c not in keyset)
                matched = f"WHEN MATCHED THEN UPDATE SET {upd} " if upd else ""
                insert = f"INSERT ({', '.join(cols)}) VALUES ({', '.join('s.' + c for c in cols)})"
            else:
                matched, insert = "WHEN MATCHED THEN UPDATE SET * ", "INSERT *"
            self.runner.execute(
                f"MERGE INTO {name} AS t USING ({select_sql}) AS s ON {on} {matched}WHEN NOT MATCHED THEN {insert}"
            )
        return self._result(name, asked, existed, before)

    def write_view(self, target: AssetRef, select_sql: str, *, comment: str = "") -> bool:
        """ALTER VIEW rather than CREATE OR REPLACE, which would drop the grants people were given on it."""
        name = self.table_name(target)
        if self.table_exists(target):
            self.runner.execute(f"ALTER VIEW {name} AS {select_sql}")
            return False
        note = f" COMMENT {string_literal(comment)}" if comment else ""
        self.runner.execute(f"CREATE VIEW {name}{note} AS {select_sql}")
        return True

    def _last_commit(self, name: str) -> dict[str, Any] | None:
        """The table's latest Delta commit (version, operation, metrics); None when it can't be read."""
        try:
            rows = self.runner.query(f"DESCRIBE HISTORY {name} LIMIT 1")
        except Exception as e:
            log.warning("couldn't read the history of %s: %s", name, e)
            return None
        return rows[0] if rows else None

    def _result(self, name: str, mode: str, existed: bool, before: dict[str, Any] | None) -> WriteResult:
        after = self._last_commit(name) or {}
        m = after.get("operationMetrics") or {}
        if isinstance(m, str):
            try:
                m = json.loads(m)
            except ValueError:
                m = {}
        rows_after = None
        try:
            rows_after = _int(self.runner.query(f"SELECT count(*) AS n FROM {name}")[0]["n"])
        except Exception as e:
            log.warning("couldn't count %s: %s", name, e)
        inserted = _int(m.get("numTargetRowsInserted"))
        updated = _int(m.get("numTargetRowsUpdated"))
        written = _int(m.get("numOutputRows"))
        if written is None and inserted is not None:
            written = inserted + (updated or 0)
        return WriteResult(
            mode=mode,
            created=not existed or mode == "table",
            rows_written=written,
            rows_inserted=inserted if inserted is not None else written,
            rows_updated=updated,
            rows_deleted=_int(m.get("numTargetRowsDeleted")),
            rows_after=rows_after,
            version_before=_int((before or {}).get("version")),
            version_after=_int(after.get("version")),
            operation=str(after.get("operation") or "") or None,
        )
