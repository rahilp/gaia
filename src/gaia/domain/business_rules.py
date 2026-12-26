"""Business rules library (spec 10.9): one plain-English statement plus its SQL, used by reference."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any, Literal

import sqlglot
from pydantic import BaseModel, Field, field_validator
from sqlglot import exp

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


def readable(sql: Any, inputs: Any) -> str:
    """The SQL of a rule for people to read: ``{amt}`` is the column it stands for, or its name when none is set."""
    try:
        got = json.loads(inputs) if isinstance(inputs, str) else inputs or []
    except ValueError:
        got = []
    columns = {str(i.get("name")): str(i.get("column") or "").rpartition(".")[2] for i in got or []}
    return _INPUT.sub(lambda x: columns.get(x[1]) or x[1], str(sql or ""))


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


_MUST = re.compile(
    r"\b(?:must|shall|should|cannot|can't|may not|has to|have to|needs?|requires?|(?:is|are) required)\b",
    re.I,
)
HOLDS_ELSEWHERE = re.compile(
    r"\s*CASE\s+WHEN\b.*\bELSE\s+TRUE\s+END\s*", re.I | re.S
)  # what true_elsewhere writes
_WHEN = re.compile(r"\b(?:when|whenever|if|once|while|where)\b", re.I)


def _which_rows(statement: str) -> tuple[str, str]:
    """The part of a sentence that says which rows it is about, and the part that says what they must be: "Completed
    trips" and "have a driver" of "Completed trips must have a driver", "when it is completed" and "a driver" of "a
    trip needs a driver when it is completed". Both empty when it names no rows."""
    if must := _MUST.search(statement):
        after = statement[must.end() :]
        when = _WHEN.search(after)
        about = statement[: must.start()] + (f" {after[when.start() :]}" if when else "")
        return about, after[: when.start()] if when else after
    clause = re.match(r"\s*(?:when|whenever|if|once)\b[^,]*,", statement, re.I)
    return (clause[0], statement[clause.end() :]) if clause else ("", "")


def _must_be(value: str, column: str, what: str) -> bool:
    """Whether ``what`` asks for this value itself: "be 'Closed'", "have status Closed", not "have a closed date"."""
    last = re.escape(column.lower().rsplit("_", 1)[-1])
    word = re.escape(value.lower())
    before = rf"\b(?:be|is|are|equals?|equal to|set to|{last})\s+(?:(?:either|always|only|in|a|an|the)\s+)*"
    return bool(re.search(rf"['\"‘“]{word}['\"’”]|{before}{word}(?!\w)", what))


def true_elsewhere(statement: str, expression_sql: str) -> str | None:
    """The SQL of "when A then B" written as ``A AND B``, corrected: rows where A is false don't break the rule.
    None when it isn't that. A is a comparison with a word that the sentence uses to say which rows it is about,
    so "every order must be in EUR and have a customer" stays as it is."""
    about, what = (x.lower() for x in _which_rows(statement))
    if not about:
        return None
    try:
        tree = sqlglot.parse_one(_INPUT.sub(r"in__\1", expression_sql), dialect="databricks").unnest()
    except Exception:
        return None
    if not isinstance(tree, exp.And):
        return None

    def names_the_rows(n: exp.Expr) -> bool:
        n = n.unnest()
        said = [n.expression] if isinstance(n, exp.EQ) else n.expressions if isinstance(n, exp.In) else []
        column = str(n.this.name).removeprefix("in__") if said else ""
        return bool(said) and all(
            isinstance(x, exp.Literal)
            and x.is_string
            and not _must_be(x.name, column, what)
            and re.search(rf"(?<!\w){re.escape(x.name.lower())}(?!\w)", about)
            for x in said
        )

    parts = list(tree.flatten(unnest=False))  # "B OR C" keeps its brackets
    when = [p for p in parts if names_the_rows(p)]
    then = [p for p in parts if not any(p is w for w in when)]
    if not when or not then:
        return None

    def text(some: list[exp.Expr]) -> str:
        return re.sub(r"\bin__(\w+)", r"{\1}", " AND ".join(p.sql(dialect="databricks") for p in some))

    return f"CASE WHEN {text(when)} THEN {text(then)} ELSE TRUE END"
