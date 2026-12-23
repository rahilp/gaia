"""Change impact (spec 10.8 #17): when a source table's schema changes (Core's ``schema_hash``), list the
mappings and joins that read the changed columns and send them back for proposal. The generated code isn't
regenerated, or written again, until they're approved again."""

from __future__ import annotations

import re
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType, Status
from gaia.domain.nested import table_and_column
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.mapping.project import Project
from gaia.services.mapping.reads import row_refs

ACTOR = "gaia:schema-change"
KEEP = {Status.APPROVED.value, Status.PUBLISHED.value}


def snapshot(g: Gaia, project: Project) -> dict[str, Any]:
    hashes = {str(a["asset_id"]).lower(): a["schema_hash"] for a in g.store.select("gaia_assets")}
    out: dict[str, Any] = {}
    for aid in project.sources:
        schema = g.collector.describe(AssetRef.parse(aid))
        out[aid.lower()] = {
            "hash": hashes.get(aid.lower()) or schema.schema_hash(),
            "columns": {c.name: c.data_type for c in schema.columns},
        }
    return out


def record(g: Gaia, project: Project) -> None:
    g.store.update(
        "gaia_map_projects",
        {"source_snapshot_json": items.dumps(snapshot(g, project))},
        {"project_id": project.project_id},
    )


def _row(g: Gaia, project: Project) -> dict[str, Any]:
    return g.store.select("gaia_map_projects", {"project_id": project.project_id})[0]


def detect(g: Gaia, project: Project) -> dict[str, Any] | None:
    """What changed in the project's sources since it was last proposed, or None."""
    old = items.loads(_row(g, project).get("source_snapshot_json"), None)
    if not old:
        return None
    hashes = {str(a["asset_id"]).lower(): a["schema_hash"] for a in g.store.select("gaia_assets")}
    assets: dict[str, Any] = {}
    for aid in project.sources:
        before = old.get(aid.lower())
        if before is None or hashes.get(aid.lower()) in (None, before["hash"]):
            continue
        now = {c.name: c.data_type for c in g.collector.describe(AssetRef.parse(aid)).columns}
        was = before["columns"]
        diff = {
            "removed": sorted(set(was) - set(now)),
            "added": sorted(set(now) - set(was)),
            "type_changed": {c: [was[c], now[c]] for c in sorted(set(was) & set(now)) if was[c] != now[c]},
        }
        if any(diff.values()):
            assets[aid.lower()] = diff
    if not assets:
        return None
    hit = {(a, c.lower()) for a, d in assets.items() for c in [*d["removed"], *d["type_changed"]]}

    def touches(mapping: dict[str, Any]) -> bool:
        return any(table_and_column(r.lower()) in hit for r in row_refs(mapping, project))

    pid = project.project_id
    mappings = [
        str(m["mapping_id"])
        for m in g.store.select("gaia_mappings", {"project_id": pid, "is_current": True})
        if touches(m) or (m["transform_type"] == "unmapped" and any(d["added"] for d in assets.values()))
    ]
    joins = []
    for j in g.store.select("gaia_map_joins", {"project_id": pid, "is_current": True}):
        cols = {
            (str(j[side]).lower(), str(k[i]).lower())
            for k in items.loads(j.get("keys_json"), []) or []
            for i, side in ((0, "left_asset"), (1, "right_asset"))
        }
        if not cols:  # v1 joins: the column names in the condition
            names = {
                w.lower() for w in re.findall(r"\.`?([A-Za-z_][A-Za-z0-9_]*)`?", str(j["condition_sql"]))
            }
            cols = {(str(j[s]).lower(), n) for n in names for s in ("left_asset", "right_asset")}
        fix_cols = {
            w.lower()
            for w in re.findall(r"\.`?([A-Za-z_][A-Za-z0-9_]*)`?", str(j.get("join_filter_sql") or ""))
        }
        if by := (items.loads(j.get("fix_json"), {}) or {}).get("order_by"):
            fix_cols.add(str(by).lower())
        cols |= {(str(j["right_asset"]).lower(), n) for n in fix_cols}
        if cols & hit:
            joins.append(str(j["join_id"]))
    return {"detected_at": items.now().isoformat(), "assets": assets, "mappings": mappings, "joins": joins}


def apply(g: Gaia, project: Project, impact: dict[str, Any]) -> int:
    """Send the affected approved mappings and joins back for proposal (they're superseded, and the next
    proposal writes new versions for review). Returns how many were reopened."""
    n = 0
    for kind, ids in (("mapping", impact["mappings"]), ("map_join", impact["joins"])):
        for item_id in ids:
            cur = items.get_current(g.store, kind, item_id)
            if cur is not None and cur["status"] in KEEP:
                items.set_status(
                    g.store,
                    kind,
                    cur,
                    Status.SUPERSEDED,
                    actor=ACTOR,
                    actor_type=ActorType.SERVICE,
                    extra={"review_note": "source schema changed: proposed again"},
                )
                n += 1
    g.store.update(
        "gaia_map_projects", {"impact_json": items.dumps(impact)}, {"project_id": project.project_id}
    )
    items.audit(
        g.store,
        actor=ACTOR,
        actor_type=ActorType.SERVICE,
        entity_type="map_project",
        entity_id=project.project_id,
        action="schema_change",
        after={"assets": list(impact["assets"]), "reopened": n},
    )
    return n


def latest(g: Gaia, project_id: str) -> dict[str, Any] | None:
    rows = g.store.select("gaia_map_projects", {"project_id": project_id})
    return items.loads(rows[0].get("impact_json"), None) if rows else None
