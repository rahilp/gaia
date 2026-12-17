"""Architecture rules (spec 5.6, 7) and generated-file sync."""

from __future__ import annotations

import re
import subprocess
import sys

from conftest import ROOT

SRC = ROOT / "src" / "gaia"
FORBIDDEN = re.compile(
    r"^\s*(from|import)\s+(pyspark|databricks|gaia\.adapters\.(local|databricks)|gaia\.factory)\b", re.M
)


def test_shared_code_imports_no_platform_code() -> None:
    offenders = []
    for pkg in ("domain", "services", "readers", "llm/templates.py", "llm/gateway.py"):
        paths = [SRC / pkg] if pkg.endswith(".py") else list((SRC / pkg).rglob("*.py"))
        for p in paths:
            if FORBIDDEN.search(p.read_text()):
                offenders.append(str(p.relative_to(ROOT)))
    assert offenders == []


def test_sqlite_migrations_in_sync() -> None:
    r = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "gen_sqlite_migrations.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout


def test_prompt_schemas_in_sync() -> None:
    r = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "gen_prompt_schemas.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_no_secrets_committed() -> None:
    pattern = re.compile(r"(dapi[0-9a-f]{32}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY)")
    hits = [
        str(p)
        for p in ROOT.rglob("*")
        if p.is_file()
        and ".venv" not in p.parts
        and ".git" not in p.parts
        and p.suffix in {".py", ".yaml", ".yml", ".md", ".json", ".sql", ".toml"}
        and pattern.search(p.read_text(errors="ignore"))
    ]
    assert hits == []
