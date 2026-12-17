"""Mapping module inputs (spec 10.2, Appendix E.1)."""

from __future__ import annotations

import re
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TargetType = Literal[
    "string", "int", "bigint", "smallint", "double", "float", "decimal", "date", "timestamp", "boolean"
]


class TargetColumn(BaseModel):
    name: str
    type: str = "string"
    required: bool = False
    business_key: bool = False
    description: str | None = None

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

    def listed_values(self) -> list[str]:
        """``"active, inactive, frozen, pending"`` -> the four values (a code list in the description)."""
        d = (self.description or "").strip()
        parts = [p.strip() for p in d.split(",")]
        if len(parts) >= 2 and all(re.fullmatch(r"[A-Za-z0-9_ -]{1,30}", p) for p in parts):
            return parts
        return []


class TargetModel(BaseModel):
    target: str
    description: str | None = None
    columns: list[TargetColumn] = Field(min_length=1)
    # Rows whose business key is missing can't be loaded; duplicates of a business key are collapsed
    # (latest by the driving source's load timestamp). Both are reported (DECISIONS D-021).
    dedupe_business_key: bool = True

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


def load_target_model(text: str) -> TargetModel:
    data = yaml.safe_load(text) or {}
    m = TargetModel.model_validate(data)
    names = [c.name.lower() for c in m.columns]
    if len(names) != len(set(names)):
        raise ValueError("target column names must be unique")
    return m
