"""Dataset rules after each pipeline update (spec 12.7): uniqueness, freshness, row counts and
referential rules can't be row expectations, so gaia-dq-run checks them on the loaded tables with run id
``pipe:<update_id>``; results move the Quality scores like any run."""

from __future__ import annotations

from dataclasses import dataclass, field

from gaia.domain.assets import AssetRef
from gaia.services.container import Gaia
from gaia.services.pipelines.draft import running_spec
from gaia.services.quality.run import evaluate_and_record

PIPE_PREFIX = "pipe:"


@dataclass
class CheckStats:
    run_id: str
    tables: int = 0
    rules: int = 0
    failed: list[str] = field(default_factory=list)  # "<table>: <rule>"
    errors: list[str] = field(default_factory=list)
    governance: list[str] = field(default_factory=list)  # quarantine tags and purge outcomes (D-126)


def _env(g: Gaia, pid: str, update_id: str, there: list[str]) -> str:
    """Where the update ran. The scheduled job doesn't say, and only production has a schedule."""
    for r in g.store.select("gaia_pipeline_runs", {"pipeline_id": pid, "update_id": update_id}, limit=1):
        return str(r["env"])
    return "prod" if "prod" in there else "dev"


def post_update(g: Gaia, pid: str, update_id: str) -> CheckStats:
    """The checks of the version that ran, on the tables it filled: production's own, not the ones in dev."""
    from gaia.services.pipelines import governance
    from gaia.services.pipelines.release import deployed, for_env

    stats = CheckStats(run_id=PIPE_PREFIX + update_id)
    there = list(deployed(g, pid))
    env = _env(g, pid, update_id, there)
    for one in there or [env]:  # quarantine tags and purge (D-126)
        stats.governance += governance.apply(g, running_spec(g, pid, one), update_id, one)
    spec = for_env(g, running_spec(g, pid, env), env)
    only = set(spec.post_update_rules)
    if not only:
        return stats
    for d in spec.published():
        if not d.target:
            continue
        built = (
            AssetRef.parse(d.target)  # a SQL job writes into the table that is there
            if d.kind == "merge_task"
            else AssetRef(catalog=spec.catalog, schema_=spec.schema_, table=d.name)
        )
        try:
            ev = evaluate_and_record(
                g, AssetRef.parse(d.target), stats.run_id, table=g.engine.table_name(built), only=only
            )
        except Exception as e:
            stats.errors.append(f"{d.name}: {str(e).splitlines()[0][:200]}")
            continue
        if not ev.results:
            continue
        stats.tables += 1
        stats.rules += len(ev.results)
        stats.failed += [f"{d.name}: {r.rule_id}" for r in ev.results if not r.passed]
    return stats
