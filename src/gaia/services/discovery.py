"""Setup, asset discovery and profiling jobs' logic (spec 8.10)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from gaia import __version__
from gaia.domain.assets import AssetRef
from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.migrations import apply_migrations
from gaia.services import history, items
from gaia.services.container import Gaia
from gaia.services.masking import Sensitivity, judge_profile, mask_profile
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
        from gaia.services import roles

        roles.reload_config_roles(g.store, g.cfg.roles, actor=actor)
        from gaia.services.retention import secure_audit_tables

        secure_audit_tables(g)
        from gaia.services.masking import remask_all_profiles

        try:  # profiles written before masking at write time (D-119)
            remask_all_profiles(g)
        except Exception as e:
            log.warning("couldn't re-mask stored profiles: %s", scrub_error(e))
        try:  # profiles from before history existed become one snapshot each (D-138)
            history.baseline(g)
        except Exception as e:
            log.warning("couldn't write the profile history baseline: %s", scrub_error(e))
        from gaia.services.separation import refresh_exceptions_view

        try:
            refresh_exceptions_view(g.store)
        except Exception as e:
            log.warning("couldn't create the approval exceptions view: %s", scrub_error(e))
        from gaia.services import archive, masking_window

        try:  # mask_pii: false in gaia.yaml or saved settings is no longer applied (D-150)
            masking_window.ignored_overrides(g)
        except Exception as e:
            log.warning("couldn't check the masking settings: %s", scrub_error(e))
        archive.ensure_volume(g, actor=actor)  # best effort; never fails setup (D-151)
    if module == "mapping":
        from gaia.services.mapping.project import baseline_versions

        try:  # projects from before versioning get a v1 (D-136)
            baseline_versions(g, actor=actor)
        except Exception as e:
            log.warning("couldn't write mapping project baselines: %s", scrub_error(e))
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
    if module == "quality":  # their numbers would go back to the uncorrected data without anyone deciding it
        from gaia.services.quality import corrected_use

        if reads := corrected_use.in_use(g):
            more = f" and {len(reads) - 3} more" if len(reads) > 3 else ""
            raise ValueError(
                f"{', '.join(reads[:3])}{more} read corrected data. On the Quality page, choose Use the loaded "
                "data for each, then turn Data quality off."
            )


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
    """Kept for callers: config roles applied as a diff and audited (D-115); app roles stay."""
    from gaia.services import roles

    roles.reload_config_roles(g.store, g.cfg.roles)


@dataclass
class DiscoverStats:
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # tables that couldn't be read: they stay as they were


def discover(g: Gaia) -> DiscoverStats:
    stats = DiscoverStats()
    seen: set[str] = set()
    existing = {r["asset_id"].lower(): r for r in g.store.select("gaia_assets")}
    from gaia.services.made_tables import made_tables

    failed: Exception | None = None
    # tables built for people stay in; corrected (D-209) and pipeline copies stay out
    for asset in made_tables(g).list(g, g.cfg.scope):
        try:
            schema = g.collector.describe(asset)
        except Exception as e:  # one table that can't be read never stops the others (D-232)
            log.warning("couldn't read %s: %s", asset.asset_id, scrub_error(e))
            stats.errors.append(f"{asset.asset_id}: {scrub_error(e, 300)}")
            seen.add(asset.asset_id.lower())
            failed = e
            continue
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
        if not cur["in_scope"]:
            _scope_audit(g, cur, "scope:in", {"in_scope": False}, {"in_scope": True})
        if (cur.get("owner") or None) != (values["owner"] or None):
            _scope_audit(g, cur, "owner_change", {"owner": cur.get("owner")}, {"owner": values["owner"]})
    if failed is not None and len(stats.errors) == len(seen):  # none could be read: that is the job failing
        raise failed
    for key, row in existing.items():
        if key not in seen and row["in_scope"]:
            g.store.update("gaia_assets", {"in_scope": False}, {"asset_id": row["asset_id"]})
            _scope_audit(g, row, "scope:out", {"in_scope": True}, {"in_scope": False})
            stats.removed.append(row["asset_id"])
    inside = {str(r["asset_id"]) for r in g.store.select("gaia_assets", {"in_scope": True})}
    items.follow_scope(g.store, inside, actor=DISCOVER)
    return stats


DISCOVER = "gaia:discover"


def _scope_audit(
    g: Gaia, row: dict[str, Any], action: str, before: dict[str, Any], after: dict[str, Any]
) -> None:
    """A table moved in or out of scope, or its owner changed: before and after (D-136)."""
    items.audit(
        g.store,
        actor=DISCOVER,
        actor_type=ActorType.SERVICE,
        entity_type="asset",
        entity_id=str(row["asset_id"]),
        action=action,
        before=before,
        after=after,
    )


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
            # The stored copy is masked (D-119): GAIA's tables are a PHI store, not a second copy of the data.
            sens = Sensitivity(g, fresh=True)
            verdicts = judge_profile(sens, asset.asset_id, prof, sens.for_schema(schema))
            prof = mask_profile(prof, verdicts, g.cfg.privacy)
        except Exception as e:
            log.warning("profiling failed for %s: %s", row["asset_id"], scrub_error(e))
            stats.errors.append(f"{row['asset_id']}: {scrub_error(e)}")
            continue
        # Current view replaced; the run is also appended to history (D-138), both from the masked profile.
        sid = items.new_id()
        rows = [
            items.existing(g.store, "gaia_profiles", {**r, "snapshot_id": sid})
            for r in profile_rows(prof, run_id or "adhoc")
        ]
        with items.atomic(g.store):
            g.store.delete("gaia_profiles", {"asset_id": row["asset_id"]})
            g.store.insert("gaia_profiles", rows)
            history.append_profile(g, rows, snapshot_id=sid, schema_hash=schema.schema_hash())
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
        stats.errors += [
            f"{row['asset_id']}.{c.column_name}: couldn't read this column: {c.read_error}"
            for c in prof.columns
            if c.read_error
        ]
    return stats
