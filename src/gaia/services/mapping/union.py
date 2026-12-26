"""Combining systems (spec 10.8 #5) and precedence (#6): one branch per source system, keys made
collision-free, stacked with ``_source_system``; when systems disagree, an owner-approved rule per column
decides which value wins."""

from __future__ import annotations

import re
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.nested import inside_a_column, parts_of, ref_of
from gaia.llm.gateway import Gateway
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import SchemaCache
from gaia.services.mapping import matched
from gaia.services.mapping.grain import unique_keys
from gaia.services.mapping.joins import colref, current_joins
from gaia.services.mapping.project import Project
from gaia.services.masking import Sensitivity, mask_value
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import _lit, _q, profile_from_rows
from gaia.services.sqlsafe import text_literal

APPROVED = {Status.APPROVED.value, Status.PUBLISHED.value}
LIVE = APPROVED | {Status.PROPOSED.value, Status.NEEDS_OWNER.value}
MIN_KEY_SCORE = 0.5
JOIN_MATCH = 0.5
XWALK_MATCH = 0.95
XWALK_NAME = re.compile(r"LEGACY|OLD|XREF|ORIG|SRC|ALT|PREV|EXT", re.I)


def systems_of(project: Project) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for a in project.sources:
        out.setdefault(AssetRef.parse(a).schema_.lower(), []).append(a)
    return out


def _key_like(g: Gaia, asset_id: str, column: str) -> bool:
    if column in unique_keys(g, asset_id):
        return True
    prof = profile_from_rows(
        AssetRef.parse(asset_id), g.store.select("gaia_profiles", {"asset_id": asset_id})
    )
    c = prof.column(column) if prof else None
    return bool(c and c.row_count and c.distinct_count >= 0.9 * c.row_count)


def union_systems(g: Gaia, project: Project, cands: dict[str, list[Any]]) -> dict[str, list[str]]:
    """Systems that each hold the whole entity: a good, key-like candidate for every business key column.
    Two or more of them make the project a union."""
    if by_match := matched.branches(g, project):
        return by_match
    groups = systems_of(project)
    keys = project.model.business_keys
    if len(groups) < 2 or not keys:
        return {}
    ok: dict[str, list[str]] = {}
    for sys, srcs in groups.items():
        inside = {s.lower() for s in srcs}
        good = True
        for k in keys:
            best = next((c for c in cands.get(k.name, []) if c.source.asset_id.lower() in inside), None)
            if (
                best is None
                or best.score < MIN_KEY_SCORE
                or not _key_like(g, best.source.asset_id, best.source.column)
            ):
                good = False
                break
        if good:
            ok[sys] = srcs
    if len(ok) < 2 or _joinable(g, project, ok):
        return {}
    return ok


def _joinable(g: Gaia, project: Project, systems: dict[str, list[str]]) -> bool:
    """Systems that join on a key most rows match (a CRM member carrying its ERP customer number) are one
    branch with a join, not a union."""
    from gaia.services.mapping.joins import _flip, candidate_edges, measure_edge

    sys_of = {a.lower(): s for s, srcs in systems.items() for a in srcs}
    for e in candidate_edges(g, project):
        a, b = sys_of.get(e.left_asset.lower()), sys_of.get(e.right_asset.lower())
        if not a or not b or a == b:
            continue
        for o in (e, _flip(e)):
            measure_edge(g, o, composite=False, fixes=False)
            if (o.match_rate or 0) >= JOIN_MATCH:
                return True
    return False


def union_branches(g: Gaia, project: Project) -> list[Project]:
    """The project's union branches, in the order they were proposed (first = system of record)."""
    rows = [
        r
        for r in g.store.select("gaia_map_branches", {"project_id": project.project_id, "is_current": True})
        if r["status"] in LIVE and str(r["branch_id"]) != f"{project.project_id}:main"
    ]
    rows.sort(key=lambda r: str(r["proposed_at"]))
    order = list(systems_of(project))
    rows.sort(key=lambda r: order.index(str(r["source_system"])) if str(r["source_system"]) in order else 99)
    return [project.for_branch(str(r["source_system"]), items.loads(r["sources_json"], [])) for r in rows]


# -- keys ------------------------------------------------------------------------------------------------


def crosswalk_column(
    g: Gaia, asset_id: str, primary_asset: str, primary_col: str
) -> tuple[str, int, int] | None:
    """A column of ``asset_id`` whose values are keys of the primary system (LEGACY_CUST_NO):
    (column, rows with a value, rows whose value is a primary key)."""
    t, p = (g.engine.table_name(AssetRef.parse(a)) for a in (asset_id, primary_asset))
    best = None
    for col, typ in (SchemaCache(g).columns(asset_id) or {}).items():
        if not str(typ).lower().startswith("string") or not XWALK_NAME.search(col):
            continue
        row = g.engine.sql(
            f"SELECT COUNT(a.{_q(col)}) AS n, SUM(CASE WHEN k.k IS NOT NULL THEN 1 ELSE 0 END) AS m FROM {t} a "
            f"LEFT JOIN (SELECT DISTINCT CAST({_q(primary_col)} AS STRING) AS k FROM {p}) k ON a.{_q(col)} = k.k"
        )[0]
        n, m = int(row["n"] or 0), int(row["m"] or 0)
        if n >= 10 and m >= XWALK_MATCH * n and (best is None or m > best[2]):
            best = (col, n, m)
    return best


def _natural(g: Gaia, sub: Project, driving: str, mapped: list[str]) -> list[str]:
    uk = unique_keys(g, driving)
    if mapped and mapped[0] in uk:
        return uk
    return mapped[:1] or uk


def _key_sql(alias: str, cols: list[str]) -> str:
    """A source's own key as one string. With several columns it is empty as soon as one part is: concat_ws
    skipped an empty part, so rows without a customer number all got their company code as the key and were
    loaded as one customer (D-199)."""
    if len(cols) == 1:
        return f"CAST({colref(alias, cols[0])} AS STRING)"
    return "concat(" + ", '-', ".join(f"CAST({colref(alias, c)} AS STRING)" for c in cols) + ")"


def rewrite_keys(g: Gaia, project: Project, branches: list[tuple[Project, str]]) -> None:
    """Make each branch's business key collision-free (``key_collision``): prefix it with the system code,
    or map it through a crosswalk column onto the first system's keys, or leave it as is."""
    keys = project.model.business_keys
    if len(keys) != 1:
        return
    k = keys[0]
    strategy = project.model.key_collision
    if all(matched.branch_list(g, sub) for sub, _ in branches):
        for sub, drv in branches:
            _match_key(g, sub, drv, k.name)
        return
    natural: list[tuple[Project, str, list[str]]] = []
    for sub, drv in branches:
        m = items.get_current(g.store, "mapping", f"{sub.item_prefix}:{k.name.lower()}")
        refs = [str(r) for r in items.loads(m["source_refs_json"], [])] if m else []
        refs = [] if any(map(inside_a_column, refs)) else [parts_of(r)[-1] for r in refs]
        natural.append((sub, drv, _natural(g, sub, drv, refs)))
    p_sub, p_drv, p_cols = natural[0]
    for i, (sub, drv, cols) in enumerate(natural):
        if not cols:
            continue
        alias = sub.aliases()[drv]
        nat = _key_sql(alias, cols)
        prefixed = f"concat({text_literal(str(sub.branch).upper() + ':')}, {nat})"
        refs = [ref_of(*drv.split("."), c) for c in cols]
        ev = [f"{AssetRef.parse(drv).table} is unique on {' + '.join(cols)}"]
        if strategy == "none":
            expr = nat
            ev.append("key collision: none (keys are shared across systems as they are)")
        elif strategy == "prefix" or i == 0:
            expr = nat if (strategy == "crosswalk" and i == 0) else prefixed
            ev.append(
                f"{sub.branch} is the system of record: its keys are the target keys"
                if expr == nat
                else f"key collision: prefixed with {str(sub.branch).upper()}: so keys from different systems can't clash"
            )
        else:
            xw = crosswalk_column(g, drv, p_drv, p_cols[0]) if len(p_cols) == 1 else None
            if xw:
                expr = f"COALESCE({colref(alias, xw[0])}, {prefixed})"
                refs.append(f"{drv}.{xw[0]}")
                ev.append(
                    f"crosswalk: {xw[2]:,} of {xw[1]:,} {xw[0]} values are {AssetRef.parse(p_drv).table} "
                    f"{p_cols[0]} keys, so those rows merge with {p_sub.branch}; the rest are prefixed"
                )
            else:
                expr = prefixed
                ev.append("no crosswalk column found; keys are prefixed with the system code")
        mid = f"{sub.item_prefix}:{k.name.lower()}"
        cur = items.get_current(g.store, "mapping", mid)
        if cur is not None and cur["transform_expr"] == expr and cur["status"] != Status.REJECTED.value:
            continue
        if cur is not None and cur["status"] in APPROVED and cur["proposed_by"] == "rule:union":
            continue
        _write_key(
            g,
            sub,
            k.name,
            cur,
            refs,
            expr,
            ev,
            f"Business key for the {sub.branch} branch of a union ({strategy}).",
        )


def _match_key(g: Gaia, sub: Project, driving: str, column: str) -> None:
    """A branch of matched records gets its key from the match table, whatever the model drafted (D-232)."""
    m = matched.matched(g, sub)
    if m is None:
        return
    table = AssetRef.parse(m.table).table
    cur = items.get_current(g.store, "mapping", f"{sub.item_prefix}:{column.lower()}")
    expr = colref(sub.aliases()[m.table], matched.MATCH_ID)
    # the list first: its rows are what the branch starts from
    refs = [*(ref_of(*driving.split("."), c) for c in m.lists[driving].key), f"{m.table}.{matched.MATCH_ID}"]
    if cur is not None and (
        cur["status"] in APPROVED
        or (cur["transform_expr"], items.loads(cur["source_refs_json"], [])) == (expr, refs)
    ):
        return
    ev = [
        f"{table} gives every {AssetRef.parse(driving).table} record a match ID",
        "Gaia wrote that table from the approved matching rules",
    ]
    _write_key(g, sub, column, cur, refs, expr, ev, "Records with the same match ID become one row.")


def _write_key(
    g: Gaia, sub: Project, column: str, cur: Any, refs: list[str], expr: str, ev: list[str], why: str
) -> None:
    row = {
        **(cur or {}),
        "mapping_id": f"{sub.item_prefix}:{column.lower()}",
        "branch_id": sub.item_prefix,
        "project_id": sub.project_id,
        "target_entity": sub.entity,
        "target_column": column,
        "source_refs_json": items.dumps(refs),
        "transform_type": "derive",
        "transform_expr": expr,
        "question_for_owner": None,
        "status": Status.PROPOSED.value,
        "confidence": 0.8,
        "evidence_json": items.dumps(ev),
        "rationale": why,
        "proposed_by": "rule:union",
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
    with items.decision_stands(f"mapping {row['mapping_id']}"):
        items.add_version(
            g.store,
            "mapping",
            cur,
            row,
            actor="rule:union",
            actor_type=ActorType.SERVICE,
            action="propose:union-key",
        )


# -- precedence ------------------------------------------------------------------------------------------


def _union_sql(g: Gaia, project: Project, branches: list[Project], statuses: set[str]) -> str | None:
    """Each branch's key and column values stacked, with live (or approved) mappings and joins: for
    measuring conflicts before anything is approved."""
    from gaia.services import business_rules
    from gaia.services.mapping import refdata
    from gaia.services.mapping.codegen import expand_rules
    from gaia.services.mapping.listrows import source_columns
    from gaia.services.mapping.sqlbuild import (
        ExprError,
        asset_by_alias,
        counted_assets,
        from_clause,
        join_path,
        qualify_expr,
        with_counts,
    )

    parts = []
    k = project.model.business_keys[0].name
    for sub in branches:
        alias_asset = asset_by_alias(sub)
        counted: set[str] = set()
        by_alias = source_columns(g, sub)
        maps = {
            str(m["target_column"]).lower(): m
            for m in g.store.select("gaia_mappings", {"branch_id": sub.item_prefix, "is_current": True})
            if m["status"] in statuses and m["transform_expr"]
        }
        km = maps.get(k.lower())
        if km is None:
            return None
        used: set[str] = set()
        sel = []
        for c in project.model.columns:
            m = maps.get(c.name.lower())
            expr = "NULL"
            if m is not None:
                try:  # RULE and CODE_MAP references are replaced first, as in the generated code
                    x = expand_rules(g, sub, str(m["transform_expr"]), "mapping", str(m["mapping_id"]))
                    x = refdata.expand(g.store, x, live=statuses == LIVE, system=sub.branch)
                    q, al = qualify_expr(x, by_alias)
                    expr, used = f"CAST({q} AS STRING)", used | {alias_asset[a] for a in al}
                    counted |= counted_assets(sub, al)
                except (ExprError, business_rules.RuleNotUsable, refdata.RefNotUsable):
                    pass
            sel.append(f"{expr} AS {_q(c.name)}")
        drv = items.get_current(g.store, "map_branch", sub.item_prefix)
        driving = str(drv["driving_asset"]) if drv else sub.sources[0]
        joins = [j for j in current_joins(g, sub) if j["status"] in statuses and not j.get("fan_out")]
        try:
            path = with_counts(join_path(joins, driving, used - {driving}), counted)
            frm = from_clause(g, sub, driving, path)
        except (ExprError, StopIteration):
            return None
        parts.append(f"SELECT {text_literal(sub.branch)} AS _sys, {', '.join(sel)} {frm}")
    return " UNION ALL ".join(parts)


def propose_precedence(
    g: Gaia, project: Project, branches: list[Project], owner: str
) -> list[dict[str, Any]]:
    """For each target column where systems disagree on shared keys, a precedence rule for the owner."""
    u = _union_sql(g, project, branches, LIVE)
    if u is None:
        return []
    k = _q(project.model.business_keys[0].name)
    order = [str(b.branch) for b in branches]
    sens = Sensitivity(g)
    key_v = sens.target(project, project.model.business_keys[0].name).sensitive
    privacy = g.cfg.privacy

    def _mask(v: Any, sensitive: bool) -> str:
        return str(mask_value(str(v), sensitive_column=sensitive, privacy=privacy))

    out = []
    for c in project.model.columns:
        if c.business_key:
            continue
        col = _q(c.name)
        col_v = sens.target(project, c.name).sensitive
        row = g.engine.sql(
            f"SELECT COUNT(*) AS shared, SUM(CASE WHEN nv > 1 THEN 1 ELSE 0 END) AS conflicts, "
            f"SUM(CASE WHEN nv > 1 AND nt < 2 THEN 1 ELSE 0 END) AS spelled, "
            f"SUM(CASE WHEN nn > 0 AND nn < ns THEN 1 ELSE 0 END) AS gaps FROM ("
            f"SELECT {k}, COUNT(DISTINCT _sys) AS ns, COUNT(DISTINCT {col}) AS nv, "
            f"COUNT(DISTINCT REPLACE(LOWER(CAST({col} AS STRING)), ' ', '')) AS nt, "
            f"COUNT(DISTINCT CASE WHEN {col} IS NOT NULL THEN _sys END) AS nn FROM ({u}) u "
            f"WHERE {k} IS NOT NULL GROUP BY {k} HAVING COUNT(DISTINCT _sys) > 1) x"
        )[0]
        shared, conflicts, gaps, spelled = (
            int(row[x] or 0) for x in ("shared", "conflicts", "gaps", "spelled")
        )
        if not shared or not (conflicts or gaps):
            continue
        filled = {
            r["_sys"]: int(r["n"] or 0)
            for r in g.engine.sql(f"SELECT _sys, COUNT({col}) AS n FROM ({u}) u GROUP BY _sys")
        }
        if sum(n > 0 for n in filled.values()) < 2:
            continue  # only one system keeps it, so there is nothing to choose (D-233)
        if gaps > conflicts:
            strategy = "most_complete"
            sys_order = sorted(order, key=lambda s: -filled.get(s, 0))
            why = f"{gaps:,} shared keys have {c.name} in only some systems; take the first value that is filled"
        else:
            strategy = "system_of_record"
            sys_order = order
            why = f"{order[0]} is listed first, so it is the system of record; the others fill its gaps"
        # Examples are customer values: masked with the key's and the column's verdicts (D-119).
        keys = g.engine.sql(
            f"SELECT {k} AS k FROM ({u}) u WHERE {k} IS NOT NULL GROUP BY {k} "
            f"HAVING COUNT(DISTINCT _sys) > 1 AND COUNT(DISTINCT {col}) > 1 ORDER BY {k} LIMIT 2"
        )
        ex = []
        for kr in keys:
            pairs = g.engine.sql(
                f"SELECT _sys, CAST({col} AS STRING) AS v FROM ({u}) u WHERE CAST({k} AS STRING) = "
                f"{_lit(str(kr['k']))} ORDER BY _sys"
            )
            shown = " | ".join(
                f"{p['_sys']}: {'(empty)' if p['v'] is None else _mask(p['v'], col_v)}" for p in pairs
            )
            # a hidden value as a row of letters and nines says nothing
            if all(p["v"] is None or _mask(p["v"], col_v) == str(p["v"]) for p in pairs):
                k_v = _mask(kr["k"], key_v)
                ex.append(f"for example {k_v}: {shown}" if k_v == str(kr["k"]) else f"for example {shown}")
        pid = f"{project.project_id}:{c.name.lower()}"
        cur = items.get_current(g.store, "map_precedence", pid)
        new = {
            "precedence_id": pid,
            "project_id": project.project_id,
            "target_entity": project.entity,
            "target_column": c.name,
            "strategy": strategy,
            "system_order_json": items.dumps(sys_order),
            "recency_column": None,
            "rule_id": None,
            "conflicts": conflicts,
            "keys_compared": shared,
            "status": Status.NEEDS_OWNER.value,
            "confidence": 0.7,
            "evidence_json": items.dumps(
                [
                    f"{conflicts:,} of {shared:,} keys found in several systems have different {c.name} values"
                    if conflicts
                    else f"{shared:,} keys are found in several systems",
                    *([f"{spelled:,} of them differ only in capitals or spaces"] if spelled else []),
                    *ex,
                    *(f"{n:,} rows of {s} have a {c.name}" for s, n in filled.items()),
                ]
            ),
            "rationale": why + ".",
            "proposed_by": "rule:precedence",
            "proposed_at": items.now(),
            "assigned_role": Role.OWNER.value,
            "assigned_to": owner,
            "reviewer": None,
            "reviewed_at": None,
            "review_note": None,
            "published_at": None,
            "published_hash": None,
            "publish_error": None,
        }
        if cur is not None and (
            cur["status"] in APPROVED
            or (
                cur["status"] != Status.REJECTED.value
                and (cur["strategy"], cur["system_order_json"]) == (new["strategy"], new["system_order_json"])
            )
        ):
            out.append(cur)
            continue
        with items.decision_stands(f"order of systems for {project.name}"):
            items.add_version(
                g.store,
                "map_precedence",
                cur,
                new,
                actor="rule:precedence",
                actor_type=ActorType.SERVICE,
                action="propose:precedence",
            )
        out.append(new)
    return out


def _filled_elsewhere(g: Gaia, project: Project, branches: list[Project]) -> None:
    """Nobody is asked where one system keeps a column that another one fills (D-233). A person may still map it."""
    needed = {c.name.lower() for c in project.model.columns if c.business_key or c.required}
    rows = [
        m
        for b in branches
        for m in g.store.select("gaia_mappings", {"branch_id": b.item_prefix, "is_current": True})
    ]
    by = {b.item_prefix: str(b.branch) for b in branches}
    fills: dict[str, list[str]] = {}
    for m in rows:
        if m["status"] in LIVE and m["transform_expr"]:
            fills.setdefault(str(m["target_column"]).lower(), []).append(by[str(m["branch_id"])])
    for m in rows:
        col = str(m["target_column"]).lower()
        if (
            m["status"] in items.WAITING
            and m["transform_type"] == "unmapped"
            and col in fills
            and col not in needed
        ):
            items.set_status(
                g.store,
                "mapping",
                m,
                Status.SUPERSEDED,
                actor="rule:union",
                actor_type=ActorType.SERVICE,
                extra={
                    "review_note": f"Not in {by[str(m['branch_id'])]}. {' and '.join(fills[col])} fills it."
                },
                check=False,
            )


def propose_union(
    g: Gaia, gateway: Gateway, project: Project, systems: dict[str, list[str]], stats: Any, run_id: str | None
) -> None:
    from gaia.services.mapping.propose import propose_branch, shape_rows

    branches: list[tuple[Project, str]] = []
    for sys, srcs in systems.items():
        sub = project.for_branch(sys, srcs)
        drv = propose_branch(g, gateway, sub, stats, shape=False)
        if drv is None:
            return
        branches.append((sub, drv))
    rewrite_keys(g, project, branches)
    _filled_elsewhere(g, project, [b for b, _ in branches])
    for sub, drv in branches:
        shape_rows(g, gateway, sub, drv, reviewer_for(g, drv), stats)
    stats.precedence_proposed += len(
        propose_precedence(g, project, [b for b, _ in branches], reviewer_for(g, branches[0][1]))
    )


# -- code ------------------------------------------------------------------------------------------------


def _order_sql(systems: list[str]) -> str:
    return (
        "CASE _source_system "
        + " ".join(f"WHEN {text_literal(s)} THEN {i}" for i, s in enumerate(systems))
        + " ELSE 99 END"
    )


def _unkeyed(project: Project, keys: list[str], cols: str, order: str) -> tuple[str, str]:
    """Where rows without a business key go when a pipeline keeps them in (D-199): the filter that keeps them
    out of the merge by key, and the SELECTs that carry them past it.

    Rows that share a key are one customer, so each column may come from another system. Rows without a key
    share nothing: merged, they came out as one row with one customer's name and another's email. Those a
    check takes out (``no_key``) now reach it one by one, as they arrived. Of those that stay in the load, one
    whole row is kept for each key, as in a target with one source."""
    if not project.keep_null_keys:  # reviewed mapping code: the branches have left these rows out already
        return "", ""
    taken = [cond for _, cond in project.no_key]
    missing = list(dict.fromkeys([f"{k} IS NULL" for k in keys] + taken))
    out = ""
    if taken:
        out += f"\nUNION ALL\nSELECT {cols} FROM u\nWHERE {' OR '.join(taken)}"
    checked = {k.lower() for k, _ in project.no_key}
    if any(c.name.lower() not in checked for c in project.model.business_keys):
        rest = f"({' OR '.join(missing)})" + (f" AND NOT ({' OR '.join(taken)})" if taken else "")
        out += (
            f"\nUNION ALL\nSELECT {cols} FROM (\n  SELECT u.*, ROW_NUMBER() OVER (PARTITION BY {', '.join(keys)} "
            f"ORDER BY {order}) AS _gaia_rn\n  FROM u\n  WHERE {rest}\n) n WHERE _gaia_rn = 1"
        )
    return f"\n  WHERE NOT ({' OR '.join(missing)})", out


def build_union_plan(
    g: Gaia,
    project: Project,
    branches: list[Project],
    overrides: dict[str, dict[str, Any]] | None = None,
) -> Any:
    """Every branch's SELECT stacked, then one row per key: each column from the system its precedence
    rule picks (first filled value in system order, or the most recent)."""
    from gaia.services.mapping.codegen import Plan, branch_plan

    plans = []
    problems: list[str] = []
    for b in branches:
        p = branch_plan(g, b, overrides)
        if isinstance(p, list):
            problems += [f"{b.branch}: {x}" for x in p]
        else:
            plans.append(p)
    rules = {
        str(r["target_column"]).lower(): r
        for r in g.store.select("gaia_map_precedence", {"project_id": project.project_id, "is_current": True})
        if r["status"] != Status.REJECTED.value
    }
    waiting = [r for r in rules.values() if r["status"] not in APPROVED]
    problems += [
        f"precedence for {r['target_column']}: strategy must be system_of_record, most_recent or most_complete"
        for r in rules.values()
        if r["strategy"] not in ("system_of_record", "most_recent", "most_complete")
    ]
    problems += [
        f"precedence: {r['target_column']} differs between systems for {int(r['conflicts'] or 0):,} keys; "
        "the business owner approves which system wins"
        for r in waiting
    ]
    if problems:
        return problems
    model = project.model
    systems = [str(b.branch) for b in branches]
    keys = [_q(c.name) for c in model.business_keys]
    part = ", ".join(keys)
    default = _order_sql(systems)
    # One system can hold a key twice. Its newer row comes first, and rows that tie there are told apart by
    # every column they hold, so the same value wins on every run and a row's values stay together.
    tie = "".join(f", {_q(c.name)}" for c in model.columns if not c.business_key)
    sel: list[tuple[str, str]] = [(k, "") for k in keys]
    for c in model.columns:
        if c.business_key:
            continue
        r = rules.get(c.name.lower())
        order = f"{default}, _gaia_ts DESC NULLS LAST"
        if r is not None:
            order = (
                f"_gaia_ts DESC NULLS LAST, {default}"
                if r["strategy"] == "most_recent"
                else f"{_order_sql(items.loads(r['system_order_json'], systems))}, _gaia_ts DESC NULLS LAST"
            )
        sel.append(
            (
                f"first_value({_q(c.name)}, true) OVER (PARTITION BY {part} ORDER BY {order}{tie} "
                f"ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS {_q(c.name)}",
                str(r["strategy"]).replace("_", " ") if r is not None else "",
            )
        )
    sel.append(
        (
            f"array_join(array_sort(collect_set(_source_system) OVER (PARTITION BY {part})), ',') AS _source_system",
            "",
        )
    )
    sel.append(
        (
            # every row of a key holds the same values by now, so which one is kept makes no difference
            f"ROW_NUMBER() OVER (PARTITION BY {part} ORDER BY {default}, _gaia_ts DESC NULLS LAST) AS _gaia_rn",
            "",
        )
    )
    body = "\n".join(
        f"    {x}{',' if i < len(sel) - 1 else ''}" + (f"  -- {note}" if note else "")
        for i, (x, note) in enumerate(sel)
    )

    def stacked(sqls: list[str]) -> str:
        return "\n  UNION ALL\n".join(f"  SELECT * FROM (\n{s}\n  ) b{i}" for i, s in enumerate(sqls))

    cols = ", ".join([_q(c.name) for c in model.columns] + ["_source_system"])
    keyed, unkeyed = _unkeyed(project, keys, cols, f"{default}, _gaia_ts DESC NULLS LAST{tie}")

    def assemble(sqls: list[str]) -> str:
        return (
            f"WITH u AS (\n{stacked(sqls)}\n), r AS (\n  SELECT\n{body}\n  FROM u{keyed}\n)\n"
            f"SELECT {cols} FROM r WHERE _gaia_rn = 1{unkeyed}"
        )

    select_sql = assemble([p.select_sql for p in plans])
    portable = assemble([p.code_sql for p in plans])
    expected = f"SELECT COUNT(*) AS n FROM (SELECT DISTINCT {part} FROM (\n{stacked([p.select_sql for p in plans])}\n) s) d"
    first = plans[0]
    # Rows of several systems with one key become one row, each column from the system that wins. Two rows of the
    # same system with one key are repeats, and only the newer one's values are sure to be used.
    twice = (
        f"SELECT {cols} FROM (SELECT u.*, ROW_NUMBER() OVER (PARTITION BY _source_system, {part} ORDER BY "
        f"_gaia_ts DESC NULLS LAST{tie}) AS _gaia_rn FROM (\n{stacked([p.select_sql for p in plans])}\n) u "
        f"WHERE {' AND '.join(f'{k} IS NOT NULL' for k in keys)}) WHERE _gaia_rn > 1"
    )
    left_out = [
        {**x, "why": f"{b.branch}: {x['why'][:1].lower()}{x['why'][1:]}"}
        for b, p in zip([b for b in branches if b.branch], plans, strict=False)
        for x in p.left_out
    ]
    left_out.append(
        {
            "why": f"Rows not used, because a newer row of the same system has the same {' + '.join(c.name for c in model.business_keys)}",
            "sql": twice,
        }
    )
    return Plan(
        project,
        first.driving,
        select_sql,
        first.target_object,
        [*first.columns, ("_source_system", "string", "Source systems this row was built from")],
        first.business_keys,
        [w for p in plans for w in p.warnings],
        portable,
        expected,
        column_checks={
            k: {
                c: sum(p.column_checks.get(k, {}).get(c, 0) for p in plans)
                for p0 in plans
                for c in p0.column_checks.get(k, {})
            }
            for k in ("truncated", "precision_lost")
        },
        branch_plans=plans,
        left_out=left_out,
    )
