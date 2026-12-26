"""Local Spark engine over the demo Parquet files.

``gaia_demo.crm.mbr_mstr`` is registered as the Spark table ``crm.mbr_mstr`` in an in-memory catalog,
so generated Spark SQL is the same shape it will be on Databricks (only the table name differs).
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

from gaia.adapters.base import Row, WriteResult
from gaia.domain.assets import AssetRef

_SPARK: Any = None
_SPARK_LOCK = threading.Lock()


def delta_jars() -> list[Path]:
    """Delta Lake jars for local Spark, if present (``make jars`` downloads them to ``.jars/``).

    With them, local Spark runs the Databricks adapters against real Delta tables (contract tests)."""
    folder = Path(os.environ.get("GAIA_DELTA_JARS", Path(__file__).resolve().parents[4] / ".jars"))
    return sorted(folder.glob("delta-*.jar")) if folder.is_dir() else []


def get_spark() -> Any:
    """One local SparkSession per process (startup is slow; tests share it)."""
    global _SPARK
    with _SPARK_LOCK:
        if _SPARK is None:
            os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
            from pyspark.sql import SparkSession

            builder = SparkSession.builder
            jars = delta_jars()
            if jars:
                import tempfile

                builder = (
                    builder.config("spark.jars", ",".join(str(j) for j in jars))
                    .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                    .config(
                        "spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"
                    )
                    .config("spark.sql.warehouse.dir", tempfile.mkdtemp(prefix="gaia-wh-"))
                    # Databricks creates Delta tables by default; match it
                    .config("spark.sql.sources.default", "delta")
                    .config("spark.sql.legacy.createHiveTableByDefault", "false")
                )
            _SPARK = (
                builder.master("local[2]")
                .appName("gaia-local")
                .config("spark.sql.catalogImplementation", "in-memory")
                .config("spark.sql.session.timeZone", "UTC")
                .config("spark.sql.variable.substitute", "false")  # ${...} in SQL text stays text (D-194)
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
        # "_pipelines" and "_volumes" hold pipeline state and file drops, not tables
        for schema_dir in sorted(
            p for p in self.data_dir.iterdir() if p.is_dir() and not p.name.startswith("_")
        ):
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
                if t.isTemporary:
                    continue  # session temp views (e.g. a pipeline check's DataFrame) aren't catalog tables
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

    def table_exists(self, asset: AssetRef) -> bool:
        if asset.catalog.lower() != self.catalog.lower():
            return False
        return bool(self.spark.catalog.tableExists(f"{asset.schema_}.{asset.table}"))

    def data_version(self, asset: AssetRef) -> str | None:
        """When the table's file was last written. None for what has no file, such as a view."""
        f = self.data_dir / asset.schema_ / f"{asset.table}.parquet"
        if asset.catalog.lower() != self.catalog.lower() or not f.exists():
            return None
        parts = [f, *f.iterdir()] if f.is_dir() else [f]
        return str(max(p.stat().st_mtime_ns for p in parts))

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
        """Local stand-in for the Databricks writes: parquet under ``data_dir`` (table, merge, append) or a
        view. An identity column is filled with the next numbers after the table's largest. The table version
        is a sidecar counter (``<table>.parquet.gaia_version``), like a Delta version."""
        from pyspark.sql import Window
        from pyspark.sql import functions as F

        name = self.table_name(target)
        self.spark.sql(f"CREATE DATABASE IF NOT EXISTS `{target.schema_}`")
        if mode == "view":
            self.spark.sql(f"CREATE OR REPLACE VIEW {name} AS {select_sql}")
            return WriteResult(mode="view")
        if mode not in ("table", "merge", "append"):
            raise ValueError(f"unknown write mode {mode}")
        path = self.data_dir / target.schema_ / f"{target.table}.parquet"
        vfile = path.with_name(path.name + ".gaia_version")
        existed = self.table_exists(target)
        version_before = int(vfile.read_text()) if existed and vfile.exists() else (0 if existed else None)
        new = self.spark.sql(select_sql)
        if columns:
            new = new.select(*columns)
        written = new.count()
        ident = next(
            (d.split()[0].strip("`") for d in create_columns or [] if "GENERATED ALWAYS AS IDENTITY" in d),
            None,
        )
        old = self.spark.table(name) if mode != "table" and self.table_exists(target) else None
        updated = 0
        if old is not None and mode == "merge":
            if not keys:
                raise ValueError("merge needs business keys")
            updated = new.select(*keys).join(old.select(*keys), keys, "left_semi").count()
            kept = [c for c in old.columns if c not in new.columns]  # MERGE updates only the written columns
            if kept:
                new = new.join(old.select(*keys, *kept), keys, "left")
        if ident:
            top = old.agg(F.max(ident)).first()[0] if old is not None and ident in old.columns else None
            if ident not in new.columns:
                new = new.withColumn(ident, F.lit(None).cast("bigint"))
            w = Window.orderBy(*(keys or new.columns[:1]))
            new = new.withColumn(
                ident,
                F.coalesce(F.col(ident), F.lit(int(top or 0)) + F.row_number().over(w)).cast("bigint"),
            )
        if old is not None:
            if mode == "merge":
                old = old.join(new.select(*keys), keys, "left_anti")
            new = old.unionByName(new, allowMissingColumns=True)
        tmp = path.with_name(path.name + ".tmp")
        new.write.mode("overwrite").parquet(str(tmp))
        self.spark.sql(f"DROP TABLE IF EXISTS {name}")
        if path.exists():
            shutil.rmtree(path)
        tmp.rename(path)
        self.spark.sql(f"CREATE TABLE {name} USING parquet OPTIONS (path '{path.resolve()}')")
        version_after = (version_before if version_before is not None else -1) + 1
        vfile.write_text(str(version_after))
        if batch:
            with self._batches(target).open("a") as f:
                f.write(batch + "\n")
        after = int(self.spark.table(name).count())
        return WriteResult(
            mode=mode,
            created=not existed or mode == "table",
            rows_written=int(written),
            rows_inserted=int(written - updated),
            rows_updated=int(updated),
            rows_deleted=0,
            rows_after=after,
            version_before=version_before,
            version_after=version_after,
            operation={"table": "CREATE OR REPLACE TABLE AS SELECT", "merge": "MERGE", "append": "WRITE"}[
                mode
            ],
        )

    def _batches(self, target: AssetRef) -> Path:
        return self.data_dir / target.schema_ / f"{target.table}.parquet.gaia_batches"

    def load_started(self, target: AssetRef) -> Row:
        return {"marked": True}

    def load_finished(self, target: AssetRef, batch: str, started: Row) -> bool:
        kept = self._batches(target)
        return kept.exists() and batch in kept.read_text().split()

    def write_view(self, target: AssetRef, select_sql: str, *, comment: str = "") -> bool:
        created = not self.table_exists(target)
        self.spark.sql(f"CREATE DATABASE IF NOT EXISTS `{target.schema_}`")
        self.spark.sql(f"CREATE OR REPLACE VIEW {self.table_name(target)} AS {select_sql}")
        return created

    def sql(self, query: str) -> list[Row]:
        """Values in the shapes Databricks' runners return: dates and times as ISO text, decimals as floats. Code
        that only worked with this engine's own passed every test and failed there (D-237)."""
        from gaia.adapters.databricks.sql import normalize_value

        return [
            {k: normalize_value(v) for k, v in r.asDict(recursive=True).items()}
            for r in self.spark.sql(query).collect()
        ]
