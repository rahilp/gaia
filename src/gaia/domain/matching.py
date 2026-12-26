"""Matching the same thing across systems (D-211): the plan people approve, and what the model may answer.

Nothing here knows what the thing is. A plan names tables, the columns that identify a record in each, fields
the tables have in common, and rules over those fields. A record is one distinct key value in one table, so a
thing can live in a master list, in the lines of an order or inside an array.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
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


def doubt_question(label: str, off: bool) -> str:
    """What Gaia asks about a rule that the data can't confirm. The page offers its answers (D-219)."""
    why = "differ in most other things" if off else "have nothing else that confirms it"
    return f"Do these systems use the same {label} for the same thing? The records that share it {why}."


def possible_pairs(plan: MatchPlan, rule: MatchRule, checks: dict[str, Any]) -> int:
    """How many pairs ``rule`` would find if every record of the smaller table of each two had its match."""
    fields = [p.field for p in rule.parts]
    have = [
        min(int((s.get("filled") or {}).get(f) or 0) for f in fields)
        for s in checks.get("sources") or []
        if all((s.get("filled") or {}).get(f) for f in fields)
    ]
    return sum(min(a, b) for i, a in enumerate(have) for b in have[i + 1 :])


def advice(
    plan: MatchPlan, rule: MatchRule, checks: dict[str, Any], off: bool, decided: int = 0
) -> tuple[str, str]:
    """(answer, why): what Gaia recommends to someone it asks whether ``rule`` always means the same thing:
    "yes", or "unsure", which has a person answer pair by pair. It is only shown; nobody's answer is filled in."""
    label = " and ".join(p.field.replace("_", " ") for p in rule.parts)
    if off:
        return "unsure", f"the {label} agrees but most other things don't, so each pair needs a look"
    kinds = {plan.field(p.field).kind for p in rule.parts}
    if any(p.how == "similar" for p in rule.parts) or not kinds & {"id", "email"}:
        return "unsure", f"two different things can have the same {label}"
    if any(r.get("counted") for r in checks.get("rules") or [] if r.get("rule") == rule.label()):
        return (
            "unsure",
            f"the {label} is a plain number that goes up by one, and two systems that both count have the same "
            "numbers for different things",
        )
    possible = possible_pairs(plan, rule, checks)
    found = int(checks.get("unclear") or 0) + decided
    if sum(r.outcome == "ask" for r in plan.rules) > 1 or not possible or not found:
        return "yes", f"the {label} looks like one that is given out once, and nothing speaks against it"
    if found > 1.05 * possible:
        return (
            "unsure",
            f"several records of one table have the same {label}, so it doesn't stand for one thing",
        )
    share = found / possible
    if share < 0.5:
        return "unsure", f"only {share:.0%} of the records that could match have the same {label}"
    n = min(found, possible)
    how = "all of the" if n == possible else f"{n:,} of the"
    return (
        "yes",
        f"{how} {possible:,} pairs there could be have the same {label}, and nothing speaks against it",
    )


WHO = (
    "id",
    "name",
    "email",
    "phone",
)  # the kinds that say who or what a record is; a region or a status doesn't


def lean(fields: Iterable[tuple[str, str, str]]) -> tuple[str, str] | None:
    """(same or different, why) for one pair, from (name, kind, verdict) of each field. None when nothing could be
    compared. A number that identifies someone and differs always speaks against it, and what identifies someone
    counts above a region or a status, which many records share."""
    seen = [(n.replace("_", " "), k, v) for n, k, v in fields if v != "missing"]
    if not seen:
        return None

    def said(some: list[str]) -> str:
        return " and ".join([", ".join(some[:-1]), some[-1]] if len(some) > 1 else some)

    if off := [n for n, k, v in seen if k == "id" and v == "different"]:
        return "different", f"the {said(off)} {'is' if len(off) == 1 else 'are'} different"
    who = [x for x in seen if x[1] in WHO]
    ok, no = ([n for n, _, v in who if (v != "different") is x] for x in (True, False))
    rest = [v != "different" for _, k, v in seen if k not in WHO]
    if not who:
        return (
            "different",
            f"only the {said([n for n, _, _ in seen])} could be compared, and that doesn't say who or what a record is",
        )
    if no and len(ok) <= len(no):
        less = f", also if the {said(ok)} {'agrees' if len(ok) == 1 else 'agree'}" if ok else ""
        return "different", f"the {said(no)} {'differs' if len(no) == 1 else 'differ'}{less}"
    if not no and [k for _, k, _ in who] == ["name"] and rest and sum(rest) * 2 < len(rest):
        return "different", f"only the {said(ok)} agrees, and two different things can have that in common"
    why = f"the {said(ok)} {'agrees' if len(ok) == 1 else 'agree'}"
    if no:
        return "same", f"{why}, and only the {said(no)} {'differs' if len(no) == 1 else 'differ'}"
    against = ", which says more than what differs" if rest and not all(rest) else ""
    return "same", why + (against or ", and nothing that identifies them is different")


def one_of(name: str) -> str:
    """One of the things a set matches, for a question about two records: "store locations" -> "store location".
    A name it can't shorten stays as it is."""
    words = name.split()
    if not words:
        return "thing"
    if words[0][1:] == words[0][1:].lower():  # "Parts", not "SKUs"
        words[0] = words[0].lower()
    last = words[-1]
    low = last.lower()
    if low == "people":
        last = "person"
    elif low.endswith("ies") and len(low) > 4:
        last = last[:-3] + "y"
    elif low.endswith(("sses", "xes", "ches", "shes")):
        last = last[:-2]
    elif low.endswith("s") and (
        last[-2:] == last[-2:-1].upper() + "s" or not low.endswith(("ss", "us", "is"))
    ):
        last = last[:-1]
    return " ".join([*words[:-1], last])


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
# Customers run Gaia on whatever model their workspace has, so a near miss in the shape of an answer is read for
# what it says. Whether it is true is checked on the data (services.matching).
_KINDS = {
    "id": "id", "identifier": "id", "key": "id", "code": "id", "number_or_code": "id", "uuid": "id", "integer": "number",
    "name": "name", "email": "email", "e-mail": "email", "phone": "phone", "telephone": "phone", "date": "date",
    "datetime": "date", "timestamp": "date", "number": "number", "amount": "number", "decimal": "number",
}  # fmt: skip


def _texts(v: Any) -> list[str]:
    """A list of texts, from a list, one text or nothing."""
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, dict):  # {"column": "x"}
        v = list(v.values())
    return [str(x) for x in v if isinstance(x, str | int) and str(x).strip()] if isinstance(v, list) else []


def _dicts(v: Any) -> list[dict[str, Any]]:
    return [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, dict)]


class Tracks(BaseModel):
    """The columns of a table that say which one of some thing a row is about, and what that thing is."""

    columns: list[str] = Field(default_factory=list)  # asked first: the column leads to the thing
    thing: str
    one_row_each: bool = False  # the table is that system's own list of them

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        return {**v, "columns": _texts(v.get("columns"))} if isinstance(v, dict) else v


class TableTracks(BaseModel):
    table: str
    system: str = ""
    tracks: list[Tracks] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        tracks = [x for x in _dicts(v.get("tracks")) if isinstance(x.get("thing"), str)]
        return {**v, "system": str(v.get("system") or ""), "tracks": tracks}


class Thing(BaseModel):
    name: str = ""
    description: str = ""

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if isinstance(v, str):
            return {"name": v}
        return {k: str(v.get(k) or "") for k in ("name", "description")} if isinstance(v, dict) else v


class MatchThingsResponse(BaseModel):
    """Output of prompt ``match_things.v1``. The tables come first: each is looked at on its own, and Gaia
    puts together the ones that track the same thing."""

    KEEP_VALID: ClassVar[str] = "tables"
    tables: list[TableTracks]
    things: list[Thing] = Field(default_factory=list)


class DraftColumns(BaseModel):
    table: str
    columns: list[str]

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        return {**v, "columns": _texts(v.get("columns", v.get("column")))} if isinstance(v, dict) else v


class DraftField(BaseModel):
    name: str
    kind: Kind = "text"
    columns: list[DraftColumns]

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        cols = v.get("columns")
        if isinstance(cols, dict):  # {"table": ["column"]}
            cols = [{"table": t, "columns": c} for t, c in cols.items()]
        cols = [x for x in _dicts(cols) if isinstance(x.get("table"), str)]
        return {**v, "kind": _KINDS.get(str(v.get("kind")).strip().lower(), "text"), "columns": cols}


class DraftSource(BaseModel):
    table: str
    system: str = ""
    # asked for, but an answer without it still counts: Gaia then takes the key from the data
    key_columns: list[str] = Field(json_schema_extra={"minItems": 1, "maxItems": 4})

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        return {**v, "system": str(v.get("system") or ""), "key_columns": _texts(v.get("key_columns"))[:4]}


class DraftPart(BaseModel):
    field: str
    how: Compare = "exact"

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if isinstance(v, str):
            return {"field": v}
        if isinstance(v, dict):
            return {
                **v,
                "how": "similar" if str(v.get("how")).lower().startswith(("sim", "fuz")) else "exact",
            }
        return v


class DraftRule(BaseModel):
    parts: list[DraftPart]
    outcome: Outcome = "ask"

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        parts = v.get("parts")
        parts = parts if isinstance(parts, list) else [parts]
        parts = [
            x
            for x in parts
            if isinstance(x, str) or (isinstance(x, dict) and isinstance(x.get("field"), str))
        ]
        return {
            **v,
            "parts": parts,
            "outcome": "same" if str(v.get("outcome")).strip().lower() == "same" else "ask",
        }


class MatchPlanResponse(BaseModel):
    """Output of prompt ``match_plan.v1``."""

    sources: list[DraftSource]
    fields: list[DraftField]
    rules: list[DraftRule]
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)
    question_for_owner: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _read(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        try:
            sure = float(v.get("confidence", 0.5))
        except (TypeError, ValueError):
            sure = 0.5
        ask = v.get("question_for_owner")
        out = {
            **v,
            "confidence": min(1.0, max(0.0, sure / 100 if sure > 1 else sure)),
            "evidence": [x[:300] for x in _texts(v.get("evidence"))[:6]],
            "question_for_owner": ask.strip()[:500] or None if isinstance(ask, str) else None,
        }
        for part, need in (("sources", "table"), ("fields", "name"), ("rules", "parts")):
            if part in v:  # one that is missing altogether is worth asking for again
                out[part] = [x for x in _dicts(v[part]) if x.get(need)]
        return out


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
