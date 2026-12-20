"""The install's state folder (.gaia/install/<host>__<catalog>.<schema>/) and its state.json.

state.json records each finished step, so ``--resume`` (or a plain rerun) continues where it stopped.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_stamp(now: str) -> str:
    return re.sub(r"[^0-9TZ]", "", now)


def state_dir(base: Path, host: str, catalog: str, schema: str) -> Path:
    """``base`` is normally <repo>/.gaia/install (git ignores .gaia/)."""
    slug = re.sub(r"[^a-z0-9.-]+", "-", (urlparse(host).netloc or host).lower()).strip("-")
    return base / f"{slug}__{catalog}.{schema}"


def find_state_dirs(base: Path) -> list[Path]:
    return sorted(p for p in base.glob("*") if (p / "answers.yaml").exists()) if base.exists() else []


@dataclass
class InstallState:
    path: Path
    install_id: str = ""
    mode: str = "install"
    target: str = ""
    answers_sha256: str = ""
    started_at: str = ""
    finished_at: str = ""
    operator: str = ""
    app: dict[str, str] = field(default_factory=dict)
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    grant_files: list[dict[str, str]] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)
    history: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> InstallState | None:
        f = path / "state.json"
        if not f.exists():
            return None
        d = json.loads(f.read_text())
        d.pop("schema", None)
        return cls(path=path, **d)

    def save(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        d = {k: v for k, v in self.__dict__.items() if k != "path"}
        (self.path / "state.json").write_text(json.dumps({"schema": 1, **d}, indent=2) + "\n")

    def new_run(self, mode: str, target: str, answers_sha: str, operator: str, now: str) -> None:
        if self.install_id:
            self.history.append(
                {
                    "install_id": self.install_id,
                    "mode": self.mode,
                    "finished_at": self.finished_at or "unfinished",
                }
            )
        self.install_id = f"inst-{utc_stamp(now)}-{secrets.token_hex(3)}"
        self.mode, self.target, self.answers_sha256, self.operator = mode, target, answers_sha, operator
        self.started_at, self.finished_at = now, ""
        self.steps = {}

    @property
    def unfinished(self) -> bool:
        return bool(self.install_id) and not self.finished_at

    def done(self, step: str) -> bool:
        return self.steps.get(step, {}).get("status") == "done"

    def mark(self, step: str, status: str, now: str, **extra: str) -> None:
        s = self.steps.setdefault(step, {})
        s.update(status=status, at=now, **{k: v for k, v in extra.items() if v})
        self.save()

    def add_grant_file(self, path: Path, sha: str, ran_by: str, now: str) -> None:
        self.grant_files = [g for g in self.grant_files if g["path"] != path.name]
        self.grant_files.append({"path": path.name, "sha256": sha, "ran_by": ran_by, "at": now})
        self.save()
