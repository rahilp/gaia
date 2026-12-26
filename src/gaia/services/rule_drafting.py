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
from gaia.domain.business_rules import BusinessRule, RuleInput, readable, tidy_inputs, true_elsewhere
from gaia.domain.contracts import BusinessRulesResponse, DraftedBusinessRule
from gaia.domain.enums import ActorType
from gaia.domain.rule_words import share
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.business_rules import propose_rule, rule_id_for
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache, history
from gaia.services.masking import Sensitivity, prompt_top_values
from gaia.services.rule_check import NOT_SURE, check, doubts, names_of, with_flag
from gaia.services.rule_counts import Counted, count
from gaia.services.rule_look import AGREE, MOST, keep, links_for_prompt, look, sure_at_most

log = logging.getLogger(__name__)
PURPOSE = "business_rules"
MIN_REPEATS = 3
MOST_COLUMNS = 300  # what one prompt lists


@dataclass
class DraftStats:
    snippets: int = 0
    proposed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    llm_calls: int = 0
    errors: list[str] = field(default_factory=list)


def _columns(g: Gaia, assets: list[str], about: str = "") -> list[dict[str, Any]]:
    """Columns the model may bind inputs to, with their approved or proposed meanings, and the values of a column
    that has only a few: a condition on a code is a guess without them. ``about``: the words of the rule; the tables
    that share most words with it come first, since a long list is cut."""
    sens = Sensitivity(g, describe=False)
    tables: list[tuple[int, list[dict[str, Any]]]] = []
    words = _stems(about)
    for aid in assets:
        meanings = {
            str(r["column_name"]).lower(): r
            for r in g.store.select("gaia_column_meanings", {"asset_id": aid, "is_current": True})
        }
        profiles = {
            str(r["column_name"]).lower(): items.loads(r.get("profile_json"), {}) or {}
            for r in g.store.select("gaia_profiles", {"asset_id": aid}, order_by="profiled_at")
        }
        out = []
        for c in g.collector.describe(AssetRef.parse(aid)).columns:
            m = meanings.get(c.name.lower(), {})
            entry = {
                "ref": f"{aid}.{c.name}",
                "business_name": m.get("business_name"),
                "description": m.get("description"),
                "data_type": c.data_type,
            }
            out.append(entry | _values(g, sens, aid, c.name, profiles.get(c.name.lower()) or {}))
        said = " ".join(f"{x['ref']} {x['business_name'] or ''} {x['description'] or ''}" for x in out)
        tables.append((len(words & _stems(said)), out))
    if words:
        tables.sort(key=lambda t: -t[0])
    return [c for _, cols in tables for c in cols]


def _stems(text: str) -> set[str]:
    """The words of a text without their endings, so that "trucks" finds ``truck_id``."""
    return {w[:5] for w in re.findall(r"[a-z]{3,}", text.lower())}


FEW_VALUES = 15


def _values(g: Gaia, sens: Sensitivity, asset: str, column: str, prof: dict[str, Any]) -> dict[str, Any]:
    """What the last reading of a column adds: its values when they are few, and how much of it is blank."""
    out: dict[str, Any] = {}
    top = prof.get("top_values") or []
    if g.cfg.privacy.send_samples and 0 < int(prof.get("distinct_count") or 0) <= FEW_VALUES and top:
        v = sens.verdict(asset, column, stored=prof.get("sensitive"))
        if not v.sensitive:
            shown = prompt_top_values(top, sensitive_column=False, privacy=g.cfg.privacy)
            out["values"] = [x["value"] for x in shown[:FEW_VALUES]]
    if float(prof.get("null_pct") or 0) > 0:
        out["blank"] = (
            f"{share(int(prof.get('null_count') or 0), int(prof.get('row_count') or 0))} of the rows"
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


def _row_of(rule: BusinessRule, about: str | None = None) -> dict[str, Any]:
    return {
        "asset_id": about,
        "rule_id": rule_id_for(rule.name),
        "name": rule.name,
        "statement": rule.statement,
        "rule_type": rule.rule_type,
        "expression_sql": rule.expression_sql,
        "inputs_json": items.dumps([i.model_dump() for i in rule.inputs]),
    }


def _never_true(g: Gaia, rule: BusinessRule) -> tuple[str, list[str]] | None:
    """ "No refund" written as ``refund = 0`` where the column is blank instead: the SQL then counts a blank as 0."""
    from gaia.services.rule_counts import blanks_as_zero

    return blanks_as_zero(g, _row_of(rule))


OTHER_ROWS = "The rule says nothing about the other rows, so they don't break it"


def _for_its_rows(rule: BusinessRule) -> bool:
    """A check that is about some rows only must hold for all others. True when the draft had to be corrected."""
    if rule.rule_type != "validation" or not rule.expression_sql:
        return False
    fixed = true_elsewhere(rule.statement, rule.expression_sql)
    if fixed:
        rule.expression_sql = fixed
    return bool(fixed)


def _write_again(
    g: Gaia, gateway: Gateway, rule: BusinessRule, note: str, columns: list[dict[str, Any]], why: str = ""
) -> BusinessRule | None:
    """The formula of one rule written again for its words. ``why``: what the database said about the last one.
    None when the model gives nothing usable."""
    before: dict[str, Any] = {
        "note": note,
        "statement": rule.statement,
        "expression_sql": rule.expression_sql,
        "inputs": [i.model_dump() for i in rule.inputs],
    }
    if why:
        before["what_went_wrong"] = why
    ctx: dict[str, Any] = {
        "origin": "workshop_notes",
        "text": rule.statement[:4000],
        "rule_before_the_change": before,
        "snippets": [],
        "columns": columns,
        "links": links_for_prompt(g),
        "existing_rules": [],
    }
    try:
        resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx), BusinessRulesResponse)
    except (AIFailed, BudgetExceeded) as e:
        log.warning("the SQL of rule %s wasn't written again: %s", rule.name, e)
        return None
    column_for = _column_lookup([str(c["ref"]) for c in columns])
    for d in resp.rules:
        sql, inputs, wrong = _read(d, column_for)
        new = rule.model_copy(update={"expression_sql": sql, "inputs": inputs})
        if wrong or new.problems():
            continue
        _for_its_rows(new)
        if fixed := _never_true(g, new):
            new.expression_sql = fixed[0]
        return new
    return None


def _read(
    d: DraftedBusinessRule, column_for: Callable[[str], str | None]
) -> tuple[str | None, list[RuleInput], str]:
    """(formula, inputs, what is wrong with them) of one drafted rule. An input the model forgot to declare is the
    column of that name, when the table the rule is about has one."""
    bad = [i.column for i in d.inputs if i.column and not column_for(i.column)]
    sql, inputs = tidy_inputs(
        d.expression_sql, [(i.name, i.term, column_for(i.column or "")) for i in d.inputs]
    )
    if bad:  # never accept invented columns
        return sql, inputs, f"Gaia doesn't know the column {', '.join(bad)}"
    named = BusinessRule(name=d.name, statement=d.statement, rule_type=d.rule_type, expression_sql=sql)
    about = [d.about_table or "", *(i.column.rpartition(".")[0] for i in inputs if i.column)]
    for name in named.placeholders():
        if name in {i.name for i in inputs}:
            continue
        if hit := next((c for t in about if t and (c := column_for(f"{t}.{name}"))), None):
            inputs.append(RuleInput(name=name, term=name.replace("_", " "), column=hit))
    used = named.placeholders()
    none = [i.term or i.name.replace("_", " ") for i in inputs if not i.column and i.name in used]
    return sql, inputs, f"no column holds {' or '.join(none)}" if none else ""


CANT_USE = (
    "This formula can't be used. Write the same rule again so that it works, and give the whole formula. When no "
    "column holds what it needs, propose no rule."
)


def _tried(
    g: Gaia, gateway: Gateway, rule: BusinessRule, columns: list[dict[str, Any]], about: str | None = None
) -> tuple[BusinessRule, Counted | None]:
    """The rule with a formula that was run on the tables. One that can't run goes back to the model once, with the
    exact message."""
    got = count(g, _row_of(rule, about), examples=True)
    if got is None or not got.error:
        return rule, got
    again = _write_again(g, gateway, rule, CANT_USE, columns, got.error)
    if again is None or again.expression_sql == rule.expression_sql:
        return rule, got
    return again, count(g, _row_of(again, about), examples=True)


def sql_for(
    g: Gaia, row: dict[str, Any], statement: str, *, run_id: str | None = None
) -> dict[str, Any] | None:
    """The SQL of a rule whose words a person changed, written again from the new words: ``expression_sql`` and
    ``inputs_json``. None when the model gives nothing that runs; the caller then says the two may not agree."""
    old = [str(i.get("column") or "") for i in items.loads(row.get("inputs_json"), []) or []]
    mine = [".".join(c.split(".")[:3]) for c in old if c.count(".") >= 3]
    known = [str(r["asset_id"]) for r in g.store.select("gaia_assets", {"in_scope": True})]
    rest = [k for k in known if k not in mine]
    columns = [*_columns(g, list(dict.fromkeys(mine))), *_columns(g, rest, statement)][:MOST_COLUMNS]
    before = BusinessRule(
        name=str(row["name"]),
        statement=statement,
        rule_type=row["rule_type"],
        expression_sql=row.get("expression_sql"),
        inputs=items.loads(row.get("inputs_json"), []) or [],
    )
    gateway = g.gateway(run_id=run_id, module="core")
    note = "Write this one rule again for the words in text. Keep its columns where they still fit."
    new = _write_again(g, gateway, before, note, columns)
    if new is None:
        return None
    new, got = _tried(g, gateway, new, columns, row.get("asset_id"))
    if got is not None and got.error:
        return None
    out = {
        "expression_sql": new.expression_sql,
        "inputs_json": items.dumps([i.model_dump() for i in new.inputs]),
    }
    then = {**row, **out, "statement": statement, "version": int(row.get("version") or 1) + 1}
    if found := look(g, gateway, then, got, columns):
        keep(g, then, found, call=gateway.last_call, run_id=run_id)
    return out


def _look_again(
    g: Gaia, rule: BusinessRule, sure: float, got: Counted | None = None
) -> tuple[list[str], bool]:
    """Checks a draft before anyone is asked about it: (what a person should know, whether it can't be sure). A
    check that names a yes or no column and never reads it is corrected where the data shows that this is meant. ``got``: the rows it matches, when they were counted."""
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
        got = None
        said.append(f"The words are about {new['term']}, so the SQL compares it with the condition")
    found = check(g, row, lambda r: got if got and r["rule_id"] == row["rule_id"] else count(g, r))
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


def _snippet_of(snippets: list[dict[str, Any]], excerpt: str, rule: BusinessRule) -> dict[str, Any] | None:
    """The repeated logic a drafted rule comes from: what it quotes, or else the same columns and values."""

    def plain(text: str) -> str:
        return re.sub(r"[\s()`]+", "", text).lower()

    said = plain(excerpt)
    for s in snippets:
        if plain(s["sql"]) in said or (len(said) > 5 and said in plain(s["sql"])):
            return s

    def parts(sql: str) -> set[str]:
        try:
            tree = sqlglot.parse_one(sql, read="databricks")
        except sqlglot.errors.SqlglotError:
            return set()
        return {c.name.lower() for c in tree.find_all(exp.Column)} | {
            str(x.this).lower() for x in tree.find_all(exp.Literal)
        }

    mine = parts(readable(rule.expression_sql, [i.model_dump() for i in rule.inputs]))
    return next((s for s in snippets if mine and parts(s["sql"]) == mine), None)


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
    columns = _columns(g, assets, text or "")[:MOST_COLUMNS]
    ctx: dict[str, Any] = {
        "origin": "workshop_notes" if origin == "typed" else origin,
        "text": (text or "")[:20000],
        "snippets": snippets,
        "columns": columns,
        "links": links_for_prompt(g),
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
    stats.skipped += [x.strip() for x in resp.left_out if x.strip()]
    column_for = _column_lookup([str(c["ref"]) for c in columns])
    looked = mended = 0
    for d in resp.rules:
        sql, inputs, wrong = _read(d, column_for)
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
        call = getattr(gateway, "last_call", None)
        if (wrong or rule.problems()) and mended < MOST:
            mended += 1
            said = wrong or "; ".join(rule.problems())
            if again := _write_again(g, gateway, rule, CANT_USE, columns, said):
                rule, wrong, call = again, "", getattr(gateway, "last_call", None)
        if wrong or rule.problems():
            stats.skipped.append(f"{d.name}: {wrong or '; '.join(rule.problems())}")
            continue
        snippet = _snippet_of(snippets, d.source_excerpt or "", rule)
        if origin == "query_history" and snippet is None:
            stats.skipped.append(f"{d.name}: none of the queries says this")
            continue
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

        about = (d.about_table or "").replace("`", "").lower()
        asset = next((a for a in assets if a.lower() == about), None) or rule_asset(rule)
        if _for_its_rows(rule):
            ev.append(OTHER_ROWS)
        if fixed := _never_true(g, rule):
            rule.expression_sql, why = fixed
            ev += why
        sure = d.confidence
        if elsewhere := _not_in_code(origin, text or "", rule):
            ev.insert(0, elsewhere)
            sure = min(sure, 0.6)
        first = rule.expression_sql
        rule, got = _tried(g, gateway, rule, columns, asset)
        if got is not None and got.table and not got.error:
            asset = got.table  # the table whose rows were counted
        if rule.expression_sql != first:
            call = getattr(gateway, "last_call", None)
            ev.append("Gaia wrote the formula a second time, because the first one couldn't run")
        if got is not None and got.error:
            ev.insert(0, f"The formula can't run: {got.error}")
            sure = min(sure, 0.3)
        ran = rule.expression_sql
        seen, doubted = _look_again(g, rule, sure, got)
        if doubted:
            sure = min(sure, NOT_SURE)
        if rule.expression_sql != ran:
            got = count(g, _row_of(rule, asset), examples=True)
        found = None
        if looked < MOST:
            looked += 1
            source = snippet["sql"] if snippet else (d.source_excerpt or "") if origin != "typed" else ""
            found = look(g, gateway, _row_of(rule, asset), got, columns, source=source)
            sure = min(sure, sure_at_most(found))
        if found is not None and found.verdict != AGREE:  # its question is about the words and the SQL too
            names = names_of(g, [asset.lower()] if asset else [])
            asked = doubts(_row_of(rule, asset), names)
            seen = [x for x in seen if x not in asked]
        ev = [*seen, *ev]
        look_call = getattr(gateway, "last_call", None)
        with ai_lineage.drafted_by(call):
            row = propose_rule(
                g.store,
                rule,
                actor=f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
                actor_type=ActorType.AI,
                asset_id=asset,
                confidence=sure,
                evidence=ev,
                rationale=d.rationale,
                assigned_to=reviewer_for(g, asset) if asset else None,
            )
        if found is not None:
            keep(g, row, found, call=look_call, run_id=run_id)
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
