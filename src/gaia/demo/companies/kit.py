"""What a practice company is made of, and how it is written to disk.

A company offers the same functions as ``gaia.demo.generator`` (``build``, ``build_queries``,
``build_lineage``, ``build_platform_metadata``), so the local engine and the dev-only Databricks loader can
use either one.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from gaia.demo.generator import FIRST, LAST, Dataset, planted_queries

STR = pa.string()
INT = pa.int32()
LONG = pa.int64()
NUM = pa.float64()
BOOL = pa.bool_()
DAY = pa.date32()
TS = pa.timestamp("us", tz="UTC")

Row = dict[str, Any]


@dataclass(frozen=True)
class Company:
    key: str  # insurer | retailer | manufacturer
    name: str
    industry: str
    catalog: str
    schemas: tuple[str, ...]
    tables: Callable[[date, random.Random], Dataset]
    query_templates: list[tuple[int, str]]  # (times run, SQL with {c} = catalog and {d} = a date)
    analysts: list[str]
    owners: dict[str, str]  # schema -> steward
    lineage: dict[tuple[str, str], dict[str, str]]  # (raw table, table) -> {raw column: column}
    column_comments: dict[str, str] = field(default_factory=dict)  # schema.table.column -> comment
    column_tags: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def marker(self) -> str:
        """The catalog comment that says the loader made this catalog, and may drop it."""
        return (
            f"GAIA demo data ({self.name}, practice company). Created by gaia-demo-load; "
            "drop it with gaia-demo-drop."
        )

    def build(self, as_of: date, seed: int = 42) -> Dataset:
        return self.tables(as_of, random.Random(seed))

    def build_queries(self, as_of: date, seed: int = 42, catalog: str | None = None) -> list[dict[str, str]]:
        return planted_queries(self.query_templates, self.analysts, as_of, seed, catalog or self.catalog)

    def build_lineage(self, catalog: str | None = None) -> dict[str, Any]:
        c = catalog or self.catalog
        cols = [
            {
                "source_asset": f"{c}.{raw}",
                "source_column": a,
                "target_asset": f"{c}.{table}",
                "target_column": b,
            }
            for (raw, table), pairs in self.lineage.items()
            for a, b in pairs.items()
        ]
        return {
            "table_edges": [{"source": f"{c}.{s}", "target": f"{c}.{t}"} for s, t in sorted(self.lineage)],
            "column_edges": cols,
        }

    def build_platform_metadata(self, catalog: str | None = None) -> dict[str, Any]:
        c = catalog or self.catalog
        return {
            "owners": {f"{c}.{s}.*": o for s, o in self.owners.items()},
            "column_comments": {f"{c}.{k}": v for k, v in self.column_comments.items()},
            "column_tags": {f"{c}.{k}": v for k, v in self.column_tags.items()},
        }

    def write(self, out: Path, as_of: date, seed: int = 42) -> Dataset:
        """The same files as ``gaia.demo.generator.write``, for the local engine."""
        ds = self.build(as_of, seed)
        for name, cols in ds.tables.items():
            schema, table = name.split(".")
            path = out / schema / f"{table}.parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.table({c: pa.array(v, type=ds.types[name][c]) for c, v in cols.items()}), path)
        queries = self.build_queries(as_of, seed)
        (out / "queries.sql").write_text(";\n".join(q["statement_text"] for q in queries) + ";\n")
        for file, data in (
            ("query_history", queries),
            ("lineage", self.build_lineage()),
            ("platform_metadata", self.build_platform_metadata()),
            (
                "manifest",
                {
                    "marker": self.marker,
                    "company": self.key,
                    "catalog": self.catalog,
                    "as_of": as_of.isoformat(),
                    "seed": seed,
                    "tables": {n: len(next(iter(c.values()))) for n, c in ds.tables.items()},
                },
            ),
        ):
            (out / f"{file}.json").write_text(json.dumps(data, indent=1))
        return ds


def add_rows(ds: Dataset, name: str, types: dict[str, pa.DataType], rows: list[Row]) -> None:
    ds.add(name, {c: (t, [r[c] for r in rows]) for c, t in types.items()})


def loaded_at(as_of: date, *, days_ago: int = 0) -> datetime:
    """01:00 UTC on the day, or some days earlier for a table whose load stopped."""
    return datetime(as_of.year, as_of.month, as_of.day, 1, tzinfo=UTC) - timedelta(days=days_ago)


def day_between(rng: random.Random, as_of: date, newest: int, oldest: int) -> date:
    return as_of - timedelta(days=rng.randint(newest, oldest))


def at_time(rng: random.Random, d: date) -> datetime:
    return datetime(d.year, d.month, d.day, rng.randint(6, 22), rng.randint(0, 59), tzinfo=UTC)


def person(rng: random.Random) -> tuple[str, str]:
    return rng.choice(FIRST), rng.choice(LAST)


class Planted:
    """Row numbers for planted problems. Each call takes rows no earlier call took, so one bad row has one
    problem and the counts in the golden files stay exact."""

    def __init__(self, rng: random.Random, rows: int) -> None:
        self._free = list(range(rows))
        rng.shuffle(self._free)

    def take(self, n: int, ok: Callable[[int], bool] = lambda i: True) -> list[int]:
        """``n`` free row numbers in order, only among rows that ``ok`` accepts."""
        out = [i for i in self._free if ok(i)][:n]
        taken = set(out)
        self._free = [i for i in self._free if i not in taken]
        return sorted(out)
