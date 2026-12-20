"""What every installer stage shares."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gaia.domain.config import GaiaConfig
from gaia.install.answers import InstallAnswers
from gaia.install.runner import Databricks
from gaia.install.state import InstallState

Ask = Callable[[str, str], str]


@dataclass
class Me:
    user: str = ""
    groups: set[str] = field(default_factory=set)
    metastore_admin: bool = False
    workspace_admin: bool = False


@dataclass
class Ctx:
    a: InstallAnswers
    cfg: GaiaConfig
    root: Path
    config_path: Path
    sdir: Path
    db: Databricks
    st: InstallState
    out: Callable[[str], None]
    now: Callable[[], str]
    ask: Ask | None = None
    interactive: bool = False
    run_grants: bool = False
    grants_done: bool = False
    allow_dev: bool = False
    mode: str = "install"
    config_text: str = ""
    me: Me = field(default_factory=Me)
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def target(self) -> str:
        return self.a.target

    @property
    def job_principal(self) -> str:
        """Who the jobs run as: the service principal's application id, or the installer (target customer)."""
        return self.a.jobs.service_principal if self.target == "customer_sp" else self.me.user

    @property
    def app_principal(self) -> str:
        return self.st.app.get("principal", "")
