"""Drafting business rules (spec 10.9 "Where rules come from").

The model reads code the customer points at (legacy SQL, stored procedures, ETL jobs), workshop notes, or
the logic repeated in query history, and proposes rules. People approve every one (both halves).
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.business_rules import BusinessRule, RuleInput, tidy_inputs, true_elsewhere
from gaia.domain.contracts import BusinessRulesResponse
from gaia.domain.enums import ActorType
from gaia.llm.gateway import AIFailed, BudgetExceeded
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.business_rules import propose_rule, rule_id_for
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache, history
from gaia.services.masking import Sensitivity
from gaia.services.rule_check import NOT_SURE, check, with_flag

log = logging.getLogger(__name__)
PURPOSE = "business_rules"
MIN_REPEATS = 3


@dataclass
class DraftStats:
    snippets: int = 0
    proposed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    llm_calls: int = 0
    errors: list[str] = field(default_factory=list)


def _columns(g: Gaia, assets: list[str]) -> list[dict[str, Any]]:
    """Columns the model may bind inputs to, with their approved or proposed meanings."""
    out = []
    for aid in assets:
        meanings = {
            str(r["column_name"]).lower(): r
            for r in g.store.select("gaia_column_meanings", {"asset_id": aid, "is_current": True})
        }
        for c in g.collector.describe(AssetRef.parse(aid)).columns:
            m = meanings.get(c.name.lower(), {})
            out.append(
                {
                    "ref": f"{aid}.{c.name}",
                    "business_name": m.get("business_name"),
                    "description": m.get("description"),
                    "data_type": c.data_type,
                }
            )
    return out


def repeated_logic(g: Gaia, assets: list[str], min_repeats: int = MIN_REPEATS) -> list[dict[str, Any]]:
    """Predicates and CASE expressions written again and again in query history, most frequent first."""
    schemas = SchemaCache(g)
    sens = Sensitivity(g)
    seen: Counter[str] = Counter()
    where: dict[str, str] = {}
    for aid in assets:
        ref = AssetRef.parse(aid)
        schema = schemas.get(aid)
        cols = {c.name.lower() for c in schema.columns} if schema else set()
        for rec in history(g, ref, sens):
            try:
                tree = sqlglot.parse_one(rec.statement_text, read="databricks")
            except sqlglot.errors.ParseError:
                continue
            if tree is None:
                continue
            nodes: list[exp.Expression] = [w.this for w in tree.find_all(exp.Where)]
            nodes += list(tree.find_all(exp.Case))
            for n in nodes:
                for part in n.flatten() if isinstance(n, exp.And) else [n]:
                    names = {c.name.lower() for c in part.find_all(exp.Column)}
                    if not names or not names <= cols:
                        continue
                    for c in part.find_all(exp.Column):
                        c.set("table", None)
                    text = part.sql(dialect="databricks")
                    seen[text] += 1
                    where.setdefault(text, aid)
    return [{"sql": s, "asset": where[s], "count": n} for s, n in seen.most_common() if n >= min_repeats][:20]


def _column_lookup(refs: list[str]) -> Callable[[str], str | None]:
    """The full name of a column the model named in full, or as ``table.column`` when only one table fits."""
    known = {r.lower(): r for r in refs}

    def find(name: str) -> str | None:
        n = name.strip().replace("`", "").lower()
        ends = [r for k, r in known.items() if "." in n and k.endswith("." + n)]
        return known.get(n) or (ends[0] if len(ends) == 1 else None)

    return find


def _never_true(g: Gaia, rule: BusinessRule) -> tuple[str, list[str]] | None:
    """ "No refund" written as ``refund = 0`` where the column is blank instead: the SQL then counts a blank as 0."""
    from gaia.services.rule_counts import blanks_as_zero

    row = {
        "rule_type": rule.rule_type,
        "expression_sql": rule.expression_sql,
        "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
    }
    return blanks_as_zero(g, row)


OTHER_ROWS = "The rule says nothing about the other rows, so they don't break it"


def _for_its_rows(rule: BusinessRule) -> bool:
    """A check that is about some rows only must hold for all others. True when the draft had to be corrected."""
    if rule.rule_type != "validation" or not rule.expression_sql:
        return False
    fixed = true_elsewhere(rule.statement, rule.expression_sql)
    if fixed:
        rule.expression_sql = fixed
    return bool(fixed)


def sql_for(
    g: Gaia, row: dict[str, Any], statement: str, *, run_id: str | None = None
) -> dict[str, Any] | None:
    """The SQL of a rule whose words a person changed, written again from the new words: ``expression_sql`` and
    ``inputs_json``. None when the model gives nothing usable; the caller then says the two may not agree."""
    old = [str(i.get("column") or "") for i in items.loads(row.get("inputs_json"), []) or []]
    mine = [".".join(c.split(".")[:3]) for c in old if c.count(".") >= 3]
    known = [str(r["asset_id"]) for r in g.store.select("gaia_assets", {"in_scope": True})]
    columns = _columns(g, list(dict.fromkeys([*mine, *known])))[:300]
    ctx: dict[str, Any] = {
        "origin": "workshop_notes",
        "text": statement[:4000],
        "rule_before_the_change": {
            "note": "Write this one rule again for the words in text. Keep its columns where they still fit.",
            "statement": row.get("statement"),
            "expression_sql": row.get("expression_sql"),
            "inputs": items.loads(row.get("inputs_json"), []),
        },
        "snippets": [],
        "columns": columns,
        "existing_rules": [],
    }
    try:
        resp = g.gateway(run_id=run_id, module="core").complete_json(
            PURPOSE, render(PURPOSE, ctx), BusinessRulesResponse
        )
    except (AIFailed, BudgetExceeded) as e:
        log.warning("the SQL of rule %s wasn't written again: %s", row.get("rule_id"), e)
        return None
    column_for = _column_lookup([str(c["ref"]) for c in columns])
    for d in resp.rules:
        if any(i.column and not column_for(i.column) for i in d.inputs):
            continue
        sql, inputs = tidy_inputs(
            d.expression_sql, [(i.name, i.term, column_for(i.column or "")) for i in d.inputs]
        )
        rule = BusinessRule(
            name=str(row["name"]),
            statement=statement,
            rule_type=row["rule_type"],
            expression_sql=sql,
            inputs=inputs,
        )
        if rule.problems():
            continue
        _for_its_rows(rule)
        if fixed := _never_true(g, rule):
            rule.expression_sql = fixed[0]
        return {
            "expression_sql": rule.expression_sql,
            "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
        }
    return None


def _look_again(g: Gaia, rule: BusinessRule, sure: float) -> tuple[list[str], bool]:
    """Checks a draft before anyone is asked about it: (what a person should know, whether it can't be sure). A
    check that names a yes or no column and never reads it is corrected where the data shows that this is meant."""
    row: dict[str, Any] = {
        "rule_id": rule_id_for(rule.name),
        "name": rule.name,
        "statement": rule.statement,
        "rule_type": rule.rule_type,
        "expression_sql": rule.expression_sql,
        "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
        "origin": rule.origin,
        "status": "proposed",
        "confidence": sure,
        "proposed_at": str(items.now()),
    }
    said = []
    if better := with_flag(g, row):
        rule.expression_sql, new = better
        rule.inputs = [*rule.inputs, RuleInput(**new)]
        row |= {
            "expression_sql": rule.expression_sql,
            "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
        }
        said.append(f"The words are about {new['term']}, so the SQL compares it with the condition")
    found = check(g, row)
    # another rule can change or go, so what it says against this one is worked out when someone looks
    return [*said, *found.doubts, *([found.broken] if found.broken else [])], found.any


def _not_in_code(origin: str, text: str, rule: BusinessRule) -> str:
    """Says so when the pasted code reads other tables than the ones the rule was written for."""
    if origin != "existing_code":
        return ""
    words = {w.lower() for w in re.findall(r"\w+", text)}
    tables = sorted({i.column.split(".")[2] for i in rule.inputs if i.column and i.column.count(".") >= 3})
    missing = [t for t in tables if t.lower() not in words]
    return (
        f"The code doesn't mention {' or '.join(missing)}. Check that this is the table the rule is about."
        if missing
        else ""
    )


def draft_rules(
    g: Gaia,
    *,
    origin: str,
    text: str | None = None,
    assets: list[str] | None = None,
    origin_ref: str | None = None,
    actor: str = "gaia:rule-drafting",
    run_id: str | None = None,
) -> DraftStats:
    """``origin``: ``existing_code``, ``workshop_notes`` or ``typed`` (a person's own sentence), with ``text``; or
    ``query_history``."""
    if origin not in ("existing_code", "query_history", "workshop_notes", "typed"):
        raise ValueError("draft rules from existing_code, query_history or workshop_notes")
    stats = DraftStats()
    assets = assets or [r["asset_id"] for r in g.store.select("gaia_assets", {"in_scope": True})]
    snippets = repeated_logic(g, assets) if origin == "query_history" else []
    stats.snippets = len(snippets)
    if origin == "query_history" and not snippets:
        return stats
    if origin != "query_history" and not (text or "").strip():
        raise ValueError("paste the code or notes to draft rules from")
    existing = {
        str(r.get("expression_sql") or "").lower()
        for r in g.store.select("gaia_business_rules", {"is_current": True})
    }
    columns = _columns(g, assets)[:300]
    ctx: dict[str, Any] = {
        "origin": "workshop_notes" if origin == "typed" else origin,
        "text": (text or "")[:20000],
        "snippets": snippets,
        "columns": columns,
        "existing_rules": [
            {"name": r["name"], "statement": r["statement"]}
            for r in g.store.select("gaia_business_rules", {"is_current": True})
        ],
    }
    gateway = g.gateway(run_id=run_id, module="core")
    try:
        resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx), BusinessRulesResponse)
        stats.llm_calls += 1
    except (AIFailed, BudgetExceeded) as e:
        log.warning("business rules not drafted: %s", e)
        stats.errors.append(
            "The AI budget is used up. Write the rule yourself."
            if isinstance(e, BudgetExceeded)
            else "Gaia's AI didn't give an answer it could use. Try again, or write the rule yourself."
        )
        return stats
    if dropped := getattr(gateway, "last_dropped", 0):
        stats.skipped.append(f"{dropped} more that the AI left incomplete")
    column_for = _column_lookup([str(c["ref"]) for c in columns])
    for d in resp.rules:
        bad = [i.column for i in d.inputs if i.column and not column_for(i.column)]
        if bad:  # never accept invented columns
            stats.skipped.append(f"{d.name}: Gaia doesn't know the column {', '.join(bad)}")
            continue
        sql, inputs = tidy_inputs(
            d.expression_sql, [(i.name, i.term, column_for(i.column or "")) for i in d.inputs]
        )
        if (sql or "").lower() in existing or items.get_current(
            g.store, "business_rule", rule_id_for(d.name)
        ):
            stats.skipped.append(f"{d.name}: already in the library")
            continue
        rule = BusinessRule(
            name=d.name,
            statement=d.statement,
            rule_type=d.rule_type,
            expression_sql=sql,
            inputs=inputs,
            origin=origin,
            origin_ref=origin_ref or (d.source_excerpt or "")[:500] or None,
        )
        if rule.problems():
            stats.skipped.append(f"{d.name}: {'; '.join(rule.problems())}")
            continue
        snippet = next((s for s in snippets if s["sql"].lower() in (d.source_excerpt or "").lower()), None)
        ev = [
            "Gaia wrote this from the words someone typed"
            if origin == "typed"
            else f"drafted from {origin.replace('_', ' ')}"
        ]
        if snippet:
            ev.append(f"the same logic appears in {snippet['count']} queries: {snippet['sql']}")
        elif d.source_excerpt:
            ev.append(f"source: {d.source_excerpt[:200]}")
        from gaia.services.business_rules import rule_asset
        from gaia.services.ownership import reviewer_for

        asset = rule_asset(rule)
        if _for_its_rows(rule):
            ev.append(OTHER_ROWS)
        if fixed := _never_true(g, rule):
            rule.expression_sql, why = fixed
            ev += why
        sure = d.confidence
        if elsewhere := _not_in_code(origin, text or "", rule):
            ev.insert(0, elsewhere)
            sure = min(sure, 0.6)
        said, doubted = _look_again(g, rule, sure)
        if doubted:
            sure = min(sure, NOT_SURE)
        ev = [*said, *ev]
        with ai_lineage.drafted_by(getattr(gateway, "last_call", None)):
            row = propose_rule(
                g.store,
                rule,
                actor=f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
                actor_type=ActorType.AI,
                confidence=sure,
                evidence=ev,
                rationale=d.rationale,
                assigned_to=reviewer_for(g, asset) if asset else None,
            )
        stats.proposed.append(str(row["rule_id"]))
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="business_rule",
        entity_id="*",
        action=f"draft:{origin}",
        after={"proposed": stats.proposed, "skipped": stats.skipped},
    )
    return stats
