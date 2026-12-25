"""Turn typed text into a Goal: slash forces the type, else the model, else keywords (D-094)."""

from __future__ import annotations

import logging
import re
from typing import Any

from gaia.domain.intent import GOALS, MAX_OBJECTS, Goal, GoalType, IntentResponse, ObjRef
from gaia.services.intent import keywords
from gaia.services.intent.catalog import Catalog
from gaia.services.intent.parse import parse
from gaia.services.intent.resolve import STOP, Resolution, resolve

log = logging.getLogger(__name__)

MAX_TABLE_CANDIDATES = 40
MAX_BUSINESS_NAMES = 25
CLARIFY = "Tell Gaia a bit more: do you want to connect, describe, check, fix, match, build, protect or explain something?"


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
    if goal.goal_type == GoalType.UNCLEAR and not goal.clarification:
        goal.clarification = CLARIFY
    return goal


def _by_keywords(text: str, res: Resolution) -> Goal:
    gt, top2, conf = keywords.classify(text)
    clar = None
    if gt == GoalType.UNCLEAR and len(top2) == 2:
        clar = f"Do you want to {GOALS[top2[0]].label.lower()} or {GOALS[top2[1]].label.lower()}?"
    return Goal(gt, list(res.objects), source="keyword", confidence=min(conf, 0.6), clarification=clar)


def context(cat: Catalog, text: str, res: Resolution) -> dict[str, Any]:
    """What the model sees: names of tables and columns only, never data values (D-094 #4)."""
    explicit = [o.ref for o in res.objects]
    words = _words(text) - STOP - {"id"}
    named_schemas = {o.id for o in res.objects if o.kind == "schema"}
    scored: list[tuple[float, ObjRef]] = []
    for o in cat.objects:
        if o.kind != "table" or not o.in_scope or o.ref in explicit:
            continue
        names = {o.id, o.label, *o.aliases, *cat.column_names.get(o.id, [])}
        shared = len(words & {w for n in names for w in _words(n)})
        exact = bool(words & {_one(o.id.rsplit(".", 1)[-1].lower()), o.label.lower()})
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
                    cat.column_names.get(o.id, []), key=lambda n: -len(words & _words(n))
                )[:MAX_BUSINESS_NAMES],
            }
            for o in cands
            if o is not None
        ],
        "explicit": explicit,
    }


def _one(word: str) -> str:
    """A word without its plural, so "facilities" meets "facility_id" and "trucks" meets "truck"."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _words(text: str) -> set[str]:
    return {_one(w) for x in re.findall(r"[a-z0-9_]+", text.lower()) for w in (x, *x.split("_")) if w}


def _ask_model(g: Any, cat: Catalog, text: str, res: Resolution) -> Goal | None:
    from gaia.llm import templates

    ctx = context(cat, text, res)
    allowed = {c["ref"] for c in ctx["candidates"]}
    try:
        gateway = g.gateway(run_id=None, module="core")
        out: IntentResponse = gateway.complete_json(
            "intent", templates.render("intent", ctx), IntentResponse, max_tokens=400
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
