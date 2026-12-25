"""Mapping module inputs (spec 10.2, Appendix E.1) and the v1.1 table-level settings (spec 10.8)."""

from __future__ import annotations

import re
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TargetType = Literal[
    "string", "int", "bigint", "smallint", "double", "float", "decimal", "date", "timestamp", "boolean"
]
NullPolicy = Literal["keep", "default", "reject"]
AUDIT_COLUMNS = ("_source_system", "_source_tables", "_loaded_at", "_batch_id", "_record_hash")


def sql_type(t: str) -> str:
    """The type to CAST to: ``string(40)`` is a string whose length is checked, not a Spark type."""
    return "STRING" if t.lower().startswith("string") else t.upper()


class TargetColumn(BaseModel):
    name: str
    type: str = "string"
    required: bool = False
    business_key: bool = False
    description: str | None = None
    # v1.1 #13: keep null, use `default` (a SQL literal), or drop the row. None keeps v1 behaviour.
    null_policy: NullPolicy | None = None
    default: str | None = None

    @field_validator("name")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not _IDENT.match(v):
            raise ValueError(f"target column {v!r} must be a plain identifier")
        return v

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        base = v.lower().split("(")[0].strip()
        allowed = set(TargetType.__args__)  # type: ignore[attr-defined]
        if base not in allowed:
            raise ValueError(f"target type {v!r} must be one of {sorted(allowed)}")
        if not re.fullmatch(r"[a-z]+(\(\d+(,\s*\d+)?\))?", v.lower()):
            raise ValueError(f"bad type {v!r}")
        return v.lower()

    @property
    def max_length(self) -> int | None:
        """``string(40)`` -> 40 (Spark has no length limit; the model's length is checked, v1.1 #14)."""
        m = re.fullmatch(r"string\((\d+)\)", self.type)
        return int(m.group(1)) if m else None

    def effective_null_policy(self) -> NullPolicy | None:
        if self.null_policy:
            return self.null_policy
        return "reject" if self.business_key else None

    def listed_values(self) -> list[str]:
        """``"active, inactive, frozen, pending"`` -> the four values (a code list in the description)."""
        d = (self.description or "").strip()
        parts = [p.strip() for p in d.split(",")]
        if len(parts) >= 2 and all(re.fullmatch(r"[A-Za-z0-9_ -]{1,30}", p) for p in parts):
            return parts
        return []


class LoadPattern(BaseModel):
    """Recorded for the planned Pipelines module (v1.1 #10); codegen still writes a full load."""

    mode: Literal["full", "incremental"] = "full"
    watermark: str | None = None
    scd_type: Literal[1, 2] = 1
    deletes: Literal["ignore", "soft", "hard"] = "ignore"


class SurrogateKey(BaseModel):
    """v1.1 #8: ``hash`` of business key + source system (deterministic), or a BIGINT ``identity`` column."""

    name: str
    method: Literal["hash", "identity"] = "hash"

    @field_validator("name")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not _IDENT.match(v):
            raise ValueError(f"surrogate key {v!r} must be a plain identifier")
        return v


class TargetModel(BaseModel):
    target: str
    description: str | None = None
    purpose: str | None = None  # what the table is for, in the words of the person who asked for it
    columns: list[TargetColumn] = Field(min_length=1)
    # Rows whose business key is missing can't be loaded; duplicates of a business key are collapsed
    # (latest by the driving source's load timestamp). Both are reported (DECISIONS D-021).
    dedupe_business_key: bool = True
    # v1.1 (spec 10.8)
    grain: str | None = None  # "one row per customer"; defaults to one row per business key
    # A row for each item of this list, as table.column or table.column.field: order lines inside an order (D-215)
    one_row_per: str | None = None
    existing_table: str | None = None  # catalog.schema.table imported as the target (#1)
    # catalog.schema the new table goes to; None = the setting, or beside the sources (D-264)
    target_schema: str | None = None
    surrogate_key: SurrogateKey | None = None
    audit_columns: list[str] = Field(default_factory=list)
    key_collision: Literal["prefix", "crosswalk", "none"] = "prefix"
    load: LoadPattern = Field(default_factory=LoadPattern)
    # How the approved code loads the target; None = merge into an existing table, else gaia.yaml's write_mode
    write_mode: Literal["view", "table", "merge", "append"] | None = None

    @field_validator("audit_columns")
    @classmethod
    def _audit(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if c not in AUDIT_COLUMNS]
        if bad:
            raise ValueError(f"audit columns must be among {list(AUDIT_COLUMNS)}; got {bad}")
        return v

    @field_validator("existing_table")
    @classmethod
    def _existing(cls, v: str | None) -> str | None:
        if v and v.count(".") != 2:
            raise ValueError("existing_table must be catalog.schema.table")
        return v

    @field_validator("target_schema")
    @classmethod
    def _schema(cls, v: str | None) -> str | None:
        if v and not (v.count(".") == 1 and all(v.split("."))):
            raise ValueError("target_schema must be catalog.schema")
        return v or None

    @field_validator("target")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not _IDENT.match(v):
            raise ValueError(f"target {v!r} must be a plain identifier")
        return v

    @property
    def business_keys(self) -> list[TargetColumn]:
        return [c for c in self.columns if c.business_key]

    def column(self, name: str) -> TargetColumn | None:
        return next((c for c in self.columns if c.name.lower() == name.lower()), None)

    @property
    def grain_text(self) -> str:
        if self.grain:
            return self.grain
        keys = ", ".join(c.name for c in self.business_keys)
        return f"one row per {keys}" if keys else "one row per source row"

    def problems(self) -> list[str]:
        """Things a person must decide before code can be generated (plain English)."""
        out = []
        for c in self.columns:
            if c.null_policy == "default" and not c.default:
                out.append(f"{c.name} uses a default for missing values but has no default set")
            if c.required and not c.effective_null_policy():
                out.append(f"choose what happens when required column {c.name} is missing")
        if self.load.mode == "incremental" and not self.load.watermark:
            out.append("an incremental load needs a watermark column")
        names = {c.name.lower() for c in self.columns}
        if self.surrogate_key and self.surrogate_key.name.lower() in names:
            out.append(f"surrogate key {self.surrogate_key.name} clashes with a target column")
        return out


def load_target_model(text: str) -> TargetModel:
    data = yaml.safe_load(text) or {}
    m = TargetModel.model_validate(data)
    names = [c.name.lower() for c in m.columns]
    if len(names) != len(set(names)):
        raise ValueError("target column names must be unique")
    clash = sorted(set(names) & set(AUDIT_COLUMNS))
    if clash:
        raise ValueError(f"target columns can't use reserved audit names: {clash}")
    return m


class DraftColumn(BaseModel):
    name: str = Field(description="snake_case column name for the target")
    type: str = Field(description="string, int, bigint, decimal(18,2), date, timestamp or boolean")
    required: bool = False
    business_key: bool = Field(default=False, description="true for the column(s) that identify one row")
    description: str = Field(description="One plain sentence: what the column holds")
    from_columns: list[str] = Field(
        default_factory=list, description="table.column refs it most likely comes from"
    )


class TargetDraftResponse(BaseModel):
    """The AI's first draft of a target table for a /build goal (D-098). A person edits it before saving."""

    target: str = Field(description="snake_case table name")
    description: str = Field(description="What one row is, in one sentence")
    grain: str = Field(description="For example: one row per customer")
    columns: list[DraftColumn] = Field(min_length=1, max_length=80)
    question_for_owner: str | None = None
