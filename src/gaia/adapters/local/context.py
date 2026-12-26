"""Local context collector, publisher and runtime."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import yaml

from gaia.adapters.base import PlatformChange, QueryRecord
from gaia.adapters.local.engine import LocalSparkEngine
from gaia.adapters.local.platform import LocalPlatform
from gaia.domain.assets import AssetRef, ColumnEdge, ColumnSchema, Lineage, Scope, TableSchema
from gaia.readers.sql_mask import mask_sql_literals


class LocalContextCollector:
    def __init__(self, engine: LocalSparkEngine, platform: LocalPlatform) -> None:
        self.engine = engine
        self.platform = platform

    def list_assets(self, scope: Scope) -> list[AssetRef]:
        return [a for a in self.engine.assets() if scope.matches(a.asset_id)]

    def describe(self, asset: AssetRef) -> TableSchema:
        cols = []
        for name, dtype, nullable in self.engine.columns(asset):
            key = f"{asset.asset_id}.{name}"
            cols.append(
                ColumnSchema(
                    name=name,
                    data_type=dtype,
                    nullable=nullable,
                    comment=self.platform.get_comment(key),
                    tags=self.platform.get_tags(key),
                )
            )
        return TableSchema(
            asset=asset,
            columns=cols,
            comment=self.platform.get_comment(asset.asset_id),
            owner=self.platform.owner_of(asset.asset_id),
            tags=self.platform.get_tags(asset.asset_id),
        )

    def lineage(self, asset: AssetRef, hops: int = 1) -> Lineage:
        aid = asset.asset_id.lower()
        edges = [ColumnEdge.model_validate(e) for e in self.platform.lineage.get("column_edges", [])]
        tables = [
            (e["source"].lower(), e["target"].lower()) for e in self.platform.lineage.get("table_edges", [])
        ]
        up: set[str] = set()
        down: set[str] = set()
        frontier_up, frontier_down = {aid}, {aid}
        for _ in range(max(1, hops)):
            frontier_up = {s for s, t in tables if t in frontier_up} - up
            frontier_down = {t for s, t in tables if s in frontier_down} - down
            up |= frontier_up
            down |= frontier_down
        touched = {aid} | up | down
        return Lineage(
            upstream_tables=sorted(up),
            downstream_tables=sorted(down),
            column_edges=[
                e for e in edges if e.target_asset.lower() in touched and e.source_asset.lower() in touched
            ],
        )

    def query_history(self, asset: AssetRef, days: int) -> list[QueryRecord]:
        needle = f"{asset.schema_}.{asset.table}".lower()
        since = datetime.now(UTC) - timedelta(days=days)
        out = []
        for q in self.platform.query_history:
            if needle not in q["statement_text"].lower():
                continue
            ts = q.get("start_time")
            if ts and datetime.fromisoformat(ts) < since:
                continue
            out.append(QueryRecord(mask_sql_literals(q["statement_text"]), q.get("executed_by"), ts))  # D-120
        return out

    def primary_key(self, asset: AssetRef) -> list[str]:
        return next((c for _, c, ref, _ in self.platform.constraints(asset.asset_id) if ref is None), [])

    def foreign_keys(self, asset: AssetRef) -> list[tuple[str, list[str], str, list[str]]]:
        return [(n, c, ref, rc) for n, c, ref, rc in self.platform.constraints(asset.asset_id) if ref]

    def neighbors(self, asset: AssetRef) -> list[AssetRef]:
        lin = self.lineage(asset)
        ids = {a.asset_id.lower() for a in self.engine.assets() if a.schema_ == asset.schema_}
        ids |= set(lin.upstream_tables) | set(lin.downstream_tables)
        ids.discard(asset.asset_id.lower())
        return [AssetRef.parse(i) for i in sorted(ids)]


class LocalPublisher:
    def __init__(
        self,
        platform: LocalPlatform,
        principal: str = "gaia-local-sp",
        engine: LocalSparkEngine | None = None,
    ) -> None:
        self.platform = platform
        self.principal = principal
        self.engine = engine

    # metric views: stored as YAML; values computed the way Databricks would for a measure with no grouping
    def create_metric_view(self, view: AssetRef, yaml_text: str) -> None:
        self.platform.set_metric_view(view.asset_id, yaml_text, actor=self.principal)

    def get_metric_view(self, view: AssetRef) -> str | None:
        return self.platform.get_metric_view(view.asset_id)

    def drop_metric_view(self, view: AssetRef) -> None:
        self.platform.drop_metric_view(view.asset_id)

    def list_metric_views(self) -> list[AssetRef]:
        return [AssetRef.parse(k) for k in self.platform.list_metric_views()]

    def measure_value(self, view: AssetRef, measure: str) -> Any:
        """``SELECT MEASURE(m) FROM view`` with no dimensions: the measure over the filtered source."""
        if self.engine is None:
            raise RuntimeError("LocalPublisher needs the engine to query metric views")
        spec = yaml.safe_load(self.get_metric_view(view) or "") or {}
        m = next((x for x in spec.get("measures") or [] if x.get("name") == measure), None)
        if m is None:
            raise KeyError(f"{view.asset_id} has no measure {measure}")
        src = self.engine.table_name(AssetRef.parse(str(spec["source"])))
        where = f" WHERE {spec['filter']}" if spec.get("filter") else ""
        rows = self.engine.sql(f"SELECT {m['expr']} AS v FROM {src} AS source{where}")
        return rows[0]["v"] if rows else None

    def set_column_comment(self, asset: AssetRef, column: str, text: str) -> None:
        self.platform.set_comment(f"{asset.asset_id}.{column}", text, actor=self.principal)

    def set_column_comments(self, asset: AssetRef, texts: dict[str, str]) -> dict[str, Exception]:
        failed: dict[str, Exception] = {}
        for c, t in texts.items():
            try:
                self.set_column_comment(asset, c, t)
            except Exception as e:
                failed[c] = e
        return failed

    def get_column_comments(self, asset: AssetRef) -> dict[str, str]:
        found = self.platform.comments_under(asset.asset_id)
        return {c.lower(): t for c, t in found.items() if t}

    def get_column_comment(self, asset: AssetRef, column: str) -> str | None:
        return self.platform.get_comment(f"{asset.asset_id}.{column}")

    def set_table_comment(self, asset: AssetRef, text: str) -> None:
        self.platform.set_comment(asset.asset_id, text, actor=self.principal)

    def get_table_comment(self, asset: AssetRef) -> str | None:
        return self.platform.get_comment(asset.asset_id)

    def set_column_tags(self, asset: AssetRef, column: str, tags: dict[str, str]) -> None:
        for k, v in tags.items():
            self.platform.set_tag(f"{asset.asset_id}.{column}", k, v, actor=self.principal)

    def unset_column_tags(self, asset: AssetRef, column: str, tags: list[str]) -> None:
        for k in tags:
            self.platform.unset_tag(f"{asset.asset_id}.{column}", k, actor=self.principal)

    def get_column_tags(self, asset: AssetRef, column: str) -> dict[str, str]:
        return self.platform.get_tags(f"{asset.asset_id}.{column}")

    # keys (D-166)
    def get_primary_key(self, asset: AssetRef) -> tuple[str | None, list[str]]:
        return next(
            ((n, c) for n, c, ref, _ in self.platform.constraints(asset.asset_id) if ref is None), (None, [])
        )

    def nullable_columns(self, asset: AssetRef, columns: list[str]) -> list[str]:
        return [c for c in columns if not self.platform.is_not_null(f"{asset.asset_id}.{c}")]

    def set_not_null(self, asset: AssetRef, column: str, on: bool) -> None:
        self.platform.set_not_null(f"{asset.asset_id}.{column}", on)

    def add_primary_key(self, asset: AssetRef, name: str, columns: list[str]) -> None:
        self.platform.add_constraint(asset.asset_id, name, columns)

    def add_foreign_key(
        self, asset: AssetRef, name: str, columns: list[str], ref: AssetRef, ref_columns: list[str]
    ) -> None:
        self.platform.add_constraint(asset.asset_id, name, columns, ref.asset_id, ref_columns)

    def drop_constraint(self, asset: AssetRef, name: str) -> None:
        self.platform.drop_constraint(asset.asset_id, name)

    def last_changed_by(self, asset: AssetRef, column: str | None = None) -> str | None:
        key = f"{asset.asset_id}.{column}" if column else asset.asset_id
        return self.platform.last_actor(key)

    def change_history(self, asset: AssetRef, column: str | None = None) -> list[PlatformChange]:
        """The object's changes, newest first (D-137)."""
        key = f"{asset.asset_id}.{column}" if column else asset.asset_id
        return [
            PlatformChange(
                actor=who, at=at, kind=kind, source="local_audit", scope="column" if column else "table"
            )
            for kind, who, at in self.platform.history(key)
        ]


class LocalRuntime:
    def __init__(self, principal: str = "gaia-local-sp") -> None:
        self.principal = principal
        self.triggered: list[tuple[str, dict[str, str] | None]] = []
        self.lineage: list[dict[str, str]] = []  # the lineage parameters each trigger would pass (D-112)
        self.cancelled_runs: list[str] = []
        self._secrets: dict[tuple[str, str], str] = {}  # values set in the app; memory only
        self.secret_writes: list[tuple[str, str]] = []  # (scope, key) of each write, never the value
        self.schedules: dict[str, dict[str, Any]] = {}  # job -> deployed schedule (tests set these)
        self.schedule_writes: list[tuple[str, dict[str, Any]]] = []
        self.active: list[dict[str, Any]] | None = (
            None  # queued and running runs; None: can't tell (tests set it)
        )
        self.runs: dict[str, dict[str, Any]] = {}  # job -> its newest run (tests set these)
        self.schedule_error: Exception | None = None  # tests: refuse schedule changes

    def current_principal(self) -> str:
        return self.principal

    def principal_kind(self) -> str:
        return "local"

    def job_run_as(self, job_name: str) -> str | None:
        return self.principal

    def secret(self, scope: str, key: str) -> str:
        """Locally a secret comes from GAIA_SECRET_<SCOPE>_<KEY>."""
        if (scope, key) in self._secrets:
            return self._secrets[(scope, key)]
        name = "GAIA_SECRET_" + re.sub(r"[^A-Z0-9]", "_", f"{scope}_{key}".upper())
        return os.environ.get(name, "")

    def put_secret(self, scope: str, key: str, value: str) -> None:
        self._secrets[(scope, key)] = value
        self.secret_writes.append((scope, key))

    def job_schedule(self, job_name: str) -> dict[str, Any] | None:
        s = self.schedules.get(job_name)
        return dict(s) if s is not None else None

    def set_job_schedule(self, job_name: str, **schedule: Any) -> None:
        if self.schedule_error is not None:
            raise self.schedule_error
        if job_name not in self.schedules:
            raise LookupError(f"{job_name} isn't deployed")
        self.schedules[job_name] = {**self.schedules[job_name], **schedule}
        self.schedule_writes.append((job_name, schedule))

    def trigger_job(
        self, job_name: str, params: dict[str, str] | None = None, *, strict: bool = False
    ) -> str | None:
        from gaia.domain import audit_context

        self.triggered.append((job_name, params))
        self.lineage.append({**audit_context.job_parameters(), **(params or {})})
        return f"local-{len(self.triggered)}"

    def active_runs(self) -> list[dict[str, Any]] | None:
        """Locally nothing runs a triggered job: GAIA's own run records give the state."""
        return None if self.active is None else [dict(r) for r in self.active]

    def last_run(self, job_name: str) -> dict[str, Any] | None:
        return self.runs.get(job_name)

    def cancel_job(self, job_name: str) -> int | None:
        """Locally jobs run in the caller's process; there is nothing to stop."""
        self.cancelled = [*getattr(self, "cancelled", []), job_name]
        return 0

    def cancel_run(self, platform_run_id: str) -> bool | None:
        self.cancelled_runs.append(str(platform_run_id))
        return True

    def run_status(self, run_id: str) -> dict[str, str] | None:
        """Locally nothing runs a triggered job; GAIA's own run records give the state."""
        return None
