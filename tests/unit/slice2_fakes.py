"""Shared fakes for the audit slice 2 tests (identity, context, lineage, denials, roles, reconciliation)."""

from __future__ import annotations

from typing import Any

from gaia.domain import load_config
from gaia.services.container import Gaia


class FakeDatabricksRuntime:
    """What the CLI and jobs see of Databricks: who is signed in, and triggering jobs."""

    def __init__(self, me: str = "real@x", groups: list[str] | None = None, kind: str = "user") -> None:
        self.me = me
        self.groups = groups or []
        self.kind = kind
        self.triggered: list[tuple[str, dict[str, str] | None]] = []
        self.cancelled_runs: list[str] = []

    def current_principal(self) -> str:
        return self.me

    def current_groups(self) -> list[str]:
        return list(self.groups)

    def principal_kind(self) -> str:
        return self.kind

    def trigger_job(self, job_name: str, params: dict[str, str] | None = None) -> str | None:
        self.triggered.append((job_name, params))
        return "123"

    def cancel_run(self, platform_run_id: str) -> bool:
        self.cancelled_runs.append(platform_run_id)
        return True

    def secret(self, scope: str, key: str) -> str:
        return ""


def gaia(store: Any, *, runtime: Any = None, adapter: str = "local", **cfg_over: Any) -> Gaia:
    import conftest
    from gaia.adapters.local.context import LocalRuntime

    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.adapter = adapter  # type: ignore[assignment]
    for k, v in cfg_over.items():
        section, field = k.split("__")
        setattr(getattr(cfg, section), field, v)
    return Gaia(
        cfg=cfg,
        store=store,
        engine=None,  # type: ignore[arg-type]
        collector=None,  # type: ignore[arg-type]
        publisher=None,  # type: ignore[arg-type]
        runtime=runtime or LocalRuntime(),
        llm_backend=None,  # type: ignore[arg-type]
    )


def proposed_meaning(
    store: Any, *, asset: str = "gaia_demo.crm.mbr_mstr", col: str = "ZIP"
) -> dict[str, Any]:
    """A proposed column meaning for engineers, written the way the jobs write one."""
    from gaia.services import items

    row = {
        "asset_id": asset,
        "column_name": col,
        "business_name": "Postal code",
        "description": "Where the member lives",
        "semantic_type": "other",
        "unit": None,
        "pii": "none",
        "status": "proposed",
        "confidence": 0.95,
        "evidence_json": "[]",
        "alternatives_json": "[]",
        "rationale": "r",
        "proposed_by": "ai:test",
        "proposed_at": items.now(),
        "assigned_role": "engineer",
        "assigned_to": None,
    }
    return items.add_version(
        store, "column_meaning", None, row, actor="gaia-job", actor_type="service", action="propose"
    )


ENGINEER_GROUP = "data-engineers@crunchyfit.example"
