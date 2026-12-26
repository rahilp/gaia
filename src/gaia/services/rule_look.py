"""A second look at a business rule: does its formula count what its words say?

Another model call gets the words, the formula, how many rows match and a few masked rows of each side, never the
first model's reasons. What it finds is one question with the answer Gaia recommends, and where it can the formula that
goes with that answer, tried on the tables. It is kept beside the other second opinions (``gaia_second_opinions``)
under the exact words and formula it is about, so a change of either ends it. When the AI budget is tight there is no
second look, and the rule waits for a person as before.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.business_rules import BusinessRule, tidy_inputs
from gaia.domain.contracts import RuleSecondLookResponse
from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items, rule_counts
from gaia.services.container import Gaia
from gaia.services.masking import prompt_value
from gaia.services.second_opinion import AGREE, DISAGREE, TABLE, ready

log = logging.getLogger(__name__)

PURPOSE = "rule_second_look"
ITEM_TYPE = "business_rule"
OUT_TOKENS = 2500  # a sentence or two and a formula, plus what a reasoning model thinks first
MOST = 5  # rules looked at in one go: a pasted procedure can hold dozens
DOUBTED, UNSURE_AT = 0.5, 0.65  # how sure Gaia can be of a rule the second look doubts, or can't judge


@dataclass
class Look:
    verdict: str
    question: str = ""
    answer: str = ""
    found: str = ""  # what the formula counts too, or leaves out
    better: Row | None = None  # expression_sql and inputs_json that go with the answer; it ran on the tables


def rule_hash(row: Mapping[str, Any]) -> str:
    """The words and the formula a look is about."""
    inputs = {
        str(i.get("name")): str(i.get("column") or "") for i in items.loads(row.get("inputs_json"), []) or []
    }
    said = [str(row.get("statement") or ""), str(row.get("expression_sql") or ""), inputs]
    return hashlib.sha256(json.dumps(said, sort_keys=True).encode()).hexdigest()[:32]


def look(
    g: Gaia,
    gateway: Gateway,
    row: Row,
    got: rule_counts.Counted | None,
    columns: list[dict[str, Any]],
    *,
    source: str = "",
) -> Look | None:
    """What a second look finds, None when there was none. ``columns``: what the drafting prompt knows about the
    columns; only those of the rule's own tables are sent. ``source``: the code or notes the rule was read from."""
    if not g.cfg.review.second_opinion or not row.get("expression_sql") or not gateway.room_for_extras():
        return None
    refs = [str(i.get("column") or "") for i in items.loads(row.get("inputs_json"), []) or []]
    tables = {".".join(c.split(".")[:3]).lower() for c in refs if c.count(".") >= 3}
    if got is not None and got.table:
        tables.add(got.table.lower())
    near = {
        t.lower() for x in rule_counts.links(g)[0] for t in (x["table"], x["other"])
        if {x["table"].lower(), x["other"].lower()} & tables
    }  # fmt: skip
    mine = [c for c in columns if ".".join(str(c["ref"]).split(".")[:3]).lower() in tables | near]
    ctx: dict[str, Any] = {
        "words": row.get("statement"),
        "kind": row.get("rule_type"),
        "formula": row["expression_sql"],
        "inputs": [
            {"name": i.get("name"), "column": i.get("column")}
            for i in items.loads(row.get("inputs_json"), []) or []
        ],
        "columns": mine[:120],
        "links": links_for_prompt(g, tables),
    }
    if source.strip():
        ctx["it_comes_from"] = source[:1000]
    if got is not None and not got.error and got.rows:
        privacy = g.cfg.privacy
        safe = rule_counts.shown(
            g,
            got,
            lambda v, _c, verdict: prompt_value(v, sensitive_column=verdict.sensitive, privacy=privacy),
        )
        ctx["today"] = {"rows": got.rows, "one_row_is_one_row_of": got.table} | (
            {"values_it_gives": [{"value": v, "rows": n} for v, n in safe.groups]}
            if got.kinds
            else {"rows_that_match": got.matching}
        )
        if privacy.send_samples:
            ctx |= {"some_rows_that_match" if not got.kinds else "some_rows": safe.yes}
            if safe.no:
                ctx["some_rows_that_do_not_match"] = safe.no
    try:
        resp = gateway.complete_json(
            PURPOSE,
            render(PURPOSE, ctx),
            RuleSecondLookResponse,
            max_tokens=OUT_TOKENS,
            backend=g.second_backend(),
        )
    except (AIFailed, BudgetExceeded) as e:  # no opinion: the rule waits for a person, as it did before
        log.warning("no second look at rule %s: %s", row.get("rule_id"), scrub_error(e, 200))
        return None
    if resp.verdict == AGREE:
        return Look(AGREE)
    found = " ".join(x.strip() for x in (resp.counts_too, resp.leaves_out) if x.strip())
    out = Look(resp.verdict, resp.question.strip(), resp.answer.strip(), found[:600])
    out.better = _better(g, row, resp, columns)
    if not out.question and not found:
        return Look(AGREE)  # a doubt without a reason helps nobody
    if out.better and _same_rows(g, row, out.better, got):
        return Look(AGREE)  # the formula it would rather have counts the same rows
    return out


def _better(g: Gaia, row: Row, resp: RuleSecondLookResponse, columns: list[dict[str, Any]]) -> Row | None:
    from gaia.services.rule_drafting import _column_lookup

    if not resp.expression_sql:
        return None
    refs = [str(c["ref"]) for c in columns]
    find = _column_lookup(refs)
    bound = [(i.name, i.term, find(i.column or "")) for i in resp.inputs]
    wrote = resp.expression_sql
    if "{" not in wrote and not re.search(r"\bselect\b", wrote, re.I):  # orders.total, written out
        bound = []
        for name in dict.fromkeys(
            re.findall(r"\b[A-Za-z_]\w*\.[A-Za-z_]\w*\b", re.sub(r"'[^']*'", "''", wrote))
        ):
            if column := find(name):
                as_input = name.replace(".", "_").lower()
                bound.append((as_input, None, column))
                wrote = re.sub(rf"(?<![\w.]){re.escape(name)}\b", "{" + as_input + "}", wrote)
    if any(c is None for _, _, c in bound):
        return None
    sql, inputs = tidy_inputs(wrote, bound)
    rule = BusinessRule(
        name=str(row["name"]),
        statement=str(row["statement"]),
        rule_type=row["rule_type"],
        expression_sql=sql,
        inputs=inputs,
    )
    if rule.problems() or sql == row.get("expression_sql"):
        return None
    used = {i.name: i for i in inputs if i.name in rule.placeholders()}
    better: Row = {
        "expression_sql": sql,
        "inputs_json": items.dumps([i.model_dump() for i in used.values()]),
    }
    tried = rule_counts.count(g, {**row, **better})
    return better if tried is not None and not tried.problem else None


def _same_rows(g: Gaia, row: Row, better: Row, got: rule_counts.Counted | None) -> bool:
    """Whether both formulas are true for exactly the same rows today."""
    if got is None or got.kinds or got.error:
        return False
    names = {str(i["name"]): i for i in items.loads(row.get("inputs_json"), []) or []}
    theirs = items.loads(better["inputs_json"], []) or []
    sql = str(better["expression_sql"])
    both = list(names.values())
    for i in theirs:  # the inputs of both in one formula, under names that don't clash
        sql = sql.replace("{" + str(i["name"]) + "}", "{gaia_b_" + str(i["name"]) + "}")
        both.append({**i, "name": f"gaia_b_{i['name']}"})
    apart = f"NOT (COALESCE({row['expression_sql']}, FALSE) <=> COALESCE({sql}, FALSE))"
    diff = rule_counts.count(
        g, {**row, "rule_type": "derivation", "expression_sql": apart, "inputs_json": items.dumps(both)}
    )
    return (
        diff is not None
        and not diff.problem
        and not diff.kinds
        and diff.rows == got.rows
        and not diff.matching
    )


def links_for_prompt(g: Gaia, tables: set[str] | None = None) -> list[dict[str, Any]]:
    """The approved links between tables; ``tables`` in lower case: only those of these tables."""
    return [
        {"table": x["table"], "points_to": x["other"], "on": [f"{a} = {b}" for a, b in x["on"]]}
        for x in rule_counts.links(g)[0]
        if tables is None or {x["table"].lower(), x["other"].lower()} & tables
    ]


# --- kept and answered ----------------------------------------------------------------------------------
def keep(g: Gaia, row: Row, got: Look, *, call: Any = None, run_id: str | None = None) -> None:
    if not ready(g.store):
        return
    said = {"question": got.question, "answer": got.answer, "found": got.found, "better": got.better}
    g.store.insert(
        TABLE,
        [
            {
                "opinion_id": items.new_id(),
                "item_type": ITEM_TYPE,
                "item_id": str(row["rule_id"]),
                "item_version": int(row.get("version") or 1),
                "draft_hash": rule_hash(row),
                "asset_id": row.get("asset_id"),
                "verdict": got.verdict,
                "reason": None if got.verdict == AGREE else json.dumps(said),
                "model": getattr(call, "model", None),
                "endpoint": getattr(call, "endpoint", None),
                "prompt_template": versioned(PURPOSE),
                "call_id": getattr(call, "call_id", None),
                "run_id": run_id,
                "checked_at": items.now(),
            }
        ],
    )


def open_question(g: Gaia, row: Row) -> Look | None:
    """What the second look asks about this rule as it reads now, None when nothing or when it was answered."""
    if not ready(g.store):
        return None
    rows = g.store.select(
        TABLE,
        {"item_type": ITEM_TYPE, "item_id": str(row["rule_id"]), "draft_hash": rule_hash(row)},
        order_by="checked_at",
    )
    if not rows or rows[-1].get("verdict") == AGREE:
        return None
    said = items.loads(rows[-1].get("reason"), {}) or {}
    return Look(
        str(rows[-1]["verdict"]),
        str(said.get("question") or ""),
        str(said.get("answer") or ""),
        str(said.get("found") or ""),
        said.get("better") or None,
    )


def asked(g: Gaia, row: Row) -> bool:
    """Whether the second look asked something about this rule as it reads now, answered or not."""
    if not ready(g.store):
        return False
    mine = {"item_type": ITEM_TYPE, "item_id": str(row["rule_id"]), "draft_hash": rule_hash(row)}
    return any(r.get("verdict") != AGREE for r in g.store.select(TABLE, mine))


def answer(g: Gaia, row: Row, yes: bool, actor: str) -> Row:
    """A person answers what the second look asked. Yes: the rule gets the recommended formula and waits for its
    approval as before. No: the formula stays, and the question isn't asked again."""
    from gaia.services import business_rules
    from gaia.services.second_opinion import AGREE as SETTLED

    asked = open_question(g, row)
    if asked is None:
        raise ValueError("Someone answered this meanwhile. Open the rule again.")
    if yes:
        if not asked.better:
            raise ValueError("Gaia has no formula for this answer. Change the formula or the words.")
        why = f"Gaia asked: {asked.question or asked.found} {actor} said yes, so Gaia changed the formula"
        return business_rules.take_formula(g.store, row, asked.better, actor, why)
    keep(g, row, Look(SETTLED))
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type=ITEM_TYPE,
        entity_id=str(row["rule_id"]),
        action="answer",
        after={"question": asked.question, "answer": "no, the formula stays"},
    )
    return row


def sure_at_most(got: Look | None) -> float:
    if got is None or got.verdict == AGREE:
        return 1.0
    return DOUBTED if got.verdict == DISAGREE else UNSURE_AT
