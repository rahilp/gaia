"""What an engineer or admin of some tables only may work on.

A role can be given for some tables (``sales.*.*``). A mapping, a pipeline and a job aren't one table, so this says
which tables each of them is about. The work on it takes the role on all of them, or on the table it fills."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from gaia.services import items
from gaia.services.container import Gaia

# Gaia jobs that can do their work for some tables. Every other job looks at all of them.
PER_TABLE = ("gaia-core-infer-meanings", "gaia-dq-draft", "gaia-dq-run")


def of_project(g: Gaia, project_id: str) -> tuple[list[str], list[str]]:
    """(the tables a mapping reads, the names of the table it fills). Both empty when Gaia doesn't know it."""
    from gaia.services.mapping.project import load_project

    try:
        p = load_project(g, project_id)
    except KeyError:
        return [], []
    names = [p.model.existing_table, p.model.target_schema and f"{p.model.target_schema}.{p.model.target}"]
    built = g.store.select("gaia_map_artifacts", {"project_id": p.project_id, "is_current": True})
    names += [str(r["target_object"]) for r in built if r.get("target_object")]
    return [str(x) for x in p.sources], [str(x) for x in names if x]


def of_matching(g: Gaia, wanted: str) -> list[str]:
    """The tables of one set of matching rules, or of a thing to match that has no rules yet."""
    from gaia.services.matching import draft, sets

    row = items.get_current(g.store, sets.ITEM, wanted)
    if row is not None:
        plan = items.loads(row.get("plan_json"), {}) or {}
        return [str(s.get("asset")) for s in plan.get("sources") or []]
    found = g.store.select(sets.THINGS, {"thing_id": wanted})
    return [str(t["table"]) for r in found for t in draft.thing_of(r)["tables"]]


def of_pipeline(g: Gaia, pid: str) -> list[tuple[list[str], list[str]]]:
    """The same as ``of_project`` for everything a pipeline loads. A system that is connected has the schema it
    lands in, as a table there."""
    if pid.startswith("src:"):
        row = items.get_current(g.store, "source_system", pid) or {}
        return [(lands_in(str(row.get("lands_in") or "")), [])]
    out = [of_project(g, x) for x in projects_of(g, pid)]
    if not out:
        here = g.store.select("gaia_pipeline_sources", {"pipeline_id": pid, "is_current": True})
        out = [([str(r["asset_id"]) for r in here], [])]
    return out


def projects_of(g: Gaia, pid: str, *, ever: bool = False) -> list[str]:
    """The mappings a pipeline loads. ``ever``: also those of its earlier versions, whose rows can still be there."""
    rows = g.store.select("gaia_pipelines", {"pipeline_id": pid, **({} if ever else {"is_current": True})})
    return list(dict.fromkeys(str(x) for r in rows for x in items.loads(r.get("project_ids_json"), []) or []))


def lands_in(schema: str) -> list[str]:
    return [f"{schema.strip()}.new_table"] if schema.strip() else []


def missing(covers: Any, parts: Iterable[tuple[list[str], list[str]]]) -> list[str] | None:
    """The tables the role doesn't cover. None when Gaia can't tell what the work is about, which isn't a yes."""
    out: list[str] = []
    known = False
    for reads, fills in parts:
        known = known or bool(reads or fills)
        if not any(covers(x) for x in fills):
            out += [x for x in reads if not covers(x)] or (fills if not reads else [])
    return list(dict.fromkeys(out)) if known else None
