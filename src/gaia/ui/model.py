"""What each app screen shows and does (spec 12.1), without Streamlit, so it is tested like any service.

The Streamlit layer (``gaia.ui.app``) only lays these out. Every action goes through ``ReviewService`` and is
attributed to the signed-in user; module screens exist only for modules registered in ``gaia_install``.
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from gaia.adapters.base import Row
from gaia.domain.assets import AssetRef, ColumnSchema
from gaia.domain.enums import ActorType, Role
from gaia.domain.review import Actor
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.items import ITEM_TYPES
from gaia.services.masking import column_is_sensitive, mask_top_values
from gaia.services.publish import auto_publish_hook
from gaia.services.review import NO_BULK, ReviewService

SCREENS = [
    "Home",
    "Review queue",
    "Review item",
    "Asset",
    "Quality",
    "Mapping workbench",
    "KPI library",
    "Settings",
]
MODULE_SCREENS = {"Quality": "quality", "Mapping workbench": "mapping", "KPI library": "semantics"}
PUBLISH_JOB = "gaia-core-publish"


def _loads(v: Any, default: Any = None) -> Any:
    return items.loads(v, default)


def _month_start() -> str:
    now = datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


class PublishTrigger:
    """On Databricks the app has no rights on customer tables: approvals start the publish job, at most
    once per ``min_interval_s`` (the job publishes everything pending; spec 8.10)."""

    def __init__(self, g: Gaia, min_interval_s: float = 20.0) -> None:
        self.g = g
        self.min_interval_s = min_interval_s
        self._last = 0.0
        self._lock = threading.Lock()
        self.runs: list[str | None] = []

    def __call__(self, item_type: str, row: Row) -> None:
        with self._lock:
            if time.monotonic() - self._last < self.min_interval_s:
                return
            self._last = time.monotonic()
        self.runs.append(self.g.runtime.trigger_job(PUBLISH_JOB))


def on_approved_hook(g: Gaia) -> Any:
    if g.cfg.adapter == "databricks":
        return PublishTrigger(g) if g.cfg.publish.mode == "auto_on_approve" else None
    return auto_publish_hook(g)


@dataclass
class AppModel:
    g: Gaia
    actor: Actor
    review: ReviewService = field(init=False)

    def __post_init__(self) -> None:
        self.review = ReviewService(
            self.g.store,
            bulk_min_confidence=self.g.cfg.review.bulk_approve_min_confidence,
            on_approved=on_approved_hook(self.g),
        )

    # -- who and what ------------------------------------------------------------------------------
    def installed(self) -> list[str]:
        return items.installed_modules(self.g.store)

    def screens(self) -> list[str]:
        mods = set(self.installed())
        return [s for s in SCREENS if s not in MODULE_SCREENS or MODULE_SCREENS[s] in mods]

    def roles(self, asset: str | None = None) -> set[Role]:
        return self.review.roles_for(self.actor, asset)

    def is_admin(self) -> bool:
        return Role.ADMIN in self.roles()

    def can_bulk(self) -> bool:
        return bool(self.roles() & {Role.ADMIN, Role.ENGINEER})

    # -- Home --------------------------------------------------------------------------------------
    def home(self) -> dict[str, Any]:
        s = self.g.store
        assets = s.select("gaia_assets", {"in_scope": True})
        meanings = s.select("gaia_column_meanings", {"is_current": True})
        approved = sum(1 for m in meanings if m["status"] in ("approved", "published"))
        queue = s.select(items.QUEUE_VIEW) if s.table_exists(items.QUEUE_VIEW) else []
        out: dict[str, Any] = {
            "assets_in_scope": len(assets),
            "columns": len(meanings),
            "columns_approved": approved,
            "pct_columns_approved": round(100.0 * approved / len(meanings), 1) if meanings else 0.0,
            "pending_by_module": dict(Counter(r["module"] for r in queue)),
            "assigned_to_me": sum(1 for r in queue if str(r.get("assigned_to") or "").lower() in self._me()),
        }
        month = _month_start()
        calls = [c for c in s.select("gaia_llm_calls") if str(c.get("called_at") or "") >= month]
        out["ai_calls_month"] = len(calls)
        out["ai_tokens_month"] = sum(
            int(c["input_tokens"] or 0) + int(c["output_tokens"] or 0) for c in calls
        )
        out["ai_cost_month"] = round(sum(float(c["est_cost"] or 0) for c in calls), 2)
        out["ai_budget_month"] = self.g.cfg.llm.max_tokens_per_month
        if "quality" in self.installed():
            out["open_incidents"] = len(s.select("gaia_dq_incidents", {"status": ["open", "acknowledged"]}))
            out["quality_trend"] = self.quality_trend()
        out["recent_runs"] = s.select("gaia_runs", order_by="started_at DESC", limit=10)
        return out

    def _me(self) -> set[str]:
        return {p.lower() for p in self.actor.principals}

    # -- Review queue ------------------------------------------------------------------------------
    def queue(
        self,
        *,
        module: str | None = None,
        role: str | None = None,
        min_confidence: float | None = None,
        asset_like: str | None = None,
        mine: bool = False,
    ) -> list[Row]:
        rows = self.review.queue(
            module=module, role=role, min_confidence=min_confidence, asset_like=asset_like
        )
        if mine:
            me = self._me()
            rows = [r for r in rows if str(r.get("assigned_to") or "").lower() in me]
        return rows

    def bulk_approve(self, item_type: str, item_ids: list[str]) -> Any:
        if item_type in NO_BULK:
            raise ValueError(f"{item_type} items are approved one at a time")
        return self.review.bulk_approve(item_type, item_ids, self.actor)

    # -- Review item -------------------------------------------------------------------------------
    def item(self, item_type: str, item_id: str) -> dict[str, Any]:
        t = ITEM_TYPES[item_type]
        row = self.review.get(item_type, item_id)
        hist = items.history(self.g.store, item_type, item_id)
        detail: dict[str, Any] = {
            "type": item_type,
            "row": row,
            "asset": row.get(t.asset_sql) if t.asset_sql in row else None,
            "editable": list(t.editable),
            "evidence": _loads(row.get("evidence_json"), []) or [],
            "history": hist,
            "bulk_allowed": item_type not in NO_BULK,
            "drift": self.drift_for(item_type, item_id),
        }
        if item_type == "column_meaning":
            detail["alternatives"] = _loads(row.get("alternatives_json"), []) or []
            detail["samples"] = self.samples(str(row["asset_id"]), str(row["column_name"]))
        elif item_type == "dq_rule":
            detail["dry_run"] = {
                "rows_checked": row.get("dryrun_rows_checked"),
                "rows_failed": row.get("dryrun_rows_failed"),
                "fail_rate": row.get("dryrun_fail_rate"),
                "samples": _loads(row.get("dryrun_samples_json"), []) or [],
            }
        elif item_type == "mapping":
            detail["sources"] = _loads(row.get("source_refs_json"), []) or []
            detail["validation"] = _loads(row.get("validation_json"), {}) or {}
        elif item_type == "map_artifact":
            detail["validation"] = _loads(row.get("validation_report_json"), {}) or {}
        elif item_type == "kpi_candidate":
            detail["variants"] = _loads(row.get("variants_json"), []) or []
        return detail

    def drift_for(self, item_type: str, item_id: str) -> Row | None:
        rows = self.g.store.select(
            "gaia_drift_events",
            {"entity_type": item_type, "entity_id": item_id},
            order_by="detected_at DESC",
            limit=1,
        )
        return rows[0] if rows else None

    def samples(self, asset_id: str, column: str) -> list[dict[str, Any]]:
        """Top values from the latest profile, masked the way the model sees them (spec 13.2)."""
        rows = self.g.store.select("gaia_profiles", {"asset_id": asset_id, "column_name": column})
        if not rows:
            return []
        latest = max(rows, key=lambda r: str(r.get("profiled_at") or ""))
        prof = json.loads(latest["profile_json"])
        approved = self.g.store.select(
            "gaia_column_meanings",
            {
                "asset_id": asset_id,
                "column_name": column,
                "is_current": True,
                "status": ["approved", "published"],
            },
        )
        sem = approved[0].get("semantic_type") if approved else None
        col = ColumnSchema(name=column, data_type=str(latest.get("data_type") or "string"))
        sensitive = column_is_sensitive(col, self.g.cfg.privacy, sem)
        return mask_top_values(
            prof.get("top_values") or [], sensitive_column=sensitive, privacy=self.g.cfg.privacy
        )

    def approve(
        self, item_type: str, item_id: str, *, note: str | None = None, edits: Row | None = None
    ) -> Row:
        return self.review.approve(item_type, item_id, self.actor, note=note, edits=edits or None)

    def reject(self, item_type: str, item_id: str, reason: str) -> Row:
        if not reason.strip():
            raise ValueError("a reason is required to reject")
        return self.review.reject(item_type, item_id, self.actor, reason=reason)

    def send_to_owner(self, item_type: str, item_id: str, owner: str, note: str | None = None) -> Row:
        return self.review.send_to_owner(item_type, item_id, self.actor, owner=owner, note=note)

    def ask(self, item_type: str, item_id: str, note: str) -> Row:
        return self.review.add_note(item_type, item_id, self.actor, note=note)

    # -- Asset -------------------------------------------------------------------------------------
    def assets(self) -> list[str]:
        return sorted(r["asset_id"] for r in self.g.store.select("gaia_assets", {"in_scope": True}))

    def asset(self, asset_id: str) -> dict[str, Any]:
        s = self.g.store
        info = s.select("gaia_assets", {"asset_id": asset_id})
        out: dict[str, Any] = {
            "asset": info[0] if info else {"asset_id": asset_id},
            "columns": sorted(
                s.select("gaia_column_meanings", {"asset_id": asset_id, "is_current": True}),
                key=lambda r: str(r["column_name"]).lower(),
            ),
        }
        try:
            lin = self.g.collector.lineage(AssetRef.parse(asset_id))
            out["lineage"] = {"upstream": lin.upstream_tables, "downstream": lin.downstream_tables}
        except Exception as e:  # lineage is context, never a reason to fail the page
            out["lineage"] = {"error": str(e)}
        if "quality" in self.installed():
            out["rules"] = s.select("gaia_dq_rules", {"asset_id": asset_id, "is_current": True})
            out["scores"] = s.select(
                "gaia_dq_scores", {"asset_id": asset_id}, order_by="scored_at DESC", limit=30
            )
            out["incidents"] = s.select(
                "gaia_dq_incidents", {"asset_id": asset_id}, order_by="opened_at DESC"
            )
        return out

    def rerun_inference(self) -> str | None:
        if not self.roles() & {Role.ADMIN, Role.ENGINEER}:
            raise PermissionError("engineers and admins can start inference")
        return self.g.runtime.trigger_job("gaia-core-infer-meanings")

    # -- Quality -----------------------------------------------------------------------------------
    def quality_trend(self) -> dict[str, list[tuple[str, float | None]]]:
        series: dict[str, list[tuple[str, float | None]]] = defaultdict(list)
        for r in self.g.store.select("gaia_dq_scores", order_by="scored_at"):
            series[r["asset_id"]].append((str(r["scored_at"]), r.get("overall")))
        return dict(series)

    def quality(self) -> dict[str, Any]:
        s = self.g.store
        latest = s.select("gaia_dq_results", order_by="evaluated_at DESC", limit=1)
        results = s.select("gaia_dq_results", {"run_id": latest[0]["run_id"]}) if latest else []
        return {
            "trend": self.quality_trend(),
            "results": sorted(
                results, key=lambda r: (bool(r["passed"]), str(r["asset_id"]), str(r["rule_id"]))
            ),
            "incidents": s.select("gaia_dq_incidents", order_by="opened_at DESC"),
        }

    def set_incident(self, incident_id: str, status: str) -> None:
        from gaia.services.quality.monitor import set_incident_status

        set_incident_status(self.g, incident_id, status, self.actor.name)

    # -- Mapping -----------------------------------------------------------------------------------
    def mapping_projects(self) -> list[Row]:
        return self.g.store.select("gaia_map_projects", order_by="created_at DESC")

    def mapping_workbench(self, project_id: str) -> dict[str, Any]:
        s = self.g.store
        return {
            "targets": s.select("gaia_map_target_columns", {"project_id": project_id}),
            "mappings": s.select("gaia_mappings", {"project_id": project_id, "is_current": True}),
            "joins": s.select("gaia_map_joins", {"project_id": project_id, "is_current": True}),
            "artifacts": s.select("gaia_map_artifacts", {"project_id": project_id, "is_current": True}),
        }

    def generate_code(self) -> str | None:
        if not self.roles() & {Role.ADMIN, Role.ENGINEER}:
            raise PermissionError("engineers and admins can generate code")
        return self.g.runtime.trigger_job("gaia-map-codegen")

    # -- KPI library -------------------------------------------------------------------------------
    def kpi_library(self) -> dict[str, Any]:
        s = self.g.store
        return {
            "kpis": s.select("gaia_kpis", {"is_current": True}, order_by="name"),
            "candidates": s.select(
                "gaia_kpi_candidates", {"is_current": True, "status": ["proposed", "needs_owner"]}
            ),
            "publications": s.select("gaia_kpi_publications", order_by="published_at DESC"),
        }

    def certify(self, candidate_id: str, choices: list[Any], note: str | None = None) -> list[Row]:
        from gaia.services.semantics.decide import certify

        return certify(self.g, self.review, candidate_id, self.actor, choices, note=note)

    # -- Settings ----------------------------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        cfg = self.g.cfg
        return {
            "installed": self.g.store.select("gaia_install"),
            "roles": self.g.store.select("gaia_roles", order_by="role"),
            "scope": cfg.scope.model_dump(),
            "thresholds": cfg.review.model_dump(),
            "endpoints": {
                "chat": cfg.llm.chat_endpoint,
                "embeddings": cfg.llm.embed_endpoint,
                "backend": cfg.llm.backend,
            },
            "budgets": {"per_run": cfg.llm.max_tokens_per_run, "per_month": cfg.llm.max_tokens_per_month},
            "publish": cfg.publish.model_dump(),
        }

    def add_role(self, principal: str, role: str, scope: str = "*") -> None:
        if not self.is_admin():
            raise PermissionError("only admins change roles")
        Role(role)
        self.g.store.insert(
            "gaia_roles",
            [
                {
                    "principal": principal.strip(),
                    "principal_type": "unknown",
                    "role": role,
                    "scope_pattern": scope or "*",
                    "created_by": self.actor.name,
                    "created_at": items.now(),
                }
            ],
        )
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="role",
            entity_id=f"{principal}:{role}:{scope}",
            action="grant",
        )

    def remove_role(self, principal: str, role: str, scope: str = "*") -> None:
        if not self.is_admin():
            raise PermissionError("only admins change roles")
        self.g.store.delete("gaia_roles", {"principal": principal, "role": role, "scope_pattern": scope})
        items.audit(
            self.g.store,
            actor=self.actor.name,
            actor_type=ActorType.USER,
            entity_type="role",
            entity_id=f"{principal}:{role}:{scope}",
            action="revoke",
        )
