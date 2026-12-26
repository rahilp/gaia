"""Code generation and validation (spec 10.4), run by ``gaia-map-codegen``.

When every required target column has an approved mapping, GAIA writes a Spark SQL ``SELECT`` and a thin
PySpark notebook that writes the target, validates both against the data, and stores them as an artifact
for review. Nothing is created in the customer's schema here: that happens only when the artifact itself
is approved (``writer.publish_artifact``).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.enums import ActorType, Role, Status
from gaia.domain.evidence import canonical_time
from gaia.domain.mapping import TargetModel, sql_type
from gaia.domain.scrub import scrub_error
from gaia.llm.gateway import Gateway
from gaia.services import business_rules, items, sqlsafe
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.mapping import copies, reconcile, refdata, texts
from gaia.services.mapping.candidates import family
from gaia.services.mapping.filters import leaves_rows
from gaia.services.mapping.grain import approved_aggregation, coarser, rolled_up
from gaia.services.mapping.joins import colref, current_joins
from gaia.services.mapping.listrows import list_rows, source_columns, without_items
from gaia.services.mapping.matched import branch_list
from gaia.services.mapping.project import Project, list_projects, load_project
from gaia.services.mapping.propose import mapped_asset
from gaia.services.mapping.reads import as_sql
from gaia.services.mapping.reads import reads as read_columns
from gaia.services.mapping.sqlbuild import (
    ExprError,
    asset_by_alias,
    counted_assets,
    from_clause,
    join_path,
    join_type,
    main_table,
    qualify_expr,
    read_from,
    with_counts,
)
from gaia.services.mapping.target import BATCH, existing_schema, finish, target_object, write_mode
from gaia.services.ownership import reviewer_for
from gaia.services.profiling import _q
from gaia.services.sqlsafe import comment_text, text_literal

log = logging.getLogger(__name__)
RN = "_gaia_rn"
ROW = "_gaia_row"  # numbers the main table's rows, to count the ones the approved joins keep
_LOAD_HINT = ("load", "ingest", "updated", "modified", "_ts")


@dataclass
class CodegenStats:
    projects: int = 0
    generated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    waiting: dict[str, list[str]] = field(default_factory=dict)
    failed_validation: list[str] = field(default_factory=list)
    repaired: list[str] = field(default_factory=list)  # mappings Gaia changed to pass the checks (D-165)
    llm_calls: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class Plan:
    project: Project
    driving: str
    select_sql: str
    target_object: str
    columns: list[tuple[str, str, str | None]]  # (name, type, description)
    business_keys: list[str]
    warnings: list[str]
    portable_sql: str = ""  # select_sql with full three-part source names, for the reviewed code
    # rows the target should have: the main table's rows that its filters and the approved joins keep, or groups
    expected_rows_sql: str = ""
    main_rows_sql: str = (
        ""  # the main table's rows after its own filters, when a join or filter leaves some out
    )
    row_rules: list[str] = field(
        default_factory=list
    )  # what was approved that leaves main rows out, in words
    create_columns: list[str] = field(default_factory=list)  # column definitions, for an identity key
    rejected_sql: str = ""  # rows the null policy drops
    column_checks: dict[str, dict[str, int]] = field(default_factory=dict)  # truncated / precision_lost
    reconcile: dict[str, Any] = field(default_factory=dict)  # source-side SQL (reconcile.spec)
    # each reason rows are left out: why (words), sql (those rows), asset (whose columns; None: the target's)
    before_grouping_sql: str = ""  # the main table's rows, when several of them become one
    left_out: list[dict[str, Any]] = field(default_factory=list)
    # exact copies in the main table, when each of them would count: whether they are left out, and the source's
    # amounts the other way
    copies: dict[str, Any] = field(default_factory=dict)
    branch_plans: list[Plan] = field(default_factory=list)  # a union's branches, each inlined in code_sql

    @property
    def code_sql(self) -> str:
        return self.portable_sql or self.select_sql


def artifact_id(project: Project) -> str:
    return f"{project.project_id}:{project.entity.lower()}"


def _sql_str(s: str | None) -> str:
    return text_literal(s or "")


def _current(g: Gaia, table: str, project: Project) -> list[dict[str, Any]]:
    return g.store.select(table, {"project_id": project.project_id, "is_current": True})


def build_plan(
    g: Gaia, project: Project, overrides: dict[str, dict[str, Any]] | None = None
) -> Plan | list[str]:
    """The SELECT for a target, or the list of reasons it can't be generated yet. ``overrides`` (mapping id ->
    changed fields) tries other expressions without storing them."""
    if target_object(g, project).count(".") != 2:
        return ["set mapping.target_schema (catalog.schema) in gaia.yaml"]
    from gaia.services.mapping.union import build_union_plan, union_branches

    branches = union_branches(g, project)
    plan = (
        build_union_plan(g, project, branches, overrides) if branches else branch_plan(g, project, overrides)
    )
    return plan if isinstance(plan, list) else finish(g, plan)


def is_code_fix(mapping: dict[str, Any]) -> bool:
    """A mapping Gaia changed because the generated code failed a check, waiting for approval (D-165)."""
    return ":code_fix." in str(mapping.get("proposed_by") or "") and mapping["status"] in (
        Status.PROPOSED.value,
        Status.NEEDS_OWNER.value,
    )


def _row_wise(sql: str) -> bool:
    """Whether a checked expression can also stand in the ORDER BY that picks one row for a key."""
    try:
        return sqlsafe.row_wise(sqlsafe.parse_one(sql))
    except sqlsafe.UnsafeSQL:
        return False


def _over(sql: str, group_by: list[str]) -> bool:
    """The expression reads grouped columns only, so it has one value per group: CAST(a.x AS INT) by a.x."""
    if not _row_wise(sql):
        return False
    grouped = {x.replace("`", "").lower() for x in group_by}
    return all(".".join([r.alias, *r.path]).lower() in grouped for r in read_columns(sql))


def _added_up_twice(
    g: Gaia,
    project: Project,
    driving: str,
    path: list[dict[str, Any]],
    narrowed: dict[str, list[str]],
    where: list[str],
    agg_exprs: dict[str, str],
    by_alias: dict[str, set[str]],
) -> str | None:
    """A summary adds up the main table's figures, so a join that repeats its rows counts them twice. The join
    was measured when it was approved, and the data can have changed since. The comparison with the source can't
    see it: it reads the same joins (D-222)."""
    alias = project.aliases()[driving]
    adds = [
        name
        for name, e in agg_exprs.items()
        if re.search(r"\b(SUM|AVG)\s*\(", e, re.I)
        and any(r.alias.lower() == alias.lower() for r in read_columns(e))
    ]
    if not adds:
        return None
    try:
        frm = from_clause(g, project, driving, path, narrowed=narrowed, row_id=ROW)
    except ExprError as e:
        return f"joins: {e}"
    r = g.engine.sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT {alias}.{ROW}) AS d {frm}"
        + (f" WHERE {' AND '.join(where)}" if where else "")
    )[0]
    n, d = int(r["n"] or 0), int(r["d"] or 0)
    if n <= d:
        return None
    others = ", ".join(AssetRef.parse(str(j["right_asset"])).table for j in path)
    return (
        f"joins: joined to {others}, {d:,} rows of {AssetRef.parse(driving).table} become {n:,}, so {', '.join(adds)} "
        "would count some of them more than once. Under Review mappings, change the join so that it finds one row"
    )


def _branch_rows(g: Gaia, table: str, project: Project) -> list[dict[str, Any]]:
    """Current rows of this branch: its own branch id, or none for a one-branch project."""
    branch = project.item_prefix if project.branch else None
    return [r for r in _current(g, table, project) if r.get("branch_id") == branch]


def branch_plan(
    g: Gaia, project: Project, overrides: dict[str, dict[str, Any]] | None = None
) -> Plan | list[str]:
    """One branch's SELECT. A union branch (``project.branch``) adds ``_source_system`` and ``_gaia_ts``
    and leaves collapsing duplicate keys to the union."""
    model: TargetModel = project.model
    union = project.branch is not None
    maps = {
        str(m["target_column"]).lower(): {**m, **(overrides or {}).get(str(m["mapping_id"]), {})}
        for m in _branch_rows(g, "gaia_mappings", project)
    }
    agg = approved_aggregation(g, project)
    agg_exprs = rolled_up(g, project, agg) if agg else {}
    waiting = []
    for c in model.columns:
        m = maps.get(c.name.lower())
        ok = c.name.lower() in agg_exprs or (
            m is not None and m["status"] in APPROVED and m["transform_type"] != "unmapped"
        )
        if (
            not ok and m is not None and is_code_fix(m)
        ):  # an optional column must not turn into NULL meanwhile
            waiting.append(f"Gaia changed {c.name} to fix a check that failed: approve the new mapping first")
        elif c.required and not ok:
            waiting.append(
                f"required column {c.name} has no approved mapping ({m['status'] if m else 'none'})"
            )
    if waiting:
        return waiting
    aliases = project.aliases()
    alias_asset = asset_by_alias(project)
    counted: set[str] = set()  # sources whose rows are counted for each main row
    try:
        rows_of = list_rows(g, project)
        by_alias = source_columns(g, project)
    except ExprError as e:
        return [str(e)]
    exprs: dict[str, str] = {}
    notes: dict[str, str] = {}
    used: set[str] = set()
    warnings: list[str] = []
    driving = None
    raw: dict[str, str] = {}
    reads: list[str] = []  # the target columns built from a source row's own columns, in the model's order
    for c in model.columns:
        m = maps.get(c.name.lower())
        if c.name.lower() in agg_exprs:
            try:
                expr = agg_exprs[c.name.lower()]
                if m is not None:
                    expr = expand_rules(g, project, expr, "mapping", str(m["mapping_id"]))
                expr = refdata.expand(g.store, expr, system=project.branch)
                q, aliases_used = qualify_expr(expr, by_alias)
            except (ExprError, business_rules.RuleNotUsable, refdata.RefNotUsable) as e:
                return [f"aggregation of {c.name}: {e}"]
            exprs[c.name] = f"CAST({q} AS {sql_type(c.type)})"
            used |= {alias_asset[a] for a in aliases_used}
            counted |= counted_assets(project, aliases_used)
            continue
        if (
            m is None
            or m["status"] not in APPROVED
            or m["transform_type"] == "unmapped"
            or not m["transform_expr"]
        ):
            exprs[c.name] = f"CAST(NULL AS {sql_type(c.type)})"
            if not (
                union and m is not None and m["status"] == Status.SUPERSEDED.value
            ):  # another system fills it
                warnings.append(
                    f"{c.name} is not mapped yet ({m['status'] if m else 'no proposal'}); written as NULL"
                )
            continue
        try:
            expr = expand_rules(g, project, str(m["transform_expr"]), "mapping", str(m["mapping_id"]))
            expr = refdata.expand(g.store, expr, system=project.branch)
            q, aliases_used = qualify_expr(expr, by_alias)
        except (ExprError, business_rules.RuleNotUsable, refdata.RefNotUsable) as e:
            return [f"{c.name}: {e}"]
        ruled = business_rules.names_for(g.store, "mapping", str(m["mapping_id"]))
        if ruled:
            notes[c.name] = f"Business rules: {', '.join(ruled)}."
        val = items.loads(m.get("validation_json"), {}) or {}
        rtype = str(val.get("result_type") or "")
        exprs[c.name] = q if rtype == c.type else f"CAST({q} AS {sql_type(c.type)})"
        raw[c.name] = q
        if aliases_used and _row_wise(q):
            reads.append(c.name)
        used |= {alias_asset[a] for a in aliases_used}
        counted |= counted_assets(project, aliases_used)
        if c.business_key and driving is None:
            refs = items.loads(m["source_refs_json"], [])
            driving = mapped_asset(refs[0]) if refs else None
    driving = branch_list(g, project) or driving  # the key is in the match table, the rows are in the list
    if driving is None:  # no business key: the source most columns come from
        counts: dict[str, int] = {}
        for m in maps.values():
            for r in items.loads(m["source_refs_json"], []) if m["status"] in APPROVED else []:
                counts[mapped_asset(r)] = counts.get(mapped_asset(r), 0) + 1
        driving = max(project.sources, key=lambda a: counts.get(a, 0))
    driving = (
        rows_of.asset_id if rows_of else next(a for a in project.sources if a.lower() == driving.lower())
    )
    if rows_of and (n := without_items(g, rows_of)):
        warnings.append(
            f"{n:,} rows of {AssetRef.parse(driving).table} have nothing in {'.'.join(rows_of.path)}, so they give no "
            f"row: {project.entity} has one row for each item"
        )
    where: list[str] = []  # the SELECT's WHERE: filters on the main table, and any that read several tables
    drv_where: list[str] = []  # those that read only the main table: the rows the target starts from
    narrowed: dict[str, list[str]] = {}  # joined table -> its own row filters, applied before it is joined
    narrowed_names: dict[str, list[str]] = {}
    row_rules: list[str] = []
    said: list[str] = []  # the filters in the WHERE, in words
    mine = {a.lower() for a in project.sources}
    for f in _current(g, "gaia_map_filters", project):
        owner = str(f["asset_id"]).lower()
        if f["status"] not in APPROVED or owner not in mine or copies.is_copies(f):
            continue
        name = str(f.get("description") or f["filter_id"])
        try:
            fx = expand_rules(g, project, str(f["filter_sql"]), "map_filter", str(f["filter_id"]))
            q, aliases_used = qualify_expr(fx, by_alias)
        except (ExprError, business_rules.RuleNotUsable) as e:
            return [f"row filter {name}: {e}"]
        tables = {alias_asset[a].lower() for a in aliases_used}  # the tables the filter reads
        if owner != driving.lower() and tables <= {owner} and not leaves_rows(f):
            # A filter on a joined table narrows that table before it is joined. Which main rows stay is then
            # decided by the join's own type, as its reviewer approved it. In the WHERE, where this stood until
            # D-198, it left out every main row whose match it removed, whatever the join said. One that says
            # which rows of the new table count (``leaves_rows``) goes in the WHERE: that is what it is for.
            narrowed.setdefault(owner, []).append(f"({q})")
            narrowed_names.setdefault(owner, []).append(name)
            continue
        where.append(f"({q})")
        said.append(f"the row filter {name}")
        if tables <= {driving.lower()}:
            drv_where.append(f"({q})")
        else:  # it reads a joined table next to another one: the main rows it leaves out are meant
            row_rules.append(f"the row filter {name}")
        used |= {alias_asset[a] for a in aliases_used}
        counted |= counted_assets(project, aliases_used)
    group_by: list[str] = []
    if agg:
        try:
            group_by = [qualify_expr(x, by_alias)[0] for x in items.loads(agg["group_by_json"], []) or []]
        except ExprError as e:
            return [f"aggregation group-by: {e}"]
        loose = [
            c.name
            for c in model.columns
            if c.name in raw
            and c.name.lower() not in agg_exprs
            and raw[c.name] not in group_by
            and not _over(raw[c.name], group_by)
        ]
        if loose:
            return [
                f"aggregation: {', '.join(loose)} can vary within one {project.entity}; "
                "add them to the group-by or aggregate them"
            ]
    joins = [j for j in current_joins(g, project) if j["status"] in APPROVED]
    needed = used - {driving}
    if driving in counted:
        return [
            f"the rows of {AssetRef.parse(driving).table} can't be counted here: {project.entity} starts from them"
        ]
    for j in joins:
        # An approved inner join says "only rows that have a match", whether or not a column is read from the
        # joined table. One that no approved path reaches from the main table isn't part of this target.
        right = next((a for a in project.sources if a.lower() == str(j["right_asset"]).lower()), None)
        if right is None or right in needed or str(j.get("join_type") or "").lower() != "inner":
            continue
        with contextlib.suppress(ExprError, StopIteration):
            join_path(joins, driving, {right})
            needed.add(right)
    try:
        path = with_counts(join_path(joins, driving, needed), counted)
    except (ExprError, StopIteration) as e:
        return [f"joins: {e or 'no approved join path'}"]
    if path and (twice := _added_up_twice(g, project, driving, path, narrowed, where, agg_exprs, by_alias)):
        return [twice]
    keys = [c.name for c in model.business_keys]
    dedupe = bool(keys and model.dedupe_business_key and not agg and not union)
    try:
        frm = from_clause(g, project, driving, path, narrowed=narrowed)
        row_rules = [
            f"the inner join to {AssetRef.parse(str(j['right_asset'])).table}"
            for j in path
            if join_type(j) == "inner"
        ] + row_rules
    except ExprError as e:
        return [f"joins: {e}"]
    joined = {str(j["right_asset"]).lower() for j in path}
    for owner, names in narrowed_names.items():
        if owner not in joined:  # nothing is read from the table, and its join keeps every main row
            warnings.append(
                f"the row filter on {AssetRef.parse(owner).table} ({'; '.join(names)}) changes nothing: no "
                f"column of {project.entity} is read from that table"
            )
    conds = ([] if project.keep_null_keys else [f"{exprs[k]} IS NOT NULL" for k in keys]) + where
    if keys and not agg:
        key_list = ", ".join(raw.get(k, exprs[k]) for k in keys)
        # COUNT(DISTINCT a, b) leaves out rows where one is empty, so those aren't repeats either
        whole = " AND ".join(f"({raw.get(k, exprs[k])}) IS NOT NULL" for k in keys)
        rep = g.engine.sql(
            f"SELECT COUNT(*) AS n, COUNT(DISTINCT {key_list}) AS d, "
            f"SUM(CASE WHEN {whole} THEN 1 ELSE 0 END) AS keyed {frm}"
            + (f" WHERE {' AND '.join(conds)}" if conds else "")
        )[0]
        n, d = int(rep["n"] or 0), int(rep["d"] or 0)
        # with the item's place in the key, what repeats is the row the list is in, delivered again
        placed = rows_of is not None and any(rows_of.position in exprs[k] for k in keys)
        if rows_of and not placed and (extra := int(rep["keyed"] or 0) - d) > 0:
            # not duplicates to collapse: the target was asked for a row per item, and items would be lost
            return [
                f"grain: {extra:,} items of {'.'.join(rows_of.path)} have the same {project.entity} key as another "
                f"one, so they would be left out. Add the item's place in the list ({rows_of.position}), or a "
                "field that tells the items apart, to the business key"
            ]
        if coarser(n, d):
            return [
                f"grain: the {n:,} {AssetRef.parse(driving).table} rows hold only {d:,} different "
                f"{' + '.join(keys)}, so several rows have to become one row of {project.entity}. Under Review "
                "mappings, approve the roll-up that says how, or add a row filter that keeps one of them"
            ]
    keyed = [f"{exprs[k]} IS NOT NULL" for k in keys]
    try:
        left_out = _kept_out(
            g,
            project,
            driving,
            path,
            narrowed,
            where + (keyed if agg else []),
            said + ([f"a blank {' or '.join(keys)}"] if agg and keys else []),
        )
    except ExprError as e:
        return [f"joins: {e}"]
    lines = ["WITH src AS (", "  SELECT"]
    moved = texts.moved(
        g, project
    )  # a text about a source the column no longer reads isn't written on the table
    said_of = {
        c.name: x.now if (x := moved.get(c.name.lower())) is not None else c.description
        for c in model.columns
    }
    descs = {
        c.name: " ".join(x for x in (said_of[c.name], notes.get(c.name)) if x) or None for c in model.columns
    }
    sel: list[tuple[str, str | None]] = [
        (f"{exprs[c.name]} AS {_q(c.name)}", descs[c.name]) for c in model.columns
    ]
    schema = g.collector.describe(AssetRef.parse(driving))
    ts = next(
        (
            col.name
            for col in schema.columns
            if col.data_type.lower().startswith("timestamp")
            and any(h in col.name.lower() for h in _LOAD_HINT)
        ),
        None,
    )
    if union:
        sel.append((f"{text_literal(project.branch)} AS _source_system", "source system of this branch"))
        sel.append(
            (
                f"{colref(aliases[driving], ts) if ts and not group_by else 'CAST(NULL AS TIMESTAMP)'} AS _gaia_ts",
                "when the source row last changed",
            )
        )
    order: str | None = None
    if dedupe:
        # The newest row for a key, then the first by everything the target row holds: two source rows that
        # tie on the first part would otherwise be kept in turn, a different one on another run.
        order = f"{colref(aliases[driving], ts)} DESC" if ts else ", ".join(exprs[k] for k in keys)
        order += "".join(f", {exprs[c]}" for c in reads if c not in keys)
        sel.append(
            (
                f"ROW_NUMBER() OVER (PARTITION BY {', '.join(exprs[k] for k in keys)} ORDER BY {order}) AS {RN}",
                "one row per business key: "
                + ("the newest, then " if ts else "")
                + "the first by every column",
            )
        )
    for i, (expr_sql, note) in enumerate(sel):
        comma = "," if i < len(sel) - 1 else ""
        clean = comment_text(note)
        lines.append(f"    {expr_sql}{comma}" + (f"  -- {clean}" if clean else ""))
    lines += ["  " + ln for ln in frm.splitlines()]
    whose = len(lines)  # where the WHERE goes
    if conds:
        lines.append("  WHERE " + "\n    AND ".join(conds))
    if group_by:
        lines.append("  GROUP BY " + ", ".join(group_by))
    lines.append(")")
    cols = ", ".join([_q(c.name) for c in model.columns] + (["_source_system", "_gaia_ts"] if union else []))
    # A row without a business key is nobody's duplicate. Ranked with the others it would be dropped for all
    # but one of them before the check that takes such rows out (and counts or keeps them) ever saw it.
    apart = "".join(f"\n   OR {cond}" for _, cond in project.no_key)
    lines.append(f"SELECT {cols} FROM src" + (f" WHERE {RN} = 1{apart}" if dedupe else ""))
    plain = ", ".join(_q(c.name) for c in model.columns)
    if dedupe:
        left_out.append(
            {
                "why": f"Rows not used, because another row has the same {' + '.join(keys)}",
                "sql": "\n".join([*lines[:-1], f"SELECT {plain} FROM src WHERE {RN} > 1"]),
            }
        )
    if keys and not agg and not project.keep_null_keys:
        blank = " AND ".join([f"NOT ({' AND '.join(keyed)})", *where])
        left_out.append(
            {
                "why": f"Rows without a value in {' or '.join(keys)}, which identifies a row of {project.entity}",
                "sql": "\n".join([*lines[:whose], f"  WHERE {blank}", ")", f"SELECT {plain} FROM src"]),
            }
        )
    drv_alias = aliases[driving]
    main = f"SELECT COUNT(*) AS n FROM {main_table(g, project, driving)} AS {drv_alias}" + (
        f" WHERE {' AND '.join(drv_where)}" if drv_where else ""
    )
    main_rows = ""
    if group_by:
        expected = (
            f"SELECT COUNT(*) AS n FROM (SELECT DISTINCT {', '.join(group_by)} {frm}"
            + (f" WHERE {' AND '.join(conds)}" if conds else "")
            + ") g"
        )
    elif row_rules:
        # An approved inner join, or a filter that reads a joined table, leaves main rows out on purpose. The
        # target should hold the main rows those keep, each once however many rows it joins to. Rows without
        # a business key are not taken off here, so the check still sees them go missing.
        try:
            numbered = from_clause(g, project, driving, path, narrowed=narrowed, row_id=ROW)
        except ExprError as e:
            return [f"joins: {e}"]
        expected = f"SELECT COUNT(DISTINCT {drv_alias}.{ROW}) AS n {numbered}" + (
            f" WHERE {' AND '.join(where)}" if where else ""
        )
        main_rows = main
    else:
        expected = main
    target = target_object(g, project)
    checks, tz = column_checks(g, model, raw, frm, conds, maps)

    def source_side(joined: str) -> dict[str, Any]:
        by_key = {k: exprs[k] for k in keys}
        return reconcile.spec(
            model, maps, aliases, by_alias, joined, conds, by_key, order, agg_exprs, rows_of
        )

    rec = source_side(frm) if not union else {}
    doubled: dict[str, Any] = {}
    if copies.counts_twice(project, bool(agg)):
        gone = copies.left_out(g, project, driving)
        table = g.engine.table_name(read_from(g, project, driving))
        doubled = {"asset": driving, "table": table, "left_out": gone}
        if rec.get("source_sql"):
            other = from_clause(g, project, driving, path, narrowed=narrowed, without_copies=not gone)
            doubled["other_sql"] = source_side(other)["source_sql"]
        if gone:
            name = AssetRef.parse(driving).table
            left_out.insert(
                0,
                {
                    "why": f"Extra copies of rows in {name}. One of each stays",
                    "sql": copies.extra_sql(g, driving, table),
                    "asset": driving,
                },
            )
    warnings += tz
    select_sql = "\n".join(lines)
    portable = select_sql
    for a in project.sources:
        ref = read_from(g, project, a)
        canon = ".".join(_q(p) for p in (ref.catalog, ref.schema_, ref.table))
        portable = portable.replace(f"{g.engine.table_name(ref)} AS ", f"{canon} AS ")
    return Plan(
        project,
        driving,
        select_sql,
        target,
        [(c.name, c.type, descs[c.name]) for c in model.columns],
        keys,
        warnings,
        portable,
        expected,
        main_rows,
        row_rules if main_rows else [],
        column_checks=checks,
        reconcile=rec,
        left_out=left_out,
        before_grouping_sql=main if group_by else "",
        copies=doubled,
    )


def _kept_out(
    g: Gaia,
    project: Project,
    driving: str,
    path: list[dict[str, Any]],
    narrowed: dict[str, list[str]],
    keep: list[str],
    said: list[str],
) -> list[dict[str, Any]]:
    """The main table's rows that no filter and inner join together let through, read in one pass: every join is
    made a left join, and a main row is left out when none of its joined rows passes."""
    aliases = {k.lower(): v for k, v in project.aliases().items()}
    flags, why = list(keep), list(said)
    for j in path:
        pairs = items.loads(j.get("keys_json"), []) or []
        if join_type(j) == "inner" and pairs:
            right = str(j["right_asset"])
            flags.append(f"{colref(aliases[right.lower()], str(pairs[0][1]))} IS NOT NULL")
            why.append(f"the inner join to {AssetRef.parse(right).table}")
    if not flags:
        return []
    alias = aliases[driving.lower()]
    frm = from_clause(
        g, project, driving, [{**j, "join_type": "left"} for j in path], narrowed=narrowed, row_id=ROW
    )
    names = [c.name for c in g.collector.describe(AssetRef.parse(driving)).columns]
    n = f"{alias}.{ROW}"
    also = beside(project, driving, keep)
    shown = ", ".join(_q(c) for c in [*names, *(x[0] for x in also)])
    read = [colref(alias, c) for c in names]
    read += [f"{colref(aliases[a.lower()], c)} AS {_q(x)}" for x, a, c in also]
    sql = (
        f"SELECT {shown} FROM (\nSELECT {', '.join(read)}, "
        f"MAX(CASE WHEN {' AND '.join(flags)} THEN 1 ELSE 0 END) OVER (PARTITION BY {n}) AS _gaia_kept, "
        f"ROW_NUMBER() OVER (PARTITION BY {n} ORDER BY {n}) AS _gaia_once\n{frm}\n) _gaia_all "
        "WHERE _gaia_kept = 0 AND _gaia_once = 1"
    )
    by = " and ".join(why)
    return [
        {
            "why": f"Rows of {AssetRef.parse(driving).table} left out by {by}",
            "sql": sql,
            "asset": driving,
            "beside": also,
        }
    ]


def beside(project: Project, driving: str, conds: Sequence[str]) -> list[tuple[str, str, str]]:
    """The columns of joined tables that these conditions decide by: (the name to show, the table, the column). The
    main table's own columns don't say why such a row is left out. Neither does a column that is only checked for a
    blank, such as the key Gaia adds for rows without a match, when another one decides."""
    assets = {v.lower(): k for k, v in project.aliases().items()}
    out: dict[str, tuple[str, str, str]] = {}
    cols = [c for x in conds for c in sqlsafe.parse_one(x).find_all(exp.Column)]
    compared = [
        c for c in cols if not (isinstance(c.parent, exp.Is) and isinstance(c.parent.expression, exp.Null))
    ]
    for col in compared or cols:
        parts = [p.name for p in col.parts]
        asset = assets.get(parts[0].lower())
        if asset and len(parts) > 1 and asset.lower() != driving.lower():
            name = f"{AssetRef.parse(asset).table}.{parts[1]}"
            out.setdefault(name.lower(), (name, asset, parts[1]))
    return list(out.values())


def _other_digits(value: str, cast: str, scale: int) -> str:
    """Whether ``cast`` holds another number than ``value``. A DOUBLE stores 0.1 + 0.2 as 0.30000000000000004: that
    tail comes from how the number is kept and is no digit anyone wrote, so only a difference beyond it counts. A
    DECIMAL or a text has no such tail, and every digit counts."""
    v, c = f"CAST({value} AS DOUBLE)", f"CAST({cast} AS DOUBLE)"
    tail = f"GREATEST(ABS({v}) * {{}}, 1E-{scale + 6})"
    return (
        f"ABS({v} - {c}) > CASE typeof({value}) WHEN 'double' THEN {tail.format('1E-14')} "
        f"WHEN 'float' THEN {tail.format('5E-7')} ELSE 0 END"
    )


def column_checks(
    g: Gaia,
    model: TargetModel,
    raw: dict[str, str],
    frm: str,
    conds: list[str],
    maps: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Values that won't fit the target (spec 10.8 #14): longer than ``string(n)``, or changed by the
    ``decimal(p,s)`` cast. Plus time zone notes for timestamps."""
    sums: list[str] = []
    kinds: list[tuple[str, str]] = []
    tz: list[str] = []
    for c in model.columns:
        r = raw.get(c.name)
        if r is None:
            continue
        if c.max_length:
            sums.append(f"SUM(CASE WHEN length(CAST({r} AS STRING)) > {c.max_length} THEN 1 ELSE 0 END)")
            kinds.append(("truncated", c.name))
        elif c.type.startswith("decimal("):
            d = f"try_cast({r} AS {c.type.upper()})"
            sums.append(
                f"SUM(CASE WHEN {r} IS NOT NULL AND ({d} IS NULL OR "
                f"{_other_digits(r, d, int(c.type.rstrip(')').partition(',')[2] or 0))}) THEN 1 ELSE 0 END)"
            )
            kinds.append(("precision_lost", c.name))
        if c.type == "timestamp":
            m = maps.get(c.name.lower()) or {}
            got = str((items.loads(m.get("validation_json"), {}) or {}).get("result_type") or "")
            if got == "timestamp_ntz":
                tz.append(
                    f"{c.name}: the source has no time zone, so it's read in the session's (UTC unless set)"
                )
            elif got in ("string", "date"):
                tz.append(f"{c.name}: built from a {got}, so the time zone is the session's (UTC unless set)")
    out: dict[str, dict[str, int]] = {"truncated": {}, "precision_lost": {}}
    if not sums:
        return out, tz
    row = g.engine.sql(
        f"SELECT {', '.join(f'{s} AS c{i}' for i, s in enumerate(sums))} {frm}"
        + (f" WHERE {' AND '.join(conds)}" if conds else "")
    )[0]
    for i, (kind, name) in enumerate(kinds):
        n = int(row.get(f"c{i}") or 0)
        if n:
            out[kind][name] = n
    return out, tz


def expand_rules(g: Gaia, project: Project, sql: str, used_by_type: str, used_by_id: str | None) -> str:
    """``RULE('id')`` -> the rule's SQL over this project's aliases, at the version the use was approved with."""
    if not business_rules.refs(sql):
        return sql

    def bind(ref: str) -> str:
        sql = as_sql(ref, project.aliases())
        if sql is None:
            raise ExprError(f"business rule input {ref} isn't in this project's sources")
        return sql

    pins = business_rules.pins(g.store, used_by_type, used_by_id) if used_by_id else None
    return business_rules.expand_refs(g.store, sql, bind, pins)


# --- the code people review --------------------------------------------------------------------------
def write_statements(plan: Plan, mode: str) -> list[str]:
    """Databricks SQL that writes the target (spec 10.4 write modes; 10.8 #1 existing tables, #8 identity)."""
    obj = plan.target_object
    model = plan.project.model
    names = [_q(n) for n, _, _ in plan.columns]
    out: list[str] = []
    if mode == "view":
        cols = ", ".join(f"{_q(n)} COMMENT {_sql_str(d)}" if d else _q(n) for n, _, d in plan.columns)
        out.append(
            f"CREATE OR REPLACE VIEW {obj} ({cols}) COMMENT {_sql_str(model.description)} AS\n{plan.code_sql}"
        )
        return out
    insert = f"INSERT INTO {obj} ({', '.join(names)})\n{plan.code_sql}"
    if plan.create_columns:  # identity key: the table must exist before it's loaded (no CTAS)
        verb = "CREATE OR REPLACE TABLE" if mode == "table" else "CREATE TABLE IF NOT EXISTS"
        out.append(f"{verb} {obj} (\n  " + ",\n  ".join(plan.create_columns) + "\n)")
    elif not model.existing_table:
        if mode == "table":
            out.append(f"CREATE OR REPLACE TABLE {obj} AS\n{plan.code_sql}")
        else:
            out.append(f"CREATE TABLE IF NOT EXISTS {obj} AS SELECT * FROM (\n{plan.code_sql}\n) WHERE 1 = 0")
    if mode == "merge":
        if not plan.business_keys:
            raise ValueError("merge needs a business key in the target model")
        on = " AND ".join(f"t.{_q(k)} <=> s.{_q(k)}" for k in plan.business_keys)
        upd = ", ".join(f"t.{c} = s.{c}" for c in names if c.strip("`") not in plan.business_keys)
        out.append(
            f"MERGE INTO {obj} AS t USING (\n{plan.code_sql}\n) AS s ON {on}\n"
            + (f"WHEN MATCHED THEN UPDATE SET {upd}\n" if upd else "")
            + f"WHEN NOT MATCHED THEN INSERT ({', '.join(names)}) VALUES ({', '.join('s.' + c for c in names)})"
        )
    elif mode == "append" or plan.create_columns:
        out.append(insert)
    if model.description and not model.existing_table:
        out.append(f"COMMENT ON TABLE {obj} IS {_sql_str(model.description)}")
    for n, _, d in plan.columns:
        if d and not model.existing_table:
            out.append(f"ALTER TABLE {obj} ALTER COLUMN {_q(n)} COMMENT {_sql_str(d)}")
    return out


def _py_string(sql: str) -> str:
    """``sql`` on its own lines as a Python string that evaluates to exactly that text. A raw triple-quoted
    string keeps the SQL readable and its backslashes as they are. What it can't hold: three double quotes in
    a row (escaping them changes the SQL, or ends the string early after a backslash), a carriage return
    (Python reads one in a file as a line feed) and a NUL. SQL with any of those is written as an ordinary
    escaped string instead."""
    text = f"\n{sql}\n"
    plain = '"""' not in sql and "\r" not in sql and "\x00" not in sql
    return f'r"""{text}"""' if plain else repr(text)


def _one_line(text: Any) -> str:
    """Free text for a ``#`` comment: a line break in a project name must not start a line of code."""
    return " ".join(str(text or "").split())


def notebook(plan: Plan, mode: str, approver_note: str = "") -> str:
    stmts = write_statements(plan, mode)
    body = "\n\n".join(f'spark.sql({_py_string(s)}.replace("{BATCH}", batch_id))' for s in stmts)
    note = _one_line(approver_note)
    return (
        "# Databricks notebook source\n"
        f"# GAIA generated: target {_one_line(plan.target_object)} from mapping project "
        f"'{_one_line(plan.project.name)}'.\n"
        "# Created only after this artifact is approved in GAIA. Do not edit by hand: change the mappings\n"
        "# in GAIA and regenerate, so the review trail stays complete.\n"
        f"# Write mode: {_one_line(mode)}.{(' ' + note) if note else ''}\n\n"
        "# COMMAND ----------\n\n"
        "import uuid\n\nbatch_id = str(uuid.uuid4())  # _batch_id of every row this run writes\n\n"
        f"{body}\n"
    )


# --- validation ----------------------------------------------------------------------------------------
def _explain_ok(g: Gaia, sql: str) -> str | None:
    try:
        rows = g.engine.sql(f"EXPLAIN {sql}")
    except Exception as e:
        return scrub_error(str(e).splitlines()[0], 300)
    text = " ".join(str(v) for r in rows for v in r.values())
    if "AnalysisException" in text or "Error occurred during query planning" in text:
        return text[:300]
    return None


def validate(g: Gaia, plan: Plan) -> dict[str, Any]:
    cfg = g.cfg.mapping
    report: dict[str, Any] = {"select_sql": plan.select_sql, "warnings": list(plan.warnings), "checks": {}}
    checks: dict[str, Any] = report["checks"]
    err = _explain_ok(g, plan.select_sql)
    checks["compiles"] = {"ok": err is None, "error": err}
    if err:
        report["status"] = "failed"
        return report
    sample = g.engine.sql(
        f"SELECT COUNT(*) AS n FROM (SELECT * FROM ({plan.select_sql}) q LIMIT {cfg.sample_rows}) s"
    )[0]
    checks["sample_run"] = {"ok": True, "rows": int(sample["n"] or 0)}
    view = f"gaia_validate_{uuid.uuid4().hex[:10]}"
    g.engine.sql(f"CREATE OR REPLACE TEMP VIEW {view} AS {plan.select_sql}")
    aggs = ["COUNT(*) AS __n"]
    for i, (name, _, _) in enumerate(plan.columns):
        aggs += [
            f"SUM(CASE WHEN {_q(name)} IS NULL THEN 1 ELSE 0 END) AS n{i}",
            f"MAX(typeof({_q(name)})) AS t{i}",
        ]
    if plan.business_keys:
        key = ", ".join(_q(k) for k in plan.business_keys)
        aggs.append(f"COUNT(DISTINCT {key}) AS __keys")
    full = g.engine.sql(f"SELECT {', '.join(aggs)} FROM {view}")[0]
    rows = int(full["__n"] or 0)
    drv = read_from(g, plan.project, plan.driving)
    drows = int(
        g.engine.sql(plan.expected_rows_sql or f"SELECT COUNT(*) AS n FROM {g.engine.table_name(drv)}")[0][
            "n"
        ]
        or 0
    )
    # The main table's rows before an approved inner join (or a filter that reads a joined table) left some
    # out. Those are not a fault: ``drows`` already counts only the rows the approved joins keep.
    main = int(g.engine.sql(plan.main_rows_sql)[0]["n"] or 0) if plan.main_rows_sql else None
    left_out = max(main - drows, 0) if main is not None else 0
    rejected = int(g.engine.sql(plan.rejected_sql)[0]["n"] or 0) if plan.rejected_sql else 0
    if rejected:
        checks["null_policy"] = {"ok": True, "rows_rejected": rejected}
        drows -= rejected
    ratio = rows / drows if drows else 0.0
    checks["row_count"] = {
        "ok": abs(1 - ratio) <= cfg.row_count_tolerance,
        "target_rows": rows,
        "driving_rows": drows,
        "driving_source": plan.driving,
        "ratio": round(ratio, 4),
        "tolerance": cfg.row_count_tolerance,
    }
    if main is not None:
        checks["row_count"].update(main_rows=main, left_out_by_joins=left_out, left_out_by=plan.row_rules)
    if plan.before_grouping_sql:  # only said beside the others: grouping makes fewer rows on purpose
        checks["row_count"]["source_rows"] = int(g.engine.sql(plan.before_grouping_sql)[0]["n"] or 0)
    required = {c.name for c in plan.project.model.columns if c.required}
    nulls = {name: int(full.get(f"n{i}") or 0) for i, (name, _, _) in enumerate(plan.columns)}
    bad_nulls = {k: v for k, v in nulls.items() if k in required and v}
    checks["required_not_null"] = {"ok": not bad_nulls, "nulls": bad_nulls}
    mism = {}
    for i, (name, typ, _) in enumerate(plan.columns):
        t = str(full.get(f"t{i}") or "void")
        if t != "void" and family(t) != family(typ):
            mism[name] = {"expected": typ, "got": t}
    checks["types"] = {"ok": not mism, "mismatches": mism}
    if plan.business_keys:
        keys = int(full.get("__keys") or 0)
        checks["business_key_unique"] = {"ok": keys == rows, "distinct_keys": keys, "rows": rows}
    cc = plan.column_checks
    if (
        cc.get("truncated")
        or cc.get("precision_lost")
        or any(c.max_length or c.type.startswith("decimal(") for c in plan.project.model.columns)
    ):
        checks["values_fit"] = {
            "ok": not cc.get("truncated") and not cc.get("precision_lost"),
            "truncated": cc.get("truncated", {}),
            "precision_lost": cc.get("precision_lost", {}),
        }
    if plan.project.model.existing_table:
        checks["existing_table"] = existing_schema(g, plan)
    if plan.reconcile:
        try:
            checks["reconciliation"] = reconcile.check(g, plan.reconcile, view, rejected)
        except Exception as e:  # a reconciliation query that can't run is a failed check, not a crash
            checks["reconciliation"] = {"ok": False, "error": scrub_error(str(e).splitlines()[0], 300)}
    if found := [c for p in plan.branch_plans or [plan] if (c := _copies_in(g, p))]:
        checks["copies"] = {"ok": True, "tables": found}
    report["column_null_rates"] = {k: round(v / rows, 4) if rows else 0.0 for k, v in nulls.items()}
    report["left_out"] = [{**p, "rows": _count_out(g, p)} for p in plan.left_out]
    # target quality rules, when the Quality module is installed and the target already has approved rules
    if "quality" in items.installed_modules(g.store):
        from gaia.services.quality.executor import RuleToRun, evaluate_asset
        from gaia.services.quality.rules import runnable_rules, spec_from_row

        rules = runnable_rules(g.store, plan.target_object)
        if rules:
            asset = AssetRef.parse(plan.target_object)
            schema = TableSchema(
                asset=asset, columns=[ColumnSchema(name=n, data_type=t) for n, t, _ in plan.columns]
            )
            ev = evaluate_asset(
                g,
                asset,
                [RuleToRun(str(r["rule_id"]), int(r["version"]), spec_from_row(r)) for r in rules],
                schema=schema,
                table=view,
                with_stats=False,
                with_samples=False,
            )
            failed = [r.spec.id for r in ev.results if not r.passed and r.spec.severity == "error"]
            checks["quality_rules"] = {
                "ok": not failed,
                "rules": len(ev.results),
                "failed_error_rules": failed,
                "failed_warn_rules": [
                    r.spec.id for r in ev.results if not r.passed and r.spec.severity == "warn"
                ],
            }
    with contextlib.suppress(Exception):
        g.engine.sql(f"DROP VIEW IF EXISTS {view}")
    report["status"] = "passed" if all(c.get("ok") for c in checks.values()) else "failed"
    return report


def _copies_in(g: Gaia, plan: Plan) -> dict[str, Any]:
    """The main table's exact copies, and each total with them and without them. Both sides of the comparison read
    the same rows, so without this nothing says that a total holds rows twice."""
    if not plan.copies:
        return {}
    total, extra = copies.count(g, plan.driving, plan.copies["table"])
    if not extra:
        return {}
    gone = bool(plan.copies["left_out"])
    out = {"asset": plan.driving, "rows": total, "copies": extra, "left_out": gone, "amounts": []}
    if plan.copies.get("other_sql"):
        names = plan.reconcile["amounts"]
        now, other = (
            [sum(float(r.get(f"a{i}") or 0) for r in g.engine.sql(sql)) for i in range(len(names))]
            for sql in (plan.reconcile["source_sql"], plan.copies["other_sql"])
        )
        with_them, without = (other, now) if gone else (now, other)
        out["amounts"] = [
            {"column": c, "with_copies": round(a, 2), "without_copies": round(b, 2)}
            for c, a, b in zip(names, with_them, without, strict=True)
        ]
    return out


def _count_out(g: Gaia, part: dict[str, Any]) -> int | None:
    """How many rows a reason leaves out, or None when they can't be counted: then a person has to look."""
    try:
        return int(g.engine.sql(f"SELECT COUNT(*) AS n FROM (\n{part['sql']}\n) o")[0]["n"] or 0)
    except Exception as e:
        log.warning("couldn't count the rows left out (%s): %s", part["why"], scrub_error(e))
        return None


def inputs_hash(plan: Plan, mode: str) -> str:
    return hashlib.sha256(json.dumps([plan.select_sql, mode, plan.target_object]).encode()).hexdigest()


MADE_FROM = ("mapping", "map_join", "map_branch", "map_filter", "map_aggregation", "map_precedence")


def made_from(g: Gaia, project_id: str) -> dict[str, int]:
    """The approved decisions a project's code is made from: item -> version (D-263)."""
    out: dict[str, int] = {}
    for t in MADE_FROM:
        it = items.ITEM_TYPES[t]
        if g.store.table_exists(it.table):
            for r in g.store.select(it.table, {"project_id": project_id, "is_current": True}):
                if r["status"] in APPROVED:
                    out[f"{t}:{r[it.id_col]}"] = int(r["version"])
    return out


def behind(g: Gaia, project_id: str) -> bool:
    """Whether something this project's code is made from was decided differently since, so the code has to be
    written again. Read from Gaia's own tables only: a page asks it each time it is drawn (D-263)."""
    from gaia.services.mapping.project import load_project

    arts = [
        a
        for a in g.store.select("gaia_map_artifacts", {"project_id": project_id, "is_current": True})
        if a["status"] not in (Status.REJECTED.value, Status.RETIRED.value)
    ]
    if not arts:
        return False
    # code for a name the table had before stays on record: only the code for this name and place counts (D-264)
    goes = target_object(g, load_project(g, project_id)).lower()
    here = [a for a in arts if str(a.get("target_object") or goes).lower() == goes]
    if not here:
        return True
    for art in here:
        was = items.loads(art.get("validation_report_json"), {}).get("made_from")
        if was is None:  # written before Gaia kept this: a later approval says enough
            at = canonical_time(art.get("proposed_at")) or ""
            for t in MADE_FROM:
                table = items.ITEM_TYPES[t].table
                if g.store.table_exists(table) and any(
                    r["status"] in APPROVED and (canonical_time(r.get("reviewed_at")) or "") > at
                    for r in g.store.select(table, {"project_id": project_id, "is_current": True})
                ):
                    return True
            continue
        now = made_from(g, project_id)
        if any(was.get(k) != v for k, v in now.items()):
            return True
        for k in set(was) - set(now):  # taken away; one that waits for a decision leaves the code as it is
            t, iid = k.split(":", 1)
            row = items.get_current(g.store, t, iid)
            if row is None or row["status"] not in items.WAITING:
                return True
    return False


def _still_right(
    g: Gaia, cur: dict[str, Any], report: dict[str, Any], made: dict[str, int]
) -> dict[str, Any]:
    """The same code from newer decisions: keep which ones, so it isn't called out of date."""
    if report.get("made_from") == made:
        return cur
    kept = items.dumps({**report, "made_from": made})
    g.store.update(
        "gaia_map_artifacts",
        {"validation_report_json": kept},
        {"artifact_id": cur["artifact_id"], "version": cur["version"]},
    )
    return {**cur, "validation_report_json": kept}


def _failing(report: dict[str, Any]) -> set[str]:
    return {k for k, c in (report.get("checks") or {}).items() if not c.get("ok")}


def generate_project(
    g: Gaia, project: Project, stats: CodegenStats, gateway: Gateway | None = None
) -> dict[str, Any] | None:
    stats.projects += 1
    made = made_from(g, project.project_id)
    plan = build_plan(g, project)
    if isinstance(plan, list):
        stats.waiting[project.name] = plan
        return None
    asked = [copies.ask(g, p.project, p.driving) for p in plan.branch_plans or [plan] if p.copies]
    if waits := [r for r in asked if r is not None]:
        stats.waiting[project.name] = [
            f"{AssetRef.parse(str(r['asset_id'])).table} holds {int(r['rows_removed']):,} exact copies of rows. "
            "Under Review mappings, say whether they count"
            for r in waits
        ]
        return None
    mode = write_mode(g, project.model)
    h = inputs_hash(plan, mode)
    aid = artifact_id(project)
    cur = items.get_current(g.store, "map_artifact", aid)
    if (
        cur is not None
        and items.loads(cur["validation_report_json"], {}).get("inputs_hash") == h
        and cur["status"] not in (Status.REJECTED.value,)
    ):
        # The same code, and maybe not the same data: code nobody decided on is checked again (D-222).
        before = items.loads(cur["validation_report_json"], {})
        report = validate(g, plan) if cur["status"] in items.WAITING else before
        if cur["status"] not in items.WAITING:
            stats.unchanged.append(project.name)
            return _still_right(g, cur, before, made)
        if _failing(report) == _failing(before) and "left_out" in before:
            stats.unchanged.append(project.name)
            return _still_right(g, cur, before, made)
    else:
        report = validate(g, plan)
    report["inputs_hash"] = h
    report["made_from"] = made
    report["business_keys"] = plan.business_keys
    report["columns"] = [n for n, _, _ in plan.columns]
    report["create_columns"] = plan.create_columns
    report["driving_source"] = plan.driving
    passed = report["status"] == "passed"
    repair: dict[str, Any] = {}
    if not passed and gateway is not None:
        from gaia.services.mapping.codefix import repair_code

        try:
            repair = repair_code(g, gateway, project, plan, report, stats)
        except Exception as e:  # a repair that breaks leaves the failed code for a person, as before
            log.exception("code repair failed for %s", project.name)
            stats.errors.append(f"{project.name}: {scrub_error(e)}")
        if repair.get("changed"):
            stats.waiting[project.name] = [
                f"Gaia changed {', '.join(repair['changed'])} to fix a check that failed: "
                "approve the new mappings, then the code is generated again"
            ]
            return None
        report["repair"] = repair
    if not passed:
        stats.failed_validation.append(project.name)
    failing = [k for k, v in report["checks"].items() if not v.get("ok")]
    rc = report["checks"].get("row_count", {})
    ev = [
        f"validation {report['status']}" + (f": {', '.join(failing)}" if failing else ""),
        f"{rc.get('target_rows', 0):,} rows from {rc.get('main_rows', rc.get('driving_rows', 0)):,} in "
        f"{AssetRef.parse(plan.driving).table}"
        + (
            f" ({rc['left_out_by_joins']:,} left out by {' and '.join(rc.get('left_out_by') or ['a join'])}, "
            "as approved)"
            if rc.get("left_out_by_joins")
            else ""
        ),
    ]
    if repair.get("question"):
        ev.append(str(repair["question"]))
    ev += plan.warnings[:3]
    owner = reviewer_for(g, plan.driving)
    row = {
        "artifact_id": aid,
        "project_id": project.project_id,
        "target_entity": project.entity,
        "language": "python",
        "code": notebook(plan, mode),
        "write_mode": mode,
        "target_object": plan.target_object,
        "validation_status": report["status"],
        "validation_report_json": items.dumps(report),
        # Artifacts are never bulk-approved; a failed validation goes to a person to decide.
        "status": (Status.PROPOSED if passed else Status.NEEDS_OWNER).value,
        "confidence": 0.85 if passed else 0.3,
        "evidence_json": items.dumps(ev[:5]),
        "rationale": "Creates the target only after this artifact is approved.",
        "proposed_by": "gaia:map-codegen",
        "proposed_at": items.now(),
        "assigned_role": (Role.ENGINEER if passed else Role.OWNER).value,
        "assigned_to": None if passed else owner,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    items.add_version(
        g.store,
        "map_artifact",
        cur,
        row,
        actor="gaia:map-codegen",
        actor_type=ActorType.SERVICE,
        action="propose:codegen",
    )
    stats.generated.append(project.name)
    return row


def codegen(g: Gaia, projects: list[str] | None = None, run_id: str | None = None) -> CodegenStats:
    stats = CodegenStats()
    gateway = g.gateway(run_id=run_id, module="mapping")
    todo = [load_project(g, p) for p in projects] if projects else list_projects(g)
    for p in todo:
        try:
            generate_project(g, p, stats, gateway)
        except Exception as e:
            log.exception("codegen failed for %s", p.name)
            stats.errors.append(f"{p.name}: {e}")
    return stats
