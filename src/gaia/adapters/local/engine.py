"""Local Spark engine over the demo Parquet files.

``gaia_demo.crm.mbr_mstr`` is registered as the Spark table ``crm.mbr_mstr`` in an in-memory catalog,
so generated Spark SQL is the same shape it will be on Databricks (only the table name differs).
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef

_SPARK: Any = None
_SPARK_LOCK = threading.Lock()


def get_spark() -> Any:
    """One local SparkSession per process (startup is slow; tests share it)."""
    global _SPARK
    with _SPARK_LOCK:
        if _SPARK is None:
            os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
            from pyspark.sql import SparkSession

            _SPARK = (
                SparkSession.builder.master("local[2]")
                .appName("gaia-local")
                .config("spark.sql.catalogImplementation", "in-memory")
                .config("spark.sql.session.timeZone", "UTC")
                .config("spark.sql.shuffle.partitions", "4")
                .config("spark.ui.enabled", "false")
                .config("spark.ui.showConsoleProgress", "false")
                .config("spark.driver.memory", "1g")
                .getOrCreate()
            )
            _SPARK.sparkContext.setLogLevel("ERROR")
        return _SPARK


class LocalSparkEngine:
    def __init__(self, data_dir: str | Path, catalog: str = "gaia_demo") -> None:
        self.data_dir = Path(data_dir)
        self.catalog = catalog
        self.spark = get_spark()
        self.register()

    def register(self) -> None:
        """(Re)register every ``<schema>/<table>.parquet`` under ``data_dir``."""
        for schema_dir in sorted(p for p in self.data_dir.iterdir() if p.is_dir()):
            schema = schema_dir.name
            self.spark.sql(f"CREATE DATABASE IF NOT EXISTS `{schema}`")
            for f in sorted(schema_dir.glob("*.parquet")):
                name = f"`{schema}`.`{f.stem}`"
                self.spark.sql(f"DROP TABLE IF EXISTS {name}")
                self.spark.sql(f"CREATE TABLE {name} USING parquet OPTIONS (path '{f.resolve()}')")

    def refresh(self) -> None:
        self.spark.catalog.clearCache()
        self.register()

    def assets(self) -> list[AssetRef]:
        out = []
        for db in self.spark.catalog.listDatabases():
            if db.name == "default":
                continue
            for t in self.spark.catalog.listTables(db.name):
                out.append(AssetRef(catalog=self.catalog, schema_=db.name, table=t.name))
        return sorted(out, key=lambda a: a.asset_id)

    def columns(self, asset: AssetRef) -> list[tuple[str, str, bool]]:
        df = self.spark.table(self.table_name(asset))
        return [(f.name, f.dataType.simpleString(), f.nullable) for f in df.schema.fields]

    # Engine protocol ------------------------------------------------------------------------------
    def table_name(self, asset: AssetRef) -> str:
        if asset.catalog.lower() != self.catalog.lower():
            raise KeyError(f"local engine only serves catalog {self.catalog}, not {asset.asset_id}")
        return f"`{asset.schema_}`.`{asset.table}`"

    def sql(self, query: str) -> list[Row]:
        return [r.asDict(recursive=True) for r in self.spark.sql(query).collect()]
