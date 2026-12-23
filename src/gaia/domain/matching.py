"""Matching the same thing across systems (D-207): the plan people approve, and what the model may answer.

Nothing here knows what the thing is. A plan names tables, the columns that identify a record in each, fields
the tables have in common, and rules over those fields. A record is one distinct key value in one table, so a
thing can live in a master list, in the lines of an order or inside an array.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field, model_validator

Kind = Literal["id", "name", "email", "phone", "date", "number", "text"]
Compare = Literal["exact", "similar"]
Outcome = Literal["same", "ask"]
SIMILAR_KINDS = frozenset({"name", "text"})  # the kinds two values can be "almost the same" in

# Words people type where a value is missing. Never applied to a table's own key ("NA" is Namibia's code).
PLACEHOLDERS = ["n/a", "na", "none", "null", "nil", "unknown", "undefined", "not available", "tbd", "test"]


class MatchSource(BaseModel):
    asset: str
    system: str = ""  # what people call the system it comes from
    key: list[str] = Field(min_length=1, max_length=4)


class MatchField(BaseModel):
    name: str = Field(min_length=1)
    kind: Kind = "text"
    # asset -> its columns; several are read as one value (first name, last name)
    columns: dict[str, list[str]]


class RulePart(BaseModel):
    field: str
    how: Compare = "exact"


class MatchRule(BaseModel):
    parts: list[RulePart] = Field(min_length=1, max_length=4)
    outcome: Outcome = "ask"

    def label(self) -> str:
        return " and ".join(p.field if p.how == "exact" else f"similar {p.field}" for p in self.parts)


class MatchPlan(BaseModel):
    """What is approved: exactly this is what the table is built from (``plan_hash``)."""

    sources: list[MatchSource]
    fields: list[MatchField]
    rules: list[MatchRule]
    ignore: list[str] = Field(default_factory=lambda: list(PLACEHOLDERS))

    def field(self, name: str) -> MatchField:
        return next(f for f in self.fields if f.name == name)

    def plan_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()[:16]

    def problems(self) -> list[str]:
        """What is wrong with the plan before anything is counted, in words a person can act on."""
        out: list[str] = []
        assets = [s.asset for s in self.sources]
        if len(assets) < 2:
            out.append("Matching needs at least two tables.")
        if len({a.lower() for a in assets}) != len(assets):
            out.append("A table is listed twice.")
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names):
            out.append("Two fields have the same name.")
        for f in self.fields:
            if stray := [a for a in f.columns if a not in assets]:
                out.append(f"{f.name} uses {stray[0]}, which isn't one of the tables.")
        if not self.rules:
            out.append("Add at least one rule.")
        for i, r in enumerate(self.rules, 1):
            missing = [p.field for p in r.parts if p.field not in names]
            if missing:
                out.append(f"Rule {i} uses {missing[0]}, which isn't one of the fields.")
                continue
            if len({p.field for p in r.parts}) != len(r.parts):
                out.append(f"Rule {i} uses the same field twice.")
            similar = [p for p in r.parts if p.how == "similar"]
            if similar and r.outcome == "same":
                out.append(f"Rule {i}: similar values are only a hint, so a person has to decide those.")
            if any(self.field(p.field).kind not in SIMILAR_KINDS for p in similar):
                out.append(f"Rule {i}: only names and text can be compared as similar.")
            if not self.covered(r):
                out.append(f"Rule {i} can't match anything: no two tables have all of its fields.")
        return out

    def covered(self, rule: MatchRule) -> list[str]:
        """The tables that have every field of ``rule``; empty when fewer than two do."""
        have = [
            s.asset for s in self.sources if all(self.field(p.field).columns.get(s.asset) for p in rule.parts)
        ]
        return have if len(have) > 1 else []


# --- what the model answers -------------------------------------------------------------------------------
class Tracks(BaseModel):
    """The columns of a table that say which one of some thing a row is about, and what that thing is."""

    columns: list[str] = Field(default_factory=list)  # asked first: the column leads to the thing
    thing: str
    one_row_each: bool = False  # the table is that system's own list of them


class TableTracks(BaseModel):
    table: str
    system: str = ""
    tracks: list[Tracks] = Field(default_factory=list)


class Thing(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = ""


class MatchThingsResponse(BaseModel):
    """Output of prompt ``match_things.v1``. The tables come first: each is looked at on its own, and Gaia
    puts together the ones that track the same thing."""

    KEEP_VALID: ClassVar[str] = "tables"
    tables: list[TableTracks] = Field(default_factory=list)
    things: list[Thing] = Field(default_factory=list)


class DraftColumns(BaseModel):
    table: str
    columns: list[str]


class DraftField(BaseModel):
    name: str
    kind: Kind = "text"
    columns: list[DraftColumns]


class DraftSource(BaseModel):
    table: str
    system: str = ""
    key_columns: list[str] = Field(min_length=1, max_length=4)


class MatchPlanResponse(BaseModel):
    """Output of prompt ``match_plan.v1``."""

    sources: list[DraftSource]
    fields: list[DraftField]
    rules: list[MatchRule]
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    question_for_owner: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _short(cls, v: Any) -> Any:
        if isinstance(v, dict) and isinstance(v.get("evidence"), list):
            v = {**v, "evidence": [str(e)[:300] for e in v["evidence"][:6]]}
        return v


# --- why a plan can't be approved -------------------------------------------------------------------------
NOT_CHECKED = "Gaia hasn't checked these rules against the data yet. That takes a few minutes."


def approval_problem(row: dict[str, Any]) -> str | None:
    """Why this set of rules can't be approved: only counted rules can, and only if nothing stands out."""

    def load(v: Any) -> Any:
        return json.loads(v) if isinstance(v, str) and v else (v or {})

    checks = load(row.get("checks_json"))
    plan = MatchPlan.model_validate(load(row.get("plan_json")))
    if found := plan.problems():
        return found[0]
    if checks.get("plan_hash") != plan.plan_hash():
        return NOT_CHECKED
    problems = checks.get("problems") or []
    return str(problems[0]) if problems else None
