"""Source schema pre-check (spec 12.9): runs before each scheduled update. A dropped or renamed column that an
approved mapping or join uses pauses the pipeline's job, raises a ``schema_change_blocked`` incident and asks
Mapping to propose a remap; the update doesn't run. Added columns are only reported."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.nested import table_and_column
from gaia.domain.pipelines import REF, PipelineSpec
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project, load_project
from gaia.services.mapping.reads import row_refs
from gaia.services.pipelines.draft import load_spec, running_spec
from gaia.services.pipelines.harvest import HarvestStats, _incident
from gaia.services.pipelines.release import deployed
from gaia.services.platform_writes import platform_write
from gaia.services.quality import correct

APPROVED = (Status.APPROVED.value, Status.PUBLISHED.value)


@dataclass
class PrecheckStats:
    blocked: dict[str, list[str]] = field(default_factory=dict)  # asset -> missing columns
    added: dict[str, list[str]] = field(default_factory=dict)
    paused: list[str] = field(default_factory=list)  # environments whose job was paused
    remap_requested: list[str] = field(default_factory=list)
    by_env: dict[str, dict[str, list[str]]] = field(default_factory=dict)  # deployed env -> what it misses

    @property
    def ok(self) -> bool:
        return not self.blocked

    def missing(self, env: str) -> dict[str, list[str]]:
        return self.by_env.get(env, {}) if self.by_env else self.blocked

    def stops(self, env: str) -> bool:
        """Whether something that ``env`` itself reads is gone."""
        return bool(self.missing(env))

    @property
    def stops_schedule(self) -> bool:
        """Only production runs on a schedule; before a release it is about whatever there is."""
        return self.stops("prod") if "prod" in self.by_env else not self.ok


def used_columns(g: Gaia, project_ids: list[str], *, ever: bool = False) -> dict[str, dict[str, str]]:
    """asset -> {column (lower): project name} for approved mappings and joins. ``ever``: with older versions."""

    def counts(r: dict[str, Any]) -> bool:
        if r["project_id"] not in project_ids:
            return False
        old = ever and r.get("reviewed_at") and r["status"] != Status.REJECTED.value
        return bool(old) or (bool(r["is_current"]) and r["status"] in APPROVED)

    only = {} if ever else {"is_current": True}
    names = {str(r["project_id"]): str(r["name"]) for r in g.store.select("gaia_map_projects")}
    out: dict[str, dict[str, str]] = {}
    projects: dict[str, Project | None] = {}
    for m in g.store.select("gaia_mappings", only):
        if not counts(m):
            continue
        pid = str(m["project_id"])
        if pid not in projects:
            projects[pid] = load_project(g, pid) if pid in names else None
        for ref in row_refs(m, projects[pid]):
            asset, col = table_and_column(ref)
            if asset and col:
                out.setdefault(asset, {})[col.lower()] = names.get(str(m["project_id"]), "")
    known = _profiled(g)
    for j in g.store.select("gaia_map_joins", only):
        if not counts(j):
            continue
        tokens = {t.lower() for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", str(j.get("condition_sql") or ""))}
        for asset in (j["left_asset"], j["right_asset"]):
            for col in tokens & known.get(str(asset), set()):
                out.setdefault(str(asset), {})[col] = names.get(str(j["project_id"]), "")
    return out


def running_columns(g: Gaia, spec: PipelineSpec) -> dict[str, dict[str, str]]:
    """The same for a version of the pipeline that runs: the columns its own code reads from each table, or from the
    corrected copy of it, among all that a mapping or join of its projects was ever approved to read. A newer mapping
    that isn't released yet changes nothing there, and a table that only an older version read doesn't count."""
    ever = used_columns(g, spec.project_ids, ever=True)
    reads: dict[str, set[str]] = {}
    for d in spec.datasets:
        for sql in (d.sql, *(f.sql for f in d.flows)):
            for table, cols in _reads(sql, ever).items() if sql else ():
                reads.setdefault(table, set()).update(cols)
    out: dict[str, dict[str, str]] = {}
    for asset, known in ever.items():
        copy = str((correct.corrected_row(g, asset) or {}).get("target_object") or "").lower()
        named = reads.get(asset.lower(), set()) | reads.get(copy, set())
        if mine := {c: p for c, p in known.items() if c in named}:
            out[asset] = mine
    return out


def _full(t: exp.Table) -> str:
    return f"{t.catalog}.{t.db}.{t.name}".lower() if t.catalog and t.db else ""


def _reads(sql: str, assets: Iterable[str]) -> dict[str, set[str]]:
    """Table -> the names of columns this SQL may read from it (all lower case). A column goes to the table its alias
    stands for. When the SQL doesn't say which table one is from, it counts for all of them: better one too many."""
    text = REF.sub(lambda m: m.group(2), sql)
    try:
        tree = sqlglot.parse_one(text, read="databricks")
    except sqlglot.errors.SqlglotError:
        plain, words = text.replace("`", "").lower(), set(re.findall(r"[a-z_][a-z0-9_]*", text.lower()))
        return {n: set(words) for a in assets if (n := a.lower()) in plain}
    within = {
        c.alias.lower(): {f for t in c.find_all(exp.Table) if (f := _full(t))} for c in tree.find_all(exp.CTE)
    }
    alias: dict[str, set[str]] = {}
    for t in tree.find_all(exp.Table):
        alias.setdefault(t.alias_or_name.lower(), set()).update(
            {f} if (f := _full(t)) else within.get(t.name.lower(), set())
        )
    for s in tree.find_all(exp.Subquery):
        if s.alias:
            inner = {f for t in s.find_all(exp.Table) if (f := _full(t))}
            inner |= {f for t in s.find_all(exp.Table) for f in within.get(t.name.lower(), set())}
            alias.setdefault(s.alias.lower(), set()).update(inner)
    out: dict[str, set[str]] = {f: set() for t in tree.find_all(exp.Table) if (f := _full(t))}
    for c in tree.find_all(exp.Column):
        names = [p.name.lower() for p in c.parts]
        for table in (alias.get(names[0]) if len(names) > 1 else None) or out:
            out[table].update(names)
    for j in tree.find_all(exp.Join):
        for name in j.args.get("using") or []:
            for cols in out.values():
                cols.add(name.name.lower())
    return out


def _profiled(g: Gaia) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in g.store.select("gaia_profiles"):
        out.setdefault(str(r["asset_id"]), set()).add(str(r["column_name"]).lower())
    return out


def precheck(g: Gaia, pid: str, *, actor: str = "gaia:pipe-precheck") -> PrecheckStats:
    stats = PrecheckStats()
    spec = load_spec(g, pid)
    # what runs in each environment, not a newer version that waits: a table it adds or leaves out changes nothing yet
    reads = {env: running_columns(g, running_spec(g, pid, env)) for env in deployed(g, pid)}
    used: dict[str, dict[str, str]] = {} if reads else used_columns(g, spec.project_ids)
    for one in reads.values():
        for asset, names in one.items():
            used.setdefault(asset, {}).update(names)
    known = _profiled(g)
    for asset, cols in sorted(used.items()):
        try:
            now = {c.name.lower() for c in g.collector.describe(AssetRef.parse(asset)).columns}
        except Exception:
            now = set()  # the table itself is gone
        missing = sorted(c for c in cols if c not in now)
        if missing:
            stats.blocked[asset] = missing
        added = sorted(now - known.get(asset, now))
        if added:
            stats.added[asset] = added
    for asset, new_cols in stats.added.items():
        items.audit(
            g.store,
            actor=actor,
            actor_type=ActorType.SERVICE,
            entity_type="source_schema",
            entity_id=asset,
            action="columns_added",
            after={"columns": new_cols, "pipeline": pid},
        )
    if not stats.blocked:
        return stats
    for env, mine in reads.items():
        stats.by_env[env] = {
            a: got for a, cols in stats.blocked.items() if (got := [c for c in cols if c in mine.get(a, {})])
        }
    ops = g.pipeline_ops
    for env, ref in deployed(g, pid).items():
        if not stats.stops(env):
            continue
        if ops is not None:  # always paused and logged, even when the incident is already open (D-131)
            with platform_write(
                g.store,
                actor=actor,
                entity_type="pipeline",
                entity_id=pid,
                op="pause_pipeline_job",
                target={"object": f"job {ref.job_id or ref.platform_id}", "kind": "job", "env": env},
                intended={"paused": True, "missing": stats.missing(env)},
            ) as w:
                ops.set_paused(ref, True)
                w.note(env=env, paused=True)
            stats.paused.append(env)
    projects = sorted({p for a, cols in stats.blocked.items() for c in cols if (p := used[a][c])})
    for name in projects:
        with platform_write(
            g.store,
            actor=actor,
            entity_type="pipeline",
            entity_id=pid,
            op="trigger_job",
            target={"object": "job gaia-map-propose", "kind": "job"},
            intended={"project": name},
        ) as w:
            run = g.runtime.trigger_job("gaia-map-propose", {"project": name})
            w.note(run_id=run)
        if run is not None:
            stats.remap_requested.append(name)
    key = ";".join(f"{a}:{','.join(c)}" for a, c in sorted(stats.blocked.items()))
    if not any(
        i["rule_id"] == key and i["status"] == "open"
        for i in (g.store.select("gaia_dq_incidents") if g.store.table_exists("gaia_dq_incidents") else [])
    ):
        lost = "; ".join(f"{AssetRef.parse(a).table}: {', '.join(c)}" for a, c in stats.blocked.items())
        _incident(
            g,
            HarvestStats(),
            actor=actor,
            run=f"precheck:{pid}:{items.now().strftime('%Y%m%dT%H%M%S')}",
            asset=next(iter(stats.blocked)),
            kind="schema_change_blocked",
            key=key,
            summary=f"{spec.name} is paused{'' if stats.stops_schedule else ' in dev'}: columns it reads are gone ({lost}).",
            cause="A source column used by an approved mapping or join was dropped or renamed.",
            action=(
                "Review the remap Mapping proposes"
                + (f" for {', '.join(projects)}" if projects else "")
                + ", approve the regenerated pipeline, then unpause its job."
            ),
        )
    return stats


def unpause(g: Gaia, pid: str, *, actor: str) -> list[str]:
    """After the remap is approved and the pipeline redeployed (or the column is back)."""
    stats = precheck(g, pid, actor=actor)
    if stats.stops_schedule:
        gone = stats.missing("prod" if "prod" in stats.by_env else "")
        raise RuntimeError("Columns are still missing: " + "; ".join(f"{a}: {c}" for a, c in gone.items()))
    out = []
    if g.pipeline_ops is not None:
        for env, ref in deployed(g, pid).items():
            if stats.stops(env):  # dev alone still misses something
                continue
            with platform_write(
                g.store,
                actor=actor,
                actor_type=ActorType.USER if "@" in actor else ActorType.SERVICE,
                entity_type="pipeline",
                entity_id=pid,
                op="resume_pipeline_job",
                target={"object": f"job {ref.job_id or ref.platform_id}", "kind": "job", "env": env},
                intended={"paused": False},
            ) as w:
                g.pipeline_ops.set_paused(ref, False)
                w.note(env=env, paused=False)
            out.append(env)
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="pipeline",
        entity_id=pid,
        action="unpause",
        after={"envs": out},
    )
    return out
