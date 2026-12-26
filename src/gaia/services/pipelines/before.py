"""What a release does to the tables that are in production, worked out before anyone presses the button: the tables
it doesn't build any more, and the values it changes in rows that are there."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from gaia.domain.assets import AssetRef
from gaia.domain.pipelines import Dataset, PipelineSpec
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.governance import _job_principal
from gaia.services.mapping import sqlchange
from gaia.services.pipelines.change import _fills, _once, _targets
from gaia.services.pipelines.draft import running_spec
from gaia.services.pipelines.hidden import CantCompare, Hidden
from gaia.services.pipelines.release import deployed, for_env, next_spec
from gaia.services.profiling import _q

log = logging.getLogger(__name__)


@dataclass
class Going:
    """A table in production that the new version doesn't build. ``rows`` None: Gaia couldn't count them."""

    table: str
    rows: int | None = None
    tables: list[str] | None = None  # that were filled from it lately; None: Gaia couldn't read that
    people: list[str] | None = None  # who queried it lately; None: the same
    days: int = 0
    kpis: list[str] = field(default_factory=list)
    job: bool = False  # a SQL job writes into it, and not a pipeline


@dataclass
class Changing:
    """A column that gets another value in rows that are in production now."""

    table: str
    column: str
    rows: int  # that get another value
    of: int  # rows that are in both
    why_not: str = ""  # Gaia can't compare the table (``column`` is empty then), and why


def _versions(g: Gaia, pid: str) -> tuple[PipelineSpec, PipelineSpec] | None:
    """(what runs in production, the version that would be released), or None when nothing runs there."""
    if "prod" not in deployed(g, pid):
        return None
    return running_spec(g, pid, "prod"), next_spec(g, pid)


def _place(g: Gaia, spec: PipelineSpec, env: str, d: Dataset) -> AssetRef:
    if d.kind == "merge_task" and d.target:
        return AssetRef.parse(d.target)
    at = for_env(g, spec, env)
    return AssetRef(catalog=at.catalog, schema_=at.schema_, table=d.name)


def going(g: Gaia, pid: str) -> list[Going]:
    """The tables that leave the pipeline with the newest version. Databricks keeps such a table: the next run marks
    it inactive, people can still read it, and nothing loads it any more (docs, 2026-12-26)."""
    if (both := _versions(g, pid)) is None:
        return []
    now, new = both
    own = {_place(g, now, "prod", d).asset_id.lower() for d in now.published()}
    stay, out = _targets(new), []
    for name, d in sorted(_targets(now).items()):
        if name in stay:
            continue
        at = _place(g, now, "prod", d)
        x = Going(at.asset_id, job=d.kind == "merge_task", days=g.cfg.context.query_history_days)
        try:
            x.rows = int(g.engine.sql(f"SELECT COUNT(*) AS n FROM {g.engine.table_name(at)}")[0]["n"])
        except Exception as e:
            log.info("couldn't count %s: %s", at, scrub_error(e, 200))
        try:
            lin = getattr(g.collector, "tables_beside", g.collector.lineage)(at)
            x.tables = (
                None if lin.unread else sorted(t for t in lin.downstream_tables if t.lower() not in own)
            )
        except Exception as e:
            log.info("couldn't read what is filled from %s: %s", at, scrub_error(e, 200))
        try:
            jobs = {_job_principal(g).lower()}
            who = {str(q.executed_by) for q in g.collector.query_history(at, x.days) if q.executed_by}
            x.people = sorted(w for w in who if w.lower() not in jobs)
        except Exception as e:
            log.info("no query history for %s: %s", at, scrub_error(e, 200))
        if g.store.table_exists("gaia_kpis"):
            x.kpis = sorted(
                str(k["name"])
                for k in g.store.select("gaia_kpis", {"is_current": True})
                if str(k.get("source_asset") or "").lower() == at.asset_id.lower()
                and k["status"] in (*items.WAITING, "approved", "published")
            )
        out.append(x)
    return out


def changing(g: Gaia, pid: str) -> list[Changing]:
    """The columns whose formula changed, with how many rows of production get another value. Dev has this version's
    result, so the two tables are compared by their key. Only counts: no value leaves the tables. A table that keeps
    the rows it has until someone rebuilds it is left out, and so is a masked column, which reads the same for all."""
    if (both := _versions(g, pid)) is None:
        return []
    now, new = both
    was, out, masks = _targets(now), [], Hidden(g, now.catalog)
    for name, n in sorted(_targets(new).items()):
        d = was.get(name)
        keys = n.keys or _keys(g, n)
        if d is None or n.kind == "merge_task" or _once(n) or not keys:
            continue
        a, b = _fills(now, name), _fills(new, name)
        cols = {c for step in b if step in a for c in sqlchange.refilled(a[step], b[step])}
        prod, dev = _place(g, now, "prod", d), _place(g, new, "dev", n)
        try:
            there = [{c.name.lower() for c in g.collector.describe(t).columns} for t in (prod, dev)]
            masks.coded(prod, d)
            masks.coded(dev, n)
            masked = masks.of(prod) | masks.of(dev)
            both_have = there[0] & there[1]
            cols = {c for c in cols if c.lower() in both_have - masked - {k.lower() for k in keys}}
            if not cols or not {k.lower() for k in keys} <= both_have:
                continue
            order = sorted(cols)
            counts = ", ".join(
                f"COUNT_IF(NOT (p.{_q(c)} <=> d.{_q(c)})) AS c{i}" for i, c in enumerate(order)
            )
            on = " AND ".join(f"p.{_q(k)} <=> d.{_q(k)}" for k in keys)
            if "__end_at" in both_have:
                on += " AND p.`__END_AT` IS NULL AND d.`__END_AT` IS NULL"
            sql = (
                f"SELECT COUNT(*) AS n, {counts} FROM {g.engine.table_name(prod)} AS p "
                f"JOIN {g.engine.table_name(dev)} AS d ON {on}"
            )
            masks.stops(sql, keys)
            row = g.engine.sql(sql)[0]
        except CantCompare as e:
            out.append(Changing(name, "", 0, 0, str(e)))
            continue
        except Exception as e:  # the release window still says which formulas changed
            log.info("couldn't compare %s with %s: %s", prod, dev, scrub_error(e, 200))
            continue
        total = int(row["n"] or 0)
        out += [Changing(name, c, k, total) for i, c in enumerate(order) if (k := int(row[f"c{i}"] or 0))]
    return out


def _keys(g: Gaia, d: Dataset) -> list[str]:
    """The key of the mapping that fills the table: a table that is made again on each run doesn't name one."""
    from gaia.services.mapping.project import load_project

    try:
        project = load_project(g, str(d.properties.get("gaia.mapping_project") or ""))
    except (KeyError, ValueError):
        return []
    return [c.name for c in project.model.business_keys]
