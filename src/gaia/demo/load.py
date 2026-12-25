"""Load the "Crunchy Fit" demo dataset into a Databricks **dev** workspace, on request only (D-054).

This is never part of a GAIA install. It runs only from the separate ``gaia-demo`` bundle (which has no
customer target and no schedule), and only when the run passes ``confirm=load-demo-data``.

What it does, in a catalog of its own (default ``gaia_demo``):

1. Creates the catalog, or reuses it only if it carries the GAIA demo marker comment. A catalog without
   the marker is never touched.
2. Writes the crm, pos and erp tables. ``crm.mbr_mstr`` and ``erp.loc`` are built with CTAS from
   ``raw.*`` extracts so Unity Catalog records real table and column lineage.
3. Applies the planted platform metadata: the one existing column comment, the PII tag, and steward
   tags on each schema (stand-ins for owners, which must be real principals).
4. Writes the planted query log to ``raw.query_history`` (same columns as ``system.query.history``) and
   replays it on a SQL warehouse. Workspaces without ``system.query.history`` (Free Edition) point
   ``context.query_history_table`` at the stand-in (D-055).

``drop_main`` removes the catalog again, and only if it carries the marker.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from gaia.adapters.databricks.sql import quote_name, string_literal

if TYPE_CHECKING:
    from gaia.demo.companies.kit import Company

log = logging.getLogger(__name__)

CONFIRM_LOAD = "load-demo-data"
CONFIRM_DROP = "drop-demo-data"
MARKER = "GAIA demo data (Crunchy Fit). Created by gaia-demo-load; drop it with gaia-demo-drop."
SCHEMAS = ("raw", "crm", "pos", "erp", "erp2")
HISTORY_TABLE = "raw.query_history"  # stand-in for system.query.history (D-055)


def history_arrow(queries: Sequence[dict[str, Any]]) -> Any:
    """The planted query log with the system.query.history columns GAIA reads."""
    from datetime import datetime

    import pyarrow as pa

    n = len(queries)
    return pa.table(
        {
            "statement_text": pa.array([q["statement_text"] for q in queries], pa.string()),
            "executed_by": pa.array([q["executed_by"] for q in queries], pa.string()),
            "start_time": pa.array(
                [datetime.fromisoformat(str(q["start_time"])) for q in queries], pa.timestamp("us", tz="UTC")
            ),
            "statement_type": pa.array(["SELECT"] * n, pa.string()),
            "execution_status": pa.array(["FINISHED"] * n, pa.string()),
        }
    )


class Target(Protocol):
    """Where the demo goes. ``SparkTarget`` on Databricks; a fake in tests."""

    def sql(self, statement: str) -> list[dict[str, Any]]: ...

    def write_table(self, full_name: str, table: Any) -> None:
        """Overwrite ``catalog.schema.table`` with a pyarrow table."""
        ...

    def write_file(self, path: str, text: str) -> None:
        """Write a text file into a volume."""
        ...


class DemoRefused(RuntimeError):
    """The loader refused to act (no confirmation, or a catalog it doesn't own)."""


@dataclass
class LoadSummary:
    catalog: str
    tables: dict[str, int] = field(default_factory=dict)
    lineage_tables: list[str] = field(default_factory=list)
    history_table: str = ""
    history_rows: int = 0
    queries_replayed: int = 0
    queries_failed: int = 0


# ---- safety --------------------------------------------------------------------------------------


def catalog_state(t: Target, catalog: str, marker: str = MARKER) -> str:
    """``missing``, ``demo`` (has the marker) or ``other`` (exists, not ours)."""
    names = {str(next(iter(r.values()))) for r in t.sql(f"SHOW CATALOGS LIKE {string_literal(catalog)}")}
    if catalog not in names:
        return "missing"
    rows = t.sql(f"DESCRIBE CATALOG EXTENDED {quote_name(catalog)}")
    return "demo" if any(marker in str(v) for r in rows for v in r.values()) else "other"


def _require(confirm: str, expected: str, action: str) -> None:
    if confirm != expected:
        raise DemoRefused(
            f"Refusing to {action}: this writes demo tables and must be asked for explicitly. "
            f"Run it with confirm={expected}."
        )


# GAIA's own schema in a demo workspace is marked dev, so tools/demo_reset.py may drop it (D-108).
DEV_PROPERTY = "gaia.env"
DEV_VALUE = "dev"
_DEV_RE = re.compile(r"gaia\.env[\s,=:'\"()]*dev\b")


def dev_marked(values: Iterable[Any]) -> bool:
    """Whether DESCRIBE SCHEMA EXTENDED output carries gaia.env=dev (Properties show as ((gaia.env,dev)))."""
    return any(_DEV_RE.search(str(v)) for v in values)


def mark_dev_schema(t: Target, gaia_schema: str) -> None:
    """Create GAIA's schema if needed and mark it dev. Never marks a schema that already holds an install."""
    cat, sch = gaia_schema.split(".")
    exists = t.sql(f"SHOW SCHEMAS IN {quote_name(cat)} LIKE {string_literal(sch)}")
    if exists:
        described = t.sql(f"DESCRIBE SCHEMA EXTENDED {quote_name(cat, sch)}")
        tables = t.sql(f"SHOW TABLES IN {quote_name(cat, sch)}")
        installed = any("gaia_install" in {str(v) for v in r.values()} for r in tables)
        if installed and not dev_marked(v for r in described for v in r.values()):
            raise DemoRefused(
                f"{gaia_schema} already holds a GAIA install that isn't marked as dev, so the loader won't mark "
                f"it. If it really is a dev install, an admin can run: ALTER SCHEMA `{cat}`.`{sch}` SET "
                "DBPROPERTIES ('gaia.env' = 'dev')"
            )
    t.sql(f"CREATE SCHEMA IF NOT EXISTS {quote_name(cat, sch)}")
    t.sql(
        f"ALTER SCHEMA {quote_name(cat, sch)} SET DBPROPERTIES "
        f"({string_literal(DEV_PROPERTY)} = {string_literal(DEV_VALUE)})"
    )


# ---- plan ----------------------------------------------------------------------------------------


@dataclass
class LineageBuild:
    """A table built by CTAS from a raw extract, so lineage is real."""

    target: str  # schema.table
    raw: str  # schema.table
    raw_columns: dict[str, str]  # target column -> raw column


def lineage_builds(lineage: dict[str, Any], catalog: str) -> list[LineageBuild]:
    builds: dict[str, LineageBuild] = {}
    prefix = f"{catalog}."
    for e in lineage["column_edges"]:
        target = e["target_asset"].removeprefix(prefix)
        raw = e["source_asset"].removeprefix(prefix)
        b = builds.setdefault(target, LineageBuild(target=target, raw=raw, raw_columns={}))
        b.raw_columns[e["target_column"]] = e["source_column"]
    return list(builds.values())


def ctas_sql(catalog: str, b: LineageBuild, columns: Sequence[str]) -> str:
    select = ", ".join(
        f"{quote_name(b.raw_columns[c])} AS {quote_name(c)}" if c in b.raw_columns else quote_name(c)
        for c in columns
    )
    return (
        f"CREATE OR REPLACE TABLE {quote_name(catalog, *b.target.split('.'))} AS "
        f"SELECT {select} FROM {quote_name(catalog, *b.raw.split('.'))}"
    )


def metadata_sql(catalog: str, meta: dict[str, Any]) -> list[str]:
    out = []
    for pattern, steward in meta.get("owners", {}).items():
        schema = pattern.removeprefix(f"{catalog}.").removesuffix(".*")
        out.append(
            f"ALTER SCHEMA {quote_name(catalog, schema)} SET TAGS "
            f"({string_literal('steward')} = {string_literal(steward)})"
        )
    for col, comment in meta.get("column_comments", {}).items():
        _, schema, table, column = col.split(".")
        out.append(
            f"ALTER TABLE {quote_name(catalog, schema, table)} ALTER COLUMN {quote_name(column)} "
            f"COMMENT {string_literal(comment)}"
        )
    for col, tags in meta.get("column_tags", {}).items():
        _, schema, table, column = col.split(".")
        pairs = ", ".join(f"{string_literal(k)} = {string_literal(v)}" for k, v in tags.items())
        out.append(
            f"ALTER TABLE {quote_name(catalog, schema, table)} ALTER COLUMN {quote_name(column)} SET TAGS ({pairs})"
        )
    return out


# ---- load / drop ---------------------------------------------------------------------------------


def load(
    t: Target,
    *,
    catalog: str,
    confirm: str,
    as_of: date,
    seed: int = 42,
    replay: Callable[[str], None] | None = None,
    gaia_schema: str = "",
    company: Company | None = None,
) -> LoadSummary:
    """Write the demo into ``catalog``. ``replay`` runs one query (on a SQL warehouse); ``None`` skips it.
    ``company``: a practice company instead of Crunchy Fit. Each has its own marker, so one never
    overwrites another's catalog.

    ``gaia_schema`` (catalog.schema): GAIA's own schema in this dev workspace, marked dev first (D-108)."""
    import pyarrow as pa

    from gaia.demo import generator

    gen: Any = company or generator
    marker = company.marker if company else MARKER
    schemas = ("raw", *company.schemas) if company else SCHEMAS
    _require(confirm, CONFIRM_LOAD, "load demo data")
    state = catalog_state(t, catalog, marker)
    if state == "other":
        raise DemoRefused(
            f"Catalog {catalog!r} already exists and isn't a GAIA demo catalog. Pick another name with "
            f"--catalog; the loader never writes into a catalog it didn't create."
        )
    if gaia_schema:
        mark_dev_schema(t, gaia_schema)
    if state == "missing":
        try:
            t.sql(f"CREATE CATALOG {quote_name(catalog)}")
        except Exception as e:
            raise RuntimeError(
                f"Couldn't create catalog {catalog!r} ({e}). If the workspace needs a managed location, "
                f"create the catalog yourself, then run: COMMENT ON CATALOG `{catalog}` IS '{marker}'"
            ) from e
    t.sql(f"COMMENT ON CATALOG {quote_name(catalog)} IS {string_literal(marker)}")
    for s in schemas:
        t.sql(f"CREATE SCHEMA IF NOT EXISTS {quote_name(catalog, s)}")

    ds = gen.build(as_of, seed)
    summary = LoadSummary(catalog=catalog)
    builds = {b.target: b for b in lineage_builds(gen.build_lineage(catalog), catalog)}

    def arrow(name: str, rename: dict[str, str] | None = None) -> Any:
        cols = ds.tables[name]
        types = ds.types[name]
        rename = rename or {}
        return pa.table({rename.get(c, c): pa.array(v, type=types[c]) for c, v in cols.items()})

    for name, cols in ds.tables.items():
        rows = len(next(iter(cols.values())))
        if name in builds:
            b = builds[name]
            t.write_table(f"{catalog}.{b.raw}", arrow(name, b.raw_columns))
            t.sql(ctas_sql(catalog, b, list(cols)))
            summary.lineage_tables.append(name)
        else:
            t.write_table(f"{catalog}.{name}", arrow(name))
        summary.tables[name] = rows
        log.info("wrote %s.%s (%d rows)", catalog, name, rows)

    if company is None:
        from gaia.demo.changes import PARTNER_DIR, partner_file

        _, sch, vol = PARTNER_DIR  # the files the Landing pipeline loads
        t.sql(f"CREATE SCHEMA IF NOT EXISTS {quote_name(catalog, sch)}")
        t.sql(f"CREATE VOLUME IF NOT EXISTS {quote_name(catalog, sch, vol)}")
        name, text = partner_file(ds.tables["crm.mbr_mstr"]["MBR_ID"], as_of, seed)
        t.write_file(f"/Volumes/{catalog}/{sch}/{vol}/{name}", text)

    for stmt in metadata_sql(catalog, gen.build_platform_metadata(catalog)):
        t.sql(stmt)

    queries = gen.build_queries(as_of, seed, catalog)
    summary.history_table = f"{catalog}.{HISTORY_TABLE}"
    t.write_table(summary.history_table, history_arrow(queries))
    summary.history_rows = len(queries)

    if replay is not None:
        for q in queries:
            try:
                replay(q["statement_text"])
                summary.queries_replayed += 1
            except Exception as e:
                summary.queries_failed += 1
                log.warning("replay failed: %s", e)
    return summary


def drop(t: Target, *, catalog: str, confirm: str, marker: str = MARKER) -> bool:
    """Drop ``catalog`` if, and only if, it carries the demo marker. Returns whether it dropped."""
    _require(confirm, CONFIRM_DROP, "drop the demo catalog")
    state = catalog_state(t, catalog, marker)
    if state == "missing":
        return False
    if state != "demo":
        raise DemoRefused(f"Catalog {catalog!r} isn't a GAIA demo catalog; not dropping it.")
    t.sql(f"DROP CATALOG {quote_name(catalog)} CASCADE")
    return True


# ---- Databricks wiring ---------------------------------------------------------------------------


class SparkTarget:
    def __init__(self, spark: Any) -> None:
        self.spark = spark

    def sql(self, statement: str) -> list[dict[str, Any]]:
        return [r.asDict() for r in self.spark.sql(statement).collect()]

    def write_table(self, full_name: str, table: Any) -> None:
        df = self.spark.createDataFrame(table.to_pandas())
        (
            df.write.mode("overwrite")
            .option("overwriteSchema", "true")
            .saveAsTable(quote_name(*full_name.split(".")))
        )

    def write_file(self, path: str, text: str) -> None:
        Path(path).write_text(text, newline="")


def warehouse_replayer(warehouse_id: str) -> Callable[[str], None]:
    """Run each query on a SQL warehouse so it lands in ``system.query.history`` like an analyst's."""
    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient()

    def run(statement: str) -> None:
        r = w.statement_execution.execute_statement(
            statement=statement, warehouse_id=warehouse_id, wait_timeout="30s"
        )
        while r.status and r.status.state and r.status.state.value in ("PENDING", "RUNNING"):
            time.sleep(1)
            r = w.statement_execution.get_statement(r.statement_id or "")
        state = r.status.state.value if r.status and r.status.state else "UNKNOWN"
        if state != "SUCCEEDED":
            err = r.status.error.message if r.status and r.status.error else state
            raise RuntimeError(err)

    return run


def _args(argv: list[str] | None, confirm_word: str) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="GAIA demo data (dev only)")
    ap.add_argument("--company", default="", help="insurer, retailer or manufacturer; empty = Crunchy Fit")
    ap.add_argument("--catalog", default="", help="default: gaia_demo, or the practice company's own")
    ap.add_argument("--confirm", default="", help=f"must be {confirm_word!r}")
    ap.add_argument("--as-of", default="")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--warehouse-id", default="", help="SQL warehouse for the query replay")
    ap.add_argument("--skip-queries", action="store_true")
    ap.add_argument("--gaia-schema", default="", help="GAIA's catalog.schema to mark as dev (D-108)")
    a = ap.parse_args(argv)
    if a.company:
        from gaia.demo.companies import company

        a.company = company(a.company)
    a.catalog = a.catalog or (a.company.catalog if a.company else "gaia_demo")
    return a


def _spark() -> Any:
    from pyspark.sql import SparkSession

    return SparkSession.builder.getOrCreate()


def load_main(argv: list[str] | None = None) -> None:
    from gaia.services import app_logs

    app_logs.configure(None, process="demo", level="INFO")
    a = _args(argv, CONFIRM_LOAD)
    replay = None
    if not a.skip_queries:
        if not a.warehouse_id:
            raise SystemExit("--warehouse-id is required for the query replay (or pass --skip-queries)")
        replay = warehouse_replayer(a.warehouse_id)
    s = load(
        SparkTarget(_spark()),
        catalog=a.catalog,
        confirm=a.confirm,
        as_of=date.fromisoformat(a.as_of) if a.as_of else date.today(),
        seed=a.seed,
        replay=replay,
        gaia_schema=a.gaia_schema.strip(),
        company=a.company or None,
    )
    print(
        f"GAIA demo loaded into {s.catalog}: {len(s.tables)} tables, lineage via {s.lineage_tables}, "
        f"{s.queries_replayed} queries replayed ({s.queries_failed} failed), {s.history_rows} in "
        f"{s.history_table}. Add '{s.catalog}.*' to scope.include in gaia.yaml so GAIA reads it. If the "
        f"workspace has no system.query.history (Free Edition), also set "
        f"context.query_history_table: {s.history_table}"
    )


def drop_main(argv: list[str] | None = None) -> None:
    from gaia.services import app_logs

    app_logs.configure(None, process="demo", level="INFO")
    a = _args(argv, CONFIRM_DROP)
    marker = a.company.marker if a.company else MARKER
    dropped = drop(SparkTarget(_spark()), catalog=a.catalog, confirm=a.confirm, marker=marker)
    print(f"Dropped {a.catalog}" if dropped else f"{a.catalog} doesn't exist; nothing to drop")
