"""Setup, asset discovery and profiling jobs' logic (spec 8.10)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from gaia import __version__
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType
from gaia.migrations import apply_migrations
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.profiling import profile_rows, profile_table

log = logging.getLogger(__name__)


def setup_module(g: Gaia, module: str, *, actor: str = "gaia-setup") -> list[str]:
    """Create or upgrade a module's tables, register it, refresh the review queue view."""
    if module == "core":
        # A store with its own schema (Delta) creates it if the principal may; the grant script also does.
        ensure = getattr(g.store, "ensure_schema", None)
        if callable(ensure):
            ensure()
        ready = getattr(g.store, "audit_schema_ready", None)
        if callable(ready) and not ready():
            raise RuntimeError(
                f"The audit schema {g.cfg.audit.audit_schema} doesn't exist yet. Ask an admin to run the grant "
                "script (section 1b), then run setup again."
            )
    installed = items.installed_modules(g.store)
    if module != "core" and "core" not in installed:
        raise RuntimeError(f"install core before {module}")
    if module == "pipelines" and "mapping" not in installed:  # the one hard module dependency (12.20)
        raise RuntimeError("install mapping before pipelines: pipelines build approved mappings")
    applied = apply_migrations(g.store, module, actor=actor)
    g.store.update(
        "gaia_install",
        {"config_json": g.cfg.model_dump_json(), "version": __version__, "status": "installed"},
        {"module": module},
    )
    if module == "core":
        seed_roles(g)
        from gaia.services.retention import secure_audit_tables

        secure_audit_tables(g)
    if module == "semantics":
        from gaia.services.semantics.glossary import refresh_glossary_view

        refresh_glossary_view(g.store)
    items.refresh_queue_view(g.store, items.installed_modules(g.store))
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="module",
        entity_id=module,
        action="setup",
        after={"applied": applied, "version": __version__},
    )
    return applied


def check_uninstall(g: Gaia, module: str) -> None:
    """Raise if ``module`` can't be uninstalled now; run before anything (audit rows, archives) is written."""
    if module == "core":
        raise ValueError("core can't be uninstalled while GAIA is in use")
    if module == "mapping" and "pipelines" in items.installed_modules(g.store):
        raise ValueError("uninstall pipelines first: its pipelines are built from mappings")


def uninstall_module(g: Gaia, module: str, *, actor: str = "gaia-teardown") -> None:
    """Mark a module uninstalled; its tables are kept (``--purge`` is a platform teardown concern)."""
    check_uninstall(g, module)
    g.store.update("gaia_install", {"status": "uninstalled"}, {"module": module})
    items.refresh_queue_view(g.store, items.installed_modules(g.store))
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="module",
        entity_id=module,
        action="uninstall",
    )


def seed_roles(g: Gaia) -> None:
    """Roles from config are re-seeded each setup; roles added in the app (created_by != config) stay."""
    g.store.delete("gaia_roles", {"created_by": "config"})
    g.store.insert(
        "gaia_roles",
        [
            {
                "principal": r.principal,
                "principal_type": "unknown",  # user vs group is resolved by the platform at check time
                "role": r.role,
                "scope_pattern": r.scope,
                "created_by": "config",
                "created_at": items.now(),
            }
            for r in g.cfg.roles
        ],
    )


@dataclass
class DiscoverStats:
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)


def discover(g: Gaia) -> DiscoverStats:
    stats = DiscoverStats()
    seen: set[str] = set()
    existing = {r["asset_id"].lower(): r for r in g.store.select("gaia_assets")}
    for asset in g.collector.list_assets(g.cfg.scope):
        schema = g.collector.describe(asset)
        h = schema.schema_hash()
        aid = asset.asset_id
        seen.add(aid.lower())
        cur = existing.get(aid.lower())
        if cur is None:
            g.store.insert(
                "gaia_assets",
                [
                    {
                        "asset_id": aid,
                        "catalog_name": asset.catalog,
                        "schema_name": asset.schema_,
                        "table_name": asset.table,
                        "owner": schema.owner,
                        "in_scope": True,
                        "row_count_est": None,
                        "schema_hash": h,
                        "last_profiled_at": None,
                        "last_seen_at": items.now(),
                        "meaning_signature": None,
                        "profile_signature": None,
                    }
                ],
            )
            stats.new.append(aid)
            continue
        values: dict[str, Any] = {
            "last_seen_at": items.now(),
            "in_scope": True,
            "owner": schema.owner or cur["owner"],
        }
        if cur["schema_hash"] != h:
            values["schema_hash"] = h
            stats.changed.append(aid)
        else:
            stats.unchanged += 1
        g.store.update("gaia_assets", values, {"asset_id": cur["asset_id"]})
    for key, row in existing.items():
        if key not in seen and row["in_scope"]:
            g.store.update("gaia_assets", {"in_scope": False}, {"asset_id": row["asset_id"]})
            stats.removed.append(row["asset_id"])
    return stats


@dataclass
class ProfileStats:
    profiled: list[str] = field(default_factory=list)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def profile_assets(
    g: Gaia, asset_ids: list[str] | None = None, *, force: bool = False, run_id: str | None = None
) -> ProfileStats:
    """Profile new or changed assets (schema changed since the last profile), or all with ``force``."""
    stats = ProfileStats()
    where: dict[str, Any] = {"in_scope": True}
    if asset_ids:
        where["asset_id"] = asset_ids
    for row in g.store.select("gaia_assets", where, order_by="asset_id"):
        last = json.loads(row["profile_signature"]) if row.get("profile_signature") else {}
        if not force and row.get("last_profiled_at") and last.get("schema_hash") == row["schema_hash"]:
            stats.skipped += 1
            continue
        asset = AssetRef.parse(row["asset_id"])
        try:
            schema = g.collector.describe(asset)
            prof = profile_table(g.engine, schema, g.cfg.profile)
        except Exception as e:
            log.exception("profiling failed for %s", row["asset_id"])
            stats.errors.append(f"{row['asset_id']}: {e}")
            continue
        g.store.delete("gaia_profiles", {"asset_id": row["asset_id"]})
        g.store.insert("gaia_profiles", profile_rows(prof, run_id or "adhoc"))
        g.store.update(
            "gaia_assets",
            {
                "last_profiled_at": prof.profiled_at,
                "row_count_est": prof.row_count,
                "profile_signature": json.dumps(
                    {"schema_hash": schema.schema_hash(), "profile": prof.signature()}
                ),
            },
            {"asset_id": row["asset_id"]},
        )
        stats.profiled.append(row["asset_id"])
    return stats
