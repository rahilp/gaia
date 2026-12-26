"""Unity Catalog: the context collector (spec 8.4) and the publisher (spec 8.8) on Databricks.

Table and column details come from ``DESCRIBE TABLE EXTENDED`` (one statement per table, any table type);
listings, tags, lineage and query history come from ``information_schema`` and the ``system`` tables.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.adapters.base import PlatformChange, QueryRecord, Row
from gaia.adapters.databricks.sql import SqlRunner, quote_name, string_literal
from gaia.domain.assets import (
    AssetRef,
    ColumnEdge,
    ColumnSchema,
    Lineage,
    Scope,
    TableSchema,
    is_pipeline_own,
)
from gaia.domain.scrub import scrub_error
from gaia.readers.sql_mask import mask_sql_literals

log = logging.getLogger(__name__)

# What system.query.history shows instead of the text when the reader may not see it.
REDACTED = "<REDACTED>"
_TABLE_TYPES = ("MANAGED", "EXTERNAL", "VIEW", "MATERIALIZED_VIEW", "STREAMING_TABLE", "FOREIGN")


def _catalogs_in(scope: Scope) -> list[str] | None:
    """Catalog names the scope can match, or None if a pattern allows any catalog."""
    names = set()
    for pattern in scope.include:
        cat = pattern.split(".", 1)[0]
        if any(ch in cat for ch in "*?["):
            return None
        names.add(cat.lower())
    return sorted(names)


def describe_extended(runner: SqlRunner, asset: AssetRef) -> tuple[list[Row], dict[str, str]]:
    """Columns (name, data_type, comment) and the detail section (Owner, Comment, Type, ...)."""
    rows = runner.query(f"DESCRIBE TABLE EXTENDED {quote_name(asset.catalog, asset.schema_, asset.table)}")
    cols: list[Row] = []
    detail: dict[str, str] = {}
    section = "columns"
    for r in rows:
        name = str(r.get("col_name") or "").strip()
        if section == "columns":
            if not name or name.startswith("#"):
                section = "detail" if "Detailed" in name else "skip"
                continue
            cols.append(r)
        else:
            if name.startswith("# Detailed"):
                section = "detail"
                continue
            if section == "detail" and name:
                detail[name] = str(r.get("data_type") or "")
    return cols, detail


class DatabricksContextCollector:
    def __init__(
        self,
        runner: SqlRunner,
        *,
        exclude_schemas: list[str] | None = None,
        exclude_principals: list[str] | None = None,
        lineage_days: int = 90,
        history_table: str = "",
    ) -> None:
        self.runner = runner
        self.exclude_schemas = {s.lower() for s in exclude_schemas or []}
        self.exclude_principals = [p for p in exclude_principals or [] if p]
        self.lineage_days = lineage_days
        # A stand-in for system.query.history with the same columns (D-055); empty = the system table.
        self.history_source = (
            quote_name(*history_table.split(".")) if history_table else "system.query.history"
        )
        self.history_table = history_table.lower()

    def list_assets(self, scope: Scope) -> list[AssetRef]:
        cats = _catalogs_in(scope)
        where = ["table_schema <> 'information_schema'"]
        where.append("table_type IN (" + ", ".join(f"'{t}'" for t in _TABLE_TYPES) + ")")
        if cats is not None:
            if not cats:
                return []
            where.append("lower(table_catalog) IN (" + ", ".join(string_literal(c) for c in cats) + ")")
        rows = self.runner.query(
            "SELECT table_catalog, table_schema, table_name FROM system.information_schema.tables "
            f"WHERE {' AND '.join(where)}"
        )
        out = []
        for r in rows:
            a = AssetRef(catalog=r["table_catalog"], schema_=r["table_schema"], table=r["table_name"])
            if f"{a.catalog}.{a.schema_}".lower() in self.exclude_schemas:
                continue
            if is_pipeline_own(a.table):
                continue
            if a.asset_id.lower() == self.history_table:  # the query log is context, not data to describe
                continue
            if scope.matches(a.asset_id):
                out.append(a)
        return sorted(out, key=lambda a: a.asset_id)

    def _tags(self, asset: AssetRef) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        table_tags: dict[str, str] = {}
        col_tags: dict[str, dict[str, str]] = {}
        args = {"s": asset.schema_, "t": asset.table}
        cat = quote_name(asset.catalog)
        try:
            for r in self.runner.query(
                f"SELECT tag_name, tag_value FROM {cat}.information_schema.table_tags "
                "WHERE schema_name = :s AND table_name = :t",
                args,
            ):
                table_tags[r["tag_name"]] = r["tag_value"] or ""
            for r in self.runner.query(
                f"SELECT column_name, tag_name, tag_value FROM {cat}.information_schema.column_tags "
                "WHERE schema_name = :s AND table_name = :t",
                args,
            ):
                col_tags.setdefault(r["column_name"].lower(), {})[r["tag_name"]] = r["tag_value"] or ""
        except Exception as e:  # no information_schema (e.g. hive_metastore) or no access
            log.debug("tags unavailable for %s: %s", asset, e)
        return table_tags, col_tags

    def columns(self, asset: AssetRef) -> dict[str, str]:
        """Column name -> data type, in one statement: ``describe`` takes two more for the tags."""
        cols, _ = describe_extended(self.runner, asset)
        return {str(c["col_name"]): str(c.get("data_type") or "string") for c in cols}

    def describe(self, asset: AssetRef) -> TableSchema:
        cols, detail = describe_extended(self.runner, asset)
        table_tags, col_tags = self._tags(asset)
        return TableSchema(
            asset=asset,
            columns=[
                ColumnSchema(
                    name=str(c["col_name"]),
                    data_type=str(c.get("data_type") or "string"),
                    nullable=True,
                    comment=c.get("comment") or None,
                    tags=col_tags.get(str(c["col_name"]).lower(), {}),
                )
                for c in cols
            ],
            comment=detail.get("Comment") or None,
            owner=detail.get("Owner") or None,
            tags=table_tags,
            table_type=(detail.get("Type") or "").upper() or None,
        )

    def _since(self) -> str:
        return (datetime.now(UTC) - timedelta(days=self.lineage_days)).strftime("%Y-%m-%d %H:%M:%S")

    def lineage(self, asset: AssetRef, hops: int = 1) -> Lineage:
        """Table and column lineage from ``system.access`` (spec 8.4); empty if lineage isn't readable."""
        aid = asset.asset_id.lower()
        up: set[str] = set()
        down: set[str] = set()
        f_up, f_down = {aid}, {aid}
        since = self._since()
        try:
            for _ in range(max(1, hops)):
                rows = self._table_edges(f_up | f_down, since)
                n_up = {s for s, t in rows if t in f_up and s} - up - {aid}
                n_down = {t for s, t in rows if s in f_down and t} - down - {aid}
                up |= n_up
                down |= n_down
                f_up, f_down = n_up, n_down
                if not f_up and not f_down:
                    break
            touched = sorted({aid} | up | down)
            edges = self._column_edges(touched, since)
        except Exception as e:
            log.warning("lineage unavailable for %s: %s", asset, e)
            return Lineage(unread=True)
        return Lineage(upstream_tables=sorted(up), downstream_tables=sorted(down), column_edges=edges)

    def tables_beside(self, asset: AssetRef) -> Lineage:
        """``lineage`` without the columns, for a page: the tables one step away, in one statement. The column log
        is far bigger, and reading it takes most of the time."""
        aid = asset.asset_id.lower()
        try:
            rows = self._table_edges({aid}, self._since())
        except Exception as e:
            log.warning("lineage unavailable for %s: %s", asset, e)
            return Lineage(unread=True)
        up, down = {s for s, t in rows if t == aid} - {aid}, {t for s, t in rows if s == aid} - {aid}
        return Lineage(upstream_tables=sorted(up), downstream_tables=sorted(down))

    def _table_edges(self, ids: set[str], since: str) -> list[tuple[str, str]]:
        if not ids:
            return []
        lst = ", ".join(string_literal(i) for i in sorted(ids))
        rows = self.runner.query(
            "SELECT DISTINCT lower(source_table_full_name) AS s, lower(target_table_full_name) AS t "
            "FROM system.access.table_lineage "
            f"WHERE event_time >= TIMESTAMP {string_literal(since)} "
            f"AND (lower(source_table_full_name) IN ({lst}) OR lower(target_table_full_name) IN ({lst}))"
        )
        return [(r["s"], r["t"]) for r in rows if r["s"] and r["t"]]

    def _column_edges(self, ids: list[str], since: str) -> list[ColumnEdge]:
        lst = ", ".join(string_literal(i) for i in ids)
        rows = self.runner.query(
            "SELECT DISTINCT source_table_full_name AS sa, source_column_name AS sc, "
            "target_table_full_name AS ta, target_column_name AS tc "
            "FROM system.access.column_lineage "
            f"WHERE event_time >= TIMESTAMP {string_literal(since)} "
            f"AND lower(source_table_full_name) IN ({lst}) AND lower(target_table_full_name) IN ({lst})"
        )
        return [
            ColumnEdge(
                source_asset=r["sa"], source_column=r["sc"], target_asset=r["ta"], target_column=r["tc"]
            )
            for r in rows
            if r["sa"] and r["sc"] and r["ta"] and r["tc"]
        ]

    def query_history(self, asset: AssetRef, days: int) -> list[QueryRecord]:
        """Successful SELECTs that mention the table (spec 8.4). The text is ``<REDACTED>`` unless GAIA's
        principal may read it (DECISIONS D-041); those rows are dropped."""
        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        params: dict[str, Any] = {
            "needle": f"{asset.schema_}.{asset.table}".lower(),
            "tbl": asset.table.lower(),
        }
        not_me = ""
        if self.exclude_principals:
            names = []
            for i, p in enumerate(self.exclude_principals):
                params[f"x{i}"] = p
                names.append(f":x{i}")
            not_me = f" AND executed_by NOT IN ({', '.join(names)})"
        try:
            rows = self.runner.query(
                f"SELECT statement_text, executed_by, start_time FROM {self.history_source} "
                f"WHERE start_time >= TIMESTAMP {string_literal(since)} "
                "AND statement_type = 'SELECT' AND execution_status = 'FINISHED' "
                "AND (contains(lower(replace(statement_text, '`', '')), :needle) "
                "OR contains(lower(statement_text), :tbl))" + not_me + " ORDER BY start_time DESC LIMIT 5000",
                params,
            )
        except Exception as e:
            log.warning("query history unavailable: %s", e)
            return []
        out = []
        for r in rows:
            text = r.get("statement_text") or ""
            if not text or text.strip() == REDACTED:
                continue
            # literals masked before the text leaves the adapter (D-120); services re-mask with tags/meanings
            out.append(QueryRecord(mask_sql_literals(text), r.get("executed_by"), r.get("start_time")))
        return out

    def neighbors(self, asset: AssetRef) -> list[AssetRef]:
        ids: set[str] = set()
        try:
            for r in self.runner.query(f"SHOW TABLES IN {quote_name(asset.catalog, asset.schema_)}"):
                if not r.get("isTemporary"):
                    ids.add(f"{asset.catalog}.{asset.schema_}.{r['tableName']}".lower())
        except Exception as e:
            log.debug("cannot list %s.%s: %s", asset.catalog, asset.schema_, e)
        lin = self.lineage(asset)
        ids |= set(lin.upstream_tables) | set(lin.downstream_tables)
        ids.discard(asset.asset_id.lower())
        return [AssetRef.parse(i) for i in sorted(ids) if i.count(".") == 2]

    def primary_key(self, asset: AssetRef) -> list[str]:
        cat = quote_name(asset.catalog)
        try:
            rows = self.runner.query(
                f"SELECT k.column_name FROM {cat}.information_schema.table_constraints c "
                f"JOIN {cat}.information_schema.key_column_usage k "
                "ON k.constraint_catalog = c.constraint_catalog AND k.constraint_schema = c.constraint_schema "
                "AND k.constraint_name = c.constraint_name "
                f"WHERE c.constraint_type = 'PRIMARY KEY' AND lower(c.table_schema) = {string_literal(asset.schema_.lower())} "
                f"AND lower(c.table_name) = {string_literal(asset.table.lower())} ORDER BY k.ordinal_position"
            )
        except Exception:  # information_schema not readable: no key, not an error
            return []
        return [str(r["column_name"]) for r in rows]

    def foreign_keys(self, asset: AssetRef) -> list[tuple[str, list[str], str, list[str]]]:
        """Raises when the catalog can't be read: an unreadable key isn't a missing one."""
        cat = quote_name(asset.catalog)
        rows = self.runner.query(
            "SELECT r.constraint_name AS name, k.column_name AS col, p.table_catalog AS rc, "
            "p.table_schema AS rs, p.table_name AS rt, p.column_name AS rcol "
            f"FROM {cat}.information_schema.referential_constraints r "
            f"JOIN {cat}.information_schema.key_column_usage k "
            "ON k.constraint_catalog = r.constraint_catalog AND k.constraint_schema = r.constraint_schema "
            "AND k.constraint_name = r.constraint_name "
            "JOIN system.information_schema.key_column_usage p "
            "ON p.constraint_catalog = r.unique_constraint_catalog "
            "AND p.constraint_schema = r.unique_constraint_schema "
            "AND p.constraint_name = r.unique_constraint_name "
            "AND p.ordinal_position = k.position_in_unique_constraint "
            f"WHERE lower(k.table_schema) = {string_literal(asset.schema_.lower())} "
            f"AND lower(k.table_name) = {string_literal(asset.table.lower())} "
            "ORDER BY r.constraint_name, k.ordinal_position"
        )
        out: dict[str, tuple[str, list[str], str, list[str]]] = {}
        for r in rows:
            name = str(r["name"])
            fk = out.setdefault(name, (name, [], f"{r['rc']}.{r['rs']}.{r['rt']}", []))
            fk[1].append(str(r["col"]))
            fk[3].append(str(r["rcol"]))
        return list(out.values())


class DatabricksPublisher:
    """Writes approved text into Unity Catalog and reads it back for drift (spec 8.8, 11.6)."""

    def __init__(self, runner: SqlRunner, *, metric_view_schemas: Sequence[str] = ()) -> None:
        self.runner = runner
        self.metric_view_schemas = [s for s in metric_view_schemas if s.count(".") == 1]

    @staticmethod
    def _name(asset: AssetRef) -> str:
        return quote_name(asset.catalog, asset.schema_, asset.table)

    # comments -------------------------------------------------------------------------------------
    def set_column_comment(self, asset: AssetRef, column: str, text: str) -> None:
        lit = string_literal(text)
        try:
            self.runner.execute(
                f"ALTER TABLE {self._name(asset)} ALTER COLUMN {quote_name(column)} COMMENT {lit}"
            )
        except Exception as e:
            if "view" not in str(e).lower():
                raise
            # views take column comments through COMMENT ON COLUMN
            self.runner.execute(f"COMMENT ON COLUMN {self._name(asset)}.{quote_name(column)} IS {lit}")

    def set_column_comments(self, asset: AssetRef, texts: dict[str, str]) -> dict[str, Exception]:
        if len(texts) > 1:
            parts = ", ".join(f"{quote_name(c)} COMMENT {string_literal(t)}" for c, t in texts.items())
            try:
                self.runner.execute(f"ALTER TABLE {self._name(asset)} ALTER COLUMN {parts}")
                return {}
            except Exception as e:  # a view, an older runtime, or one column it refuses: each on its own
                log.info("comments of %s go one at a time: %s", asset, scrub_error(e, 200))
        failed: dict[str, Exception] = {}
        for c, t in texts.items():
            try:
                self.set_column_comment(asset, c, t)
            except Exception as e:
                failed[c] = e
        return failed

    def get_column_comments(self, asset: AssetRef) -> dict[str, str]:
        cols, _ = describe_extended(self.runner, asset)
        return {str(c["col_name"]).lower(): str(c["comment"]) for c in cols if c.get("comment")}

    def get_column_comment(self, asset: AssetRef, column: str) -> str | None:
        return self.get_column_comments(asset).get(column.lower())

    def set_table_comment(self, asset: AssetRef, text: str) -> None:
        self.runner.execute(f"COMMENT ON TABLE {self._name(asset)} IS {string_literal(text)}")

    def get_table_comment(self, asset: AssetRef) -> str | None:
        _, detail = describe_extended(self.runner, asset)
        return detail.get("Comment") or None

    # tags -----------------------------------------------------------------------------------------
    def set_column_tags(self, asset: AssetRef, column: str, tags: dict[str, str]) -> None:
        if not tags:
            return
        pairs = ", ".join(f"{string_literal(k)} = {string_literal(v)}" for k, v in tags.items())
        self.runner.execute(
            f"ALTER TABLE {self._name(asset)} ALTER COLUMN {quote_name(column)} SET TAGS ({pairs})"
        )

    def unset_column_tags(self, asset: AssetRef, column: str, tags: list[str]) -> None:
        if not tags:
            return
        names = ", ".join(string_literal(t) for t in tags)
        self.runner.execute(
            f"ALTER TABLE {self._name(asset)} ALTER COLUMN {quote_name(column)} UNSET TAGS ({names})"
        )

    def get_column_tags(self, asset: AssetRef, column: str) -> dict[str, str]:
        try:
            rows = self.runner.query(
                f"SELECT tag_name, tag_value FROM {quote_name(asset.catalog)}.information_schema.column_tags "
                "WHERE schema_name = :s AND table_name = :t AND lower(column_name) = :c",
                {"s": asset.schema_, "t": asset.table, "c": column.lower()},
            )
        except Exception as e:
            log.debug("column tags unavailable for %s: %s", asset, e)
            return {}
        return {r["tag_name"]: r["tag_value"] or "" for r in rows}

    # keys (D-166) ---------------------------------------------------------------------------------
    def get_primary_key(self, asset: AssetRef) -> tuple[str | None, list[str]]:
        cat = quote_name(asset.catalog)
        rows = self.runner.query(
            f"SELECT c.constraint_name AS name, k.column_name AS col "
            f"FROM {cat}.information_schema.table_constraints c "
            f"JOIN {cat}.information_schema.key_column_usage k "
            "ON k.constraint_catalog = c.constraint_catalog AND k.constraint_schema = c.constraint_schema "
            "AND k.constraint_name = c.constraint_name "
            f"WHERE c.constraint_type = 'PRIMARY KEY' "
            f"AND lower(c.table_schema) = {string_literal(asset.schema_.lower())} "
            f"AND lower(c.table_name) = {string_literal(asset.table.lower())} ORDER BY k.ordinal_position"
        )
        return (str(rows[0]["name"]) if rows else None), [str(r["col"]) for r in rows]

    def nullable_columns(self, asset: AssetRef, columns: list[str]) -> list[str]:
        rows = self.runner.query(
            f"SELECT column_name, is_nullable FROM {quote_name(asset.catalog)}.information_schema.columns "
            f"WHERE lower(table_schema) = {string_literal(asset.schema_.lower())} "
            f"AND lower(table_name) = {string_literal(asset.table.lower())}"
        )
        fixed = {str(r["column_name"]).lower() for r in rows if str(r["is_nullable"]).upper() == "NO"}
        return [c for c in columns if c.lower() not in fixed]

    def set_not_null(self, asset: AssetRef, column: str, on: bool) -> None:
        self.runner.execute(
            f"ALTER TABLE {self._name(asset)} ALTER COLUMN {quote_name(column)} {'SET' if on else 'DROP'} NOT NULL"
        )

    def add_primary_key(self, asset: AssetRef, name: str, columns: list[str]) -> None:
        cols = ", ".join(quote_name(c) for c in columns)
        self.runner.execute(
            f"ALTER TABLE {self._name(asset)} ADD CONSTRAINT {quote_name(name)} PRIMARY KEY ({cols})"
        )

    def add_foreign_key(
        self, asset: AssetRef, name: str, columns: list[str], ref: AssetRef, ref_columns: list[str]
    ) -> None:
        cols = ", ".join(quote_name(c) for c in columns)
        ref_cols = ", ".join(quote_name(c) for c in ref_columns)
        self.runner.execute(
            f"ALTER TABLE {self._name(asset)} ADD CONSTRAINT {quote_name(name)} FOREIGN KEY ({cols}) "
            f"REFERENCES {self._name(ref)} ({ref_cols})"
        )

    def drop_constraint(self, asset: AssetRef, name: str) -> None:
        self.runner.execute(
            f"ALTER TABLE {self._name(asset)} DROP CONSTRAINT IF EXISTS {quote_name(name)} RESTRICT"
        )

    # metric views ---------------------------------------------------------------------------------
    def create_metric_view(self, view: AssetRef, yaml_text: str) -> None:
        if "$$" in yaml_text:
            raise ValueError("metric view YAML cannot contain $$")
        self.runner.execute(
            f"CREATE OR REPLACE VIEW {self._name(view)} WITH METRICS LANGUAGE YAML AS $$\n{yaml_text}\n$$"
        )

    def drop_metric_view(self, view: AssetRef) -> None:
        self.runner.execute(f"DROP VIEW IF EXISTS {self._name(view)}")

    def get_metric_view(self, view: AssetRef) -> str | None:
        try:
            rows = self.runner.query(f"DESCRIBE TABLE EXTENDED {self._name(view)} AS JSON")
        except Exception as e:
            if "NOT_FOUND" in str(e) or "not found" in str(e).lower():
                return None
            raise
        if not rows:
            return None
        doc = json.loads(next(iter(rows[0].values())))
        text = doc.get("view_text")
        return str(text).strip() if text else None

    def list_metric_views(self) -> list[AssetRef]:
        return [v for s in self.metric_view_schemas for v in self._metric_views_in(s)]

    def _metric_views_in(self, schema: str) -> list[AssetRef]:
        cat, sch = schema.split(".")
        try:
            rows = self.runner.query(
                f"SELECT table_catalog, table_schema, table_name FROM {quote_name(cat)}.information_schema.tables "
                "WHERE table_schema = :s AND table_type = 'METRIC_VIEW'",
                {"s": sch},
            )
        except Exception as e:
            log.warning("cannot list metric views in %s: %s", schema, e)
            return []
        return [
            AssetRef(catalog=r["table_catalog"], schema_=r["table_schema"], table=r["table_name"])
            for r in rows
        ]

    def measure_value(self, view: AssetRef, measure: str) -> Any:
        rows = self.runner.query(f"SELECT MEASURE({quote_name(measure)}) AS v FROM {self._name(view)}")
        return rows[0]["v"] if rows else None

    # audit ----------------------------------------------------------------------------------------
    def change_history(self, asset: AssetRef, column: str | None = None) -> list[PlatformChange]:
        """Best effort (D-137): metadata changes from the table's Delta history, newest first. Delta history is
        per table, so a column's change is attributed at table scope."""
        ops = {"CHANGE COLUMN": "comment", "CHANGE COLUMNS": "comment", "COMMENT": "comment",
               "ALTER COLUMN": "comment", "SET TBLPROPERTIES": "tag", "SET TAGS": "tag", "UNSET TAGS": "tag"}  # fmt: skip
        try:
            rows = self.runner.query(f"DESCRIBE HISTORY {self._name(asset)} LIMIT 50")
        except Exception as e:
            log.debug("no Delta history for %s: %s", asset, e)
            return []
        out = []
        for r in rows:
            kind = ops.get(str(r.get("operation") or "").upper())
            if kind:
                at = r.get("timestamp")
                out.append(
                    PlatformChange(
                        actor=str(r["userName"]) if r.get("userName") else None,
                        at=str(at) if at is not None else None,
                        kind=kind,
                        source="delta_history:table",
                        scope="table",
                    )
                )
        return out

    def last_changed_by(self, asset: AssetRef, column: str | None = None) -> str | None:
        """Best effort, from the Delta history (comment changes are ``CHANGE COLUMN`` / ``SET TBLPROPERTIES``
        operations), then the Unity Catalog audit log."""
        ops = ("CHANGE COLUMN", "CHANGE COLUMNS", "SET TBLPROPERTIES", "COMMENT", "ALTER COLUMN")
        try:
            for r in self.runner.query(f"DESCRIBE HISTORY {self._name(asset)} LIMIT 50"):
                if str(r.get("operation") or "").upper() in ops and r.get("userName"):
                    return str(r["userName"])
        except Exception as e:
            log.debug("no Delta history for %s: %s", asset, e)
        try:
            rows = self.runner.query(
                "SELECT user_identity.email AS who FROM system.access.audit "
                "WHERE service_name = 'unityCatalog' AND action_name IN ('updateTables', 'updateTable') "
                "AND lower(request_params.full_name_arg) = :n ORDER BY event_time DESC LIMIT 1",
                {"n": asset.asset_id.lower()},
            )
        except Exception as e:
            log.debug("audit log unavailable: %s", e)
            return None
        return str(rows[0]["who"]) if rows and rows[0].get("who") else None
