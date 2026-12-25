"""Ingestion advisor (spec 12.5): one proposed path per source, with reasons. GAIA never writes connector
code or handles credentials: it reads Unity Catalog tables directly, lands file drops with Auto Loader, points
other systems to ``connect`` (D-208) and flags the rest with the landing table it expects."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.config import ExternalSource, FileDrop
from gaia.domain.pipelines import Dataset
from gaia.services.container import Gaia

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
                    reasons=["This table is already in your catalog, so the pipeline reads it directly."],
                )
            )
        else:
            out.append(
                SourceAdvice(
                    aid,
                    FLAG,
                    landing_table=aid,
                    reasons=["The mapping reads this table, but it isn't in your catalog."],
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
        f"Gaia's landing pipeline loads the files from {d.path}. This pipeline reads the table they go to."
        if landed
        else f"{d.format.upper()} files arrive in {d.path}. Each new file is loaded once, into the table {d.name}."
    )
    return SourceAdvice(
        aid,
        AUTO_LOADER,
        connector_type=f"files:{d.format}",
        landing_table=aid,
        reasons=[
            first,
            "If the files get new columns later, Gaia keeps their values aside until someone approves adding them.",
        ],
    )


def _flagged(g: Gaia, e: ExternalSource) -> SourceAdvice:
    from gaia.services.pipelines import connect

    found = connect.match(e.system)
    drafted = connect.landed_by(g).get(e.landing_table.lower())
    managed = found.connector is not None
    if drafted:
        managed = drafted["connector"] != connect.TEAM
    exists = g.engine.table_exists(AssetRef.parse(e.landing_table))
    reasons = [e.note] if e.note else []
    if drafted:
        reasons.append(
            f"{drafted['name']} is set up under Systems to connect, through Lakeflow Connect."
            if managed
            else f"{drafted['name']} is listed under Systems to connect: your data team brings it in."
        )
    elif found.connector:
        reasons.append(
            f"{e.system} {'has' if found.sure else 'may have'} a ready-made Lakeflow Connect connector "
            f"({found.connector.name}). Draft its setup under Systems to connect; the login stays in Databricks."
        )
    elif found.by_hand:
        reasons.append(
            f"Databricks has a ready-made connector for {found.by_hand}, but Gaia doesn't draft it: an engineer "
            "sets it up in Databricks."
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
