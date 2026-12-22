"""The set of adapters and config a job or the app works with."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from gaia.adapters.base import (
    ContextCollector,
    Engine,
    GenieOps,
    GovernanceOps,
    PipelineOps,
    Publisher,
    Runtime,
    StateStore,
)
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
    governance_ops: GovernanceOps | None = None  # Governance module (D-170)
    genie_ops: GenieOps | None = None  # a Genie space from approved work (D-188)

    def __post_init__(self) -> None:
        from gaia.services import sqlsafe

        # The functions gaia.yaml allows in model-written and typed SQL besides the built-in ones (D-191).
        sqlsafe.allow_functions(self.cfg.sql.extra_functions)

    def gateway(self, *, run_id: str | None, module: str = "core") -> Gateway:
        return Gateway(
            self.llm_backend,
            self.store,
            self.cfg.llm,
            run_id=run_id,
            module=module,
            privacy_fingerprint=self.privacy_fingerprint(),
            privacy_version=self.privacy_version,
        )

    def second_backend(self) -> ChatBackend:
        """The model that checks drafts (D-187): ``llm.review_endpoint`` when it is set and the backend can
        switch endpoints, otherwise the model that writes."""
        name = self.cfg.llm.review_endpoint.strip()
        switch = getattr(self.llm_backend, "with_chat_endpoint", None)
        if name and callable(switch) and name != getattr(self.llm_backend, "chat_endpoint", None):
            return cast(ChatBackend, switch(name))
        return self.llm_backend

    def privacy_fingerprint(self) -> str:
        """sha256 of the privacy settings in effect (D-133)."""
        import hashlib

        return hashlib.sha256(self.cfg.privacy.model_dump_json().encode()).hexdigest()

    def privacy_version(self) -> str:
        """The saved privacy settings version in effect, or ``config`` when only gaia.yaml sets them."""
        if not self.store.table_exists("gaia_settings"):
            return "config"
        rows = self.store.select("gaia_settings", {"section": "privacy"})
        return str(max(int(r.get("version") or 0) for r in rows)) if rows else "config"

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
