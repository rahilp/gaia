"""Turn typed text into a Goal: slash forces the type, else the model, else keywords (D-094)."""

from __future__ import annotations

import logging
import re
from typing import Any

from gaia.domain.intent import GOALS, MAX_OBJECTS, Goal, GoalType, IntentResponse, ObjRef
from gaia.domain.unfamiliar import words as split_words
from gaia.services.intent import keywords
from gaia.services.intent.catalog import Catalog
from gaia.services.intent.parse import parse
from gaia.services.intent.resolve import STOP, WHEN, Resolution, resolve

log = logging.getLogger(__name__)

MAX_TABLE_CANDIDATES = 40
MAX_BUSINESS_NAMES = 25
ANSWER_TOKENS = 2000  # a model that thinks first writes that down too: at 400 its answer was cut off (L2-7)
CLARIFY = (
    "Add more detail. Do you want to connect, describe, check, fix, match, build, protect or "
    "explain something?"
)


def interpret(g: Any, cat: Catalog, text: str, *, use_model: bool = True) -> Goal:
    parsed = parse(text)
    res = resolve(parsed, cat, plain_words=not (parsed.mentions or parsed.names))  # tags win over guesses
    if parsed.slash:
        goal = Goal(parsed.slash, list(res.objects), source="slash", confidence=1.0)
    elif use_model:
        goal = _ask_model(g, cat, parsed.clean_text, res) or _by_keywords(parsed.clean_text, res)
    else:
        goal = _by_keywords(parsed.clean_text, res)
    goal.text = text.strip()
    lead = f"{parsed.slash.value.capitalize()} " if parsed.slash else ""
    goal.title = goal.title or (goal.summary or lead + parsed.clean_text)[:80]
    if parsed.slash and not goal.summary:
        goal.summary = goal.title
    goal.ambiguous = {k: v for k, v in res.ambiguous.items() if not any(o in goal.objects for o in v)}
    goal.unknown = [*res.unknown, *res.gone]
    goal.out_of_scope = res.out_of_scope
    if parsed.bad_slash:
        goal.unknown.append("/" + parsed.bad_slash)
    said: list[str] = []
    if goal.goal_type == GoalType.UNCLEAR and (best := _best_type(parsed.clean_text, goal)):
        goal.goal_type, why = best
        goal.clarification = None
        said.append(f"Gaia’s best guess is “{GOALS[goal.goal_type].label}”, because {why}.")
    if goal.goal_type in ABOUT_TABLES and not (goal.objects or goal.unknown or goal.out_of_scope):
        found = _best_tables(cat, parsed.clean_text)
        goal.objects = [o for o, _ in found]
        if found:
            names = " and ".join(f"{o.label} (for “{'”, “'.join(w)}”)" for o, w in found)
            said.append(f"Selected {names}, because the names match your description.")
    if (
        goal.source == "keyword"
        and not (goal.unknown or goal.out_of_scope)
        and (more := _where_the_time_is(cat, parsed.clean_text, goal))
    ):
        goal.objects.append(more[0])
        said.append(f"Added {more[0].label}, because that table has “{more[1]}” for {more[2]}.")
    _nearest_first(goal, cat, said)
    goal.guess = " ".join(said)
    if goal.goal_type == GoalType.UNCLEAR and not goal.clarification:
        goal.clarification = CLARIFY
    return goal


# These plans start with "Choose tables", so Gaia chooses the likeliest ones (D-272)
ABOUT_TABLES = (
    GoalType.DESCRIBE, GoalType.QUALITY, GoalType.FIX, GoalType.BUILD, GoalType.KPI, GoalType.RULE, GoalType.EXPLAIN,
)  # fmt: skip
MAX_GUESSED = 3
_ASKS = re.compile(r"\b(which|who|what|how (many|much|often)|where)\b", re.I)
_AMOUNT = re.compile(
    r"\b(how (many|much|often)|most|least|top|best|worst|highest|lowest|biggest|fewest|more|less|total|average|"
    r"number of|share|percent\w*|trend|longest|shortest|slowest|fastest|largest|smallest|oldest|newest|cheapest|per|each|every|by (hour|day|week|month|quarter|year))\b",
    re.I,
)


def _best_type(text: str, goal: Goal) -> tuple[GoalType, str] | None:
    """The likeliest kind of goal and why, when the words fit none or several. None: nothing to go on."""
    gt, top2, _ = keywords.classify(text)
    if gt != GoalType.UNCLEAR or top2:
        return (gt if gt != GoalType.UNCLEAR else top2[0]), "your words fit that best"
    if _AMOUNT.search(text) and (_ASKS.search(text) or goal.objects):
        return GoalType.KPI, "you ask for a number to compare, and a KPI is where Gaia agrees how to count it"
    if goal.objects:
        return GoalType.DESCRIBE, "you name tables and not what to do with them, and this comes first"
    return None


def _folded(text: str) -> set[str]:
    """The words of a text, one form for one and many: "refunds" and "Refund Amount" share a word."""
    out = set()
    for w in split_words(text):
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif w.endswith("sses"):
            w = w[:-2]
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


NOT_SAID = {_ for w in STOP | WHEN for _ in _folded(w)} | {"id", "name", "number", "code", "type"}


_ASKING = {
    "find",
    "many",
    "much",
    "often",
    "long",
    "most",
    "least",
    "number",
    "total",
    "make",
    "tell",
    "show",
}
_LATE = {"late", "lateness", "delay", "delayed", "overdue", "tardy", "punctual", "behind"}


def content_words(text: str) -> set[str]:
    """The words of a question or a KPI that say what it is about. Late, delayed and on time are about one thing."""
    out = {w for w in _folded(text) - NOT_SAID - _ASKING if len(w) > 2}
    if out & _LATE or re.search(r"\bon[\s_-]?time\b", text, re.I):
        out = (out - _LATE - {"time"}) | {"late"}
    return out


def _best_tables(cat: Catalog, text: str) -> list[tuple[ObjRef, list[str]]]:
    """The tables whose own names or column names have the goal's words, and which words. A word few
    tables have says more than one many have. A second table only adds words the first lacks, from the same
    catalog."""
    said = _folded(text) - NOT_SAID
    by_name: dict[str, set[str]] = {}
    has: dict[str, set[str]] = {}
    tables = [o for o in cat.objects if o.kind == "table" and o.in_scope]
    for o in tables:
        by_name[o.id] = said & _folded(o.id.rsplit(".", 1)[-1])
        has[o.id] = by_name[o.id] | (said & {w for n in cat.column_names.get(o.id, []) for w in _folded(n)})
    many = {w: sum(w in h for h in has.values()) for w in said}
    out: list[tuple[ObjRef, list[str]]] = []
    left = set(said)
    while len(out) < MAX_GUESSED:
        near = [o for o in tables if not out or o.id.split(".")[0] == out[0][0].id.split(".")[0]]
        scored = [
            (sum((3 if w in by_name[o.id] else 1) / many[w] for w in has[o.id] & left), o)
            for o in near
            if has[o.id] & left
        ]
        if not scored:
            break
        group = out[0][0].group if out else ""
        _, o = min(scored, key=lambda x: (-x[0], x[1].group != group, x[1].id))
        out.append((o, sorted(has[o.id] & left)))
        left -= has[o.id]
    return out


_HOW_LONG = re.compile(
    r"\b(how long|long(er|est)|short(er|est)|slow(er|est|ly)?|fast(er|est)?|quick(er|est|ly)?|wait\w*|delay\w*)\b",
    re.I,
)
_TIMES = {"minute", "hour", "second", "duration", "delay", "wait", "elapsed"}


def _where_the_time_is(cat: Catalog, text: str, goal: Goal) -> tuple[ObjRef, str, str] | None:
    """For "which clinics keep patients waiting the longest?" with the clinics and patients named: the table that
    has a time for them, the column that holds it, and which of them it is about. It shares no other word with the
    question. None when a table of the goal has a time itself, or no other one does."""
    mine = [o for o in goal.objects if o.kind == "table"]
    if not mine or not _HOW_LONG.search(text) or len(goal.objects) >= MAX_OBJECTS:
        return None

    def timed(o: ObjRef) -> str:
        return next((n for n in cat.column_names.get(o.id, []) if _folded(n) & _TIMES), "")

    if any(timed(o) for o in mine):
        return None
    catalogs = {o.id.split(".")[0] for o in mine}
    names = {o.label: _folded(o.id.rsplit(".", 1)[-1]) for o in mine}
    about: dict[str, tuple[ObjRef, set[str]]] = {}
    for o in cat.objects:
        if o.kind == "table" and o.in_scope and o not in mine and o.id.split(".")[0] in catalogs:
            cols = [_folded(n) for n in cat.column_names.get(o.id, [])]
            if things := {label for label, n in names.items() if any(n <= c for c in cols)}:
                about[o.id] = (o, things)
    many = {label: sum(label in things for _, things in about.values()) for label in names}
    found = [(o, things) for o, things in about.values() if timed(o)]
    if not found:
        return None
    o, things = min(found, key=lambda x: (-sum(1 / many[t] for t in x[1]), x[0].id))
    return o, timed(o), " and ".join(sorted(things))


def _nearest_first(goal: Goal, cat: Catalog, said: list[str]) -> None:
    """A name that fits several things: not asked when the goal's own tables have it. Otherwise the ones nearest
    to the goal's tables come first, and Gaia fills in the first, which the person can change (D-272)."""
    mine = [t for o in goal.objects for t in cat.tables_of(o)]
    schemas, catalogs = {t.rsplit(".", 1)[0] for t in mine}, {t.split(".")[0] for t in mine}

    def far(o: ObjRef) -> int:
        own = cat.tables_of(o)
        if any(t.rsplit(".", 1)[0] in schemas for t in own):
            return 0
        return 1 if any(t.split(".")[0] in catalogs for t in own) else 2

    for name, options in list(goal.ambiguous.items()):
        if any(t in mine for o in options for t in cat.tables_of(o)):
            del goal.ambiguous[name]
            continue
        goal.ambiguous[name] = options = sorted(options, key=far)
        if options[0].in_scope and len(goal.objects) < MAX_OBJECTS:
            goal.objects.append(options[0])
            said.append(f"“{name}” fits more than one thing, and Gaia chose {options[0].label}.")


def _by_keywords(text: str, res: Resolution) -> Goal:
    gt, top2, conf = keywords.classify(text)
    clar = None
    if gt == GoalType.UNCLEAR and len(top2) == 2:
        clar = f"Do you want to {GOALS[top2[0]].label.lower()} or {GOALS[top2[1]].label.lower()}?"
    return Goal(gt, list(res.objects), source="keyword", confidence=min(conf, 0.6), clarification=clar)


def context(cat: Catalog, text: str, res: Resolution) -> dict[str, Any]:
    """What the model sees: names of tables and columns only, never data values (D-094 #4)."""
    explicit = [o.ref for o in res.objects]
    typed = _folded(text)  # "refunds" finds the table with a Refund Amount
    words = typed - NOT_SAID
    named_schemas = {o.id for o in res.objects if o.kind == "schema"}
    scored: list[tuple[float, ObjRef]] = []
    for o in cat.objects:
        if o.kind != "table" or not o.in_scope or o.ref in explicit:
            continue
        names = {o.id, o.label, *o.aliases, *cat.column_names.get(o.id, [])}
        shared = len(words & {w for n in names for w in _folded(n)})
        exact = any((own := _folded(n)) and own <= typed for n in (o.id.rsplit(".", 1)[-1], o.label))
        score = 10 * exact + shared + 5 * (o.group in named_schemas)
        # the table that holds the answer often shares no word with the question, so the rest fill what room is left
        scored.append((score, o))
    tables = [o for _, o in sorted(scored, key=lambda x: (-x[0], x[1].id))]
    cands = [cat.get(r) for r in explicit]
    cands += [o for o in cat.objects if o.kind != "table" and o.in_scope and o.ref not in explicit]
    cands += tables[:MAX_TABLE_CANDIDATES]
    return {
        "text": text,
        "goal_types": [{"id": t.value, "meaning": i.meaning, "example": i.example} for t, i in GOALS.items()]
        + [{"id": "unclear", "meaning": "the request fits none or several", "example": ""}],
        "candidates": [
            {
                "ref": o.ref,
                "kind": o.kind,
                "label": o.label,
                "group": o.group,
                "business_names": sorted(
                    cat.column_names.get(o.id, []), key=lambda n: -len(words & _folded(n))
                )[:MAX_BUSINESS_NAMES],
            }
            for o in cands
            if o is not None
        ],
        "explicit": explicit,
    }


def _ask_model(g: Any, cat: Catalog, text: str, res: Resolution) -> Goal | None:
    from gaia.llm import templates

    ctx = context(cat, text, res)
    allowed = {c["ref"] for c in ctx["candidates"]}
    try:
        gateway = g.gateway(run_id=None, module="core")
        out: IntentResponse = gateway.complete_json(
            "intent", templates.render("intent", ctx), IntentResponse, max_tokens=ANSWER_TOKENS
        )
        call = getattr(gateway, "last_call", None)
    except Exception as e:  # budget, endpoint down, bad output: keywords still work
        log.info("intent model unavailable, using keywords: %s", e)
        return None
    try:
        gt = GoalType(out.goal_type)
    except ValueError:
        return None
    objs = [o for o in res.objects]
    dropped: list[str] = []
    for item in out.objects:
        o = cat.get(item.ref) if item.ref in allowed else None
        if o is None:
            dropped.append(item.ref)
        elif o not in objs:
            objs.append(o)
    return Goal(
        gt,
        objs[:MAX_OBJECTS],
        source="model",
        summary=out.summary or "",
        confidence=float(out.confidence),
        clarification=out.clarification if gt == GoalType.UNCLEAR else None,
        dropped=dropped,
        ai_call_id=call.call_id if call else None,
    )
