"""Build context packets (spec 8.5) and turn them into model-ready, masked prompt context."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any

from gaia.adapters.base import QueryRecord
from gaia.domain.assets import AssetRef, ContextPacket, KnownMeaning, QueryUsage, TableSchema
from gaia.domain.config import PrivacyConfig
from gaia.domain.enums import Status
from gaia.domain.sensitivity import Verdict
from gaia.domain.unfamiliar import nameless
from gaia.readers.query_history import analyze_statements
from gaia.readers.sql_mask import mask_sql_literals
from gaia.services.container import Gaia
from gaia.services.masking import (
    HIDDEN_VALUES,
    Sensitivity,
    column_is_sensitive,
    describe_shape,
    prompt_top_values,
)
from gaia.services.profiling import profile_from_rows

APPROVED = [Status.APPROVED.value, Status.PUBLISHED.value]


class SchemaCache:
    """Describe each table once per job; used to qualify columns in query history."""

    def __init__(self, g: Gaia) -> None:
        self.g = g
        self._cache: dict[str, TableSchema | None] = {}

    def get(self, asset_id: str) -> TableSchema | None:
        key = asset_id.lower()
        if key not in self._cache:
            try:
                self._cache[key] = self.g.collector.describe(AssetRef.parse(asset_id))
            except Exception:
                self._cache[key] = None
        return self._cache[key]

    def columns(self, asset_id: str) -> dict[str, str] | None:
        s = self.get(asset_id)
        return {c.name: c.data_type for c in s.columns} if s else None


def history(g: Gaia, asset: AssetRef, sens: Sensitivity | None = None) -> list[QueryRecord]:
    """Query history with literals masked by the full sensitivity check (tags, meanings; D-120). The
    adapters already mask by name; this pass adds what only GAIA's store knows."""
    sens = sens or Sensitivity(g)
    check = sens.sql_predicate([asset.asset_id])
    return [
        dataclasses.replace(r, statement_text=mask_sql_literals(r.statement_text, check))
        for r in g.collector.query_history(asset, g.cfg.context.query_history_days)
    ]


def query_usage(g: Gaia, asset: AssetRef, schemas: SchemaCache) -> QueryUsage:
    records = history(g, asset)
    usage = analyze_statements(records, schemas.columns, default_catalog=asset.catalog)
    return usage.get(asset.asset_id.lower(), QueryUsage())


def approved_meanings(g: Gaia) -> list[dict[str, Any]]:
    return g.store.select("gaia_column_meanings", {"is_current": True, "status": APPROVED})


def known_meanings_for(
    g: Gaia, packet_asset: AssetRef, schema: TableSchema, approved: list[dict[str, Any]], lineage_edges: Any
) -> dict[str, list[KnownMeaning]]:
    """Approved meanings of related columns: same column name elsewhere, and upstream via lineage."""
    by_col: dict[str, list[dict[str, Any]]] = {}
    for m in approved:
        by_col.setdefault(str(m["column_name"]).lower(), []).append(m)
    by_ref = {f"{m['asset_id']}.{m['column_name']}".lower(): m for m in approved}
    out: dict[str, list[KnownMeaning]] = {}
    for col in schema.columns:
        facts: list[KnownMeaning] = []
        for e in lineage_edges.upstream_of(packet_asset.asset_id, col.name):
            up = by_ref.get(f"{e.source_asset}.{e.source_column}".lower())
            if up:
                facts.append(_km(up, "upstream"))
        for m in (
            [] if nameless(col.name) else by_col.get(col.name.lower(), [])
        ):  # _c0 is something else there
            if str(m["asset_id"]).lower() != packet_asset.asset_id.lower():
                facts.append(_km(m, "same_column_name"))
        if facts:
            out[col.name] = facts[:3]
    return out


def _km(m: dict[str, Any], relation: str) -> KnownMeaning:
    return KnownMeaning(
        source=f"{m['asset_id']}.{m['column_name']}",
        relation=relation,
        business_name=m["business_name"],
        description=m["description"] or "",
        semantic_type=m["semantic_type"] or "other",
    )


def _add_glossary_facts(
    g: Gaia, schema: TableSchema, usage: QueryUsage, known: dict[str, list[KnownMeaning]]
) -> None:
    """An imported glossary (Semantics, spec 11.5) is a known fact when its term matches a column's name,
    comment or query aliases."""
    from gaia.services.semantics.glossary import glossary_terms, matching_terms

    terms = glossary_terms(g)
    if not terms:
        return
    for col in schema.columns:
        u = usage.for_column(col.name)
        hits = matching_terms(terms, col.name, col.comment or "", *u.aliases)
        for h in hits:
            known.setdefault(col.name, []).append(
                KnownMeaning(
                    source="glossary",
                    relation="glossary",
                    business_name=h["term"],
                    description=h["definition"],
                    semantic_type="other",
                )
            )


def build_packet(g: Gaia, asset: AssetRef, schemas: SchemaCache | None = None) -> ContextPacket:
    schemas = schemas or SchemaCache(g)
    schema = schemas.get(asset.asset_id) or g.collector.describe(asset)
    profile = profile_from_rows(asset, g.store.select("gaia_profiles", {"asset_id": asset.asset_id}))
    lineage = g.collector.lineage(asset, g.cfg.context.lineage_hops)
    usage = query_usage(g, asset, schemas)
    known = known_meanings_for(g, asset, schema, approved_meanings(g), lineage)
    _add_glossary_facts(g, schema, usage, known)
    return ContextPacket(schema_=schema, profile=profile, lineage=lineage, usage=usage, known_meanings=known)


def prompt_context(
    packet: ContextPacket,
    privacy: PrivacyConfig,
    columns: list[str] | None = None,
    approved_types: dict[str, str] | None = None,
    verdicts: Mapping[str, Verdict] | None = None,
) -> dict[str, Any]:
    """The JSON a model sees for one table. Applies masking and sample limits. ``verdicts`` (lower column
    name -> verdict, from ``Sensitivity.for_schema``) wins over the name, tag and ``approved_types`` check."""
    approved_types = approved_types or {}
    wanted = {c.lower() for c in columns} if columns else None
    asset_id = packet.asset.asset_id
    cols_out = []
    for col in packet.schema_.columns:
        if wanted is not None and col.name.lower() not in wanted:
            continue
        prof = packet.profile.column(col.name) if packet.profile else None
        v = (verdicts or {}).get(col.name.lower())
        sensitive = column_is_sensitive(col, privacy, approved_types.get(col.name.lower())) or bool(v)
        is_string = col.data_type.lower().startswith(("string", "varchar", "char"))
        entry: dict[str, Any] = {
            "name": col.name,
            "data_type": col.data_type,
            "nullable": col.nullable,
            "existing_comment": col.comment,
            "tags": col.tags,
        }
        if prof:
            stats: dict[str, Any] = {
                "null_pct": prof.null_pct,
                "distinct_count": prof.distinct_count,
                "unique_ratio": round(prof.unique_ratio, 4),
                "type_shares": prof.type_shares,
            }
            # Min and max are values too: never for a sensitive column of any type (dates of birth, ids).
            if not (sensitive or (is_string and not privacy.send_samples)):
                stats["min"], stats["max"] = prof.min_value, prof.max_value
            if prof.avg_length is not None:
                stats["length"] = {"min": prof.min_length, "max": prof.max_length, "avg": prof.avg_length}
            if prof.quantiles and not sensitive:
                stats["quantiles"] = prof.quantiles
            if prof.blank_text_count:
                stats["text_that_may_mean_no_value"] = {
                    "written_as": prof.blank_texts[:5],
                    "rows": prof.blank_text_count,
                }
            entry["stats"] = stats
            entry["pattern_shapes"] = [
                {"value": describe_shape(s.value), "count": s.count} for s in prof.pattern_shapes
            ]
            if privacy.send_samples:
                entry["top_values"] = prompt_top_values(
                    [v.model_dump() for v in prof.top_values],
                    sensitive_column=sensitive,
                    privacy=privacy,
                    stored_masked=bool(prof.sensitive and prof.values_masked),
                )
            entry["values_masked"] = sensitive and privacy.mask_pii
        u = packet.usage.for_column(col.name)
        entry["query_usage"] = {
            "aliases": u.aliases,
            "expression_aliases": u.expression_aliases,
            "filters": u.filters,
            "aggregations": u.aggregations,
            "group_by_count": u.group_by_count,
        }
        entry["lineage_from"] = [
            f"{e.source_asset}.{e.source_column}" for e in packet.lineage.upstream_of(asset_id, col.name)
        ]
        entry["known_meanings"] = [k.model_dump() for k in packet.known_meanings.get(col.name, [])]
        cols_out.append(entry)
    return {
        "table": asset_id,
        "table_comment": packet.schema_.comment,
        "row_count": packet.profile.row_count if packet.profile else None,
        "query_count": packet.usage.query_count,
        "upstream_tables": packet.lineage.upstream_tables,
        "downstream_tables": packet.lineage.downstream_tables,
        "joins_seen": [j.model_dump() for j in packet.usage.joins[:10]],
        **({"hidden_values": HIDDEN_VALUES} if cols_out else {}),
        "columns": cols_out,
    }


def packet_size(ctx: dict[str, Any]) -> int:
    return len(json.dumps(ctx, default=str))
