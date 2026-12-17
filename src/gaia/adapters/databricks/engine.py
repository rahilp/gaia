"""Customer data access on Databricks: read-only SQL plus the one approved write (mapping targets)."""

from __future__ import annotations

from gaia.adapters.base import Row
from gaia.adapters.databricks.sql import SqlRunner, quote_name, string_literal
from gaia.domain.assets import AssetRef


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

    def write_target(self, target: AssetRef, select_sql: str, mode: str, keys: list[str]) -> None:
        """Spec 10.4: a view, a table (CREATE OR REPLACE ... AS) or a Delta MERGE on the business keys."""
        name = self.table_name(target)
        self.runner.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_name(target.catalog, target.schema_)}")
        if mode == "view":
            self.runner.execute(f"CREATE OR REPLACE VIEW {name} AS {select_sql}")
        elif mode == "table" or (mode == "merge" and not self.table_exists(target)):
            self.runner.execute(f"CREATE OR REPLACE TABLE {name} AS {select_sql}")
        elif mode == "merge":
            if not keys:
                raise ValueError("merge needs business keys")
            on = " AND ".join(f"t.{quote_name(k)} <=> s.{quote_name(k)}" for k in keys)
            self.runner.execute(
                f"MERGE INTO {name} AS t USING ({select_sql}) AS s ON {on} "
                "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *"
            )
        else:
            raise ValueError(f"unknown write mode {mode}")
