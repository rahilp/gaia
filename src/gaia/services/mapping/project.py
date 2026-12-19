"""Mapping projects: a target model plus its source assets (spec 10.2)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.mapping import TargetModel, load_target_model
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED


@dataclass
class Project:
    project_id: str
    name: str
    model: TargetModel
    sources: list[str]  # asset ids
    created_by: str
    branch: str | None = None  # source system of a union branch (spec 10.8 #5); None = one branch
    keep_null_keys: bool = False  # pipelines quarantine rows without a business key instead (12.11)

    @property
    def entity(self) -> str:
        return self.model.target

    @property
    def item_prefix(self) -> str:
        """Prefix of this branch's item ids: the project id, plus the system for a union branch."""
        return f"{self.project_id}:{self.branch}" if self.branch else self.project_id

    def for_branch(self, system: str, sources: list[str]) -> Project:
        return Project(
            self.project_id, self.name, self.model, sources, self.created_by, system, self.keep_null_keys
        )

    def aliases(self) -> dict[str, str]:
        """asset_id -> SQL alias: the table name, or schema_table when two sources share a table name."""
        refs = [AssetRef.parse(a) for a in self.sources]
        tables = [r.table.lower() for r in refs]
        return {
            r.asset_id: (
                r.table.lower()
                if tables.count(r.table.lower()) == 1
                else f"{r.schema_.lower()}_{r.table.lower()}"
            )
            for r in refs
        }


def create_project(g: Gaia, name: str, target_yaml: str, sources: list[str], actor: str) -> Project:
    model = load_target_model(target_yaml)
    known = {str(a["asset_id"]).lower(): str(a["asset_id"]) for a in g.store.select("gaia_assets")}
    resolved = []
    for s in sources:
        if s.lower() not in known:
            raise ValueError(f"source {s} is not a discovered asset; run discover first")
        resolved.append(known[s.lower()])
    if not resolved:
        raise ValueError("a mapping project needs at least one source")
    existing = g.store.select("gaia_map_projects", {"name": name})
    pid = str(existing[0]["project_id"]) if existing else items.new_id()
    row = {
        "project_id": pid,
        "name": name,
        "target_model_yaml": target_yaml,
        "sources_json": json.dumps(resolved),
        "created_by": actor,
        "created_at": items.now(),
    }
    if existing:
        g.store.update(
            "gaia_map_projects", {k: v for k, v in row.items() if k != "project_id"}, {"project_id": pid}
        )
        g.store.delete("gaia_map_target_columns", {"project_id": pid})
    else:
        g.store.insert("gaia_map_projects", [row])
    g.store.insert(
        "gaia_map_target_columns",
        [
            {
                "project_id": pid,
                "target_entity": model.target,
                "target_column": c.name,
                "data_type": c.type,
                "description": c.description,
                "required": c.required,
                "is_business_key": c.business_key,
                "null_policy": c.null_policy,
                "default_value": c.default,
            }
            for c in model.columns
        ],
    )
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="map_project",
        entity_id=pid,
        action="update" if existing else "create",
        after={"name": name, "sources": resolved},
    )
    return Project(pid, name, model, resolved, actor)


def load_project(g: Gaia, project: str) -> Project:
    rows = g.store.select("gaia_map_projects", {"project_id": project}) or g.store.select(
        "gaia_map_projects", {"name": project}
    )
    if not rows:
        raise KeyError(f"no mapping project {project}")
    r = rows[0]
    return Project(
        str(r["project_id"]),
        str(r["name"]),
        load_target_model(r["target_model_yaml"]),
        json.loads(r["sources_json"]),
        str(r["created_by"]),
    )


def list_projects(g: Gaia) -> list[Project]:
    """Active projects (archived ones are skipped by the scheduled jobs)."""
    return [
        load_project(g, str(r["project_id"]))
        for r in g.store.select("gaia_map_projects", order_by="name")
        if r.get("status") != "archived"
    ]


def set_project_status(g: Gaia, project_id: str, status: str | None, actor: str) -> int:
    """Archive (status "archived") or restore (None) a project. Archiving rejects its waiting proposals,
    which can be reopened; tables Gaia already wrote stay as they are."""
    if not g.store.select("gaia_map_projects", {"project_id": project_id}):
        raise KeyError(f"no mapping project {project_id}")
    g.store.update("gaia_map_projects", {"status": status}, {"project_id": project_id})
    closed = 0
    if status == "archived":
        for item_type, table in (
            ("mapping", "gaia_mappings"),
            ("map_join", "gaia_map_joins"),
            ("map_artifact", "gaia_map_artifacts"),
        ):
            for r in g.store.select(table, {"project_id": project_id, "is_current": True}):
                if r["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value):
                    items.set_status(
                        g.store,
                        item_type,
                        r,
                        Status.REJECTED,
                        actor=actor,
                        extra={
                            "reviewer": actor,
                            "reviewed_at": items.now(),
                            "review_note": "project archived",
                        },
                    )
                    closed += 1
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="map_project",
        entity_id=project_id,
        action="archive" if status == "archived" else "restore",
        after={"closed_proposals": closed},
    )
    return closed


def source_meanings(g: Gaia, asset_id: str) -> dict[str, dict[str, Any]]:
    """Approved meanings, else current proposals (same rule as Quality drafting, DECISIONS D-013)."""
    out: dict[str, dict[str, Any]] = {}
    for r in g.store.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True}):
        if r["status"] in APPROVED or r["status"] in (Status.PROPOSED.value, Status.NEEDS_OWNER.value):
            out[str(r["column_name"]).lower()] = r
    return out


def ensure_meanings(g: Gaia, project: Project, run_id: str | None) -> list[str]:
    """Spec 10.3 step 1: sources without meanings get inferred first. Returns the assets inferred."""
    from gaia.services.discovery import profile_assets
    from gaia.services.meanings import infer_meanings

    missing = [a for a in project.sources if not source_meanings(g, a)]
    if missing:
        profile_assets(g, missing, run_id=run_id)
        infer_meanings(g, missing, run_id=run_id)
    return missing
