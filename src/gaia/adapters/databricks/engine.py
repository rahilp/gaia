"""Customer data access on Databricks: read-only SQL plus the one approved write (mapping targets)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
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


# Commits that put no rows into a table.
_NO_ROWS = {
    "CREATE TABLE", "CREATE OR REPLACE TABLE", "REPLACE TABLE", "OPTIMIZE", "VACUUM START", "VACUUM END",
    "SET TBLPROPERTIES", "UNSET TBLPROPERTIES", "ADD COLUMNS", "CHANGE COLUMN", "CHANGE COLUMNS", "COMMENT",
    "ADD CONSTRAINT", "DROP CONSTRAINT", "CLUSTER BY", "UPGRADE PROTOCOL", "ANALYZE",
}  # fmt: skip


# "CREATE OR REPLACE TABLE" empties the table, so what was found in it before says nothing about it now
_SAME_ROWS = _NO_ROWS - {"CREATE TABLE", "CREATE OR REPLACE TABLE", "REPLACE TABLE"}


class NotLoaded(RuntimeError):
    """A table was made anew and could not be filled. Says what is in it now."""


def _time(v: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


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
        batch: str | None = None,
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
            if existed and _int((before or {}).get("version")) is None:
                raise NotLoaded(
                    f"Gaia can't read the history of {target.asset_id}, so it couldn't undo a rebuild that fails. "
                    "Nothing was changed. Check that Gaia owns the table and that it is a Delta table."
                )
            verb = "CREATE OR REPLACE TABLE" if mode == "table" else "CREATE TABLE IF NOT EXISTS"
            self.runner.execute(f"{verb} {name} ({', '.join(create_columns)})")
            into = f"{name} ({', '.join(cols)})" if cols else name
            try:  # a table that was just made has no rows to match, so every mode only adds them
                self.runner.execute(f"INSERT INTO {into} {select_sql}")
            except Exception as e:
                raise NotLoaded(self._put_back(name, existed, before, e)) from e
            return self._result(name, asked, existed, before)
        if not exists or mode == "table":
            self.runner.execute(f"CREATE OR REPLACE TABLE {name} AS {select_sql}")
        elif mode == "append":
            append = getattr(self.runner, "append", None)
            if batch and before is not None and callable(append):
                append(name, select_sql, batch, columns or [])
                return self._result(name, asked, existed, before)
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

    def _put_back(self, name: str, existed: bool, before: dict[str, Any] | None, error: Exception) -> str:
        """The new, empty table goes, and the one from before comes back. Returns what happened, for people."""
        shown = name.replace("`", "")
        why = str(error).strip()
        if not existed:
            try:
                last = self._last_commit(name) or {}
                if _int(last.get("version")) == 0:  # nobody else wrote to it since
                    self.runner.execute(f"DROP TABLE IF EXISTS {name}")
                    return f"Gaia couldn't fill the new table {shown}, so it removed the empty table again. The reason: {why}"
            except Exception as e:
                log.warning("couldn't remove %s: %s", name, e)
            return f"Gaia couldn't fill the new table {shown}. It may be empty now. The reason: {why}"
        undo = f"RESTORE TABLE {name} TO VERSION AS OF {(before or {}).get('version')}"
        try:
            self.runner.execute(undo)
        except Exception as e:
            log.error("couldn't restore %s: %s", name, e)
            return (
                f"Gaia couldn't rebuild {shown} and couldn't put back the table from before, so it is empty now. "
                f"To get its rows back, run: {undo}. The reason: {why}"
            )
        return f"Gaia couldn't rebuild {shown}, so it put back the table from before, with its rows. The reason: {why}"

    def load_started(self, target: AssetRef) -> Row:
        version = _int((self._last_commit(self.table_name(target)) or {}).get("version"))
        marked = version is not None and callable(getattr(self.runner, "append", None))
        return {"table_version": version, "marked": marked}

    def load_finished(self, target: AssetRef, batch: str, started: Row) -> bool:
        """From the table's Delta history. A load that couldn't carry its batch (a SQL warehouse) counts as finished
        when Gaia's own identity added rows since: rows that are in twice are worse than a load to look into."""
        rows = self.runner.query(f"DESCRIBE HISTORY {self.table_name(target)}")
        if any(str(r.get("userMetadata") or "") == batch for r in rows):
            return True
        if started.get("marked"):
            return False
        since = -1 if started.get("exists") is False else _int(started.get("table_version"))
        at = _time(started.get("at"))
        added = [
            r
            for r in rows
            if str(r.get("operation") or "").upper() not in _NO_ROWS
            and (
                (_int(r.get("version")) or 0) > since
                if since is not None
                else at is None or (t := _time(r.get("timestamp"))) is None or t >= at
            )
        ]
        if not added:
            return False
        me = str(self.runner.query("SELECT current_user() AS me")[0]["me"]).lower()
        return any(str(r.get("userName") or me).lower() == me for r in added)

    def data_version(self, asset: AssetRef) -> str | None:
        """The table's latest commit that changed what is in it, None when Databricks doesn't say: a view, or a
        table whose history this principal may not read. A new comment, such as Gaia writes, isn't a load."""
        try:
            rows = self.runner.query(f"DESCRIBE HISTORY {self.table_name(asset)} LIMIT 25")
        except Exception as e:
            log.info("couldn't read the history of %s: %s", asset.asset_id, e)
            return None
        for r in rows:
            if str(r.get("operation") or "").upper() not in _SAME_ROWS:
                return f"{r.get('version')} {r.get('timestamp')}"  # a table made anew counts from 0 again
        return None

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
