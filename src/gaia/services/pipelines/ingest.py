"""Ingestion advisor (spec 12.5): one proposed path per source, with reasons. GAIA never writes connector
code or handles credentials: v1 reads Unity Catalog tables directly, lands file drops with Auto Loader
and flags everything else with the landing table it expects."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.config import ExternalSource, FileDrop
from gaia.domain.pipelines import Dataset
from gaia.services.container import Gaia

# Sources Lakeflow Connect has managed connectors for (spec 12.5); v1.1 drafts them, v1 flags them.
MANAGED = re.compile(
    r"sql ?server|postgres|mysql|salesforce|workday|servicenow|netsuite|google analytics|sharepoint|"
    r"dynamics|sap|oracle",
    re.I,
)
UC, AUTO_LOADER, CONNECT, FLAG = "unity_catalog", "auto_loader", "lakeflow_connect", "flag"


@dataclass
class SourceAdvice:
    asset_id: str
    path: str  # unity_catalog | auto_loader | lakeflow_connect | flag
    connector_type: str | None = None
    landing_table: str | None = None
    reasons: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)

    def row(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "ingestion_path": self.path,
            "connector_type": self.connector_type,
            "landing_table": self.landing_table,
            "reasons": self.reasons,
            "gaps": self.gaps,
        }


def _drop_asset(catalog: str, schema: str, d: FileDrop) -> str:
    return f"{catalog}.{schema}.{d.name}".lower()


def bronze(g: Gaia, catalog: str, schema: str) -> list[tuple[FileDrop, Dataset]]:
    """An Auto Loader bronze streaming table for every file drop (the landing pipeline)."""
    out = []
    for d in g.cfg.pipelines.file_drops:
        out.append(
            (
                d,
                Dataset(
                    name=d.name,
                    layer="bronze",
                    kind="files",
                    path=d.path,
                    format=d.format,
                    comment=f"{d.format.upper()} files landing in {d.path}, loaded as they arrive by Auto Loader. "
                    "Built by GAIA.",
                ),
            )
        )
    return out


def _external(g: Gaia, asset_id: str) -> ExternalSource | None:
    return next(
        (e for e in g.cfg.pipelines.external_sources if e.landing_table.lower() == asset_id.lower()), None
    )


def advise(
    g: Gaia, catalog: str, schema: str, sources: list[str], targets: set[str], *, landing: bool = False
) -> list[SourceAdvice]:
    """``sources``: the asset ids the pipeline's mappings read; ``targets``: the target names it builds.
    The landing pipeline (``landing``) lists every file drop and every external source."""
    drops = {_drop_asset(catalog, schema, d): d for d in g.cfg.pipelines.file_drops}
    out: list[SourceAdvice] = []
    seen: set[str] = set()
    for aid in sources:
        key = aid.lower()
        if key in seen:
            continue
        seen.add(key)
        if key in drops:
            out.append(_auto_loader(drops[key], aid, landed=True))
            continue
        ext = _external(g, aid)
        if ext is not None:
            out.append(_flagged(g, ext))
            continue
        if g.engine.table_exists(AssetRef.parse(aid)):
            out.append(
                SourceAdvice(
                    aid,
                    UC,
                    landing_table=aid,
                    reasons=["Already a Unity Catalog table: the staging view reads it directly."],
                )
            )
        else:
            out.append(
                SourceAdvice(
                    aid,
                    FLAG,
                    landing_table=aid,
                    reasons=["The mapping reads this table, but it isn't in Unity Catalog."],
                    gaps=[f"{aid} doesn't exist: land it before the pipeline can run."],
                )
            )
    for d in g.cfg.pipelines.file_drops if landing else []:
        if _drop_asset(catalog, schema, d) not in seen:
            out.append(_auto_loader(d, f"{catalog}.{schema}.{d.name}"))
    for e in g.cfg.pipelines.external_sources:
        wanted = landing or targets & {f.lower() for f in e.feeds}
        if wanted and e.landing_table.lower() not in seen:
            out.append(_flagged(g, e))
    return out


def _auto_loader(d: FileDrop, aid: str, *, landed: bool = False) -> SourceAdvice:
    first = (
        f"Landed by the gaia_landing pipeline from {d.path}; read here as a Unity Catalog table."
        if landed
        else f"{d.format.upper()} files arrive in {d.path}: Auto Loader loads each new file once into the "
        f"bronze table {d.name}."
    )
    return SourceAdvice(
        aid,
        AUTO_LOADER,
        connector_type=f"files:{d.format}",
        landing_table=aid,
        reasons=[
            first,
            "Columns the files add later go to _rescued_data until a person approves adding them.",
        ],
    )


def _flagged(g: Gaia, e: ExternalSource) -> SourceAdvice:
    managed = bool(MANAGED.search(e.system or ""))
    exists = g.engine.table_exists(AssetRef.parse(e.landing_table))
    reasons = [e.note] if e.note else []
    if managed:
        reasons.append(
            f"{e.system} has a Lakeflow Connect connector: a managed ingestion pipeline can land it "
            "(GAIA drafts these in v1.1; the credentials stay in a connection your admin creates)."
        )
    else:
        reasons.append(
            f"No managed connector for {e.system or 'this source'}: an engineer lands it with the tool of "
            "their choice."
        )
    return SourceAdvice(
        e.landing_table,
        CONNECT if managed else FLAG,
        connector_type=e.system or None,
        landing_table=e.landing_table,
        reasons=reasons,
        gaps=[]
        if exists
        else [
            f"Expected landing table {e.landing_table} doesn't exist yet: the pipeline starts from it once it does."
        ],
    )
