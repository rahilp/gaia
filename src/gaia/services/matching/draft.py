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
from collections.abc import Iterable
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
    doubt_question,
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
from gaia.services.matching.fromdata import (
    AMOUNTS,
    MEASURE,
    Tables,
    complete,
    connect,
    events_key,
    is_list,
    mark_named,
    short,
)
from gaia.services.matching.paths import BadPath, dotted, leaves, resolve
from gaia.services.matching.sql import counting, running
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
USES_IDS = " already uses the ids of"
MAY_LIST = " may list them too."
LINED_UP_SAYS = "These tables already use the same IDs, so there is nothing to match."
SETTLED = 1.5  # values a thing has in a field on average; with more, the field is about what happened to it
TRIES = 3  # runs that ask again by themselves about what went wrong; after that a person has to
ALL_VALUES = 5_000_000  # above this many rows, overlap is measured on a fixed share of the values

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
def _system(said: str, aid: str) -> str:
    """What people call the system. A model that knows no name says "catalog.schema"; the schema is enough."""
    ref, said = AssetRef.parse(aid), " ".join(said.split())[:60]
    return (
        ref.schema_
        if said.casefold() in (f"{ref.catalog}.{ref.schema_}".casefold(), aid.casefold())
        else said
    )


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
    t = Tables(g, schemas)
    for aid in aids:
        m = source_meanings(g, aid)
        cols = []
        shown, left = _tellingest(t, aid, COLUMNS_SHORT)
        for path, _ in shown:
            said = m.get(path.lower()) or {}
            extra = [str(x) for x in (said.get("business_name"), said.get("semantic_type")) if x]
            cols.append(f"{path} ({', '.join(extra)})" if extra else path)
        more = {"columns_not_shown": left} if left else {}
        tables.append({**_table_facts(g, aid), "columns": cols, **more})
    return {"tables": tables, "things_so_far": known}


def _tellingest(
    t: Tables, aid: str, keep: int, first: Iterable[str] = ()
) -> tuple[list[tuple[str, str]], int]:
    """The columns of a wide table that say most about what a row is, in the table's own order, and how many
    were left out. A table's last columns can be its key."""
    cols = list(leaves(t.schemas.columns(aid) or {}))
    if len(cols) <= keep:
        return cols, 0
    want = {*first, *t.primary_key(aid)}

    def rank(x: tuple[int, tuple[str, str]]) -> tuple[bool, bool, float, int]:
        at, (path, kind) = x
        plain = t.kind(aid, path) in AMOUNTS or bool(MEASURE.match(kind))
        return path not in want, plain, -(t.ratio(aid, path) or 0.0), at

    kept = sorted(sorted(enumerate(cols), key=rank)[:keep])
    return [c for _, c in kept], len(cols) - keep


def inputs_hash(schemas: SchemaCache, aids: list[str]) -> str:
    """Changes when a table or a column comes or goes, so nothing is asked twice about the same tables."""
    shape = {a: sorted(p for p, _ in leaves(schemas.columns(a) or {})) for a in sorted(aids)}
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()[:16]


def find_things(
    g: Gaia, gateway: Gateway, aids: list[str], schemas: SchemaCache
) -> tuple[list[dict[str, Any]], list[str], str]:
    """[{name, description, tables: [{table, system, by, list}]}] over every table, asked in chunks. Tables of one
    schema stay together; names found so far are offered again so that chunks agree. Then the data has its say:
    which tables are lists, and which are about the same thing under two names. Returns also the tables no
    answer came for, and the last error."""
    found: dict[str, dict[str, Any]] = {}
    silent: list[str] = []
    error = ""
    todo = [aids[i : i + CHUNK] for i in range(0, len(aids), CHUNK)]
    while todo:
        chunk = todo.pop(0)
        prompt = render(THINGS, things_context(g, schemas, chunk, [t["name"] for t in found.values()]))
        try:
            resp = gateway.complete_json(THINGS, prompt, MatchThingsResponse)
        except AIFailed as e:
            error = str(e)
            if len(chunk) > max(1, CHUNK // 2):  # a long answer may have been cut off, so ask for less
                half = (len(chunk) + 1) // 2
                todo[:0] = [chunk[:half], chunk[half:]]
            else:
                silent += chunk
            continue
        silent += _take(found, resp, chunk, schemas)
    t = Tables(g, schemas)
    for entry in found.values():
        for x in entry["tables"]:
            x["list"] = is_list(t, x)
    out = list(found.values())
    mark_named(t, out)
    connect(g, out, aids, t, shared_values)
    for entry in out:
        entry["tables"] = _lists_first(entry["tables"])
    known = {x["table"] for entry in out for x in entry["tables"]}
    return out, [a for a in silent if a not in known], error


def _take(
    found: dict[str, dict[str, Any]], resp: MatchThingsResponse, chunk: list[str], schemas: SchemaCache
) -> list[str]:
    """Add one answer to what was found. Returns the tables it says nothing about."""
    says = {" ".join(t.name.split()).casefold(): t.description for t in resp.things}
    left = set(chunk)
    for t in resp.tables:
        aid = named(t.table, chunk)
        if aid is None:
            continue
        left.discard(aid)
        for x in t.tracks:
            name = " ".join(x.thing.split())[:80]
            if not name:
                continue
            entry = found.setdefault(name.casefold(), {"name": name, "description": "", "tables": []})
            entry["description"] = entry["description"] or says.get(name.casefold(), "")
            if aid in {y["table"] for y in entry["tables"]}:
                continue
            by = [p for c in x.columns[:4] if (p := column(schemas, aid, c))]
            system = " ".join(t.system.split()) or AssetRef.parse(aid).schema_
            entry["tables"].append(
                {"table": aid, "system": _system(system, aid), "by": by, "list": x.one_row_each}
            )
    return [a for a in chunk if a in left]


def named(said: str, aids: Iterable[str]) -> str | None:
    """The table a model means: its full name, or the end of it when only one table ends like that."""
    said = said.replace("`", "").strip().lower()
    ends = [a for a in aids if a.lower() == said or a.lower().endswith(f".{said}")]
    exact = [a for a in ends if a.lower() == said]
    return exact[0] if exact else ends[0] if said and len(ends) == 1 else None


def column(schemas: SchemaCache, aid: str, said: str) -> str | None:
    """The column a model means, also when it wrote the table in front or left out what the field is inside."""
    cols = schemas.columns(aid) or {}
    said = said.replace("`", "").strip().lower()
    for part in range(aid.count(".") + 1):
        said = said.removeprefix(f"{aid.lower().split('.', part)[-1]}.")
    paths = [p for p, _ in leaves(cols)]
    exact = [p for p in paths if p.lower() == said]
    ends = exact or [p for p in paths if said and p.lower().endswith(f".{said}")]
    if len(ends) != 1:
        return None
    try:
        resolve(cols, ends[0])
    except BadPath:
        return None
    return ends[0]


def _lists_first(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A system's own list of a thing is enough: its orders and events use the same ids. The rest of its
    tables only count when it has no such list. Tables of two schemas are two systems until the data says
    otherwise: a layer such as "bronze" holds the tables of many."""

    def place(t: dict[str, Any]) -> tuple[str, str]:
        return t["system"].casefold(), t["table"].lower().rsplit(".", 1)[0]

    lists = {place(t) for t in tables if t["list"]}
    kept = [t for t in tables if t["list"] or t.get("why") or place(t) not in lists]
    return sorted(kept, key=lambda t: not t["list"])


# --- which columns hold the same values -------------------------------------------------------------------
def _comparable(g: Gaia, aid: str, schemas: SchemaCache) -> list[tuple[str, str]]:
    prof = profile_from_rows(AssetRef.parse(aid), g.store.select("gaia_profiles", {"asset_id": aid}))
    m = source_meanings(g, aid)
    out = []
    for path, kind in leaves(schemas.columns(aid) or {}):
        p = prof.column(path) if prof else None
        said = str((m.get(path.lower()) or {}).get("semantic_type") or "")
        if said in AMOUNTS or MEASURE.match(kind):
            continue
        if p and p.distinct_count <= 2 < p.row_count:
            continue
        out.append((-(p.unique_ratio if p else 0.5), path, kind))
    return [(path, kind) for _, path, kind in sorted(out, key=lambda x: x[0])[:COMPARED]]


DIGITS = 0.35  # of its characters, for a value to look like a code: "DE100000037" does, "Turbine 7" doesn't


def shared_values(
    g: Gaia, aids: list[str], schemas: SchemaCache, only: dict[str, list[str]] | None = None
) -> list[dict[str, Any]]:
    """Every two columns of different tables with values in common: how many, and how many each has. Counted
    in one statement where the data is; matching doesn't wait for anyone to have joined these tables. ``codes``:
    they look like numbers or codes and not like words. ``running``: one of them could have been counted from 1.
    ``only``: just these columns of each table."""
    if len(aids) < 2:
        return []
    cols: list[tuple[str, str]] = []
    parts = []
    rows = [int(_table_facts(g, a)["rows"] or 0) for a in aids]
    share = max(1, min(max(rows) // ALL_VALUES, max(1, min(rows) // 100)))
    if only is not None:  # many tables at once: the small ones may drop out of a sample of the largest
        share = max(1, sum(rows) // (10 * ALL_VALUES))
    for aid in aids:
        lists = []
        paths = only[aid] if only is not None else [p for p, _ in _comparable(g, aid, schemas)]
        for path in paths:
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
        f"n AS (SELECT d.*, t.t FROM d JOIN VALUES {table_of} AS t(c, t) ON t.c = d.c), "
        f"s AS (SELECT c, {counting('v')}, avg(length(regexp_replace(v, '[^0-9]', '')) / length(v)) AS digits "
        "FROM d GROUP BY c) "
        "SELECT p.*, a.vals AS ln, b.vals AS rn, a.ints AS ai, a.lo AS al, a.hi AS ah, b.ints AS bi, b.lo AS bl, "
        "b.hi AS bh, least(a.digits, b.digits) AS digits, greatest(a.size, b.size) AS size FROM "
        "(SELECT a.c AS l, b.c AS r, count(*) AS shared FROM n a JOIN n b ON a.v = b.v AND a.t < b.t "
        "GROUP BY a.c, b.c) p JOIN s a ON a.c = p.l JOIN s b ON b.c = p.r"
    )

    def codes(r: Any) -> bool:
        ids = ("identifier", "foreign_key")
        words = {kinds.kind(*cols[r[s]]) for s in "lr"} & {"name", "address"}
        said = any(kinds.kind(*cols[r[s]]) in ids for s in "lr")
        return not words and (said or float(r["digits"]) >= DIGITS or float(r["size"]) <= 5)

    def counted(r: Any) -> bool:
        return any(
            running({"vals": r[n], "ints": r[f"{s}i"], "lo": r[f"{s}l"], "hi": r[f"{s}h"]}, share)
            for s, n in (("a", "ln"), ("b", "rn"))
        )

    kinds = Tables(g, schemas)
    out: list[dict[str, Any]] = [
        {
            "table_a": cols[r["l"]][0],
            "column_a": cols[r["l"]][1],
            "values_a": int(r["ln"]) * share,
            "table_b": cols[r["r"]][0],
            "column_b": cols[r["r"]][1],
            "values_b": int(r["rn"]) * share,
            "shared": int(r["shared"]) * share,
            "codes": codes(r),
            "running": counted(r),
            "size": round(float(r["size"]), 1),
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
def plan_context(
    g: Gaia, thing: dict[str, Any], schemas: SchemaCache, shared: list[dict[str, Any]]
) -> dict[str, Any]:
    tables, sens, known = [], Sensitivity(g), Tables(g, schemas)
    for t in thing["tables"]:
        aid = t["table"]
        prof = profile_from_rows(AssetRef.parse(aid), g.store.select("gaia_profiles", {"asset_id": aid}))
        m = source_meanings(g, aid)
        cols = []
        first = [r[f"column_{s}"] for r in shared for s in "ab" if r[f"table_{s}"] == aid]
        shown, left = _tellingest(known, aid, COLUMNS_FULL, [*first, *(t.get("by") or [])])
        for path, kind in shown:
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
        if left:
            facts["columns_not_shown"] = left
        tables.append({**facts, "columns": cols})
    return {
        "thing": thing["name"],
        "about": thing["description"],
        "tables": tables,
        "shared_values": shared,
    }


def build_plan(
    resp: MatchPlanResponse, thing: dict[str, Any], schemas: SchemaCache
) -> tuple[MatchPlan, list[str]]:
    """The model's answer as a plan that can run: only tables and columns that exist. Returns it with what had
    to be left out; the data completes it afterwards (``fromdata.complete``)."""
    systems = {t["table"]: t["system"] for t in thing["tables"]}
    gone: list[str] = []

    def real(aid: str, said: list[str]) -> list[str]:
        got = [column(schemas, aid, x) for x in said]
        gone.extend(f"{x} in {aid}" for x, y in zip(said, got, strict=True) if y is None)
        return [str(x) for x in got] if all(got) else []

    sources: list[MatchSource] = []
    for s in resp.sources:
        aid = named(s.table, systems)
        if aid is None:
            gone.append(s.table)
        elif aid not in {x.asset for x in sources} and (key := real(aid, s.key_columns)):
            said = _system(s.system, aid) or systems[aid]
            sources.append(MatchSource(asset=aid, system=said, key=list(dict.fromkeys(key))))
    fields: list[MatchField] = []
    for f in resp.fields:
        cols: dict[str, list[str]] = {}
        for c in f.columns:
            aid = named(c.table, systems)
            if aid and (got := real(aid, c.columns)):
                cols[aid] = got
        name = " ".join(f.name.split())
        if len(cols) > 1 and name and name.casefold() not in {x.name.casefold() for x in fields}:
            fields.append(MatchField(name=name, kind=f.kind, columns=cols))
    by_name = {f.name.casefold(): f for f in fields}
    rules: list[MatchRule] = []
    for r in resp.rules:
        used = [by_name.get(" ".join(p.field.split()).casefold()) for p in r.parts][:4]
        real_fields = [f for f in used if f]
        if not used or len(real_fields) != len(used) or len({f.name for f in real_fields}) != len(used):
            continue
        parts = [
            RulePart(field=f.name, how=p.how if f.kind in SIMILAR_KINDS else "exact")
            for f, p in zip(real_fields, r.parts, strict=False)
        ]
        similar = any(p.how == "similar" for p in parts)
        rules.append(MatchRule(parts=parts, outcome="ask" if similar else r.outcome))
    notes = []
    if gone:
        some = ", ".join(dict.fromkeys(gone[:4]))
        notes.append(f"left out what the AI model named and Gaia can't find: {some}")
    return MatchPlan(sources=sources, fields=fields, rules=rules), notes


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


def drop_lined_up(
    g: Gaia, plan: MatchPlan, mentions: frozenset[str] = frozenset()
) -> tuple[MatchPlan, list[str]]:
    """Tables that already use the same IDs need no matching. Of each such group the fullest table stays, so
    that the group can still be matched with others. ``mentions``: tables that only point at these things, as
    trips do at trailers. Returns what was left out and why."""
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
    full = {int(r["src"]): r for r in g.engine.sql(m.filled())}
    size = {i: int(r["n"] or 0) for i, r in full.items()}

    def tells(i: int, j: int) -> bool:
        """Whether a field says something about the thing: where a driver bought fuel is another city each time,
        so it says nothing about the driver."""
        return plan.sources[i].asset.lower() not in mentions or float(full[i][f"s{j}"] or 0) <= SETTLED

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
    cache = SchemaCache(g)

    def standing(i: int, most: int) -> tuple[int, int, int, int]:
        """Of two that list the same, the one that says most about each: names and contacts, not an address."""
        aid, n = plan.sources[i].asset, size.get(i, 0)
        says = sum(aid in f.columns for f in plan.fields)
        return most if n >= 0.99 * most else n, says, len(cache.columns(aid) or {}), -index[aid]

    declared = _declared(g, plan)
    facts = {(int(r["f"]), int(r["src"])): r for r in g.engine.sql(m.facts())}
    for f, a, b, part in close:
        r = trial.rules[where.index(f)]
        said = [tells(a, j) and tells(b, j) for j in range(len(plan.fields))]
        v = [
            [y if ok else "missing" for y, ok in zip(x["v"], said, strict=True)]
            for x in joined
            if int(x["rule"]) == where.index(f) and (int(x["ls"]), int(x["rs"])) == (a, b)
        ]
        compared, agree = agreement(plan, r, v)
        one, two = plan.sources[a], plan.sources[b]
        # The same numbers are the same things when the rest agrees. With nothing else to go by, two systems that
        # both count from 1 look the same as two that share their ids. Then it takes one schema that calls both
        # keys the same (and not just "id"), or a table that calls it the same and has no list of its own: it
        # counts nothing, it points at the other's list (D-253). A link that people declared or approved settles it.
        near = AssetRef.parse(one.asset).schema_ == AssetRef.parse(two.asset).schema_
        alike = [k.lower() for k in one.key] == [k.lower() for k in two.key] != ["id"]
        points = (one.asset.lower() in mentions) != (two.asset.lower() in mentions)
        sure = frozenset((one.asset.lower(), two.asset.lower())) in declared or (
            agree / compared >= 0.9
            if compared >= min(ENOUGH, max(1, len(v)))
            else not any(running(facts[f, i]) for i in (a, b)) or (alike and (near or points))
        )
        if not sure:
            continue
        small, big = sorted((a, b), key=lambda i: standing(i, max(size.get(a, 0), size.get(b, 0))))
        if small not in gone and big not in gone:
            gone[small] = (big, part)
    notes = [
        f"{short(plan.sources[i].asset)}{USES_IDS} {short(plan.sources[j].asset)} ({part:.0%} of them), "
        "so it needs no matching"
        for i, (j, part) in gone.items()
    ]
    left = [s for i, s in enumerate(plan.sources) if i not in gone]
    return _tidy(plan.model_copy(update={"sources": left})), notes


def give_way(g: Gaia, row: Row, thing: Row) -> bool:
    """Take back a draft of Gaia's own when its tables turn out to use the same IDs already: a list of trucks and
    the trips they made (D-271). Never one that a person approved, changed or answered questions about."""
    if (
        row["status"] not in sets.WAITING
        or not str(row["proposed_by"]).startswith("ai:")
        or sets.in_use(g, row) is not None
        or any(sets.decided(g, str(row["set_id"])))
    ):
        return False
    tables = items.loads(thing["tables_json"], [])
    plan, t = sets.plan_of(row), Tables(g, SchemaCache(g))
    entries = {str(x["table"]): x for x in tables}
    known = {a.lower() for a in entries}
    # the draft may still hold a table that the last look no longer says lists them, such as the trips of a truck
    events = {
        s.asset.lower()
        for s in plan.sources
        if s.asset.lower() not in known
        and len(s.key) == 1
        and (ratio := t.ratio(s.asset, s.key[0])) is not None
        and ratio < 0.9
    }
    mentions = frozenset(events | {str(x["table"]).lower() for x in tables if not x.get("list", True)})
    sources = []
    for s in plan.sources:  # a draft from before Gaia told a list from the rows about its things
        same = {c for f in plan.fields if f.kind == "id" for c in f.columns.get(s.asset, [])}
        ids = events_key(t, entries.get(s.asset, {"table": s.asset}), s.key, same)
        sources.append(s.model_copy(update={"key": ids}) if ids else s)
    left, _ = drop_lined_up(g, plan.model_copy(update={"sources": sources}), mentions)
    if len(left.sources) > 1:
        return False
    _take_back(g, row, thing)
    return True


def _take_back(g: Gaia, row: Row, thing: Row) -> None:
    items.set_status(
        g.store,
        sets.ITEM,
        row,
        Status.RETIRED,
        actor="gaia",
        actor_type=ActorType.SERVICE,
        extra={"review_note": LINED_UP_SAYS},
        check=False,
        action="retire",
    )
    sets.keep_pairs(g, str(row["set_id"]), [])
    _outcome(g, thing, SAME_IDS, LINED_UP_SAYS)
    g.store.update(sets.THINGS, {"set_id": None}, {"thing_id": thing["thing_id"]})


def _is_key(s: MatchSource, cols: list[str] | None) -> bool:
    return bool(cols) and [c.lower() for c in cols or []] == [k.lower() for k in s.key]


def _declared(g: Gaia, plan: MatchPlan) -> set[frozenset[str]]:
    """Links between these tables that the catalog states or a person approved in Gaia."""
    from gaia.domain.keys import columns_of
    from gaia.services import table_keys as tk

    out = set()
    if tk.installed(g):
        agreed = (Status.APPROVED.value, Status.PUBLISHED.value)
        keys = {x.asset.lower(): [k.lower() for k in x.key] for x in plan.sources}
        for r in g.store.select(tk.TABLE, {"is_current": True}):
            if r["kind"] == tk.PRIMARY or r["status"] not in agreed:
                continue
            here, there = str(r["asset_id"]).lower(), str(r["ref_asset"]).lower()
            to = [str(c).lower() for c in items.loads(r.get("ref_columns_json"), []) or []]
            if keys.get(here) == [c.lower() for c in columns_of(r)] and keys.get(there) == to:
                out.add(frozenset((here, there)))  # on the very columns the records are listed by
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


def default_target(
    g: Gaia, name: str, set_id: str, sources: Iterable[str], old: Row | None = None
) -> str | None:
    """Where the matches go: where an earlier version of the rules put them, or beside the tables (D-264)."""
    usual = g.cfg.mapping.target_schema.strip()
    schema = g.cfg.home(usual, sources)
    was = str((old or {}).get("target_object") or "")
    if was and (schema == usual or not was.lower().startswith(f"{usual.lower()}.") or _written(g, set_id)):
        return was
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


def _written(g: Gaia, set_id: str) -> bool:
    return any(r.get("written_at") for r in g.store.select(sets.TABLE, {"set_id": set_id}))


def draft_set(
    g: Gaia, gateway: Gateway, thing: dict[str, Any], schemas: SchemaCache, old: Row | None = None
) -> tuple[str, str, Row | None]:
    """Draft, trim and count the rules for one thing. Returns (outcome, reason in plain words, the set). ``old``
    is the draft this one replaces: the set stays the same, so answers people gave stay with it."""
    if len(thing["tables"]) < 2:
        only = thing["tables"][0]
        return ONE_TABLE, f"Only one system has them ({only['table']}), so there is nothing to match.", None
    more = len(thing["tables"]) - MAX_TABLES
    use = {**thing, "tables": thing["tables"][:MAX_TABLES]}
    aids = [t["table"] for t in use["tables"]]
    shared = shared_values(g, aids, schemas)
    prompt = render(PLAN, plan_context(g, use, schemas, shared), manifest_extra=profile_evidence(g, aids))
    notes = [str(t["why"]) for t in use["tables"] if t.get("why")]
    resp: MatchPlanResponse | None = None
    plan = MatchPlan(sources=[], fields=[], rules=[])
    try:
        resp = gateway.complete_json(PLAN, prompt, MatchPlanResponse)
        plan, said = build_plan(resp, use, schemas)
        notes += said
    except AIFailed as e:
        log.warning("no usable rules for %s from the model: %s", thing["name"], e)
        notes.append("the AI model gave no usable answer, so Gaia drafted these rules from the data alone")
    call = getattr(gateway, "last_call", None)
    got = complete(g, plan, use, shared, Tables(g, schemas), answered=bool(resp and plan.sources))
    plan, notes, ask = _tidy(got.plan), notes + got.notes, list(got.questions)

    def nothing(outcome: str, why: str) -> tuple[str, str, None]:
        tried = "; ".join(dict.fromkeys(notes))[:600]
        return outcome, f"{why} What Gaia tried: {tried}." if tried else why, None

    if len(plan.sources) < 2:
        return nothing(NOTHING_SHARED, "Gaia found no column that identifies them in two of these tables.")
    had = {s.asset for s in plan.sources}
    mentions = frozenset(str(t["table"]).lower() for t in use["tables"] if not t.get("list", True))
    plan, lined = drop_lined_up(g, plan, mentions)
    left_out = [re.escape(short(a)) for a in had - {s.asset for s in plan.sources}]
    if left_out:  # what Gaia found in a table that isn't in the rules explains nothing
        about = re.compile(rf"(?<![\w.])({'|'.join(left_out)})(?!\w)")
        notes = [n for n in notes if not about.search(n)]
    notes += lined
    if len(plan.sources) < 2:
        return SAME_IDS, LINED_UP_SAYS, None
    if not plan.rules:
        return nothing(
            NOTHING_SHARED, "These tables have nothing in common that says two records are the same."
        )
    set_id = str(old["set_id"]) if old else items.new_id()
    if more > 0:
        notes.append(f"{more} more tables list them; Gaia matches the first {MAX_TABLES}")
    plan, dropped, asks, checks, found = _settle(g, set_id, plan)
    notes = list(dict.fromkeys(notes + dropped))
    if not plan.rules:
        return nothing(NOTHING_SHARED, "Nothing these tables share says that two records are the same.")
    # What Gaia put together by itself, a person confirms: an order and its invoice can share a number too
    joined = [
        short(t["table"])
        for t in use["tables"]
        if t.get("why") and t["table"] in {s.asset for s in plan.sources}
    ]
    if joined:
        rest = [short(s.asset) for s in plan.sources if short(s.asset) not in joined]
        asks.insert(
            0, f"Do {', '.join([*rest, *joined])} list the same kind of thing? They share many values."
        )
    question = " ".join([*ask, *asks]) or (resp.question_for_owner if resp else None)
    conf = sureness(checks, guessed=resp is None or bool(ask))
    rv = g.cfg.review
    routing = route_proposal(
        conf,
        [],
        question,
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
            old,
            {
                "set_id": set_id,
                "thing_id": thing["thing_id"],
                "asset_id": plan.sources[0].asset,
                "name": thing["name"],
                "description": thing["description"],
                "plan_json": plan.model_dump_json(),
                "target_object": default_target(
                    g, thing["name"], set_id, [s.asset for s in plan.sources], old
                ),
                "checks_json": items.dumps(checks),
                "question_for_owner": question,
                "status": routing.status.value,
                "confidence": conf,
                "evidence_json": items.dumps([*(resp.evidence if resp else []), *notes]),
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
                "written_at": None,
                "written_json": None,
            },
            actor=by,
            actor_type=ActorType.AI,
            action="propose:ai",
        )
    sets.keep_pairs(g, set_id, found)
    return DRAFTED, "", row


def sureness(checks: dict[str, Any], *, guessed: bool) -> float:
    """How sure the draft is, from what the rules do on the data. The model's own number isn't used: a weak
    model is as sure of a wrong answer as of a right one."""
    same = [r for r in checks.get("rules") or [] if r["outcome"] == "same" and r.get("records")]
    if not same or checks.get("problems") or checks.get("warnings"):
        return 0.55
    rate = min(r["agree"] / r["compared"] if r["compared"] >= ENOUGH else 0.9 for r in same)
    return min(round(0.5 + 0.38 * rate, 2), 0.6 if guessed else 0.88)


def _settle(
    g: Gaia, set_id: str, plan: MatchPlan
) -> tuple[MatchPlan, list[str], list[str], dict[str, Any], list[dict[str, Any]]]:
    """Count the draft. Only a rule the data confirms joins records by itself. One that nothing confirms becomes
    a question for people, and one the data contradicts goes, unless its values can't be shared by chance."""
    notes: list[str] = []
    asks: list[str] = []
    while True:
        got = sets.measure(g, set_id, plan)
        rows = got.checks.get("rules") or []
        doubt = next((i for i, r in enumerate(rows) if r["outcome"] == "same" and not r["sure"]), None)
        if doubt is None:
            nothing = not (got.checks.get("groups") or {}).get("across") and not got.checks.get("unclear")
            if nothing and not got.checks.get("sources"):
                raise NotMatchable((got.checks["problems"] or ["the rules couldn't be counted"])[0])
            if nothing:
                plan = plan.model_copy(update={"rules": []})
                return plan, notes, asks, got.checks, []
            idle = [i for i, r in enumerate(rows) if r["outcome"] == "same" and not r.get("records")]
            if not idle or len(idle) == len(rows):
                return plan, notes, asks, got.checks, got.unclear
            notes += [f"left out the rule for the same {rows[i]['rule']}: it joins nothing" for i in idle]
            plan = plan.model_copy(update={"rules": [r for i, r in enumerate(plan.rules) if i not in idle]})
            continue
        rule, r = plan.rules[doubt], rows[doubt]
        rules = [x for i, x in enumerate(plan.rules) if i != doubt]
        off = r["compared"] >= ENOUGH and (r["compared"] - r["agree"]) / r["compared"] > 0.5
        if off and not r["tells"]:
            notes.append(
                f"left out the rule for the same {rule.label()}: the records it joins differ in everything else"
            )
        else:
            why = "differ in most other things" if off else "have nothing else that confirms it"
            notes.append(f"records with the same {rule.label()} {why}, so a person decides those")
            asks.append(doubt_question(rule.label(), off))
            rules.insert(doubt, rule.model_copy(update={"outcome": "ask"}))
        plan = plan.model_copy(update={"rules": rules})
        if not plan.rules:
            return plan, notes, asks, got.checks, []


# --- the run ----------------------------------------------------------------------------------------------
def _known(rows: list[Row], thing: dict[str, Any], names: set[str]) -> Row | None:
    """The row this thing had before: the same name, or the same tables under another name. One table can list
    several things, so tables only count when the same columns say which one."""
    by_name = next((r for r in rows if str(r["name"]).casefold() == thing["name"].casefold()), None)
    if by_name:
        return by_name
    for r in rows:
        if not r.get("added_by") and str(r["name"]).casefold() not in names and _same_tables(r, thing):
            return r
    return None


def _same_tables(row: Row, thing: dict[str, Any]) -> bool:
    was = {t["table"].lower(): t for t in items.loads(row["tables_json"], [])}
    now = {t["table"].lower(): t for t in thing["tables"]}

    def alike(a: dict[str, Any], b: dict[str, Any]) -> bool:
        one, two = set(a.get("by") or []), set(b.get("by") or [])
        return bool(one & two) if one and two else bool(a.get("list") and b.get("list"))

    both = [k for k in was.keys() & now.keys() if alike(was[k], now[k])]
    return len(both) > 1 and len(both) / min(len(was), len(now)) >= 0.5


def discover(g: Gaia, gateway: Gateway, stats: MatchStats, *, force: bool = False) -> None:
    """Find the things and draft rules for the new ones. Asked again only when tables or columns changed, or
    when someone asks for it (``force``)."""
    schemas = SchemaCache(g)
    from gaia.services.made_tables import made_tables

    # a table Gaia built from these records would match them with their own result
    made = made_tables(g).built
    aids = [a for a in tables_in_scope(g) if a.lower() not in made and schemas.columns(a)]
    rows = g.store.select(sets.THINGS)
    before = [r for r in rows if r["name"]]
    marks = [r for r in rows if not r["name"]]  # what the last look says about no thing in particular
    again = any(r["outcome"] == FAILED and int(r.get("tries") or 0) < TRIES for r in marks)
    stamp = inputs_hash(schemas, aids)
    if len(aids) < 2:
        return
    if rows and not force and not again and all(r["inputs_hash"] == stamp for r in rows):
        for r in before:  # nothing new to ask about, but what went wrong last time gets another try
            if r["outcome"] == FAILED and int(r.get("tries") or 0) < TRIES and not stats.budget_exhausted:
                draft_thing(g, gateway, r, stats, schemas)
        return
    try:
        found, silent, error = find_things(g, gateway, aids, schemas)
    except BudgetExceeded:
        stats.budget_exhausted = True
        return
    if silent and error:
        stats.errors.append(f"finding what to match in {len(silent)} tables: {error}")
    for r in marks:
        g.store.delete(sets.THINGS, {"thing_id": r["thing_id"]})
    if silent or (not found and not before):  # remembered, so that nothing is asked about every day
        tries = 1 + max((int(r.get("tries") or 0) for r in marks if r["inputs_hash"] == stamp), default=0)
        _keep(g, None, _mark(stamp, silent, tries))
    seen: set[str] = set()
    fresh: list[Row] = []
    names = {t["name"].casefold() for t in found}
    for t in found:
        old = _known([r for r in before if r["thing_id"] not in seen], t, names)
        if old is None and any(r.get("set_id") and _same_tables(r, t) for r in before):
            continue  # the same tables under a second name; people have the rules for them already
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
            "tries": old["tries"] if old else 0,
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
            lists = {x["table"].lower() for x in t["tables"] if x.get("list", True)}
            told = str(old["reason"] or "").partition(MAY_LIST)
            more = sorted((new | (set(told[0].split(", ")) if told[1] else set())) & lists)
            if more:
                row["reason"] = (
                    f"{', '.join(more)}{MAY_LIST} To include {'it' if len(more) == 1 else 'them'}, "
                    f"change the rules and add the table{'' if len(more) == 1 else 's'}."
                )
            elif told[1]:  # what it named isn't one of them any more
                row["reason"] = ""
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


def _mark(stamp: str, silent: list[str], tries: int) -> Row:
    """A row about the look itself: the tables no answer came for, or that nothing was found."""
    return {
        "thing_id": items.new_id(),
        "name": "",
        "description": "",
        "tables_json": items.dumps([{"table": a, "system": AssetRef.parse(a).schema_} for a in silent]),
        "outcome": FAILED if silent else NOTHING_SHARED,
        "reason": "",
        "set_id": None,
        "inputs_hash": stamp,
        "added_by": None,
        "tries": tries,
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
        "tries": 0,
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
    tries = int(row.get("tries") or 0) + 1 if outcome == FAILED else 0
    values = {"outcome": outcome, "reason": reason, "tries": tries, "updated_at": items.now()}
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
    g: Gaia,
    gateway: Gateway,
    row: Row,
    stats: MatchStats,
    schemas: SchemaCache | None = None,
    old: Row | None = None,
) -> None:
    """Draft the rules for one thing and record how it went. One failure never stops the others."""
    try:
        outcome, reason, made = draft_set(g, gateway, thing_of(row), schemas or SchemaCache(g), old)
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
    if old is not None and made is None and outcome == SAME_IDS:
        _take_back(g, old, row)
        stats.nothing_to_match += 1
        return
    if old is not None and made is None:
        reason, outcome = f"A new draft found nothing better, so the old one stays. {reason}", DRAFTED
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
    draft_thing(g, gateway, row, stats, old=old)


def to_combine(g: Gaia, row: Row, plan: MatchPlan) -> list[str]:
    """The tables to build one table of the things from: those that list them, also the ones left out of the
    match because they already share ids. A table that only refers to them (its orders, its visits) has nothing
    to say about each, so it is left out when two lists are there."""
    used = [s.asset for s in plan.sources]
    kept = next(iter(g.store.select(sets.THINGS, {"thing_id": row.get("thing_id")})), None)
    if kept is None:
        return used
    t, tables = Tables(g, SchemaCache(g)), thing_of(kept)["tables"]
    lists = [x["table"] for x in tables if is_list(t, x)]
    only_refer = {x["table"] for x in tables} - set(lists)
    # another list of the same kind of thing whose records nobody matched has no place in it
    hist = items.history(g.store, sets.ITEM, str(row["set_id"])) if row.get("set_id") else []
    said = "\n".join(str(n) for h in hist for n in items.loads(h.get("evidence_json"), []) or [])
    with_ids = [
        x["table"]
        for x in tables
        if x["table"] in lists
        and x["table"] not in used
        and (
            f"{short(x['table'])}{USES_IDS} " in said  # what Gaia wrote down when it left the table out
            or _uses_ids_of(g, plan, x["table"], x.get("by") or [])
        )
    ]
    out = [*(a for a in used if a not in only_refer), *with_ids]
    return out if len(out) > 1 else used


def _uses_ids_of(g: Gaia, plan: MatchPlan, asset: str, by: list[str]) -> bool:
    """Whether a table has the IDs of one of the matched tables, so that it was left out of the match for that."""
    if not by:
        return False
    for s in plan.sources:
        two = MatchPlan(
            sources=[s, MatchSource(asset=asset, key=by[:4])],
            fields=[MatchField(name="id", kind="id", columns={s.asset: s.key, asset: by[:4]})],
            rules=[MatchRule(parts=[RulePart(field="id")], outcome="same")],
        )
        try:
            if len(drop_lined_up(g, two)[0].sources) == 1:
                return True
        except Exception as e:  # a table that can't be read says nothing about its IDs
            log.info("no look at the IDs of %s: %s", asset, scrub_error(e, 200))
    return False


def start_by_hand(g: Gaia, review: ReviewService, actor: Actor, thing_id: str) -> str:
    """Rules a person writes when they know better than the draft, or when there is none. Starts from the
    tables and the columns that tell their records apart. Returns the set to open."""
    row = next(iter(g.store.select(sets.THINGS, {"thing_id": thing_id})), None)
    if row is None:
        raise KeyError("Gaia doesn't list this any more.")
    if row.get("set_id") and items.get_current(g.store, sets.ITEM, str(row["set_id"])):
        return str(row["set_id"])
    thing, schemas = thing_of(row), SchemaCache(g)
    aids = [t["table"] for t in thing["tables"]][:MAX_TABLES]
    if len(aids) < 2:
        raise ValueError("Matching needs at least two tables.")
    if not sets.may_decide(review, actor, aids):
        raise access.deny(
            g.store,
            actor,
            action="start_match_rules",
            required="owner or engineer",
            message="Writing these rules takes the owner or engineer role on every table in them.",
            entity_type=sets.ITEM,
            entity_id=thing_id,
        )
    t, sources = Tables(g, schemas), []
    for entry in thing["tables"][:MAX_TABLES]:
        aid, by = entry["table"], entry.get("by") or []
        key = by if by and not is_list(t, entry) else t.own_key(aid, by, set()) or by
        first = next((p for p, _ in leaves(schemas.columns(aid) or {})), None)
        if key or first:
            sources.append(MatchSource(asset=aid, system=entry["system"], key=key[:4] or [str(first)]))
    set_id = items.new_id()
    made = items.add_version(
        g.store,
        sets.ITEM,
        None,
        {
            "set_id": set_id,
            "thing_id": thing_id,
            "asset_id": sources[0].asset,
            "name": thing["name"],
            "description": thing["description"],
            "plan_json": MatchPlan(sources=sources, fields=[], rules=[]).model_dump_json(),
            "target_object": default_target(g, thing["name"], set_id, [s.asset for s in sources]),
            "status": Status.PROPOSED.value,
            "confidence": 1.0,
            "evidence_json": items.dumps([f"started by {actor.name}"]),
            "proposed_by": f"user:{actor.name}",
            "proposed_at": items.now(),
            "assigned_role": Role.ENGINEER.value,
        },
        actor=actor.name,
        actor_type=ActorType.USER,
        action="start_by_hand",
    )
    _outcome(g, row, DRAFTED, "", str(made["set_id"]))
    return set_id
