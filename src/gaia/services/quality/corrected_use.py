"""Which mappings and KPIs read a table's corrected copy instead of the table as it was loaded (D-218).

Approving a correction makes a corrected copy beside the loaded table (D-209), and nothing read it: the next
module still built on the values people had just corrected. A person now turns it on, for one mapping or for one
table's KPIs at a time. The copy has the loaded table's columns, so only the name in the FROM changes; meanings,
approvals and ownership stay with the loaded table. A mapping's code is then written again and approved again."""

from __future__ import annotations

from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.quality import correct

TABLE = "gaia_dq_corrected_use"
PROJECT, KPIS = "map_project", "kpis"
CORRECTED, LOADED = "corrected", "loaded"  # what a person chose; no row: nobody has decided yet
# An append load reads its source as a stream, and Databricks can't stream from a view whose old rows change.
ONLY_NEW = "it only adds new rows, so it can't read a corrected copy, where older rows change too"


def installed(g: Gaia) -> bool:
    return g.store.table_exists(TABLE) and correct.installed(g)


def used(g: Gaia, reader_type: str, reader_id: str) -> dict[str, str]:
    """Loaded table (lower case) -> the corrected copy this reader reads instead."""
    if not g.store.table_exists(TABLE):
        return {}
    rows = g.store.select(TABLE, {"reader_type": reader_type, "reader_id": reader_id, "reads": CORRECTED})
    out = {}
    for r in rows:
        if home := correct.corrected_row(g, str(r["asset_id"])):
            out[str(r["asset_id"]).lower()] = str(home["target_object"])
    return out


def source(g: Gaia, reader_type: str, reader_id: str, asset_id: str) -> AssetRef:
    """The table to read for ``asset_id``: its corrected copy when this reader uses it."""
    return AssetRef.parse(used(g, reader_type, reader_id).get(asset_id.lower(), asset_id))


def set_use(g: Gaia, reader_type: str, reader_id: str, asset_id: str, on: bool, actor: str) -> bool:
    """What one reader reads from now on. False when that was already chosen."""
    key = {"reader_type": reader_type, "reader_id": reader_id, "asset_id": asset_id}
    want = CORRECTED if on else LOADED
    have = g.store.select(TABLE, key)
    if have and have[0]["reads"] == want:
        return False
    home = correct.corrected_row(g, asset_id)
    if on and home is None:
        raise ValueError(f"{asset_id} has no corrected copy yet.")
    if on and reader_type == PROJECT:
        from gaia.services.mapping.project import load_project
        from gaia.services.mapping.target import write_mode

        p = load_project(g, reader_id)
        if write_mode(g, p.model) == "append":
            raise ValueError(f"{p.name}: {ONLY_NEW}.")

    def apply() -> None:
        said = {"reads": want, "set_by": actor, "set_at": items.now()}
        if have:
            g.store.update(TABLE, said, key)
        else:
            g.store.insert(TABLE, [{**key, **said}])

    items.logged_change(
        g.store,
        apply,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type=reader_type if reader_type == PROJECT else "asset",
        entity_id=reader_id,
        action="use_corrected" if on else "use_loaded",
        before={"asset": asset_id, "reads": have[0]["reads"] if have else LOADED},
        after={"asset": asset_id, "reads": want, "corrected": str(home["target_object"]) if home else None},
    )
    return True


def kpis_on(g: Gaia, asset: str) -> bool:
    """This table's KPIs are calculated on its corrected copy."""
    return asset.lower() in used(g, KPIS, asset)


def in_use(g: Gaia) -> list[str]:
    """The mappings and tables with KPIs that read a corrected copy now, by name."""
    out = []
    for t in readers(g):
        out += [f"the mapping {p['name']}" for p in t["projects"] if p["reads"] == CORRECTED]
        if t["kpis"] and t["kpis_read"] == CORRECTED:
            out.append(f"the KPIs on {t['asset']}")
    return list(dict.fromkeys(out))


def readers(g: Gaia) -> list[dict[str, Any]]:
    """Every corrected copy with corrections in it, and the mappings and KPIs that read the loaded table or the
    copy: ``{asset, target, projects: [{id, name, reads, why_not}], kpis: [rows], kpis_read}``. ``reads`` is "" until
    someone decides."""
    if not installed(g):
        return []
    from gaia.services.mapping.project import list_projects
    from gaia.services.mapping.target import write_mode

    projects = list_projects(g) if g.store.table_exists("gaia_map_projects") else []
    has_kpis = g.store.table_exists("gaia_kpis")
    said = {
        (str(r["reader_type"]), str(r["reader_id"]), str(r["asset_id"]).lower()): str(r["reads"])
        for r in g.store.select(TABLE)
    }
    out = []
    for home in g.store.select(correct.CORRECTED, order_by="asset_id"):
        asset = str(home["asset_id"])
        kpis = (
            [
                k
                for k in g.store.select(
                    "gaia_kpis", {"source_asset": asset, "is_current": True}, order_by="name"
                )
                if k["status"] not in ("rejected", "retired", "superseded")
            ]
            if has_kpis
            else []
        )
        row: dict[str, Any] = {
            "asset": asset,
            "target": str(home["target_object"]),
            "active": bool(correct.active(g, asset)),
            "projects": [
                {
                    "id": p.project_id,
                    "name": p.name,
                    "reads": said.get((PROJECT, p.project_id, asset.lower()), ""),
                    "why_not": ONLY_NEW if write_mode(g, p.model) == "append" else "",
                }
                for p in projects
                if asset.lower() in {s.lower() for s in _sources(g, p)}
            ],
            "kpis": kpis,
            "kpis_read": said.get((KPIS, asset, asset.lower()), ""),
        }
        if row["active"] or CORRECTED in (row["kpis_read"], *(p["reads"] for p in row["projects"])):
            out.append(row)
    return out


def _sources(g: Gaia, project: Any) -> list[str]:
    from gaia.services.mapping.union import union_branches

    return [*project.sources, *(a for b in union_branches(g, project) or [] for a in b.sources)]
