"""Intent box (spec GAIA_Intent_Spec.md, D-094): goal types, object references and the model contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

MAX_TEXT = 500  # characters of intent text kept and sent to the model
MAX_OBJECTS = 20  # objects per goal
MAX_PLAN_ASSETS = 500  # tables a goal may expand to before its plan becomes a summary


class GoalType(StrEnum):
    CONNECT = "connect"
    DESCRIBE = "describe"
    QUALITY = "quality"
    FIX = "fix"
    MATCH = "match"
    BUILD = "build"
    PIPELINE = "pipeline"
    KPI = "kpi"
    RULE = "rule"
    PROTECT = "protect"
    EXPLAIN = "explain"
    UNCLEAR = "unclear"


@dataclass(frozen=True)
class GoalInfo:
    label: str
    meaning: str
    example: str
    modules: tuple[str, ...]


# One entry per goal type; the slash command is the value (`/build`). UNCLEAR has no slash.
GOALS: dict[GoalType, GoalInfo] = {
    GoalType.CONNECT: GoalInfo(
        "Connect a system",
        "bring in data from a system or application whose tables aren't in Databricks yet",
        "Connect our Salesforce",
        ("mapping", "pipelines"),
    ),
    GoalType.DESCRIBE: GoalInfo(
        "Describe tables", "document what tables and columns mean", "Document @crm", ("core",)
    ),
    GoalType.QUALITY: GoalInfo(
        "Check data quality",
        "make sure data is valid, complete and fresh",
        "Make sure @sales.orders has no bad dates",
        ("core", "quality"),
    ),
    GoalType.FIX: GoalInfo(
        "Fix bad data",
        "correct wrong, misspelled or missing values, in a corrected copy of a table",
        "Fix the wrong states in @crm.addresses",
        ("core", "quality"),
    ),
    GoalType.MATCH: GoalInfo(
        "Match records",
        "recognize records of the same thing (a customer, a part, a supplier, anything) in different systems",
        "Match the same records across @crm and @billing",
        ("core", "mapping"),
    ),
    GoalType.BUILD: GoalInfo(
        "Build a table",
        "combine and clean source tables into a new target table",
        "Build a clean customer table from @crm.accounts and @billing",
        ("core", "mapping"),
    ),
    GoalType.PIPELINE: GoalInfo(
        "Run it as a pipeline",
        "load a mapped table on a schedule in production",
        "Load the customer table every night",
        ("mapping", "pipelines"),
    ),
    GoalType.KPI: GoalInfo(
        "Define a KPI",
        "define and certify a business metric",
        "Define net revenue from @sales",
        ("core", "semantics"),
    ),
    GoalType.RULE: GoalInfo(
        "Write a business rule",
        "capture a reusable business definition or rule",
        "An account is active when its status is A or F",
        ("core",),
    ),
    GoalType.PROTECT: GoalInfo(
        "Protect data",
        "hide sensitive columns or rows, or change who can see a table",
        "Hide the birth dates in @crm.contacts",
        ("core", "governance"),
    ),
    GoalType.EXPLAIN: GoalInfo(
        "Explain a difference",
        "find out why numbers or definitions differ",
        "Why does net revenue differ between @sales and the finance report?",
        ("core",),
    ),
}

ObjKind = Literal["table", "schema", "domain", "kpi", "rule", "project", "pipeline"]
KINDS: tuple[ObjKind, ...] = ("table", "schema", "domain", "kpi", "rule", "project", "pipeline")
KIND_LABEL = {
    "table": "Tables",
    "schema": "Schemas",
    "domain": "Business domains",
    "kpi": "KPIs",
    "rule": "Business rules",
    "project": "Mapping projects",
    "pipeline": "Pipelines",
}


@dataclass(frozen=True)
class ObjRef:
    """Something a goal can mention. Names only, never values (D-094)."""

    kind: ObjKind
    id: str
    label: str
    group: str = ""  # schema of a table, for grouping in the picker
    aliases: tuple[str, ...] = ()  # other names people use: table name, approved business names
    in_scope: bool = True

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.id}"

    @property
    def token(self) -> str:
        return f"@[{self.kind}:{self.id}]"


@dataclass
class Goal:
    """What a person wants done, as Gaia understood it."""

    goal_type: GoalType
    objects: list[ObjRef] = field(default_factory=list)
    text: str = ""
    title: str = ""
    goal_id: str | None = None
    owner: str = ""
    source: str = "manual"  # model | keyword | slash | manual
    summary: str = ""
    confidence: float = 1.0
    clarification: str | None = None
    ambiguous: dict[str, list[ObjRef]] = field(default_factory=dict)  # name -> options to choose from
    unknown: list[str] = field(default_factory=list)  # names Gaia doesn't know
    out_of_scope: list[ObjRef] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)  # model picks that weren't candidates
    guess: str = ""  # what Gaia filled in by itself and why, said above the plan (D-272)
    ai_call_id: str | None = None  # the model call that interpreted the text (D-132)


class IntentObject(BaseModel):
    ref: str = Field(description="One `ref` from the candidate list, exactly as given")


class IntentResponse(BaseModel):
    goal_type: GoalType
    objects: list[IntentObject] = Field(default_factory=list, max_length=MAX_OBJECTS)
    summary: str = Field(description="One short sentence restating the goal")
    clarification: str | None = Field(default=None, description="A question, only when goal_type is unclear")
    confidence: float = Field(ge=0, le=1)
