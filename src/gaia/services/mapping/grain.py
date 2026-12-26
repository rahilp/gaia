"""Grain (spec 10.8 #2) and aggregation (#7): what one row of each source and of the target means, measured
from the data; a target coarser than its driving source gets a proposed aggregation."""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlglot import exp

from gaia.adapters.base import StateStore
from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import GrainResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.keys import KEY_NAME, missing_part
from gaia.domain.mapping import TargetColumn
from gaia.domain.nested import inside_a_column, table_and_column
from gaia.domain.review import route_proposal
from gaia.llm.gateway import Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping.joins import colref
from gaia.services.mapping.project import Project, source_meanings
from gaia.services.profiling import _q, profile_from_rows

PURPOSE = "grain"
APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
LIVE = APPROVED | {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
GRAIN_KEY = re.compile(KEY_NAME.pattern + r"|(^|_)(LINE|SEQ|LN)(_?NO|_?NUM|_?NBR)?$", re.I)
COUNT_NAME = re.compile(r"(^|_)(count|cnt|lines|line_count|num_lines|items)$", re.I)
NUMERIC = ("int", "bigint", "smallint", "tinyint", "double", "float", "decimal", "long")
REPEAT_SHARE = 0.05  # below this, repeats are duplicates to collapse (D-021), not a different grain


ADDS_UP = re.compile(
    r"(^|_)(total|sum|avg|average|count|cnt)(_|$)|^(num|number|nbr)_", re.I
)  # a target column's name that says its value is worked out over many rows
SAID_SO = re.compile(r"\b(sum|total|number|count|average) of\b", re.I)
RATE = re.compile(r"(^|_)(price|prc|rate|pct|percent|percentage|ratio)(_|$)", re.I)
LINE_KEY = re.compile(r"(^|_)(LINE|SEQ|LN)(_?NO|_?NUM|_?NBR)?$", re.I)


def adds_up(c: TargetColumn) -> bool:
    """The target column is a figure over many source rows: a total, a count or an average."""
    return bool(ADDS_UP.search(c.name) or SAID_SO.search(c.description or ""))


def branch_id(project: Project) -> str:
    return f"{project.project_id}:{project.branch or 'main'}"


def aggregation_id(project: Project) -> str:
    return f"{branch_id(project)}:aggregate"


def _numeric(typ: str) -> bool:
    return str(typ).lower().startswith(NUMERIC)


def unique_keys(g: Gaia, asset_id: str) -> list[str]:
    """The smallest set of key-like columns that is unique in the table (single columns from profiling,
    then pairs and triples measured)."""
    ref = AssetRef.parse(asset_id)
    prof = profile_from_rows(ref, g.store.select("gaia_profiles", {"asset_id": asset_id}))
    cols = SchemaCache(g).columns(asset_id) or {}
    if prof:
        singles = [
            c.column_name
            for c in prof.columns
            if c.row_count and c.null_count == 0 and c.distinct_count == c.row_count
        ]
        keyish = [c for c in singles if GRAIN_KEY.search(c)]
        if keyish or singles:
            return [(keyish or singles)[0]]
    t = g.engine.table_name(ref)
    cands = [c for c in cols if GRAIN_KEY.search(c)][:8]
    total = int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] or 0)
    for size in (1, 2, 3):
        for combo in itertools.combinations(cands, size):
            row = g.engine.sql(f"SELECT COUNT(DISTINCT {', '.join(_q(c) for c in combo)}) AS d FROM {t}")[0]
            if int(row["d"] or 0) == total:
                return list(combo)
    return []


def key_repeats(
    g: Gaia, asset_id: str, columns: Sequence[str | Term], where: list[str] | None = None, alias: str = "t"
) -> tuple[int, int]:
    """(rows, distinct values of ``columns``) in the table, after ``where`` (unqualified conditions).
    ``columns``: names, or SQL over ``alias`` (``key_terms``)."""
    t = f"{g.engine.table_name(AssetRef.parse(asset_id))} AS {alias}"
    terms = [_term(c, alias) for c in columns]
    w = " AND ".join(
        ["(" + " OR ".join(f"{c} IS NOT NULL" for c in terms) + ")"] + [f"({x})" for x in where or []]
    )
    key = "concat_ws('|', " + ", ".join(f"COALESCE(CAST({c} AS STRING), '<null>')" for c in terms) + ")"
    row = g.engine.sql(f"SELECT COUNT(*) AS n, COUNT(DISTINCT {key}) AS d FROM {t} WHERE {w}")[0]
    return int(row["n"] or 0), int(row["d"] or 0)


def coarser(rows: int, distinct: int) -> bool:
    return rows > 0 and (rows - distinct) / rows > REPEAT_SHARE


def _mappings(g: Gaia, project: Project) -> dict[str, dict[str, Any]]:
    branch = project.item_prefix if project.branch else None
    return {
        str(m["target_column"]).lower(): m
        for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True})
        if m["status"] in LIVE and m.get("branch_id") == branch
    }


def _driving_cols(m: dict[str, Any] | None, driving: str) -> list[str]:
    refs = items.loads(m.get("source_refs_json"), []) if m else []
    return [col for asset, col in map(table_and_column, refs) if asset.lower() == driving.lower()]


def _driving_side(joins: list[dict[str, Any]], driving: str) -> dict[tuple[str, str], str]:
    """(joined table, its key column) -> the main table's column holding the same value."""
    return {
        (str(j["right_asset"]).lower(), str(rc).lower()): str(lc)
        for j in joins
        if str(j["left_asset"]).lower() == driving.lower()
        for lc, rc in items.loads(j.get("keys_json"), []) or []
    }


def target_key_columns(g: Gaia, project: Project, driving: str) -> list[str]:
    from gaia.services.mapping.joins import current_joins

    maps = _mappings(g, project)
    same = _driving_side(current_joins(g, project), driving)
    out: list[str] = []
    for c in project.model.business_keys:
        m = maps.get(c.name.lower())
        for asset, col in map(table_and_column, items.loads(m.get("source_refs_json"), []) if m else []):
            if asset.lower() == driving.lower():
                out.append(col)
            elif here := same.get((asset.lower(), col.lower())):
                out.append(here)
    return list(dict.fromkeys(out))


def _names(g: Gaia, asset_id: str, cols: list[str]) -> str:
    m = source_meanings(g, asset_id)
    words = [str((m.get(c.lower()) or {}).get("business_name") or c) for c in cols]
    return " and ".join(w.lower() for w in words)


@dataclass(frozen=True)
class Term:
    """One part of the target's key as SQL over the main table: a day read from a time of day."""

    sql: str


def _term(c: str | Term, alias: str) -> str:
    return c.sql if isinstance(c, Term) else f"{alias}.{_q(c)}"


def key_terms(g: Gaia, project: Project, driving: str) -> list[str | Term]:
    """What the target's rows are told apart by. A key worked out from a column is its own SQL: grouped by the
    time of a sale, "sales per day" would get a row for every sale (D-222)."""
    from gaia.services.mapping.joins import current_joins
    from gaia.services.mapping.sqlbuild import ExprError, qualify_expr

    alias = project.aliases()[driving]
    cols = {alias: set(SchemaCache(g).columns(driving) or {})}
    maps = _mappings(g, project)
    same = _driving_side(current_joins(g, project), driving)
    out: list[str | Term] = []
    for c in project.model.business_keys:
        m = maps.get(c.name.lower())
        refs = [table_and_column(r) for r in items.loads(m.get("source_refs_json"), []) or []] if m else []
        expr = str((m or {}).get("transform_expr") or "")
        if expr and refs and all(a.lower() == driving.lower() for a, _ in refs):
            try:
                tree = sqlsafe.parse_one(expr)
                if not isinstance(tree, exp.Column) and sqlsafe.row_wise(tree):
                    out.append(Term(qualify_expr(expr, cols)[0]))
                    continue
            except (ExprError, sqlsafe.UnsafeSQL):
                pass  # a rule or a code list by its id, which only the generated code can look up
        for a, col in refs:
            if a.lower() == driving.lower():
                out.append(col)
            elif here := same.get((a.lower(), col.lower())):
                out.append(here)
    return list(dict.fromkeys(out))


def _dependent(g: Gaia, asset_id: str, keys: Sequence[str | Term], col: str, alias: str = "t") -> bool:
    t = f"{g.engine.table_name(AssetRef.parse(asset_id))} AS {alias}"
    k = ", ".join(_term(c, alias) for c in keys)
    # a blank next to a value counts too: grouped by such a column, one key would still give two rows
    row = g.engine.sql(
        f"SELECT MAX(n) AS m FROM (SELECT COUNT(DISTINCT {_q(col)}) + "
        f"MAX(CASE WHEN {_q(col)} IS NULL THEN 1 ELSE 0 END) AS n FROM {t} GROUP BY {k}) x"
    )[0]
    return int(row["m"] or 0) <= 1


ABBREV = {"quantity": "qty", "amount": "amt", "number": "no", "total": "tot", "price": "prc"}


def _tokens(name: str) -> set[str]:
    return {ABBREV.get(t, t) for t in re.split(r"[_\W]+", name.lower()) if t}


def _measure_for(target: str, cols: dict[str, str]) -> str | None:
    """A numeric source column sharing a word with an unmapped numeric target column (total_qty -> QTY)."""
    want = _tokens(target) - {"tot", "sum", "count"}
    hits = [c for c, t in cols.items() if _numeric(t) and want & _tokens(c) and not GRAIN_KEY.search(c)]
    return hits[0] if len(hits) == 1 else None


def whole_group(expr: str | None) -> bool:
    """The expression already works its value out over many rows, as ``SUM(a) - SUM(b)`` does."""
    try:
        return bool(expr) and sqlsafe.adds_up(sqlsafe.parse_one(str(expr)))
    except sqlsafe.UnsafeSQL:
        return False


def _count(name: str, src: str | None, numeric: bool, expr: str | None) -> tuple[str, str]:
    """How a column named like a count is counted: rows, or the different values of the key it is mapped to."""
    if not src or not expr:
        return "COUNT(*)", "rows per key"
    if COUNT_NAME.search(src) and numeric:
        return f"SUM({expr})", "summed"
    distinct = re.search(r"(^|_)(distinct|unique|different)(_|$)", name, re.I)
    if distinct or (GRAIN_KEY.search(src) and not LINE_KEY.search(src)):
        return f"COUNT(DISTINCT {expr})", f"different {src} values"
    return "COUNT(*)", "rows per key"


def _over_rows(name: str, src: str, numeric: bool, expr: str) -> tuple[str, str, str]:
    """(expression, note, what a person should check) for a column whose value varies within one key."""
    tokens = _tokens(name)
    if tokens & {"min", "minimum", "lowest", "first", "earliest"}:
        return f"MIN({expr})", "the smallest", ""
    if tokens & {"max", "maximum", "highest", "last", "latest", "newest"}:
        return f"MAX({expr})", "the largest", ""
    if numeric and tokens & {"avg", "average", "mean"}:
        return f"AVG({expr})", "averaged", ""
    if numeric and (RATE.search(name) or RATE.search(src)) and "tot" not in tokens:
        return f"AVG({expr})", "averaged", f"{name} varies within one key; Gaia took the average, check it"
    if numeric and not GRAIN_KEY.search(src):
        return f"SUM({expr})", "summed", ""
    return (
        f"MAX({expr})",
        "varies; takes the largest",
        f"{name} varies within one key; MAX picks one value, check it",
    )


def _fixed_tables(
    g: Gaia, project: Project, driving: str, keys: Sequence[str | Term], joins: list[dict[str, Any]]
) -> set[str]:
    """The joined tables that give one row per target key: each column their join reads is settled by the key."""
    fixed: set[str] = set()
    for _ in joins:  # a table joined through another one is settled once that one is
        for j in joins:
            left, right = str(j["left_asset"]).lower(), str(j["right_asset"]).lower()
            cols = [str(k[0]) for k in items.loads(j.get("keys_json"), []) or []]
            if right in fixed or not cols or j.get("fan_out"):
                continue
            if left in fixed or (
                left == driving.lower()
                and all(_dependent(g, driving, keys, c, project.aliases()[driving]) for c in cols)
            ):
                fixed.add(right)
    return fixed


def build_aggregation(g: Gaia, project: Project, driving: str, keys: Sequence[str | Term]) -> dict[str, Any]:
    """Group by the target key, with the columns that never vary within a key. The rest follow their mapping: SQL
    that already adds up is used as it is, and a plain column is summed, averaged or counted by what its name
    says. Anything else takes its largest value (flagged)."""
    from gaia.services.mapping.joins import current_joins

    aliases = project.aliases()
    alias = aliases[driving]
    schemas = SchemaCache(g)
    cols = schemas.columns(driving) or {}
    maps = _mappings(g, project)
    fixed = _fixed_tables(g, project, driving, keys, current_joins(g, project))
    group_by = [k.sql if isinstance(k, Term) else colref(alias, k) for k in keys]
    aggregates: list[dict[str, str]] = []
    notes: list[str] = []

    def add(c: TargetColumn, expr: str, note: str, check: str = "") -> None:
        aggregates.append({"target_column": c.name, "expr": expr, "note": note})
        if check:
            notes.append(check)

    names = {a.lower(): a for a in project.sources}
    for c in project.model.columns:
        m = maps.get(c.name.lower())
        expr = str(m["transform_expr"]) if m and m.get("transform_expr") else None
        refs = [table_and_column(r) for r in items.loads(m.get("source_refs_json"), []) or []] if m else []
        refs = [(names[a.lower()], col) for a, col in refs if a.lower() in names]
        if c.business_key:
            # a key read from the joined table: its own column, next to the main table's with the same value
            group_by += [colref(aliases[a], col) for a, col in refs if a != driving and a.lower() in fixed]
            continue
        if whole_group(expr):
            add(c, str(expr), "from the mapping")
            continue
        own = [col for a, col in refs if a == driving]
        if not m or not refs or m["transform_type"] == "unmapped":
            measure = _measure_for(c.name, cols) if c.type.lower().startswith(NUMERIC) else None
            if COUNT_NAME.search(c.name):
                add(c, "COUNT(*)", "rows per key")
            elif measure:
                add(c, f"SUM({colref(alias, measure)})", "summed, matched by name")
            continue
        asset, src = refs[0]
        numeric = c.type.lower().startswith(NUMERIC) and all(
            _numeric((schemas.columns(a) or {}).get(col, "")) for a, col in refs
        )
        value = expr or colref(aliases[asset], src)
        if COUNT_NAME.search(c.name) and own:
            add(c, *_count(c.name, src, numeric, value))
            continue
        if all(
            a.lower() in fixed or (a == driving and _dependent(g, driving, keys, col, alias))
            for a, col in refs
        ):
            group_by += [colref(aliases[a], col) for a, col in refs]
            continue
        if any(a != driving for a, _ in refs) and not own:
            # a value of the joined table is repeated on each main row: adding it up would count it many times
            add(
                c,
                f"MAX({value})",
                "varies; takes the largest",
                f"{c.name} varies within one key; MAX picks one value, check it",
            )
            continue
        add(c, *_over_rows(c.name, src, numeric, value))
    return {"group_by": list(dict.fromkeys(group_by)), "aggregates": aggregates, "notes": notes}


def _left_out(g: Gaia, project: Project, driving: str, keys: list[str]) -> list[str]:
    """Rows of a joined table that no row of the main table points to: the summary has no row for them."""
    from gaia.services.mapping.joins import current_joins

    out = []
    for j in current_joins(g, project):
        pairs = items.loads(j.get("keys_json"), []) or []
        if (
            not pairs
            or str(j["left_asset"]).lower() != driving.lower()
            or any(k[0] not in keys for k in pairs)
        ):
            continue
        right, left = AssetRef.parse(str(j["right_asset"])), AssetRef.parse(driving)
        on = " AND ".join(f"r.{_q(b)} = t.{_q(a)}" for a, b in pairs)
        n = int(
            g.engine.sql(
                f"SELECT COUNT(*) AS n FROM {g.engine.table_name(right)} r "
                f"LEFT ANTI JOIN {g.engine.table_name(left)} t ON {on}"
            )[0]["n"]
            or 0
        )
        if n:
            out.append(
                f"{n:,} {right.table} row{'' if n == 1 else 's'} with nothing in {left.table} "
                f"{'gets' if n == 1 else 'get'} no row in {project.entity}"
            )
    return out


@ai_lineage.scoped
def propose_grain(
    g: Gaia, gateway: Gateway, project: Project, driving: str, owner: str, stats: Any
) -> dict[str, Any] | None:
    """Write the branch's grain and, when the target is coarser than the driving source, an aggregation."""
    from gaia.services.mapping import keygap
    from gaia.services.mapping.filters import current as current_filters

    nested = [
        r
        for c in project.model.business_keys
        for r in items.loads((_mappings(g, project).get(c.name.lower()) or {}).get("source_refs_json"), [])
        or []
        if inside_a_column(r)
    ]
    if project.model.one_row_per or nested:
        return None  # not columns the table can be counted by; the code's own check compares its rows (D-215)
    keys = target_key_columns(g, project, driving)
    sources: list[dict[str, Any]] = [
        {
            "asset_id": a,
            "unique_keys": uk,
            "business_names": _names(g, a, uk) if uk else None,
            "row_count": key_repeats(g, a, uk)[0] if uk else None,
        }
        for a in project.sources
        for uk in [unique_keys(g, a)]
    ]
    drv_keys: list[str] = next(list(s["unique_keys"]) for s in sources if s["asset_id"] == driving)
    where = [
        str(f["filter_sql"]).replace(f"{project.aliases()[driving]}.", "")
        for f in current_filters(g, project)
        if str(f["asset_id"]).lower() == driving.lower()
    ]
    terms = key_terms(g, project, driving)
    rows, distinct = key_repeats(g, driving, terms, where, project.aliases()[driving]) if terms else (0, 0)
    worked_out = any(whole_group(m.get("transform_expr")) for m in _mappings(g, project).values())
    fits = not (keys and (coarser(rows, distinct) or worked_out))
    # customers of two companies with the same number are not one customer: the key misses a part
    gap = None if fits or worked_out or project.branch else keygap.find(g, driving, keys, where)
    if gap:
        drv_keys = [*keys, *gap.missing]
        sources = [{**s, "unique_keys": drv_keys} if s["asset_id"] == driving else s for s in sources]
    ctx = {
        "target": {
            "name": project.entity,
            "grain": project.model.grain,
            "business_key": [c.name for c in project.model.business_keys],
            "business_key_source_columns": keys,
        },
        "driving_source": driving,
        "sources": sources,
        "key_repeats": {"rows": rows, "distinct_keys": distinct},
        "measured_fit": fits,
    }
    sent = {
        "tables": list(project.sources),
        "columns": list(
            dict.fromkeys(
                [f"{driving}.{k}" for k in keys]
                + [f"{s['asset_id']}.{k}" for s in sources for k in (s["unique_keys"] or [])]
            )
        ),
    }
    resp = gateway.complete_json(PURPOSE, render(PURPOSE, ctx, manifest_extra=sent), GrainResponse)
    stats.llm_calls += 1
    ai_lineage.adopt(getattr(gateway, "last_call", None))
    stmt = {s.asset_id.lower(): s.statement for s in resp.sources}
    drv_stmt = stmt.get(driving.lower()) or (
        f"one row per {_names(g, driving, drv_keys)}" if drv_keys else "no unique key found"
    )
    nearly = fits and not drv_keys and bool(keys) and rows > distinct > 0
    if nearly:  # "one row per record" says nothing: the target's key tells the rows apart but for a few
        drv_stmt = f"one row per {_names(g, driving, keys)}"
    table = AssetRef.parse(driving).table
    ev = _counted_lines(table, drv_keys, keys, rows, distinct)
    conf = resp.confidence if fits == resp.fits else min(resp.confidence, 0.5)
    if nearly:
        conf = NEARLY  # counted, but some rows do repeat: a person looks at it
    rv = g.cfg.review
    routing = route_proposal(
        conf,
        [],
        None,
        high_confidence=rv.high_confidence,
        owner_threshold=rv.owner_threshold,
        close_alternative_gap=rv.close_alternative_gap,
        bulk_approve_min_confidence=rv.bulk_approve_min_confidence,
    )
    target_grain = project.model.grain or resp.target_statement
    bid = branch_id(project)
    cur = items.get_current(g.store, "map_branch", bid)
    row = {
        "branch_id": bid,
        "project_id": project.project_id,
        "target_entity": project.entity,
        "source_system": project.branch or AssetRef.parse(driving).schema_,
        "driving_asset": driving,
        "sources_json": items.dumps(project.sources),
        "key_prefix": project.branch.upper() if project.branch else None,
        "grain": drv_stmt,
        "grain_keys_json": items.dumps(drv_keys),
        "status": routing.status.value,
        "confidence": conf,
        "evidence_json": items.dumps(ev),
        "rationale": (
            f"The target is {target_grain}; {table} is {drv_stmt}. "
            + (resp.explanation if not fits else fit_words(table, rows, distinct))
        )
        if not gap
        else gap_words(gap, keys),
        "proposed_by": f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
        "proposed_at": items.now(),
        "assigned_role": routing.assigned_role.value,
        "assigned_to": owner if routing.assigned_role == Role.OWNER else None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    # the key a person agreed to is in use, so the card isn't asked again; it says what is true of it now
    agreed = bool(
        cur
        and cur["status"] in APPROVED
        and fits
        and _same(items.loads(cur["grain_keys_json"], []) or [], keys)
    )
    if cur and agreed and missing_part(cur):
        now = {k: row[k] for k in ("rationale", "evidence_json")}
        items.set_fields(g.store, "map_branch", cur, now, actor="rule:grain", action="recount")
    if (
        cur is None
        or (
            cur["status"] not in APPROVED
            and (
                (cur["grain"], cur["grain_keys_json"]) != (row["grain"], row["grain_keys_json"])
                or bool(missing_part(cur)) != (gap is not None)
            )
        )
        or (cur["status"] in APPROVED and cur["grain_keys_json"] != row["grain_keys_json"] and not agreed)
    ):
        with items.decision_stands(f"rows of {project.name}"):
            items.add_version(
                g.store,
                "map_branch",
                cur,
                row,
                actor=str(row["proposed_by"]),
                actor_type=ActorType.AI,
                action="propose:grain",
            )
    if fits or gap:
        keygap.drop_grouping(g, project, "rule:grain", "Gaia took this draft back: the rows aren't grouped.")
        return None
    return _write_grouping(g, project, driving, keys, terms, (rows, distinct), drv_stmt, target_grain)


def _write_grouping(
    g: Gaia,
    project: Project,
    driving: str,
    keys: list[str],
    terms: Sequence[str | Term],
    counted: tuple[int, int],
    drv_stmt: str,
    target_grain: str,
) -> dict[str, Any] | None:
    """Propose how the rows of the main table are grouped, from the mappings as they are now."""
    rows, distinct = counted
    bid, table = branch_id(project), AssetRef.parse(driving).table
    agg = build_aggregation(g, project, driving, terms)
    left_out = _left_out(g, project, driving, keys)
    aid = aggregation_id(project)
    cur_a = items.get_current(g.store, "map_aggregation", aid)
    arow = {
        "aggregation_id": aid,
        "project_id": project.project_id,
        "target_entity": project.entity,
        "branch_id": bid,
        "source_grain": drv_stmt,
        "target_grain": target_grain,
        "group_by_json": items.dumps(agg["group_by"]),
        "aggregates_json": items.dumps(agg["aggregates"]),
        "status": Status.PROPOSED.value,
        "confidence": 0.7 if not agg["notes"] else 0.5,
        "evidence_json": items.dumps(
            [
                _rolls_up(project, table, rows, distinct),
                *agg["notes"],
                *left_out,
            ]
        ),
        "rationale": _grouped_by(target_grain, table, drv_stmt, keys),
        "proposed_by": "rule:grain",
        "proposed_at": items.now(),
        "assigned_role": Role.ENGINEER.value,
        "assigned_to": None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    if cur_a is None or (
        cur_a["status"] not in APPROVED
        and (
            cur_a["status"] == Status.SUPERSEDED.value  # Gaia took it back, and the rows need it again
            or (cur_a["group_by_json"], cur_a["aggregates_json"])
            != (arow["group_by_json"], arow["aggregates_json"])
        )
    ):
        with items.decision_stands(f"rows of {project.name}"):
            items.add_version(
                g.store,
                "map_aggregation",
                cur_a,
                arow,
                actor="rule:grain",
                actor_type=ActorType.SERVICE,
                action="propose:aggregation",
            )
        return arow
    return cur_a


def recount(g: Gaia, project: Project) -> None:
    """What was counted and said about a key, worked out again after a person changed where the key comes from. Reads
    the data and asks no model. An answer a person gave stays; only its numbers follow."""
    from gaia.services.mapping import keygap
    from gaia.services.mapping.filters import current as current_filters

    branch = items.get_current(g.store, "map_branch", branch_id(project))
    if branch is None or project.model.one_row_per:
        return
    driving, alias = str(branch["driving_asset"]), project.aliases()[str(branch["driving_asset"])]
    keys, terms = target_key_columns(g, project, driving), key_terms(g, project, driving)
    if not terms:
        return
    where = [
        str(f["filter_sql"]).replace(f"{alias}.", "")
        for f in current_filters(g, project)
        if str(f["asset_id"]).lower() == driving.lower()
    ]
    rows, distinct = key_repeats(g, driving, terms, where, alias)
    worked_out = any(whole_group(m.get("transform_expr")) for m in _mappings(g, project).values())
    fits = not (coarser(rows, distinct) or worked_out)
    gap = None if fits or worked_out or project.branch else keygap.find(g, driving, keys, where)
    unique = [*keys, *gap.missing] if gap else unique_keys(g, driving)
    said = [str(k) for k in items.loads(branch["grain_keys_json"], []) or []]
    stmt = str(branch["grain"])
    if [k.lower() for k in said] != [k.lower() for k in unique]:
        stmt = f"one row per {_names(g, driving, unique)}" if unique else "no unique key found"
    if fits and not unique and keys and rows > distinct > 0:
        stmt = f"one row per {_names(g, driving, keys)}"
    table = AssetRef.parse(driving).table
    target_grain = project.model.grain or "one row per " + " and ".join(
        c.name.replace("_", " ") for c in project.model.business_keys
    )
    why = (
        gap_words(gap, keys)
        if gap
        else f"The target is {target_grain}; {table} is {stmt}. "
        + (
            fit_words(table, rows, distinct)
            if fits
            else f"Each target row gathers about {rows / max(distinct, 1):.1f} source rows, so they are grouped."
        )
    )
    new = {
        "grain": stmt,
        "grain_keys_json": items.dumps(unique),
        "rationale": why,
        "evidence_json": items.dumps(_counted_lines(table, unique, keys, rows, distinct)),
    }
    if (
        branch["status"] in APPROVED
    ):  # what was agreed changes only with an answer; the next proposal asks again
        new = (
            {k: new[k] for k in ("rationale", "evidence_json")} if stmt == branch["grain"] and not gap else {}
        )
    items.set_fields(g.store, "map_branch", branch, new, actor="rule:grain", action="recount")
    aid = aggregation_id(project)
    cur = items.get_current(g.store, "map_aggregation", aid)
    live = cur is not None and cur["status"] in LIVE
    if fits or gap:
        # a grouping somebody wrote or approved is theirs, unless the key it goes by is still missing a part
        if live and cur is not None and cur["status"] not in APPROVED and _by_gaia(cur):
            keygap.drop_grouping(
                g, project, "rule:grain", "The key was changed, and each row has its own now."
            )
            return
        if not live:
            return
    if not live or cur is None or (cur["status"] not in APPROVED and _by_gaia(cur)):
        _write_grouping(g, project, driving, keys, terms, (rows, distinct), stmt, target_grain)
        cur = items.get_current(g.store, "map_aggregation", aid)
    if cur is not None and cur["status"] in LIVE:
        old = [str(x) for x in items.loads(cur["evidence_json"], []) or []]
        lines = [_rolls_up(project, table, rows, distinct), *(x for x in old if " roll up to " not in x)]
        words = _grouped_by(target_grain, table, stmt, keys)
        said_now = {"evidence_json": items.dumps(lines), "rationale": words}
        items.set_fields(g.store, "map_aggregation", cur, said_now, actor="rule:grain", action="recount")


def _same(a: Sequence[str], b: Sequence[str]) -> bool:
    return {str(x).lower() for x in a} == {str(x).lower() for x in b}


def _by_gaia(row: dict[str, Any]) -> bool:
    return not str(row.get("proposed_by") or "").startswith("user:")


def _counted_lines(table: str, unique: list[str], keys: list[str], rows: int, distinct: int) -> list[str]:
    return [
        f"{table} is unique on " + (" + ".join(unique) if unique else "no set of columns Gaia tried"),
        f"{rows:,} {table} rows for {distinct:,} target keys ({' + '.join(keys)})"
        if keys
        else "the target's business key isn't mapped yet",
    ]


NEARLY = 0.7


def fit_words(table: str, rows: int, distinct: int) -> str:
    n = rows - distinct
    if n <= 0 or not distinct:
        return "They fit."
    return (
        f"They fit, except that {n:,} of {rows:,} rows of {table} repeat{'s' if n == 1 else ''} the key of another "
        "row. The new table keeps one row for each key. You see the others before you build it."
    )


def _rolls_up(project: Project, table: str, rows: int, distinct: int) -> str:
    return (
        f"{rows:,} {table} rows roll up to {distinct:,} {project.entity} rows "
        f"({rows / max(distinct, 1):.1f} per key)"
    )


def _grouped_by(target_grain: str, table: str, stmt: str, keys: list[str]) -> str:
    return f"The target is {target_grain} but {table} is {stmt}: group the rows by {' + '.join(keys)}."


def gap_words(gap: Any, keys: list[str]) -> str:
    return (
        f"{gap.words()} Grouping by {' and '.join(keys)} would mix rows that have nothing to do with each other, so "
        f"Gaia recommends adding {' and '.join(gap.missing)} to what identifies a row."
    )


def approved_aggregation(g: Gaia, project: Project) -> dict[str, Any] | None:
    row = items.get_current(g.store, "map_aggregation", aggregation_id(project))
    return row if row and row["status"] in APPROVED else None


def grouping_sql(store: StateStore, mapping: Mapping[str, Any]) -> str:
    """The SQL that grouping the rows fills a column with whose mapping found nothing, or "". Approving such a
    mapping saves this SQL, so the column can't be lost."""
    if mapping.get("transform_type") != "unmapped" or mapping.get("status") not in items.WAITING:
        return ""
    if not store.table_exists("gaia_map_aggregations"):
        return ""
    # ``aggregation_id``, from the mapping's row alone
    aid = f"{mapping.get('branch_id') or str(mapping.get('project_id')) + ':main'}:aggregate"
    agg = items.get_current(store, "map_aggregation", aid)
    if agg is None or agg["status"] not in (*items.WAITING, *APPROVED):
        return ""
    column = str(mapping.get("target_column") or "").lower()
    return next(
        (
            str(a["expr"])
            for a in items.loads(agg["aggregates_json"], []) or []
            if str(a["target_column"]).lower() == column
        ),
        "",
    )


def rolled_up(g: Gaia, project: Project, agg: dict[str, Any] | None = None) -> dict[str, str]:
    """Target column (lower case) -> how the approved roll-up works it out. The roll-up holds a copy of each
    mapping's SQL, so what a person decided about a mapping afterwards counts: their new SQL takes the place of
    the copy, and a column whose mapping they rejected isn't in the roll-up any more (D-222)."""
    agg = agg or approved_aggregation(g, project)
    if agg is None:
        return {}
    branch = project.item_prefix if project.branch else None
    history: dict[str, list[dict[str, Any]]] = {}
    for m in g.store.select("gaia_mappings", {"project_id": project.project_id}):
        if m.get("branch_id") == branch:
            history.setdefault(str(m["target_column"]).lower(), []).append(m)
    out = {}
    for a in items.loads(agg["aggregates_json"], []) or []:
        name, expr = str(a["target_column"]).lower(), str(a["expr"])
        versions = history.get(name, [])
        now = next((m for m in versions if m["is_current"]), None)
        if now is not None and _after(now, agg):
            nothing = now["transform_type"] == "unmapped"
            # rejecting a draft that says "nothing fills it" isn't a word against what the roll-up counts
            if (
                nothing
                if now["status"] in APPROVED
                else now["status"] == Status.REJECTED.value and not nothing
            ):
                continue
            new = str(now.get("transform_expr") or "")
            if now["status"] in APPROVED and new:
                for old in {str(m.get("transform_expr") or "") for m in versions} - {new, ""}:
                    if (put := _in_place_of(old, new, expr)) is not None:
                        expr = put
                        break
        out[name] = expr
    return out


def _after(mapping: dict[str, Any], agg: dict[str, Any]) -> bool:
    return str(mapping.get("reviewed_at") or "") > str(agg.get("reviewed_at") or "")


def _in_place_of(old: str, new: str, expr: str) -> str | None:
    """``expr`` with the copy of ``old`` in it replaced by ``new``; None when it holds no such copy."""
    if expr == old:
        return new
    m = re.fullmatch(r"(\w+\((?:DISTINCT )?)(.*)\)", expr, re.S)
    if m is None or m[2] != old:
        return None
    return new if whole_group(new) else f"{m[1]}{new})"


def rolled_up_refs(g: Gaia, project: Project, column: str) -> list[str]:
    """The sources whose values a target column can show through its approved roll-up."""
    from gaia.services.mapping.reads import only_counts, read_refs

    expr = rolled_up(g, project).get(column.lower())
    return [] if only_counts(expr) else read_refs(expr, project)
