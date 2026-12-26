"""Business rules library (spec 10.9): one plain-English statement plus its SQL, used by reference."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field, field_validator

BusinessRuleType = Literal["derivation", "classification", "filter", "precedence", "code_map", "validation"]
RuleOrigin = Literal["existing_code", "query_history", "workshop_notes", "ai_proposed", "typed"]
UsedByType = Literal[
    "mapping", "map_filter", "map_precedence", "ref_table", "map_aggregation", "kpi", "dq_rule"
]

# '<state>', '<masked>': a value the drafter never saw. Real data does hold '<unknown>' and the like.
_BLANK_VALUE = re.compile(
    r"'\s*<(?!\s*(?:unknown|none|null|blank|empty|missing|other|undefined|n/?a|not[ _][a-z]+)\s*>)[^'<>]+>\s*'",
    re.I,
)
_BRACED = re.compile(r"\{([^{}]*)\}")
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
            raise ValueError(
                "Input names use only letters, numbers and underscores, and start with a letter, like member_status"
            )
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
        if gap := _BLANK_VALUE.search(self.expression_sql or ""):
            out.append(f"{gap[0]} in the SQL isn't a value: say which one counts")
        declared = {i.name for i in self.inputs}
        missing = [p for p in self.placeholders() if p not in declared]
        missing += [
            t.strip()
            for t in _BRACED.findall(self.expression_sql or "")
            if re.fullmatch(r"[A-Za-z_]\w*(?:[ -]+\w+)+", t.strip())  # {Customer Status}: words, not a regex
        ]
        if missing:
            out.append(
                f"Gaia doesn't know which column {' and '.join(f'{{{x}}}' for x in missing)} in the SQL stands for. "
                "Write the column itself, with its table, like orders.total"
            )
        return out


def tidy_inputs(
    expression_sql: str | None, inputs: Iterable[tuple[str, str | None, str | None]]
) -> tuple[str | None, list[RuleInput]]:
    """Drafted ``(name, term, column)`` inputs with names a rule can use, renamed in the SQL too: models write
    ``{Customer Status}`` or name the input ``{status}``, braces included."""
    out: list[RuleInput] = []
    renamed: dict[str, str] = {}
    for raw, term, column in inputs:
        old = raw.strip().strip("{}").strip()
        if old in renamed:
            continue
        name = old
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", old):
            name = re.sub(r"[^a-z0-9]+", "_", old.lower()).strip("_") or "input"
            name = f"c_{name}" if name[0].isdigit() else name
        base, n, taken = name, 1, {i.name.lower() for i in out}
        while name.lower() in taken:
            n += 1
            name = f"{base}_{n}"
        renamed[old] = name
        out.append(RuleInput(name=name, term=term, column=column))
    lowered = [k.lower() for k in renamed]
    loose = {k.lower(): v for k, v in renamed.items() if lowered.count(k.lower()) == 1}

    def sub(m: re.Match[str]) -> str:
        old = m.group(1).strip()
        new = renamed.get(old) or loose.get(old.lower())
        return f"{{{new}}}" if new else m.group(0)

    return (_BRACED.sub(sub, expression_sql) if expression_sql else expression_sql), out


def expand(expression_sql: str, bindings: dict[str, str]) -> str:
    """``{status} IN ('A', 'F')`` with ``{"status": "m.MBR_STS_CD"}`` -> ``(m.MBR_STS_CD) IN ('A', 'F')``."""

    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in bindings:
            raise ValueError(f"rule input {{{name}}} has no column bound")
        return f"({bindings[name]})"

    return _INPUT.sub(sub, expression_sql)
