"""When a changed mapping no longer fits the grouping (D-222's roll-up), found when it is saved.

A table that groups its source rows can only hold what is the same in every row of a group, or worked out over them.
Until now a person could save SQL that is neither, and learned it from code that couldn't be written, with a JSON box
as the way on. Now the save stops, says which column it is, and offers the grouping that fits, to accept with one
button (``services/leftout.LookFirst`` works the same way)."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import business_rules, items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.mapping.project import Project, load_project

log = logging.getLogger(__name__)
LIVE = (*items.WAITING, *APPROVED)
_agreed: ContextVar[bool] = ContextVar("gaia_regroup_agreed", default=False)


@dataclass
class Change:
    column: str
    sql: str
    group: bool  # one more thing the rows are grouped by; False: worked out over the rows of a group
    was: str = ""  # what it takes the place of in the grouping


@dataclass
class Regroup:
    """The grouping that fits what the mappings say now."""

    aggregation_id: str
    entity: str
    changes: list[Change]
    group_by: list[str]
    aggregates: list[dict[str, Any]]

    def edits(self) -> dict[str, Any]:
        return {
            "group_by_json": items.dumps(self.group_by),
            "aggregates_json": items.dumps(self.aggregates),
        }


class NotGrouped(ValueError):
    """Raised instead of saving a mapping the grouping has no place for. Saving it again inside ``agreed()``, which the
    window's own button does, changes the grouping with it."""

    def __init__(self, fix: Regroup) -> None:
        super().__init__(f"{fix.changes[0].column} doesn't fit how the rows are grouped.")
        self.fix = fix

    @contextmanager
    def agreed(self) -> Iterator[None]:
        token = _agreed.set(True)
        try:
            yield
        finally:
            _agreed.reset(token)


def is_agreed() -> bool:
    return _agreed.get()


def project_of(g: Gaia, row: Mapping[str, Any]) -> Project:
    """The project, narrowed to the branch the mapping belongs to."""
    from gaia.services.mapping.union import union_branches

    project = load_project(g, str(row["project_id"]))
    if not (branch := row.get("branch_id")):
        return project
    return next((b for b in union_branches(g, project) if b.item_prefix == str(branch)), project)


def _grouping(g: Gaia, project: Project) -> dict[str, Any] | None:
    from gaia.services.mapping.grain import aggregation_id

    if not g.store.table_exists("gaia_map_aggregations"):
        return None
    agg = items.get_current(g.store, "map_aggregation", aggregation_id(project))
    return agg if agg is not None and agg["status"] in LIVE else None


def fix_for(
    g: Gaia, project: Project, edited: Mapping[str, Mapping[str, Any]] | None = None
) -> Regroup | None:
    """What has to change in the grouping, or None when every column fits. ``edited``: mapping id -> the row as it is
    about to be saved. Reads Gaia's own tables only, except for a column that doesn't fit: whether its value is the
    same within a group is then measured."""
    from gaia.services.mapping import refdata
    from gaia.services.mapping.codegen import _over, expand_rules
    from gaia.services.mapping.grain import rolled_up, whole_group
    from gaia.services.mapping.listrows import source_columns
    from gaia.services.mapping.sqlbuild import ExprError, qualify_expr

    agg = _grouping(g, project)
    if agg is None:
        return None
    by_alias = source_columns(g, project)
    branch = project.item_prefix if project.branch else None

    def sql_of(m: Mapping[str, Any]) -> str:
        """The mapping's SQL as the code has it, or "" for one that fills nothing or that the code refuses itself."""
        typed = (
            (edited or {}).get(str(m["mapping_id"]), {}).get("transform_expr")
        )  # it had no source until now
        if (m.get("transform_type") == "unmapped" and not typed) or not m.get("transform_expr"):
            return ""
        try:
            x = expand_rules(g, project, str(m["transform_expr"]), "mapping", str(m["mapping_id"]))
            return qualify_expr(refdata.expand(g.store, x, live=True, system=project.branch), by_alias)[0]
        except (ExprError, business_rules.RuleNotUsable, refdata.RefNotUsable):
            return ""

    rows = {
        str(m["target_column"]).lower(): {**m, **(edited or {}).get(str(m["mapping_id"]), {})}
        for m in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True})
        if m.get("branch_id") == branch
        and (m["status"] in APPROVED or str(m["mapping_id"]) in (edited or {}))
    }
    said = [str(x) for x in items.loads(agg["group_by_json"], []) or []]
    try:
        group = {x: qualify_expr(x, by_alias)[0] for x in said}
    except ExprError:
        return None  # the grouping itself can't be read: its own page says so
    aggregates = list(items.loads(agg["aggregates_json"], []) or [])
    done = {str(a["target_column"]).lower() for a in aggregates}
    done |= set(rolled_up(g, project, agg))
    now = {k: q for k, m in rows.items() if k not in done and (q := sql_of(m))}
    loose = [
        c
        for c in project.model.columns
        if (gives := now.get(c.name.lower()))
        and not _over(gives, list(group.values()))
        and gives not in group.values()
    ]
    if not loose:
        return None
    changes = []
    for c in loose:
        name = c.name.lower()
        new, stored = now[name], str(rows[name]["transform_expr"])
        # what the column was grouped by until now goes, when no other column needs it
        old = _was(g, rows[name], group, by_alias)
        rest = {k: v for k, v in group.items() if k != old}
        others = [v for k, v in now.items() if k != name and k not in {x.name.lower() for x in loose}]
        if old and all(v in rest.values() or _over(v, list(rest.values())) for v in others):
            group = rest
        else:
            old = ""
        if c.business_key or (not whole_group(stored) and _settled(g, project, new, list(group.values()))):
            group[new] = new
            changes.append(Change(c.name, new, True, old))
            continue
        sql, note = (
            (stored, "from the mapping") if whole_group(stored) else _over_a_group(c, rows[name], stored)
        )
        aggregates.append({"target_column": c.name, "expr": sql, "note": note})
        changes.append(Change(c.name, sql, False, old))
    return Regroup(str(agg["aggregation_id"]), project.entity, changes, list(group), aggregates)


def _was(
    g: Gaia,
    row: Mapping[str, Any],
    group: dict[str, str],
    by_alias: dict[str, set[str]],
) -> str:
    """The entry of the grouping that an earlier version of this mapping put there, or ""."""
    from gaia.services.mapping.sqlbuild import ExprError, qualify_expr

    for m in items.history(g.store, "mapping", str(row["mapping_id"])):
        if not m.get("transform_expr"):
            continue
        try:
            q = qualify_expr(str(m["transform_expr"]), by_alias)[0]
        except ExprError:
            continue
        if entry := next((k for k, v in group.items() if v == q), ""):
            return entry
    return ""


def _over_a_group(c: Any, row: Mapping[str, Any], sql: str) -> tuple[str, str]:
    from gaia.domain.nested import table_and_column
    from gaia.services.mapping.grain import NUMERIC, _over_rows

    refs = items.loads(row.get("source_refs_json"), []) or []
    src = table_and_column(str(refs[0]))[1] if refs else c.name
    expr, note, check = _over_rows(c.name, src, c.type.lower().startswith(NUMERIC), sql)
    return expr, check or note


def main_source(g: Gaia, project: Project) -> str:
    """The table the target takes its rows from."""
    from gaia.services.mapping.grain import branch_id

    row = items.get_current(g.store, "map_branch", branch_id(project))
    return str(row["driving_asset"]) if row else project.sources[0]


def try_out(g: Gaia, row: Mapping[str, Any], sql: str) -> dict[str, Any]:
    """A person's SQL for a column, run on a sample like a draft's, before it is saved. Raises ``ValueError`` when it
    doesn't run on the data; what can't be tried here is left to the check of the code."""
    from gaia.domain.scrub import no_access
    from gaia.services.mapping.candidates import load_sources
    from gaia.services.mapping.grain import whole_group
    from gaia.services.mapping.joins import current_joins
    from gaia.services.mapping.propose import validate_sample

    project = project_of(g, row)
    column = project.model.column(str(row["target_column"]))
    if column is None:
        return {}
    val = validate_sample(
        g, project, main_source(g, project), current_joins(g, project), load_sources(g, project), column, sql
    )
    if val.get("compiled"):
        return {} if whole_group(sql) else val
    if "expr" in val and not no_access(ValueError(str(val.get("error")))):
        raise ValueError(f"Gaia tried this SQL on your data and it doesn't run: {val.get('error')}")
    return {}


def try_again(g: Gaia, row: Mapping[str, Any]) -> dict[str, Any]:
    """A draft whose SQL didn't run when it was written, tried once more before it is approved: what it reads or joins
    can be there by now. Returns the new result to keep with it, or raises ``ValueError`` when it still doesn't run."""
    from gaia.domain.scrub import no_access
    from gaia.services.mapping.candidates import load_sources
    from gaia.services.mapping.joins import current_joins
    from gaia.services.mapping.propose import validate_sample

    sql, was = str(row.get("transform_expr") or "").strip(), items.loads(row.get("validation_json"), {}) or {}
    if not sql or was.get("compiled") is not False or row.get("transform_type") == "unmapped":
        return {}
    project = project_of(g, row)
    column = project.model.column(str(row["target_column"]))
    if column is None:
        return {}
    val = validate_sample(
        g, project, main_source(g, project), current_joins(g, project), load_sources(g, project), column, sql
    )
    if not val.get("compiled"):
        if no_access(ValueError(str(val.get("error")))):
            return {}  # says nothing about the formula
        raise ValueError(
            f"Gaia tried the formula of {column.name} on your data again and it doesn't run: "
            f"{str(val.get('error')).rstrip('.')}. Change the formula or choose another column first."
        )
    rest = {k: v for k, v in was.items() if k not in ("compiled", "error", "expr")}
    return {
        "validation_json": items.dumps({**rest, **val}),
        "sample_null_rate": val.get("null_rate"),
        "sample_type_ok": val.get("type_ok"),
    }


def _settled(g: Gaia, project: Project, sql: str, group_by: list[str]) -> bool:
    """Whether the value is the same in every row of a group, so grouping by it too makes no more rows."""
    from gaia.services.mapping.joins import current_joins
    from gaia.services.mapping.reads import reads
    from gaia.services.mapping.sqlbuild import (
        ExprError,
        asset_by_alias,
        counted_assets,
        from_clause,
        join_path,
        with_counts,
    )

    driving = main_source(g, project)
    asset = asset_by_alias(project)
    read = {r.alias for x in [sql, *group_by] for r in reads(x) if r.alias in asset}
    needed = {asset[a] for a in read} - {driving}
    try:
        path = join_path(current_joins(g, project), driving, needed)
        frm = from_clause(g, project, driving, with_counts(path, counted_assets(project, read)))
    except (ExprError, StopIteration):
        return False
    try:
        got = g.engine.sql(
            f"SELECT MAX(n) AS n FROM (SELECT COUNT(DISTINCT {sql}) + MAX(CASE WHEN ({sql}) IS NULL THEN 1 ELSE 0 END) "
            f"AS n {frm} GROUP BY {', '.join(group_by) or '1=1'}) each_group"
        )[0]
    except (
        Exception
    ) as e:  # the app may read less than Gaia's jobs do: then one value is picked, and it says so
        log.warning("couldn't measure %s within a group: %s", sql, scrub_error(e))
        return False
    return int(got["n"] or 0) <= 1


def save(g: Gaia, review: Any, actor: Any, fix: Regroup, note: str) -> None:
    """The grouping as agreed. One that is approved gets a new approved version; one that still waits is changed and
    goes on waiting."""
    row = review.get("map_aggregation", fix.aggregation_id)
    if row["status"] in APPROVED:
        review.change("map_aggregation", fix.aggregation_id, actor, edits=fix.edits(), note=note)
        return
    items.add_version(
        g.store,
        "map_aggregation",
        row,
        {**row, **fix.edits(), "proposed_by": f"user:{actor.name}", "proposed_at": items.now()},
        actor=actor.name,
        actor_type=ActorType.USER,
        action="edit:aggregation",
    )
