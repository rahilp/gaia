"""Every condition the purpose sets on the rows, followed up.

"Leave out receipts paid any other way" gave no filter and no remark, so the total was wrong and nobody was told. The
model lists what the purpose says about which rows count. A condition that no filter or join covers yet becomes a
filter draft, measured like any other. One that no column can answer stays in sight until a person settles it."""

from __future__ import annotations

import logging
import re
from typing import Any

import yaml

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import PurposeCondition, PurposeConditionsResponse
from gaia.domain.enums import ActorType, Status
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping import copies, filters
from gaia.services.mapping.joins import current_joins
from gaia.services.mapping.project import Project

log = logging.getLogger(__name__)
PROMPT = "purpose_conditions"
ENTITY = "map_project"
FOUND, SETTLED = "purpose_conditions", "purpose_settled"
SETS_ROWS = re.compile(
    r"\b(?:leav(?:e|es|ing) out|exclud\w+|without|except|ignor\w+|skip\w*|omit\w*|only|never|"
    r"(?:do not|don't|doesn't|not) (?:count|include|use|want)|no \w+)\b",
    re.I,
)  # a second look, for a condition the model passes over
NOT_ROWS = re.compile(r"\bone (?:row|line|record) (?:per|for|each)\b", re.I)
PLAIN = {"leave", "leaves", "leaving", "exclude", "excluded", "excluding", "without", "except", "ignore", "only",
         "never", "count", "include", "rows", "that", "this", "with", "from", "were", "have", "other", "table",
         "want", "please", "should", "each", "every", "them", "they", "which", "used"}  # fmt: skip


# "Keep receipts whose store is not in the store list" takes no row out: it asks for a join that keeps them
STAYS = re.compile(
    r"^\W*(?:and |also |always |still |but )*(?:keep|include|show|count)\b(?!.*\bonly\b).*\b(?:"
    r"even (?:if|when|without|those)|(?:no|without a|without any) match|"
    r"not (?:in|on|found in|listed in|known in) (?:the|our|your|a|any) (?P<list>(?:\w+ ){0,2})"
    r"(?:list|table|master|file|data))\b",
    re.I,
)
EITHER = "It can mean: keep these rows too, or use only these. For only these, add a filter."
YEAR = r"\b(?:19|20)\d\d\b"
SETS_DATES = re.compile(
    rf"\b(?:since|after|before|until|from|between|in|during)\b[^,;.]*{YEAR}|"
    r"\b(?:last|past|previous)\s+(?:\d+|\w+)\s+(?:days?|weeks?|months?|quarters?|years?)\b",
    re.I,
)
TAKES_OUT = re.compile(
    r"\b(?:leav(?:e|es|ing) out|exclud\w+|without|except|ignor\w+|skip\w*|omit\w*|never|not|don't|doesn't|no)\b",
    re.I,
)


def clauses(text: str) -> list[str]:
    """The parts of a purpose that say which rows count, as far as their words show it."""
    return [
        x
        for p in re.split(r"(?<=[.;!?])\s+|\n+", text or "")
        for x in split(p)
        if (SETS_ROWS.search(x) or SETS_DATES.search(x)) and not NOT_ROWS.search(x)
    ]


def split(text: str) -> list[str]:
    """One sentence as the conditions in it: "Active members only, with their sales since 2025" is two, and one filter
    answers only one of them. "Only EUR and USD" is one. So is "leave out returns and orders before 2024", where the
    second half on its own would say the opposite."""
    parts: list[str] = []
    sep = ""
    for i, x in enumerate(re.split(r"(\s*[,;]\s*(?:(?:and|but)\s+)?|\s+(?:and|but)\s+)", text.strip(" .;"))):
        if i % 2:
            sep = x
            continue
        if not x:
            continue
        own = SETS_ROWS.search(x) or SETS_DATES.search(x) or NOT_ROWS.search(x)
        if not parts:
            parts.append(x)
            continue
        last = parts[-1]
        said = SETS_ROWS.search(last) or SETS_DATES.search(last) or NOT_ROWS.search(last)
        if own and said and (SETS_ROWS.search(x) or NOT_ROWS.search(x) or not TAKES_OUT.search(last)):
            parts.append(x)
        else:
            parts[-1] = last + sep + x
    return parts or [text]


def _keeps_rows(project: Project, words: str) -> bool:
    """Whether the words ask to keep rows that a join would lose. "Not on the blocked list" does so only when that list
    is one of the source tables. Otherwise it says which rows count."""
    found = STAYS.search(words)
    if found is None or not (named := (found["list"] or "").lower().split()):
        return found is not None
    tables = {w[:4] for a in project.sources for w in AssetRef.parse(a).table.lower().split("_")}
    return any(w[:4] in tables for w in named)


def _answers(part: str, sql: str) -> bool:
    """Whether a condition does this part of a sentence that sets several: a date needs its year in it, and anything
    else needs a comparison besides the one on the date."""
    dated = re.compile(rf"{YEAR}|current_date|interval|add_months|date_sub|months_between", re.I)
    if SETS_DATES.search(part) and not SETS_ROWS.search(part):
        years = re.findall(YEAR, part)
        return all(y in sql for y in years) if years else bool(dated.search(sql))
    return any(not dated.search(x) for x in re.split(r"\bAND\b", sql, flags=re.I))


def _words(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3 and w not in PLAIN}


def _spoken_for(clause: str, said: list[str]) -> bool:
    mine = _words(clause)
    if any(not any(y in s for s in said) for y in re.findall(YEAR, clause)):
        return False
    return any(_words(s) & mine or s.lower() in clause.lower() for s in said if s.strip()) or not mine


_SMALL = frozenset(["a", "an", "and", "are", "as", "at", "be", "by", "do", "does", "for", "from", "has", "in", "is", "it", "its", "of", "on", "or", "our", "that", "the", "these", "this", "to", "we", "which", "who", "with"])  # fmt: skip


def same(one: str, other: str) -> bool:
    """Whether two wordings are one condition: the model quotes the purpose a little longer or shorter each time.
    "paid in EUR" and "paid in USD" are two."""
    a, b = (set(re.findall(r"[a-z0-9]+", x.lower())) - _SMALL for x in (one, other))
    return one.strip().lower() == other.strip().lower() or bool(a and b and (a <= b or b <= a))


def _have(g: Gaia, project: Project) -> list[dict[str, str]]:
    """What decides on rows already, a rejected filter included: its question was answered."""
    rows = g.store.select("gaia_map_filters", {"project_id": project.project_id, "is_current": True})
    out = [
        {"id": str(r["filter_id"]), "keeps": str(r["filter_sql"]), "says": str(r.get("description") or "")}
        for r in rows
        if r["status"] != Status.SUPERSEDED.value and not copies.is_copies(r)
    ]
    return out + [
        {
            "id": str(j["join_id"]),
            "keeps": str(j["join_filter_sql"]),
            "says": "rows used by a join"
            + ("" if j["join_type"] == "inner" else "; it leaves no row of the main table out"),
        }
        for j in current_joins(g, project)
        if j.get("join_filter_sql")
    ]


@ai_lineage.scoped
def follow_up(g: Gaia, gateway: Gateway, project: Project, stats: Any) -> list[dict[str, str]]:
    """Draft the filters the purpose asks for and none covers, and keep the rest as open lines."""
    purpose = (project.model.purpose or "").strip()
    filters.tell_no_match(g, project)
    if not purpose:
        return []
    have = _have(g, project)
    ctx = {
        "purpose": purpose,
        "target": {
            "name": project.entity,
            "description": project.model.description,
            "columns": [c.name for c in project.model.columns],
        },
        "filters": have,
        "sources": [
            {"asset_id": a, "columns": filters._draft_context(g, project, a, "")["columns"]}
            for a in project.sources
        ],
        "hidden_values": filters.HIDDEN_VALUES,
    }
    left: list[dict[str, str]] = []
    said: list[str] = []
    was = read(g, project.project_id, purpose)
    try:
        resp = gateway.complete_json(PROMPT, render(PROMPT, ctx), PurposeConditionsResponse)
        stats.llm_calls += 1
        ai_lineage.adopt(getattr(gateway, "last_call", None))
        by_id = {h["id"]: h for h in have}
        for c in resp.conditions:
            if _keeps_rows(project, c.words):  # said below: no filter keeps rows
                if c.filter_sql and STAYS.search(c.words)["list"]:  # type: ignore[index]
                    said.append(c.words)
                    left.append({"words": c.words, "why": EITHER})
                continue
            there = by_id.get(c.covered_by or "")
            sql, parts = there["keeps"] if there else c.filter_sql or "", split(c.words)
            said += parts
            try:
                why = "" if there else _draft(g, project, c, stats)
                if there:
                    _leaves_them_out(g, project, there["id"], stats)
            except Exception as e:  # the other conditions go on, and this one stays in sight
                log.warning("a condition of %s: %s", project.name, scrub_error(e, 200))
                why = "The effect of this filter couldn't be measured."
            if why:
                left += [{"words": x, "why": why} for x in parts]
            elif len(parts) > 1:
                other = "The filter for this sentence does only the other part of it."
                left += [{"words": x, "why": other} for x in parts if not _answers(x, sql)]
    except (AIFailed, BudgetExceeded) as e:
        stats.errors.append(f"{project.name}: the conditions in the purpose were not checked: {e}")
        said = [f"{h['says']} {h['keeps']}" for h in have]
        left = list(was)  # nobody answered them, and the model didn't look
    inner = [str(j["right_asset"]) for j in current_joins(g, project) if j["join_type"] == "inner"]
    for x in clauses(purpose):
        if _keeps_rows(project, x):
            said.append(x)
            if inner:
                table = AssetRef.parse(inner[0]).table
                why = (
                    f"The join with {table} leaves out rows without a match there. Use Change the join to "
                    "keep them."
                )
                left.append({"words": x, "why": why})
            continue
        if not _spoken_for(x, said) and not any(same(x, k["words"]) for k in left):
            left.append({"words": x, "why": "Gaia found no column that marks these rows."})
    known = [*said, *(x["words"] for x in left)]
    left += [
        x
        for x in was
        if not any(same(x["words"], k) for k in known)
        and (x["why"] == EITHER or not _keeps_rows(project, x["words"]))
    ]  # it stays until a person answers it
    if left or read(g, project.project_id, purpose, settled=True):
        items.audit(
            g.store,
            actor=f"ai:{g.llm_backend.name}:{versioned(PROMPT)}",
            actor_type=ActorType.AI,
            entity_type=ENTITY,
            entity_id=project.project_id,
            action=FOUND,
            after={"purpose": purpose, "open": left},
        )
    return left


def _leaves_them_out(g: Gaia, project: Project, filter_id: str, stats: Any) -> None:
    """The filter that answers a condition has to leave the rows out, and not only blank what is joined to them."""
    row = items.get_current(g.store, "map_filter", filter_id)
    if row is not None and filters.take_rows(g, project, row):
        stats.filters_proposed += 1


def _draft(g: Gaia, project: Project, c: PurposeCondition, stats: Any) -> str:
    """Propose the condition as a filter. Returns why it can't be one, or ""."""
    none = "Gaia found no column that marks these rows."
    known = {a.lower(): a for a in project.sources}
    aid = known.get((c.asset_id or "").lower())
    if not c.filter_sql or aid is None:
        return c.reason.strip() or none
    try:
        q, total, removed = filters.measure(g, project, aid, c.filter_sql)
    except Exception as e:
        log.info("condition of %s doesn't run: %s", project.name, scrub_error(str(e).splitlines()[0], 200))
        return "Gaia wrote a filter for it, but the filter doesn't run on this data."
    key = filters._joined_key(g, project, aid)
    if total and removed == total and not (key and filters.asks_for_none(q)):
        return "Gaia's filter for it would leave out every row."
    prior = g.store.select("gaia_map_filters", {"project_id": project.project_id, "is_current": True})
    twins = [
        r
        for r in prior
        if filters.bare(str(r["filter_sql"]), key).lower() == filters.bare(q, key).lower()
        and r["status"] != Status.SUPERSEDED.value
    ]
    if twins:
        if all(filters.only_blanks(g, project, r) for r in twins):
            _leaves_them_out(g, project, str(twins[0]["filter_id"]), stats)
        return ""
    stands = [
        str(r["filter_sql"])
        for r in prior
        if r["asset_id"] == aid
        and r["status"] in (*items.WAITING, *filters.APPROVED)
        and not filters.only_blanks(g, project, r)
    ]
    if removed and stands and filters.beyond(g, project, aid, q, stands) == 0:
        return ""  # other filters leave these rows out already
    by = f"ai:{g.llm_backend.name}:{versioned(PROMPT)}"
    why = f"The purpose says: {c.words.strip(' .')}. {c.reason}".strip()
    conf = min(c.confidence, filters.MAX_CONFIDENCE)
    said = c.description or c.words
    filters.add_filter(g, project, aid, c.filter_sql, said, by, ai=(by, why, conf), rows=True, words=c.words)
    stats.filters_proposed += 1
    return ""


def read(g: Gaia, project_id: str, purpose: str, *, settled: bool = False) -> list[dict[str, str]]:
    """The conditions of this purpose that nothing covers and nobody settled. ``settled``: those too."""
    rows = g.store.select(
        "gaia_audit_log",
        {"entity_type": ENTITY, "entity_id": project_id, "action": [FOUND, SETTLED]},
        order_by="event_at",
    )
    left: list[dict[str, str]] = []
    done: list[str] = []
    for r in rows:
        after = items.loads(r.get("after_json"), {}) or {}
        if r["action"] == FOUND:
            open_ = list(after.get("open") or []) if after.get("purpose") == purpose.strip() else []
            left = [{**x, "words": w} for x in open_ for w in split(str(x["words"]))]
        else:
            done.append(str(after.get("words") or ""))
    return left if settled else [x for x in left if not any(same(str(x["words"]), w) for w in done)]


def purpose_of(project: dict[str, Any]) -> str:
    try:
        doc = yaml.safe_load(str(project.get("target_model_yaml") or "")) or {}
    except yaml.YAMLError:
        return ""
    return str(doc.get("purpose") or "").strip() if isinstance(doc, dict) else ""


def settle(g: Gaia, project_id: str, words: str, how: str, actor: str) -> None:
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type=ENTITY,
        entity_id=project_id,
        action=SETTLED,
        after={"words": words, "how": how},
    )
