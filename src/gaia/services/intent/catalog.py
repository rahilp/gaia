"""Everything a goal can mention, by name (D-094). Built from GAIA state only: names, never values."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.intent import ObjRef

APPROVED = ("approved", "published")


def norm(s: str) -> str:
    return " ".join(re.split(r"[\s._\-/]+", (s or "").lower())).strip()


@dataclass
class Catalog:
    objects: list[ObjRef] = field(default_factory=list)
    # approved column business names per table, for the model and for matching plain words (D-094 #4)
    business_names: dict[str, list[str]] = field(default_factory=dict)
    # every column's name for the model: the approved one, or else the column's own (names, never values)
    column_names: dict[str, list[str]] = field(default_factory=dict)
    domain_tables: dict[str, list[str]] = field(default_factory=dict)
    project_assets: dict[str, list[str]] = field(default_factory=dict)  # sources and target name
    pipeline_assets: dict[str, list[str]] = field(
        default_factory=dict
    )  # pipeline id, subject area, projects' assets
    _by_ref: dict[str, ObjRef] = field(default_factory=dict)
    _index: dict[str, list[ObjRef]] = field(default_factory=lambda: defaultdict(list))

    def __post_init__(self) -> None:
        self.reindex()

    def reindex(self) -> None:
        self._by_ref = {o.ref: o for o in self.objects}
        self._index = defaultdict(list)
        for o in self.objects:
            for name in {o.id, o.label, *o.aliases}:
                if name:
                    self._index[norm(name)].append(o)

    def get(self, ref: str) -> ObjRef | None:
        return self._by_ref.get(ref)

    def named(self, name: str) -> list[ObjRef]:
        return list(dict.fromkeys(self._index.get(norm(name), [])))

    def names(self) -> list[str]:
        return list(self._index)

    def tables_of(self, o: ObjRef) -> list[str]:
        """The table ids an object stands for (a schema or domain expands to its tables)."""
        if o.kind == "table":
            return [o.id]
        if o.kind == "schema":
            return [t.id for t in self.objects if t.kind == "table" and t.group == o.id and t.in_scope]
        if o.kind == "domain":
            return list(self.domain_tables.get(o.id, []))
        if o.kind == "project":
            return self._scoped(self.project_assets.get(o.id, []))
        if o.kind == "pipeline":
            return self._scoped(self.pipeline_assets.get(o.id, []))
        return [o.group] if o.group else []  # a KPI's or rule's table

    def _scoped(self, assets: list[str]) -> list[str]:
        out = []
        for a in assets:
            t = self._by_ref.get(f"table:{a}")
            if a.count(".") == 2 and (t is None or t.in_scope):
                out.append(a)
        return out

    def signature(self) -> str:
        """Changes when any object, name or scope flag changes (cache key for interpretations)."""
        parts = sorted(f"{o.ref}|{o.label}|{o.in_scope}|{','.join(o.aliases)}" for o in self.objects)
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _rows(store: Any, table: str, **kw: Any) -> list[dict[str, Any]]:
    return store.select(table, **kw) if store.table_exists(table) else []


def build_catalog(g: Any) -> Catalog:
    from gaia.services.ownership import domain_for

    store, cfg = g.store, g.cfg
    objs: list[ObjRef] = []
    biz: dict[str, list[str]] = defaultdict(list)
    named: dict[str, list[str]] = defaultdict(list)
    for r in _rows(store, "gaia_column_meanings", where={"is_current": True}):
        if r.get("status") in APPROVED and r.get("business_name") and r.get("asset_id"):
            biz[str(r["asset_id"])].append(str(r["business_name"]))
            named[str(r["asset_id"])].append(str(r["business_name"]))
        elif r.get("asset_id") and r.get("column_name"):
            named[str(r["asset_id"])].append(str(r["column_name"]))
    schemas: dict[str, bool] = {}
    domain_tables: dict[str, list[str]] = defaultdict(list)
    for a in _rows(store, "gaia_assets", order_by="asset_id"):
        aid = str(a.get("asset_id") or "")
        if aid.count(".") != 2:
            continue
        cat, sch, tbl = aid.split(".")
        in_scope = bool(a.get("in_scope"))
        objs.append(
            ObjRef(
                "table",
                aid,
                f"{sch}.{tbl}",
                group=f"{cat}.{sch}",
                aliases=(tbl, f"{sch}.{tbl}"),
                in_scope=in_scope,
            )
        )
        schemas[f"{cat}.{sch}"] = schemas.get(f"{cat}.{sch}", False) or in_scope
        d = domain_for(g, aid)
        if d is not None and in_scope:
            domain_tables[d.name].append(aid)
    objs += [ObjRef("schema", s, s.split(".", 1)[1], aliases=(s,), in_scope=on) for s, on in schemas.items()]
    objs += [ObjRef("domain", d.name, d.name) for d in cfg.ownership.domains]
    for r in _rows(store, "gaia_kpis", where={"is_current": True}):
        if r.get("status") != "retired" and r.get("name"):
            objs.append(
                ObjRef("kpi", str(r["kpi_id"]), str(r["name"]), group=str(r.get("source_asset") or ""))
            )
    for r in _rows(store, "gaia_business_rules", where={"is_current": True}):
        if r.get("status") not in ("retired", "rejected") and r.get("name"):
            objs.append(ObjRef("rule", str(r["rule_id"]), str(r["name"]), group=str(r.get("asset_id") or "")))
    project_assets: dict[str, list[str]] = {}
    for r in _rows(store, "gaia_map_projects", order_by="name"):
        if r.get("status") == "archived":
            continue
        pid = str(r["project_id"])
        project_assets[pid] = _project_assets(r)
        objs.append(ObjRef("project", pid, str(r.get("name") or pid)))
    pipeline_assets: dict[str, list[str]] = {}
    for r in _rows(store, "gaia_pipelines", where={"is_current": True}):
        pid = str(r["pipeline_id"])
        assets = [pid, str(r.get("subject_area") or "")]
        for proj in _json_list(r.get("project_ids_json")):
            assets += project_assets.get(str(proj), [])
        pipeline_assets[pid] = [a for a in dict.fromkeys(assets) if a]
        objs.append(
            ObjRef("pipeline", pid, str(r.get("name") or pid), aliases=(str(r.get("subject_area") or ""),))
        )
    for i, o in enumerate(objs):
        if o.kind == "table" and biz.get(o.id):
            objs[i] = ObjRef(o.kind, o.id, o.label, o.group, (*o.aliases, *biz[o.id]), o.in_scope)
    return Catalog(
        objects=objs,
        business_names={k: sorted(set(v)) for k, v in biz.items()},
        column_names={k: sorted(set(v)) for k, v in named.items()},
        domain_tables=dict(domain_tables),
        project_assets=project_assets,
        pipeline_assets=pipeline_assets,
    )


def _json_list(v: Any) -> list[Any]:
    import json

    if isinstance(v, list):
        return v
    try:
        out = json.loads(v or "[]")
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


def _project_assets(r: dict[str, Any]) -> list[str]:
    """A project's source tables and its target name (the queue's `asset` for mapping items)."""
    import yaml

    out = [
        str(s.get("asset_id", s)) if isinstance(s, dict) else str(s)
        for s in _json_list(r.get("sources_json"))
    ]
    try:
        target = (yaml.safe_load(r.get("target_model_yaml") or "") or {}).get("name")
    except yaml.YAMLError:
        target = None
    return [*out, str(target)] if target else out
