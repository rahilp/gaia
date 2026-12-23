"""Finding what the company tracks in more than one place, and drafting how to match it (D-211).

The model sees names, meanings, types and counts, never a value. What it answers is checked against the real
tables and then counted: a rule the data contradicts is taken out before a person sees it, and where the
tables already share their ids Gaia says that there is nothing to match.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from gaia.adapters.base import Row
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.matching import (
    SIMILAR_KINDS,
    MatchField,
    MatchPlan,
    MatchPlanResponse,
    MatchRule,
    MatchSource,
    MatchThingsResponse,
    RulePart,
)
from gaia.domain.review import Actor, route_proposal
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render
from gaia.services import access, items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED, SchemaCache
from gaia.services.history import profile_evidence
from gaia.services.mapping.project import source_meanings
from gaia.services.masking import Sensitivity, mask_value
from gaia.services.matching import normal, sets
from gaia.services.matching.check import AGREE_SAMPLE, ENOUGH, NotMatchable, agreement, matcher
from gaia.services.matching.paths import BadPath, dotted, leaves, resolve
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import profile_from_rows
from gaia.services.review import ReviewService

log = logging.getLogger(__name__)

THINGS, PLAN = "match_things", "match_plan"
CHUNK = 60  # tables in one question
COLUMNS_SHORT = 40
COLUMNS_FULL = 60
COMPARED = 30  # columns of a table whose values are compared with the other tables'
MAX_TABLES = 12  # in one set of rules
LINED_UP = 0.95
ALL_VALUES = 5_000_000  # above this many rows, overlap is measured on a fixed share of the values
_AMOUNTS = {"amount", "quantity", "percentage", "flag"}  # these overlap by chance

# What Gaia found out about a thing (gaia_match_things.outcome)
DRAFTED, ONE_TABLE, SAME_IDS, NOTHING_SHARED, LATER, FAILED = (
    "drafted", "one_table", "same_ids", "nothing_shared", "later", "failed",
)  # fmt: skip


@dataclass
class MatchStats:
    things: int = 0
    drafted: int = 0
    checked: int = 0
    written: int = 0
    nothing_to_match: int = 0
    skipped: int = 0
    failed: int = 0
    published: int = 0  # counted by the writer
    budget_exhausted: bool = False
    errors: list[str] = field(default_factory=list)


# --- what the company tracks ------------------------------------------------------------------------------
def tables_in_scope(g: Gaia) -> list[str]:
    own = sets.output_tables(g)
    rows = g.store.select("gaia_assets", {"in_scope": True}, order_by="asset_id")
    return [str(r["asset_id"]) for r in rows if str(r["asset_id"]).lower() not in own]


def _text(g: Gaia, v: Any, limit: int = 160) -> str | None:
    """Text people or other tools wrote may quote a value, so it is masked like one."""
    if v in (None, ""):
        return None
    return str(mask_value(" ".join(str(v).split()), sensitive_column=False, privacy=g.cfg.privacy))[:limit]


def _table_facts(g: Gaia, aid: str) -> dict[str, Any]:
    names = g.store.select("gaia_table_meanings", {"asset_id": aid, "is_current": True})
    says = (
        g.store.select("gaia_table_descriptions", {"asset_id": aid, "is_current": True})
        if g.store.table_exists("gaia_table_descriptions")
        else []
    )
    gone = {Status.REJECTED.value, Status.RETIRED.value}
    name = next((r for r in names if r["status"] not in gone), {})
    text = next((r for r in says if r["status"] not in gone), {})
    asset = next(iter(g.store.select("gaia_assets", {"asset_id": aid})), {})
    return {
        "table": aid,
        "called": name.get("business_name") or None,
        "about": _text(g, text.get("description") or name.get("description")),
        "rows": asset.get("row_count_est"),
    }


def things_context(g: Gaia, schemas: SchemaCache, aids: list[str], known: list[str]) -> dict[str, Any]:
    tables = []
    for aid in aids:
        m = source_meanings(g, aid)
        cols = []
        for path, _ in leaves(schemas.columns(aid) or {}):
            said = m.get(path.lower()) or {}
            extra = [str(x) for x in (said.get("business_name"), said.get("semantic_type")) if x]
            cols.append(f"{path} ({', '.join(extra)})" if extra else path)
        tables.append({**_table_facts(g, aid), "columns": cols[:COLUMNS_SHORT]})
    return {"tables": tables, "things_so_far": known}


def inputs_hash(schemas: SchemaCache, aids: list[str]) -> str:
    """Changes when a table or a column comes or goes, so nothing is asked twice about the same tables."""
    shape = {a: sorted(p for p, _ in leaves(schemas.columns(a) or {})) for a in sorted(aids)}
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()[:16]


def find_things(g: Gaia, gateway: Gateway, aids: list[str], schemas: SchemaCache) -> list[dict[str, Any]]:
    """[{name, description, tables: [{table, system, by, list}]}] over every table, asked in chunks. Tables of one
    schema stay together; names found so far are offered again so that chunks agree."""
    found: dict[str, dict[str, Any]] = {}
    real = {a.lower(): a for a in aids}
    for i in range(0, len(aids), CHUNK):
        chunk = aids[i : i + CHUNK]
        prompt = render(THINGS, things_context(g, schemas, chunk, [t["name"] for t in found.values()]))
        resp = gateway.complete_json(THINGS, prompt, MatchThingsResponse)
        says = {" ".join(t.name.split()).casefold(): t.description for t in resp.things}
        for t in resp.tables:
            aid = real.get(t.table.replace("`", "").strip().lower())
            for x in t.tracks if aid else []:
                name = " ".join(x.thing.split())[:80]
                if not name:
                    continue
                entry = found.setdefault(name.casefold(), {"name": name, "description": "", "tables": []})
                entry["description"] = entry["description"] or says.get(name.casefold(), "")
                if aid in {y["table"] for y in entry["tables"]}:
                    continue
                system = " ".join(t.system.split()) or AssetRef.parse(str(aid)).schema_
                entry["tables"].append(
                    {"table": aid, "system": system[:60], "by": x.columns[:4], "list": x.one_row_each}
                )
    for entry in found.values():
        entry["tables"] = _lists_first(entry["tables"])
    return list(found.values())


def _lists_first(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A system's own list of a thing is enough: its orders and events use the same ids. The rest of its
    tables only count when it has no such list."""
    lists = {t["system"].casefold() for t in tables if t["list"]}
    kept = [t for t in tables if t["list"] or t["system"].casefold() not in lists]
    return sorted(kept, key=lambda t: not t["list"])


# --- which columns hold the same values -------------------------------------------------------------------
def _comparable(g: Gaia, aid: str, schemas: SchemaCache) -> list[tuple[str, str]]:
    prof = profile_from_rows(AssetRef.parse(aid), g.store.select("gaia_profiles", {"asset_id": aid}))
    m = source_meanings(g, aid)
    out = []
    for path, kind in leaves(schemas.columns(aid) or {}):
        p = prof.column(path) if prof else None
        said = str((m.get(path.lower()) or {}).get("semantic_type") or "")
        if said in _AMOUNTS or re.match(r"(array<)?(boolean|float|double|real)", kind, re.I):
            continue
        if p and p.distinct_count <= 2 < p.row_count:
            continue
        out.append((-(p.unique_ratio if p else 0.5), path, kind))
    return [(path, kind) for _, path, kind in sorted(out, key=lambda x: x[0])[:COMPARED]]


def shared_values(g: Gaia, aids: list[str], schemas: SchemaCache) -> list[dict[str, Any]]:
    """Every two columns of different tables with values in common: how many, and how many each has. Counted
    in one statement where the data is; matching doesn't wait for anyone to have joined these tables."""
    cols: list[tuple[str, str]] = []
    parts = []
    rows = [int(_table_facts(g, a)["rows"] or 0) for a in aids]
    share = max(1, min(max(rows) // ALL_VALUES, max(1, min(rows) // 100)))
    for aid in aids:
        lists = []
        for path, _ in _comparable(g, aid, schemas):
            step = resolve(schemas.columns(aid) or {}, path)
            if step.listed:
                value = normal.as_text(dotted("v", step.item), step.kind, "id")
                got = f"transform(coalesce({dotted('t', step.row)}, array()), v -> {value})"
            else:
                got = f"array({normal.as_text(dotted('t', step.row), step.kind, 'id')})"
            lists.append(f"transform({got}, y -> named_struct('c', {len(cols)}, 'y', y))")
            cols.append((aid, path))
        if lists:
            parts.append(
                f"SELECT explode(concat({', '.join(lists)})) AS x FROM {g.engine.table_name(AssetRef.parse(aid))} t"
            )
    if len(parts) < 2:
        return []
    table_of = ", ".join(f"({i}, {aids.index(a)})" for i, (a, _) in enumerate(cols))
    some = f" AND pmod(xxhash64(v), {share}) = 0" if share > 1 else ""
    found = g.engine.sql(
        f"WITH d AS (SELECT DISTINCT c, v FROM (SELECT x.c AS c, {normal.normal('x.y', 'id')} AS v FROM "
        f"({' UNION ALL '.join(parts)}) WHERE x.y IS NOT NULL) WHERE v <> ''{some}), "
        f"n AS (SELECT d.*, t.t, count(*) OVER (PARTITION BY d.c) AS n FROM d "
        f"JOIN VALUES {table_of} AS t(c, t) ON t.c = d.c) "
        "SELECT a.c AS l, b.c AS r, count(*) AS shared, max(a.n) AS ln, max(b.n) AS rn FROM n a JOIN n b "
        "ON a.v = b.v AND a.t < b.t GROUP BY a.c, b.c"
    )
    out: list[dict[str, Any]] = [
        {
            "table_a": cols[r["l"]][0],
            "column_a": cols[r["l"]][1],
            "values_a": int(r["ln"]) * share,
            "table_b": cols[r["r"]][0],
            "column_b": cols[r["r"]][1],
            "values_b": int(r["rn"]) * share,
            "shared": int(r["shared"]) * share,
        }
        for r in found
        if int(r["shared"]) / min(int(r["ln"]), int(r["rn"])) >= 0.02
    ]
    # Values in common say most where they tell records apart: a flag or a time zone is in every table.
    most: dict[str, int] = {}
    for r in out:
        for s in "ab":
            most[r[f"table_{s}"]] = max(most.get(r[f"table_{s}"], 1), r[f"values_{s}"])

    def telling(r: dict[str, Any]) -> float:
        own = (r["values_a"] / most[r["table_a"]]) * (r["values_b"] / most[r["table_b"]])
        return float(r["shared"] / min(r["values_a"], r["values_b"]) * own**0.5)

    out.sort(key=lambda r: (-telling(r), -r["shared"]))
    return out[:60]


# --- drafting one set of rules ----------------------------------------------------------------------------
def plan_context(g: Gaia, thing: dict[str, Any], schemas: SchemaCache) -> dict[str, Any]:
    tables, sens = [], Sensitivity(g)
    aids = [t["table"] for t in thing["tables"]]
    for t in thing["tables"]:
        aid = t["table"]
        prof = profile_from_rows(AssetRef.parse(aid), g.store.select("gaia_profiles", {"asset_id": aid}))
        m = source_meanings(g, aid)
        cols = []
        for path, kind in list(leaves(schemas.columns(aid) or {}))[:COLUMNS_FULL]:
            said, p = m.get(path.lower()) or {}, prof.column(path) if prof else None
            entry: dict[str, Any] = {"column": path, "type": kind}
            if said:
                entry |= {
                    "called": said.get("business_name"),
                    "means": _text(g, said.get("description")),
                    "kind": said.get("semantic_type"),
                    "approved": said.get("status") in APPROVED,
                }
            if p:
                entry |= {"blank_share": round(p.null_pct, 3), "own_value_share": round(p.unique_ratio, 3)}
                if p.pattern_shapes and not sens.verdict(aid, path).sensitive:
                    entry["looks_like"] = [s.value for s in p.pattern_shapes[:2]]
            cols.append(entry)
        try:
            keys = list(g.collector.primary_key(AssetRef.parse(aid)))
        except Exception:  # a hint only
            keys = []
        facts = {**_table_facts(g, aid), "system": t["system"]}
        if t.get("by"):
            facts["identified_by"] = t["by"]
        if keys:
            facts["declared_key"] = keys
        tables.append({**facts, "columns": cols})
    return {
        "thing": thing["name"],
        "about": thing["description"],
        "tables": tables,
        "shared_values": shared_values(g, aids, schemas),
    }


def build_plan(resp: MatchPlanResponse, thing: dict[str, Any], schemas: SchemaCache) -> MatchPlan:
    """The model's answer as a plan that can run: only tables and columns that exist, only rules that at least
    two tables can follow. Anything else is dropped, never repaired by guessing."""
    systems = {t["table"].lower(): (t["table"], t["system"]) for t in thing["tables"]}

    def real(aid: str, path: str) -> str | None:
        cols = schemas.columns(aid) or {}
        path = path.replace("`", "").strip()
        try:
            resolve(cols, path)
        except BadPath:
            return None
        return next((p for p, _ in leaves(cols) if p.lower() == path.lower()), None)

    def table(name: str) -> str | None:
        return systems.get(name.replace("`", "").strip().lower(), (None, ""))[0]

    sources: list[MatchSource] = []
    for s in resp.sources:
        aid = table(s.table)
        if aid is None or any(x.asset == aid for x in sources):
            continue
        key = [real(aid, k) for k in s.key_columns]
        if all(key):
            said = " ".join(s.system.split())[:60] or systems[aid.lower()][1]
            sources.append(MatchSource(asset=aid, system=said, key=[str(k) for k in key]))
    have = {s.asset for s in sources}
    fields: list[MatchField] = []
    for f in resp.fields:
        cols: dict[str, list[str]] = {}
        for c in f.columns:
            aid = table(c.table)
            got = [real(aid, x) for x in c.columns] if aid in have and aid else []
            if aid and got and all(got):
                cols[aid] = [str(x) for x in got]
        name = " ".join(f.name.split())
        if len(cols) > 1 and name and name not in {x.name for x in fields}:
            fields.append(MatchField(name=name, kind=f.kind, columns=cols))
    kinds = {f.name: f.kind for f in fields}
    rules: list[MatchRule] = []
    for r in resp.rules:
        parts = [
            RulePart(field=n, how=p.how if kinds.get(n) in SIMILAR_KINDS else "exact")
            for p in r.parts
            for n in [" ".join(p.field.split())]
        ]
        if any(p.field not in kinds for p in parts) or len({p.field for p in parts}) != len(parts):
            continue
        similar = any(p.how == "similar" for p in parts)
        rules.append(MatchRule(parts=parts, outcome="ask" if similar else r.outcome))
    return _tidy(MatchPlan(sources=sources, fields=fields, rules=rules))


def _tidy(plan: MatchPlan) -> MatchPlan:
    """Leave out what a smaller plan no longer needs: fields one table has, rules no two tables can follow."""
    have = {s.asset for s in plan.sources}
    fields = [
        f.model_copy(update={"columns": {a: c for a, c in f.columns.items() if a in have}})
        for f in plan.fields
    ]
    fields = [f for f in fields if len(f.columns) > 1]
    names = {f.name for f in fields}
    plan = plan.model_copy(update={"fields": fields})
    rules: list[MatchRule] = []
    for r in plan.rules:
        if all(p.field in names for p in r.parts) and plan.covered(r) and r not in rules:
            rules.append(r)
    return plan.model_copy(update={"rules": rules})


def drop_lined_up(g: Gaia, plan: MatchPlan) -> tuple[MatchPlan, list[str]]:
    """Tables that already use the same IDs need no matching. Of each such group the fullest table stays, so
    that the group can still be matched with others. Returns what was left out and why."""
    if len(plan.sources) < 2:
        return plan, []
    keyed = [
        f for f in plan.fields if sum(_is_key(s, f.columns.get(s.asset)) for s in plan.sources) > 1
    ]  # fmt: skip
    if not keyed:
        return plan, []
    index = {s.asset: i for i, s in enumerate(plan.sources)}
    trial = plan.model_copy(
        update={"rules": [MatchRule(parts=[RulePart(field=f.name)], outcome="same") for f in keyed]}
    )
    m = matcher(g, "trial", trial)
    size = {int(r["src"]): int(r["n"] or 0) for r in g.engine.sql(m.filled())}
    where = [plan.fields.index(f) for f in keyed]
    shared = {
        (int(r["f"]), int(r["l"]), int(r["r"])): (int(r["ln"]), int(r["rn"]))
        for r in g.engine.sql(m.overlaps())
    }
    close: list[tuple[int, int, int, float]] = []
    for (f, a, b), (ln, rn) in shared.items():
        if f not in where or not all(_is_key(plan.sources[i], plan.fields[f].columns.get(plan.sources[i].asset)) for i in (a, b)):  # fmt: skip
            continue
        smaller = min(size.get(a, 0), size.get(b, 0))
        if smaller and min(ln, rn) / smaller >= LINED_UP:
            close.append((f, a, b, min(1.0, min(ln, rn) / smaller)))
    if not close:
        return plan, []
    joined = g.engine.sql(m.joined(AGREE_SAMPLE))
    gone: dict[int, tuple[int, float]] = {}
    declared = _declared(g, plan)
    for f, a, b, part in close:
        r = trial.rules[where.index(f)]
        v = [
            x["v"]
            for x in joined
            if int(x["rule"]) == where.index(f) and (int(x["ls"]), int(x["rs"])) == (a, b)
        ]
        compared, agree = agreement(plan, r, v)
        one, two = plan.sources[a], plan.sources[b]
        same_schema = AssetRef.parse(one.asset).schema_ == AssetRef.parse(two.asset).schema_
        # The same numbers are the same things when the rest agrees. With nothing else to go by, only tables
        # of one schema, or ones the catalog links, get the benefit of the doubt.
        sure = (
            agree / compared >= 0.9
            if compared >= min(ENOUGH, max(1, len(v)))
            else same_schema or frozenset((one.asset.lower(), two.asset.lower())) in declared
        )
        if not sure:
            continue
        small, big = sorted((a, b), key=lambda i: (size.get(i, 0), -index[plan.sources[i].asset]))
        if small not in gone and big not in gone:
            gone[small] = (big, part)
    notes = [
        f"{plan.sources[i].asset} already uses the ids of {plan.sources[j].asset} ({part:.0%} of them), "
        "so it needs no matching"
        for i, (j, part) in gone.items()
    ]
    left = [s for i, s in enumerate(plan.sources) if i not in gone]
    return _tidy(plan.model_copy(update={"sources": left})), notes


def _is_key(s: MatchSource, cols: list[str] | None) -> bool:
    return bool(cols) and [c.lower() for c in cols or []] == [k.lower() for k in s.key]


def _declared(g: Gaia, plan: MatchPlan) -> set[frozenset[str]]:
    out = set()
    for s in plan.sources:
        try:
            for _, _, ref, _ in g.collector.foreign_keys(AssetRef.parse(s.asset)):
                out.add(frozenset((s.asset.lower(), str(ref).lower())))
        except Exception:  # a catalog without constraints says nothing
            continue
    return out


def _slug(name: str) -> str:
    plain = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    # a name in a script a table name may not hold everywhere
    return plain[:60] if len(plain) > 1 else "things_" + hashlib.sha256(name.encode()).hexdigest()[:8]


def default_target(g: Gaia, name: str, set_id: str) -> str | None:
    schema = g.cfg.mapping.target_schema.strip()
    if schema.count(".") != 1:
        return None
    for n in range(1, 50):
        target = f"{schema}.{_slug(name)}_matches{'' if n == 1 else f'_{n}'}"
        try:
            sets.check_target(g, target, set_id)
        except ValueError:
            continue
        return target
    return None


def draft_set(
    g: Gaia, gateway: Gateway, thing: dict[str, Any], schemas: SchemaCache
) -> tuple[str, str, Row | None]:
    """Draft, trim and count the rules for one thing. Returns (outcome, reason in plain words, the set)."""
    if len(thing["tables"]) < 2:
        only = thing["tables"][0]
        return ONE_TABLE, f"Only one system has them ({only['table']}), so there is nothing to match.", None
    more = len(thing["tables"]) - MAX_TABLES
    use = {**thing, "tables": thing["tables"][:MAX_TABLES]}
    aids = [t["table"] for t in use["tables"]]
    prompt = render(PLAN, plan_context(g, use, schemas), manifest_extra=profile_evidence(g, aids))
    resp = gateway.complete_json(PLAN, prompt, MatchPlanResponse)
    call = getattr(gateway, "last_call", None)
    plan = build_plan(resp, use, schemas)
    if len(plan.sources) < 2:
        return NOTHING_SHARED, "Gaia found no column that identifies them in two of these tables.", None
    plan, notes = drop_lined_up(g, plan)
    if len(plan.sources) < 2:
        return SAME_IDS, "These tables already use the same IDs, so there is nothing to match.", None
    if not plan.rules:
        return NOTHING_SHARED, "These tables have nothing in common that says two records are the same.", None
    set_id = items.new_id()
    if more > 0:
        notes.append(f"{more} more tables list them; Gaia matches the first {MAX_TABLES}")
    plan, dropped, checks, found = _settle(g, set_id, plan)
    notes += dropped
    if not plan.rules:
        return NOTHING_SHARED, "Nothing these tables share says that two records are the same.", None
    conf = round(float(resp.confidence), 2)
    rv = g.cfg.review
    routing = route_proposal(
        conf,
        [],
        resp.question_for_owner,
        high_confidence=rv.high_confidence,
        owner_threshold=rv.owner_threshold,
        close_alternative_gap=rv.close_alternative_gap,
        bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
    )
    by = f"ai:{g.llm_backend.name}:{prompt.template}"
    with ai_lineage.drafted_by(call):
        row = items.add_version(
            g.store,
            sets.ITEM,
            None,
            {
                "set_id": set_id,
                "thing_id": thing["thing_id"],
                "asset_id": plan.sources[0].asset,
                "name": thing["name"],
                "description": thing["description"],
                "plan_json": plan.model_dump_json(),
                "target_object": default_target(g, thing["name"], set_id),
                "checks_json": items.dumps(checks),
                "question_for_owner": resp.question_for_owner,
                "status": routing.status.value,
                "confidence": conf,
                "evidence_json": items.dumps([*resp.evidence, *notes]),
                "rationale": None,
                "proposed_by": by,
                "proposed_at": items.now(),
                "assigned_role": routing.assigned_role.value,
                "assigned_to": reviewer_for(g, plan.sources[0].asset)
                if routing.assigned_role == Role.OWNER
                else None,
                "reviewer": None,
                "reviewed_at": None,
                "review_note": None,
                "published_at": None,
                "published_hash": None,
                "publish_error": None,
            },
            actor=by,
            actor_type=ActorType.AI,
            action="propose:ai",
        )
    sets.keep_pairs(g, set_id, found)
    return DRAFTED, "", row


def _settle(
    g: Gaia, set_id: str, plan: MatchPlan
) -> tuple[MatchPlan, list[str], dict[str, Any], list[dict[str, Any]]]:
    """Count the draft; a rule the data contradicts becomes a question for people, or goes when it asks about
    numbers that merely coincide."""
    notes: list[str] = []
    while True:
        got = sets.measure(g, set_id, plan)
        bad = next(
            (
                i
                for i, r in enumerate(got.checks.get("rules") or [])
                if r["outcome"] == "same"
                and r["compared"] >= ENOUGH
                and (r["compared"] - r["agree"]) / r["compared"] > 0.5
            ),
            None,
        )
        if bad is None:
            nothing = not (got.checks.get("groups") or {}).get("across") and not got.checks.get("unclear")
            if nothing and not got.checks.get("sources"):
                raise NotMatchable((got.checks["problems"] or ["the rules couldn't be counted"])[0])
            if nothing:
                plan = plan.model_copy(update={"rules": []})
            return plan, notes, got.checks, got.unclear
        rule = plan.rules[bad]
        notes.append(
            f"left out the rule for the same {rule.label()}: the records it joins differ in everything else"
        )
        plan = plan.model_copy(update={"rules": [r for i, r in enumerate(plan.rules) if i != bad]})
        if not plan.rules:
            return plan, notes, got.checks, []


# --- the run ----------------------------------------------------------------------------------------------
def _known(rows: list[Row], thing: dict[str, Any], names: set[str]) -> Row | None:
    """The row this thing had before: the same name, or mostly the same tables under a name that is gone now.
    One table can list several things, so the same tables alone don't make two things one."""
    now = {t["table"].lower() for t in thing["tables"]}
    by_name = next((r for r in rows if str(r["name"]).casefold() == thing["name"].casefold()), None)
    if by_name:
        return by_name
    for r in rows:
        if r.get("added_by") or str(r["name"]).casefold() in names:
            continue
        was = {t["table"].lower() for t in items.loads(r["tables_json"], [])}
        if len(now) > 1 and len(now & was) / len(now | was) > 0.5:
            return r
    return None


def discover(g: Gaia, gateway: Gateway, stats: MatchStats, *, force: bool = False) -> None:
    """Find the things and draft rules for the new ones. Asked again only when tables or columns changed, or
    when someone asks for it (``force``)."""
    schemas = SchemaCache(g)
    aids = [a for a in tables_in_scope(g) if schemas.columns(a)]
    before = g.store.select(sets.THINGS)
    stamp = inputs_hash(schemas, aids)
    if len(aids) < 2:
        return
    if before and not force and all(r["inputs_hash"] == stamp for r in before):
        for r in before:  # nothing new to ask about, but what went wrong last time gets another try
            if r["outcome"] == FAILED and not stats.budget_exhausted:
                draft_thing(g, gateway, r, stats, schemas)
        return
    try:
        found = find_things(g, gateway, aids, schemas)
    except BudgetExceeded:
        stats.budget_exhausted = True
        return
    except AIFailed as e:
        stats.errors.append(f"finding what to match: {e}")
        return
    if not found and not before:  # remembered, so that the same tables aren't asked about every day
        _keep(g, None, _nothing(stamp))
    seen: set[str] = set()
    fresh: list[Row] = []
    names = {t["name"].casefold() for t in found}
    for t in found:
        old = _known([r for r in before if r["thing_id"] not in seen], t, names)
        row: Row = {
            "thing_id": old["thing_id"] if old else items.new_id(),
            "name": old["name"] if old and old.get("set_id") else t["name"],
            "description": t["description"],
            "tables_json": items.dumps(t["tables"]),
            "outcome": old["outcome"] if old else LATER,
            "reason": old["reason"] if old else "",
            "set_id": old["set_id"] if old else None,
            "inputs_hash": stamp,
            "added_by": old["added_by"] if old else None,
            "updated_at": items.now(),
        }
        if old and old["added_by"]:  # a person said what this is and where it is
            seen.add(str(old["thing_id"]))
            g.store.update(sets.THINGS, {"inputs_hash": stamp}, {"thing_id": old["thing_id"]})
            continue
        seen.add(str(row["thing_id"]))
        was = {x["table"].lower() for x in items.loads(old["tables_json"], [])} if old else set()
        new = {x["table"].lower() for x in t["tables"]} - was
        if old and old.get("set_id"):
            if new:
                row["reason"] = (
                    f"New since these rules: {', '.join(sorted(new))}. Draft again to include them."
                )
        elif not old or new or force or old["outcome"] in (LATER, FAILED):
            row["outcome"], row["reason"] = LATER, ""
            fresh.append(row)
        _keep(g, old, row)
    for r in before:  # what the tables no longer show; its rules stay, because people may have approved them
        if r["thing_id"] not in seen:
            if r.get("set_id") or r.get("added_by"):
                g.store.update(sets.THINGS, {"inputs_hash": stamp}, {"thing_id": r["thing_id"]})
            else:
                g.store.delete(sets.THINGS, {"thing_id": r["thing_id"]})
    if not found:
        return
    stats.things = len(found)
    # the ones most systems share first; one-table things cost nothing to settle
    fresh.sort(key=_spread, reverse=True)
    drafted = 0
    for r in fresh:
        several = len(items.loads(r["tables_json"], [])) > 1
        if several and (drafted >= g.cfg.mapping.match_max_drafts or stats.budget_exhausted):
            _outcome(g, r, LATER, "Not drafted yet. Ask Gaia to draft these rules when you need them.")
            continue
        drafted += several
        draft_thing(g, gateway, r, stats, schemas)


def _spread(row: Row) -> tuple[int, int]:
    tables = items.loads(row["tables_json"], [])
    return len({t["system"].casefold() for t in tables}), len(tables)


def _nothing(stamp: str) -> Row:
    return {
        "thing_id": items.new_id(),
        "name": "",
        "description": "",
        "tables_json": "[]",
        "outcome": NOTHING_SHARED,
        "reason": "",
        "set_id": None,
        "inputs_hash": stamp,
        "added_by": None,
        "updated_at": items.now(),
    }


def add_thing(
    g: Gaia, review: ReviewService, actor: Actor, name: str, description: str, tables: list[str]
) -> str:
    """Something Gaia missed: a person names it and says where it is. Gaia drafts its rules next. Returns its id."""
    name = " ".join(name.split())[:80]
    known = {a.lower(): a for a in tables_in_scope(g)}
    aids = [known[t.lower()] for t in dict.fromkeys(tables) if t.lower() in known]
    if not name:
        raise ValueError("Give it a name, such as what one row in your list of them is.")
    if len(aids) < 2:
        raise ValueError("Choose at least two tables that have it.")
    if len(aids) > MAX_TABLES:
        raise ValueError(f"Choose at most {MAX_TABLES} tables.")
    if not sets.may_decide(review, actor, aids):
        raise access.deny(
            g.store,
            actor,
            action="add_match_thing",
            required="owner or engineer",
            message="Adding something to match takes the owner or engineer role on every table in it.",
            entity_type=sets.ITEM,
            entity_id=name,
        )
    before = g.store.select(sets.THINGS)
    old = next((r for r in before if str(r["name"]).casefold() == name.casefold()), None)
    if old and old.get("set_id"):
        raise ValueError(f"Gaia matches {old['name']} already. Open it to change its tables or rules.")
    row: Row = {
        "thing_id": old["thing_id"] if old else items.new_id(),
        "name": name,
        "description": " ".join(description.split())[:500],
        "tables_json": items.dumps([{"table": a, "system": AssetRef.parse(a).schema_} for a in aids]),
        "outcome": LATER,
        "reason": "Gaia drafts these rules next.",
        "set_id": None,
        "inputs_hash": before[0]["inputs_hash"] if before else "",
        "added_by": actor.name,
        "updated_at": items.now(),
    }
    items.logged_change(
        g.store,
        lambda: _keep(g, old, row),
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type=sets.ITEM,
        entity_id=str(row["thing_id"]),
        action="add_match_thing",
        before=None,
        after={"name": name, "tables": aids},
        undo=lambda: g.store.delete(sets.THINGS, {"thing_id": row["thing_id"]}),
    )
    return str(row["thing_id"])


def _keep(g: Gaia, old: Row | None, row: Row) -> None:
    if old is None:
        g.store.insert(sets.THINGS, [row])
    else:
        g.store.update(
            sets.THINGS, {k: v for k, v in row.items() if k != "thing_id"}, {"thing_id": row["thing_id"]}
        )


def _outcome(g: Gaia, row: Row, outcome: str, reason: str, set_id: str | None = None) -> None:
    values = {"outcome": outcome, "reason": reason, "updated_at": items.now()}
    if set_id:
        values["set_id"] = set_id
    g.store.update(sets.THINGS, values, {"thing_id": row["thing_id"]})


def thing_of(row: Row) -> dict[str, Any]:
    return {
        "thing_id": row["thing_id"],
        "name": row["name"],
        "description": row.get("description") or "",
        "tables": items.loads(row["tables_json"], []),
    }


def draft_thing(
    g: Gaia, gateway: Gateway, row: Row, stats: MatchStats, schemas: SchemaCache | None = None
) -> None:
    """Draft the rules for one thing and record how it went. One failure never stops the others."""
    try:
        outcome, reason, made = draft_set(g, gateway, thing_of(row), schemas or SchemaCache(g))
    except BudgetExceeded:
        stats.budget_exhausted = True
        _outcome(
            g, row, FAILED, "The AI budget ran out before Gaia got to these. It tries again on the next run."
        )
        return
    except (AIFailed, NotMatchable) as e:
        stats.failed += 1
        stats.errors.append(f"{row['name']}: {e}")
        _outcome(g, row, FAILED, "Gaia couldn't draft rules for these. It tries again on the next run.")
        return
    except Exception as e:
        log.exception("drafting match rules for %s failed", row["name"])
        stats.failed += 1
        stats.errors.append(f"{row['name']}: {scrub_error(e, 500)}")
        _outcome(g, row, FAILED, "Gaia couldn't draft rules for these. It tries again on the next run.")
        return
    _outcome(g, row, outcome, reason, str(made["set_id"]) if made else None)
    if made:
        stats.drafted += 1
    else:
        stats.nothing_to_match += 1


def draft_again(g: Gaia, gateway: Gateway, thing_id: str, stats: MatchStats) -> None:
    """A person asked for a new draft. An older set that was never approved gives way to it."""
    row = next(iter(g.store.select(sets.THINGS, {"thing_id": thing_id})), None)
    if row is None:
        raise KeyError(f"no such thing to match: {thing_id}")
    old = items.get_current(g.store, sets.ITEM, str(row["set_id"])) if row.get("set_id") else None
    if old is not None and sets.in_use(g, old) is not None:
        stats.skipped += 1
        stats.errors.append(f"{row['name']}: the approved rules are in use; retire them to start again")
        return
    was = row.get("set_id")
    draft_thing(g, gateway, row, stats)
    now = next(iter(g.store.select(sets.THINGS, {"thing_id": thing_id})), row)
    if old is not None and now.get("set_id") != was and old["status"] in sets.WAITING:
        items.set_status(
            g.store,
            sets.ITEM,
            old,
            Status.SUPERSEDED,
            actor=sets.MATCHER,
            actor_type=ActorType.SERVICE,
            extra={"is_current": False},
            check=False,  # never approved, so nothing is taken back
        )
