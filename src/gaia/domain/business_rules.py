"""Business rules library (spec 10.9): one plain-English statement plus its SQL, used by reference."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

BusinessRuleType = Literal["derivation", "classification", "filter", "precedence", "code_map", "validation"]
RuleOrigin = Literal["existing_code", "query_history", "workshop_notes", "ai_proposed", "typed"]
UsedByType = Literal[
    "mapping", "map_filter", "map_precedence", "ref_table", "map_aggregation", "kpi", "dq_rule"
]

_INPUT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class RuleInput(BaseModel):
    """A named input of ``expression_sql`` (``{status}``): the business term and the column carrying it."""

    name: str
    term: str | None = None
    column: str | None = None  # catalog.schema.table.column, the default binding

    @field_validator("name")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v):
            raise ValueError(f"input {v!r} must be a plain identifier")
        return v


class BusinessRule(BaseModel):
    name: str
    statement: str
    rule_type: BusinessRuleType
    expression_sql: str | None = None
    inputs: list[RuleInput] = Field(default_factory=list)
    owner: str | None = None
    origin: RuleOrigin = "typed"
    origin_ref: str | None = None

    def placeholders(self) -> list[str]:
        return list(dict.fromkeys(_INPUT.findall(self.expression_sql or "")))

    def problems(self) -> list[str]:
        out = []
        if not self.statement.strip():
            out.append("a rule needs a plain-English statement")
        if self.rule_type != "precedence" and not (self.expression_sql or "").strip():
            out.append("a rule needs its SQL (the engineer's half)")
        declared = {i.name for i in self.inputs}
        missing = [p for p in self.placeholders() if p not in declared]
        if missing:
            out.append(f"inputs used in the SQL but not declared: {', '.join(missing)}")
        return out


def expand(expression_sql: str, bindings: dict[str, str]) -> str:
    """``{status} IN ('A', 'F')`` with ``{"status": "m.MBR_STS_CD"}`` -> ``(m.MBR_STS_CD) IN ('A', 'F')``."""

    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in bindings:
            raise ValueError(f"rule input {{{name}}} has no column bound")
        return f"({bindings[name]})"

    return _INPUT.sub(sub, expression_sql)
