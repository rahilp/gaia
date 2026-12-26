"""Mapping projects: a target model plus its source assets (spec 10.2)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Role, Status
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
    # Pipelines only (D-199): (business key column, condition on the target's columns) for each check that
    # takes rows without that key out of the load. A row that meets one is no one's duplicate: it is neither
    # ranked against other rows nor merged with them, so the check sees every such row as it arrived.
    no_key: tuple[tuple[str, str], ...] = ()

    @property
    def entity(self) -> str:
        return self.model.target

    @property
    def item_prefix(self) -> str:
        """Prefix of this branch's item ids: the project id, plus the system for a union branch."""
        return f"{self.project_id}:{self.branch}" if self.branch else self.project_id

    def for_branch(self, system: str, sources: list[str]) -> Project:
        return Project(
            self.project_id,
            self.name,
            self.model,
            sources,
            self.created_by,
            system,
            self.keep_null_keys,
            self.no_key,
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


VERSIONS = "gaia_map_project_versions"


def _columns(model: TargetModel, pid: str) -> list[dict[str, Any]]:
    return [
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
    ]


def _snapshot(row: dict[str, Any], columns: list[dict[str, Any]]) -> dict[str, Any]:
    """What a version records: the project fields and its target columns."""
    return {
        "name": row.get("name"),
        "target_model_yaml": row.get("target_model_yaml"),
        "sources": json.loads(row["sources_json"]) if row.get("sources_json") else [],
        "status": row.get("status"),
        "target_columns": [{k: v for k, v in c.items() if k != "project_id"} for c in columns],
    }


def _append_version(
    g: Gaia, pid: str, version: int, snap: dict[str, Any], *, action: str, actor: str, at: Any, **kw: Any
) -> None:
    if not g.store.table_exists(VERSIONS):
        return
    g.store.insert(
        VERSIONS,
        [
            {
                "project_id": pid,
                "version": version,
                "name": snap["name"],
                "target_model_yaml": snap["target_model_yaml"],
                "sources_json": json.dumps(snap["sources"]),
                "target_columns_json": json.dumps(snap["target_columns"], default=str),
                "status": snap["status"],
                "action": action,
                "changed_by": actor,
                "changed_at": at,
                "ai_call_id": kw.get("ai_call_id"),
                "note": kw.get("note"),
            }
        ],
    )


def create_project(
    g: Gaia,
    name: str,
    target_yaml: str,
    sources: list[str],
    actor: str,
    *,
    ai_call_id: str | None = None,
) -> Project:
    """Create a project, or save a new version of the one with this name (D-136). The creator and creation
    time are kept; every save appends to gaia_map_project_versions and its audit row carries before/after."""
    model = load_target_model(target_yaml)
    known = {str(a["asset_id"]).lower(): str(a["asset_id"]) for a in g.store.select("gaia_assets")}
    resolved = []
    for s in sources:
        if s.lower() not in known:
            raise ValueError(f"source {s} is not a discovered asset; run discover first")
        resolved.append(known[s.lower()])
    if not resolved:
        raise ValueError("a mapping project needs at least one source")
    if model.one_row_per:
        from gaia.services.mapping.listrows import list_rows

        list_rows(g, Project("", name, model, resolved, actor))  # refused here, not when it is proposed
    existing = g.store.select("gaia_map_projects", {"name": name})
    prev = existing[0] if existing else None
    pid = str(prev["project_id"]) if prev else items.new_id()
    at = items.now()
    version = int((prev or {}).get("version") or (1 if prev else 0)) + 1
    row: dict[str, Any] = {
        "project_id": pid,
        "name": name,
        "target_model_yaml": target_yaml,
        "sources_json": json.dumps(resolved),
        "created_by": prev["created_by"] if prev else actor,
        "created_at": prev["created_at"] if prev else at,
        "version": version,
        "updated_by": actor,
        "updated_at": at,
        "ai_call_id": ai_call_id,
    }
    if prev:
        row["status"] = prev.get("status")
    columns = _columns(model, pid)
    before = (
        _snapshot(
            prev, g.store.select("gaia_map_target_columns", {"project_id": pid}, order_by="target_column")
        )
        if prev
        else None
    )
    after = _snapshot(row, columns)
    action = "update" if prev else "create"

    def apply() -> None:
        saved = items.existing(g.store, "gaia_map_projects", row)
        if prev:
            g.store.update(
                "gaia_map_projects",
                {k: v for k, v in saved.items() if k not in ("project_id", "status")},
                {"project_id": pid},
            )
            g.store.delete("gaia_map_target_columns", {"project_id": pid})
        else:
            g.store.insert("gaia_map_projects", [saved])
        g.store.insert("gaia_map_target_columns", columns)
        _append_version(g, pid, version, after, action=action, actor=actor, at=at, ai_call_id=ai_call_id)

    lineage = None
    if ai_call_id:
        from gaia.domain import ai_lineage

        lineage = ai_lineage.Lineage(ai_lineage.AICall(call_id=ai_call_id), None)
    items.logged_change(
        g.store,
        apply,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="map_project",
        entity_id=pid,
        action=action,
        before=before,
        after={**after, "version": version},
        lineage=lineage,
    )
    project = Project(pid, name, model, resolved, str(row["created_by"]))
    if prev:
        drop_left_columns(g, project, actor)
        was = {
            str(c["target_column"]).lower() for c in (before or {})["target_columns"] if c["is_business_key"]
        }
        if was != {c.name.lower() for c in model.business_keys}:
            from gaia.services.mapping.keygap import drop_grouping

            drop_grouping(g, project, actor, "What identifies a row was changed.", decided=True)
    return project


def drop_left_columns(g: Gaia, project: Project, actor: str) -> int:
    """A column that left the target takes its waiting mapping with it: it is on no page, so nobody could decide it,
    and the code waited for it. What a person approved stays, for when the column comes back."""
    if not g.store.table_exists("gaia_mappings"):
        return 0
    names = {c.name.lower() for c in project.model.columns}
    n = 0
    for r in g.store.select("gaia_mappings", {"project_id": project.project_id, "is_current": True}):
        if str(r["target_column"]).lower() in names or r["status"] not in (
            *items.WAITING,
            Status.PENDING_AI.value,
            Status.AI_FAILED.value,
        ):
            continue
        items.set_status(
            g.store,
            "mapping",
            r,
            Status.SUPERSEDED,
            actor=actor,
            actor_type=ActorType.SERVICE if actor.startswith("gaia:") else ActorType.USER,
            extra={"review_note": f"{r['target_column']} is no longer a column of {project.entity}."},
            check=False,
        )
        n += 1
    return n


def baseline_versions(g: Gaia, *, actor: str) -> int:
    """Projects from before versioning get a v1 holding what they are now (D-136). Idempotent."""
    if not g.store.table_exists(VERSIONS):
        return 0
    have = {str(r["project_id"]) for r in g.store.select(VERSIONS)}
    n = 0
    for p in g.store.select("gaia_map_projects"):
        pid = str(p["project_id"])
        if pid in have:
            continue
        cols = g.store.select("gaia_map_target_columns", {"project_id": pid}, order_by="target_column")
        _append_version(
            g,
            pid,
            int(p.get("version") or 1),
            _snapshot(p, cols),
            action="baseline",
            actor=actor,
            at=items.now(),
            note="state when versioning was installed",
        )
        if not p.get("version"):
            g.store.update("gaia_map_projects", {"version": 1}, {"project_id": pid})
        n += 1
    if n:
        items.audit(
            g.store,
            actor=actor,
            actor_type=ActorType.SERVICE,
            entity_type="map_project",
            entity_id="*",
            action="baseline_versions",
            after={"projects": n},
        )
    return n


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


ARCHIVED = "project archived"


def _tables(g: Gaia) -> list[tuple[str, str]]:
    """Every kind of draft that belongs to one mapping project."""
    kinds = (
        "mapping",
        "map_join",
        "map_branch",
        "map_filter",
        "map_aggregation",
        "map_precedence",
        "map_artifact",
    )
    found = [(k, items.ITEM_TYPES[k].table) for k in kinds]
    return [(k, t) for k, t in found if g.store.table_exists(t)]


def set_project_status(g: Gaia, project_id: str, status: str | None, actor: str) -> int:
    """Archive (status "archived") or restore (None) a project. Archiving turns its waiting proposals down, and
    restoring puts those back to wait; tables Gaia already wrote stay as they are."""
    found = g.store.select("gaia_map_projects", {"project_id": project_id})
    if not found:
        raise KeyError(f"no mapping project {project_id}")
    prev = found[0]
    old = prev.get("status")
    closed = 0
    if status == "archived":
        for item_type, table in _tables(g):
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
                            "review_note": ARCHIVED,
                        },
                    )
                    closed += 1
    elif old == "archived":  # nobody decided these, so their questions are open again
        for item_type, table in _tables(g):
            for r in g.store.select(table, {"project_id": project_id, "is_current": True}):
                if r["status"] == Status.REJECTED.value and r.get("review_note") == ARCHIVED:
                    items.set_status(
                        g.store,
                        item_type,
                        r,
                        Status.NEEDS_OWNER if r.get("assigned_role") == Role.OWNER.value else Status.PROPOSED,
                        actor=actor,
                        extra={"reviewer": None, "reviewed_at": None, "review_note": None},
                        check=False,
                    )
    at = items.now()
    version = int(prev.get("version") or 1) + 1
    action = "archive" if status == "archived" else "restore"
    snap = _snapshot(
        {**prev, "status": status},
        g.store.select("gaia_map_target_columns", {"project_id": project_id}, order_by="target_column"),
    )
    changes = items.existing(
        g.store,
        "gaia_map_projects",
        {"status": status, "version": version, "updated_by": actor, "updated_at": at},
    )

    def apply() -> None:  # the status change is a project version too (D-136)
        g.store.update("gaia_map_projects", changes, {"project_id": project_id})
        _append_version(g, project_id, version, snap, action=action, actor=actor, at=at)

    items.logged_change(
        g.store,
        apply,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="map_project",
        entity_id=project_id,
        action=action,
        before={"status": old, "version": prev.get("version")},
        after={"status": status, "version": version, "closed_proposals": closed},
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
