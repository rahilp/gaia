"""Which of the tables Gaia made itself count as data to work on.

A table built from an approved mapping or a matching plan was made for people, so it stays in without a pattern
naming its schema. What a pipeline writes beside it (its dev and production copies, the rows it set aside, its key
checks) is the pipeline's own: a pattern such as ``sales.*`` never takes those in, only their full name does."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from gaia.domain.assets import AssetRef, Scope
from gaia.domain.enums import Status
from gaia.domain.pipelines import PipelineSpec
from gaia.domain.scrub import scrub_error
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

_GONE = {Status.REJECTED.value, Status.RETIRED.value}


@dataclass(frozen=True)
class MadeTables:
    built: dict[str, str] = field(default_factory=dict)  # lower case -> the name as Gaia wrote it
    own: frozenset[str] = frozenset()  # lower case: copies only the pipelines and corrections use

    def takes_in(self, scope: Scope, asset_id: str) -> bool:
        """Whether Gaia works on this table under ``scope``. Leaving a table out always wins."""
        aid = asset_id.lower()
        if not Scope(include=["*"], exclude=scope.exclude).matches(aid):
            return False
        if aid in self.own:
            return aid in {p.lower() for p in scope.include}
        return aid in self.built or scope.matches(aid)

    def asked(self, scope: Scope) -> Scope:
        """``scope`` with the built tables named, to list tables with."""
        return Scope(include=[*scope.include, *self.built.values()], exclude=scope.exclude)

    def list(self, g: Gaia, scope: Scope) -> list[AssetRef]:
        """Every table there is that ``scope`` takes in."""
        return [a for a in g.collector.list_assets(self.asked(scope)) if self.takes_in(scope, a.asset_id)]


def made_tables(g: Gaia) -> MadeTables:
    from gaia.services.quality.correct import made_views

    built = _built(g)
    return MadeTables(built, frozenset((_pipelines_own(g) | made_views(g)) - set(built)))


def _built(g: Gaia) -> dict[str, str]:
    out: dict[str, str] = {}
    for table, done in (("gaia_map_artifacts", "published_at"), ("gaia_match_sets", "written_at")):
        if not g.store.table_exists(table):
            continue
        rows = g.store.select(table)
        gone = {str(r["target_object"]).lower() for r in rows if r.get("is_current") and r["status"] in _GONE}
        for r in rows:  # an earlier version that was written still stands while a newer one waits
            name = str(r.get("target_object") or "")
            if r.get(done) and name.count(".") == 2 and name.lower() not in gone:
                out[name.lower()] = name
    return out


def _pipelines_own(g: Gaia) -> set[str]:
    from gaia.services.pipelines.release import for_env

    if not g.store.table_exists("gaia_pipelines"):
        return set()
    out: set[str] = set()
    for r in g.store.select("gaia_pipelines"):  # every version: what an older one wrote is still there
        try:
            spec = PipelineSpec.model_validate_json(r["spec_json"])
            prod = for_env(g, spec, "prod")
        except Exception as e:  # one unreadable spec never hides the others
            log.warning("tables of pipeline %s: %s", r.get("pipeline_id"), scrub_error(e))
            continue
        homes = {f"{s.catalog}.{s.schema_}".lower() for s in (spec, prod)}
        homes |= {p.lower() for p in g.cfg.prod_schemas()}
        for d in spec.datasets:
            names = [d.quarantine_name()] if any(x.action == "quarantine" for x in d.expectations) else []
            # a landing table is loaded for people to use, and a job task writes the built table itself
            if d.kind not in ("temp_view", "files", "merge_task") and d.layer != "bronze":
                names.append(d.name)
            out |= {f"{home}.{n}".lower() for home in homes for n in names}
    return out
