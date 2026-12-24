"""Grain (spec 10.8 #2) and aggregation (#7): what one row of each source and of the target means, measured
from the data; a target coarser than its driving source gets a proposed aggregation."""

from __future__ import annotations

import itertools
import re
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import GrainResponse
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.keys import KEY_NAME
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
    g: Gaia, asset_id: str, columns: list[str], where: list[str] | None = None
) -> tuple[int, int]:
    """(rows, distinct values of ``columns``) in the table, after ``where`` (unqualified conditions)."""
    t = g.engine.table_name(AssetRef.parse(asset_id))
    w = " AND ".join(
        ["(" + " OR ".join(f"{_q(c)} IS NOT NULL" for c in columns) + ")"] + [f"({x})" for x in where or []]
    )
    key = "concat_ws('|', " + ", ".join(f"COALESCE(CAST({_q(c)} AS STRING), '<null>')" for c in columns) + ")"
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


def _dependent(g: Gaia, asset_id: str, keys: list[str], col: str) -> bool:
    t = g.engine.table_name(AssetRef.parse(asset_id))
    k = ", ".join(_q(c) for c in keys)
    row = g.engine.sql(
        f"SELECT MAX(n) AS m FROM (SELECT COUNT(DISTINCT {_q(col)}) AS n FROM {t} GROUP BY {k}) x"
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
    g: Gaia, project: Project, driving: str, keys: list[str], joins: list[dict[str, Any]]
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
                left == driving.lower() and all(_dependent(g, driving, keys, c) for c in cols)
            ):
                fixed.add(right)
    return fixed


def build_aggregation(g: Gaia, project: Project, driving: str, keys: list[str]) -> dict[str, Any]:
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
    group_by = [colref(alias, k) for k in keys]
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
        if all(a.lower() in fixed or (a == driving and _dependent(g, driving, keys, col)) for a, col in refs):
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
    rows, distinct = key_repeats(g, driving, keys, where) if keys else (0, 0)
    worked_out = any(whole_group(m.get("transform_expr")) for m in _mappings(g, project).values())
    fits = not (keys and (coarser(rows, distinct) or worked_out))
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
    table = AssetRef.parse(driving).table
    ev = [
        f"{table} is unique on " + (" + ".join(drv_keys) if drv_keys else "no column set GAIA tried"),
        *(
            [f"{rows:,} {table} rows for {distinct:,} target keys ({' + '.join(keys)})"]
            if keys
            else ["the target's business key isn't mapped yet"]
        ),
    ]
    conf = resp.confidence if fits == resp.fits else min(resp.confidence, 0.5)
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
        "source_system": AssetRef.parse(driving).schema_,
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
            + (resp.explanation if not fits else "They fit.")
        ),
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
    if (
        cur is None
        or (
            cur["status"] not in APPROVED
            and (cur["grain"], cur["grain_keys_json"]) != (row["grain"], row["grain_keys_json"])
        )
        or (cur["status"] in APPROVED and cur["grain_keys_json"] != row["grain_keys_json"])
    ):
        items.add_version(
            g.store,
            "map_branch",
            cur,
            row,
            actor=str(row["proposed_by"]),
            actor_type=ActorType.AI,
            action="propose:grain",
        )
    if fits:
        return None
    agg = build_aggregation(g, project, driving, keys)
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
                f"{rows:,} {table} rows roll up to {distinct:,} {project.entity} rows "
                f"({rows / max(distinct, 1):.1f} per key)",
                *agg["notes"],
                *left_out,
            ]
        ),
        "rationale": f"The target is {target_grain} but {table} is {drv_stmt}: group the rows by "
        + " + ".join(keys)
        + ".",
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
        and (cur_a["group_by_json"], cur_a["aggregates_json"])
        != (arow["group_by_json"], arow["aggregates_json"])
    ):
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


def approved_aggregation(g: Gaia, project: Project) -> dict[str, Any] | None:
    row = items.get_current(g.store, "map_aggregation", aggregation_id(project))
    return row if row and row["status"] in APPROVED else None
