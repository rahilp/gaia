"""What an approved count or total still counts after Gaia plans the table another way.

``COUNT(*)`` was approved as the addresses of each customer. The next proposal started from the customers and joined
only the billing address, so the same approved SQL counted 1 for everyone, and nothing said so. Before a new join or
filter is up for approval, every approved column worked out over rows is worked out both ways and compared, key by key."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any

from gaia.domain.enums import ActorType, Status
from gaia.domain.nested import parts_of, table_and_column, written
from gaia.domain.scrub import scrub_error
from gaia.services import business_rules, items
from gaia.services.container import Gaia
from gaia.services.mapping import refdata
from gaia.services.mapping.grain import APPROVED, _mappings, rolled_up, whole_group
from gaia.services.mapping.joins import current_joins
from gaia.services.mapping.listrows import source_columns
from gaia.services.mapping.project import Project
from gaia.services.mapping.sqlbuild import (
    asset_by_alias,
    count_alias,
    counted_assets,
    from_clause,
    join_path,
    qualify_expr,
    with_counts,
)

log = logging.getLogger(__name__)
CHANGES = "Changes what you approved: "
# Spark adds decimal fractions (DOUBLE) up in another order after another join, and the last digits then differ: about
# 1 in 10^13 of the total. One more row in a table of a billion changes a total by 1 in 10^9.
SAME_TOTAL = "1e-11"


@dataclass
class Plan:
    """Which rows a column is worked out over: the main table, its joins, the approved filters and the key."""

    driving: str
    joins: list[dict[str, Any]]
    keys: list[str]
    # (table, condition, whether it leaves the rows out also when that table is a joined one)
    filters: list[tuple[str, str, bool]] = field(default_factory=list)

    def same_rows(self, other: Plan) -> bool:
        def sig(p: Plan) -> Any:
            js = [
                [str(j.get(k)) for k in ("right_asset", "join_type", "condition_sql", "join_filter_sql")]
                + [str((items.loads(j.get("fix_json"), {}) or {}).get("applied"))]
                for j in p.joins
            ]
            return p.driving.lower(), sorted(js), p.keys, sorted(p.filters)

        return bool(sig(self) == sig(other))


@dataclass
class Changed:
    column: str
    differ: int | None  # keys whose value is another one; None: it can't be compared any more
    total: int

    def words(self, entity: str) -> str:
        if self.differ is None:
            return f"{self.column}, which can't be worked out the approved way any more"
        return (
            f"{self.column}, which gets another value in {self.differ:,} of {self.total:,} rows of {entity}"
        )


def _filters(g: Gaia, project: Project) -> list[tuple[str, str, bool]]:
    from gaia.services.mapping.filters import current, leaves_rows

    return [
        (str(f["asset_id"]).lower(), str(f["filter_sql"]), leaves_rows(f))
        for f in current(g, project, approved_only=True)
    ]


def plan_now(g: Gaia, project: Project) -> Plan | None:
    """The plan as Gaia's tables hold it, or None when the key isn't mapped or needs the generated code."""
    maps = _mappings(g, project)
    branch = project.item_prefix if project.branch else None
    for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True}):
        if m.get("branch_id") == branch:  # a key that was turned down since: what was approved went by it
            maps.setdefault(str(m["target_column"]).lower(), m)
    keys: list[str] = []
    driving = ""
    for c in project.model.business_keys:
        m = maps.get(c.name.lower()) or {}
        expr, refs = str(m.get("transform_expr") or ""), items.loads(m.get("source_refs_json"), []) or []
        if not expr or not refs or refdata.refs(expr) or business_rules.refs(expr):
            return None
        keys.append(expr)
        driving = driving or table_and_column(str(refs[0]))[0]
    main = next((a for a in project.sources if a.lower() == driving.lower()), None)
    return Plan(main, current_joins(g, project), keys, _filters(g, project)) if main and keys else None


def approved_over_rows(g: Gaia, project: Project) -> dict[str, tuple[dict[str, Any], str]]:
    """Column (lower case) -> its approved mapping and SQL, for what is counted, added up or picked over rows."""
    rolled = rolled_up(g, project)
    counts = [count_alias(a).lower() + "." for a in project.aliases().values()]
    out = {}
    for name, m in _mappings(g, project).items():
        sql = rolled.get(name) or str(m.get("transform_expr") or "")
        if m["status"] not in APPROVED or not sql or refdata.refs(sql) or business_rules.refs(sql):
            continue
        if whole_group(sql) or any(c in sql.replace("`", "").lower() for c in counts):
            out[name] = (m, sql)
    return out


def _values(g: Gaia, project: Project, plan: Plan, sql: str) -> str:
    cols, assets = source_columns(g, project), asset_by_alias(project)
    value, used = qualify_expr(sql, cols)
    keys = []
    for k in plan.keys:
        q, more = qualify_expr(k, cols)
        keys.append(q)
        used |= more
    where: list[str] = []
    narrowed: dict[str, list[str]] = {}
    for asset, cond, takes_rows in plan.filters:
        q, more = qualify_expr(
            business_rules.expand_refs(g.store, cond, lambda r: written(tuple(parts_of(r)[3:])), {}), cols
        )
        own = {assets[a].lower() for a in more} <= {asset}
        if asset != plan.driving.lower() and own and not takes_rows:
            narrowed.setdefault(asset, []).append(f"({q})")
        else:
            where.append(f"({q})")
            used |= more
    joins = [j for j in plan.joins if j["status"] != Status.REJECTED.value and not j.get("fan_out")]
    reach = {plan.driving.lower()}
    for _ in joins:  # an inner join leaves rows out, whether or not a column is read from its table
        reach |= {str(j["right_asset"]).lower() for j in joins if str(j["left_asset"]).lower() in reach}
    inner = {
        a
        for a in project.sources
        for j in joins
        if str(j["right_asset"]).lower() == a.lower() and j["join_type"] == "inner" and a.lower() in reach
    }
    needed = ({assets[a] for a in used} | inner) - {plan.driving}
    path = with_counts(join_path(joins, plan.driving, needed), counted_assets(project, used))
    frm = from_clause(g, project, plan.driving, path, narrowed=narrowed)
    key = "concat_ws('|', " + ", ".join(f"COALESCE(CAST({k} AS STRING), '<null>')" for k in keys) + ")"
    one = value if whole_group(value) else f"MAX({value})"
    return (
        f"SELECT {key} AS k, CAST({one} AS STRING) AS v, typeof({one}) AS t {frm}"
        + (f" WHERE {' AND '.join(where)}" if where else "")
        + f" GROUP BY {', '.join(keys)}"
    )


def compare(
    g: Gaia, project: Project, before: Plan, after: Plan, sql: str, instead: str | None = None
) -> tuple[int | None, int]:
    """(keys of both plans whose value differs, keys of both). ``instead``: the SQL under the new plan."""
    was = _values(g, project, before, sql)
    x, y = "TRY_CAST(a.v AS DOUBLE)", "TRY_CAST(b.v AS DOUBLE)"
    rounding = (  # counts, whole numbers, decimals and texts have to be exactly the same
        f"(a.t IN ('double', 'float') AND b.t IN ('double', 'float') "
        f"AND ABS({x} - {y}) <= {SAME_TOTAL} * GREATEST(ABS({x}), ABS({y})))"
    )
    try:
        now = _values(g, project, after, instead or sql)
        r = g.engine.sql(
            f"SELECT COUNT(*) AS n, SUM(CASE WHEN a.v <=> b.v OR {rounding} THEN 0 ELSE 1 END) AS d "
            f"FROM ({was}) a JOIN ({now}) b ON a.k = b.k"
        )[0]
    except Exception as e:
        log.info(
            "%s doesn't run under the new plan: %s", project.name, scrub_error(str(e).splitlines()[0], 200)
        )
        return None, 0
    if not int(r["n"] or 0) and int(g.engine.sql(f"SELECT COUNT(*) AS n FROM ({was})")[0]["n"] or 0):
        return None, 0  # no key is the same under both plans, so nothing was compared
    return int(r["d"] or 0), int(r["n"] or 0)


def changed(
    g: Gaia, project: Project, before: Plan | None, after: Plan | None
) -> dict[str, tuple[Changed, dict[str, Any], str]]:
    """The approved columns whose values the new plan changes."""
    if before is None or after is None or before.same_rows(after):
        return {}
    out = {}
    for name, (m, sql) in approved_over_rows(g, project).items():
        try:
            differ, total = compare(g, project, before, after, sql)
        except Exception as e:  # it didn't run before either: nothing to compare with
            log.info("can't compare %s: %s", name, scrub_error(str(e).splitlines()[0], 200))
            continue
        if differ is None or differ:
            out[name] = (Changed(str(m["target_column"]), differ, total), m, sql)
    return out


def say(entity: str, found: list[Changed]) -> str:
    return CHANGES + "; ".join(c.words(entity) for c in found) + "."


def note_on_join(g: Gaia, project: Project, join_id: str, before: Plan | None) -> None:
    """Write on a waiting join which approved columns it changes, compared with the plan before it."""
    cur = items.get_current(g.store, "map_join", join_id)
    if cur is None or cur["status"] not in items.WAITING or before is None:
        return
    put_on_join(
        g, project, cur, [c for c, _, _ in changed(g, project, before, plan_now(g, project)).values()]
    )


def put_on_join(
    g: Gaia, project: Project, row: dict[str, Any], found: list[Changed], *, asked: bool = False
) -> None:
    if not found:
        return
    impact = items.loads(row.get("row_impact_json"), {}) or {}
    impact["changes"] = say(project.entity, found) + (
        " Gaia asks you about it again below."
        if asked and len(found) == 1
        else " Gaia asks you about them again below."
        if asked
        else ""
    )
    fields = {"row_impact_json": items.dumps(impact)}
    items.set_fields(g.store, "map_join", row, fields, actor="rule:join-plan", action="recount")


def by_filter(g: Gaia, project: Project, asset_id: str, filter_sql: str, *, rows: bool = False) -> str:
    """What a new filter changes of the approved columns, in words, or ""."""
    if not approved_over_rows(g, project):
        return ""
    before = plan_now(g, project)
    if before is None:
        return ""
    after = replace(before, filters=[*before.filters, (asset_id.lower(), filter_sql, rows)])
    found = [c for c, _, _ in changed(g, project, before, after).values()]
    return say(project.entity, found) if found else ""


def reopen(g: Gaia, mapping: dict[str, Any]) -> None:
    items.set_status(
        g.store,
        "mapping",
        mapping,
        Status.SUPERSEDED,
        actor="rule:join-plan",
        actor_type=ActorType.SERVICE,
        extra={
            "review_note": "Gaia plans the rows of this table another way, so this would count something else."
        },
    )
