"""The set of adapters and config a job or the app works with."""

from __future__ import annotations

from dataclasses import dataclass, field

from gaia.adapters.base import ContextCollector, Engine, PipelineOps, Publisher, Runtime, StateStore
from gaia.domain.config import GaiaConfig
from gaia.llm.backends.base import ChatBackend
from gaia.llm.gateway import Gateway


@dataclass
class Gaia:
    cfg: GaiaConfig
    store: StateStore
    engine: Engine
    collector: ContextCollector
    publisher: Publisher
    runtime: Runtime
    llm_backend: ChatBackend
    extras: dict[str, object] = field(default_factory=dict)
    pipeline_ops: PipelineOps | None = None  # Pipelines module (spec 12.11)

    def gateway(self, *, run_id: str | None, module: str = "core") -> Gateway:
        return Gateway(self.llm_backend, self.store, self.cfg.llm, run_id=run_id, module=module)

    def admin_principal(self) -> str:
        for r in self.cfg.roles:
            if r.role == "admin":
                return r.principal
        rows = (
            self.store.select("gaia_roles", {"role": "admin"})
            if self.store.table_exists("gaia_roles")
            else []
        )
        return str(rows[0]["principal"]) if rows else "gaia-admin"
