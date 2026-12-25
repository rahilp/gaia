"""Assets, schemas, profiles and the context packet (spec 8.5)."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

# What a Databricks pipeline keeps next to its tables: the event log, and copies that live only while an update
# runs (one that failed can leave them behind, and reading them is then an error).
_PIPELINE_OWN = re.compile(
    r"^(?:__(?:staging|materiali[sz]ation|dlt|apply_changes|auto_cdc|databricks)_.*"
    r"|event_log_[0-9a-f]{8}(?:_[0-9a-f]{4}){3}_[0-9a-f]{12})$",
    re.IGNORECASE,
)


def is_pipeline_own(table: str) -> bool:
    """A table Databricks made for its own use: never data to describe, check or match (D-232)."""
    return bool(_PIPELINE_OWN.match(table))


class AssetRef(BaseModel):
    catalog: str
    schema_: str = Field(alias="schema")
    table: str

    model_config = {"populate_by_name": True, "frozen": True}

    @property
    def asset_id(self) -> str:
        return f"{self.catalog}.{self.schema_}.{self.table}"

    @classmethod
    def parse(cls, asset_id: str) -> AssetRef:
        parts = asset_id.split(".")
        if len(parts) != 3:
            raise ValueError(f"asset id must be catalog.schema.table, got {asset_id!r}")
        return cls(catalog=parts[0], schema_=parts[1], table=parts[2])

    def __str__(self) -> str:
        return self.asset_id


class Scope(BaseModel):
    include: list[str] = Field(default_factory=lambda: ["*"])
    exclude: list[str] = Field(default_factory=list)

    def matches(self, asset_id: str) -> bool:
        aid = asset_id.lower()
        inc = any(fnmatch.fnmatch(aid, p.lower()) for p in self.include)
        exc = any(fnmatch.fnmatch(aid, p.lower()) for p in self.exclude)
        return inc and not exc


class ColumnSchema(BaseModel):
    name: str
    data_type: str
    nullable: bool = True
    comment: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class TableSchema(BaseModel):
    asset: AssetRef
    columns: list[ColumnSchema]
    comment: str | None = None
    owner: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    table_type: str | None = None  # MANAGED, VIEW, STREAMING_TABLE, ...; None when the platform doesn't say

    def schema_hash(self) -> str:
        payload = [(c.name.lower(), c.data_type.lower()) for c in self.columns]
        return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:16]

    def column(self, name: str) -> ColumnSchema | None:
        for c in self.columns:
            if c.name.lower() == name.lower():
                return c
        return None


class ValueCount(BaseModel):
    value: str | None
    count: int


class ColumnProfile(BaseModel):
    column_name: str
    data_type: str
    row_count: int = 0
    null_count: int = 0
    null_pct: float = 0.0
    distinct_count: int = 0
    min_value: str | None = None
    max_value: str | None = None
    top_values: list[ValueCount] = Field(default_factory=list)
    pattern_shapes: list[ValueCount] = Field(default_factory=list)
    min_length: int | None = None
    max_length: int | None = None
    avg_length: float | None = None
    type_shares: dict[str, float] = Field(default_factory=dict)
    quantiles: dict[str, float] = Field(default_factory=dict)
    # Written with the profile (D-119): the column's verdict, why, and whether stored values were masked.
    sensitive: bool | None = None
    sensitivity: list[str] = Field(default_factory=list)
    values_masked: bool | None = None
    # Rows whose text stands for "no value" (NA, \\N, an empty text), and how it is written (D-214).
    blank_text_count: int = 0
    blank_texts: list[str] = Field(default_factory=list)
    read_error: str | None = None  # why this column couldn't be read, when the rest of its table could

    @property
    def unique_ratio(self) -> float:
        non_null = self.row_count - self.null_count
        return self.distinct_count / non_null if non_null else 0.0


class TableProfile(BaseModel):
    asset: AssetRef
    row_count: int
    sampled: bool = False
    columns: list[ColumnProfile]
    profiled_at: datetime | None = None

    def column(self, name: str) -> ColumnProfile | None:
        for c in self.columns:
            if c.column_name.lower() == name.lower():
                return c
        return None

    def signature(self) -> str:
        """Changes only when the profile changes enough to matter for inference."""
        payload = [
            (c.column_name.lower(), round(c.null_pct, 2), [s.value for s in c.pattern_shapes[:3]])
            for c in sorted(self.columns, key=lambda c: c.column_name.lower())
        ]
        return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:16]


class ColumnEdge(BaseModel):
    source_asset: str
    source_column: str
    target_asset: str
    target_column: str


class Lineage(BaseModel):
    upstream_tables: list[str] = Field(default_factory=list)
    downstream_tables: list[str] = Field(default_factory=list)
    column_edges: list[ColumnEdge] = Field(default_factory=list)
    unread: bool = False  # Databricks wouldn't let Gaia read it, so empty doesn't mean there is none

    def upstream_of(self, asset_id: str, column: str) -> list[ColumnEdge]:
        return [
            e
            for e in self.column_edges
            if e.target_asset.lower() == asset_id.lower() and e.target_column.lower() == column.lower()
        ]


class JoinUsage(BaseModel):
    column: str
    other_asset: str
    other_column: str
    count: int


class ColumnUsage(BaseModel):
    aliases: dict[str, int] = Field(default_factory=dict)  # bare column renamed: `C_O_D AS order_date`
    expression_aliases: dict[str, int] = Field(default_factory=dict)  # `date_trunc(.., C_O_D) AS order_month`
    filters: dict[str, int] = Field(default_factory=dict)
    aggregations: dict[str, int] = Field(default_factory=dict)
    group_by_count: int = 0
    select_count: int = 0


class QueryUsage(BaseModel):
    query_count: int = 0
    columns: dict[str, ColumnUsage] = Field(default_factory=dict)
    joins: list[JoinUsage] = Field(default_factory=list)

    def for_column(self, name: str) -> ColumnUsage:
        for k, v in self.columns.items():
            if k.lower() == name.lower():
                return v
        return ColumnUsage()


class KnownMeaning(BaseModel):
    """An approved meaning passed to the model as a known fact."""

    source: str  # e.g. "gaia_demo.crm.mbr_mstr.MBR_ID" or "glossary"
    relation: str  # same_column_name | upstream | glossary
    business_name: str
    description: str
    semantic_type: str


class ContextPacket(BaseModel):
    """Everything GAIA knows about one table, reused by every module."""

    schema_: TableSchema = Field(alias="schema")
    profile: TableProfile | None = None
    lineage: Lineage = Field(default_factory=Lineage)
    usage: QueryUsage = Field(default_factory=QueryUsage)
    known_meanings: dict[str, list[KnownMeaning]] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}

    @property
    def asset(self) -> AssetRef:
        return self.schema_.asset


def json_dumps(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True)
