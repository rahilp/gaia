"""Versioned, additive migrations per store dialect and module.

Layout: ``migrations/<dialect>/<module>/NNNN_description.sql`` (DECISIONS D-004). SQL files use
``${catalog}`` and ``${schema}`` placeholders; the store decides how to qualify names.

The SQLite files are generated from the Databricks ones by ``tools/gen_sqlite_migrations.py`` and a
unit test checks they stay in sync.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from gaia import __version__
from gaia.adapters.base import StateStore

MIGRATIONS_DIR = Path(__file__).parent
_FILE_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


@dataclass(frozen=True)
class Migration:
    module: str
    number: int
    path: Path

    @property
    def name(self) -> str:
        return self.path.stem


def list_migrations(dialect: str, module: str) -> list[Migration]:
    folder = MIGRATIONS_DIR / dialect / module
    if not folder.is_dir():
        raise FileNotFoundError(f"no migrations for dialect={dialect} module={module}")
    found = []
    for p in folder.iterdir():
        m = _FILE_RE.match(p.name)
        if m:
            found.append(Migration(module, int(m.group(1)), p))
    found.sort(key=lambda m: m.number)
    numbers = [m.number for m in found]
    # Gaps are allowed so parallel branches can reserve number ranges (D-141); repeats and a missing 0001 aren't.
    if len(set(numbers)) != len(numbers) or (numbers and numbers[0] != 1):
        raise ValueError(f"migrations for {module} must start at 0001 and never repeat a number: {numbers}")
    return found


_CREATE_RE = re.compile(r"CREATE TABLE IF NOT EXISTS \$\{catalog\}\.\$\{schema\}\.(\w+)", re.I)


def module_tables(module: str) -> list[str]:
    """The tables a module's migrations create (for ``teardown --purge``)."""
    names: list[str] = []
    for mig in list_migrations("databricks", module):
        for name in _CREATE_RE.findall(mig.path.read_text()):
            if name not in names:
                names.append(name)
    return names


def current_version(store: StateStore, module: str) -> int:
    if not store.table_exists("gaia_install"):
        return 0
    rows = store.select("gaia_install", {"module": module})
    return max((int(r["migration_version"] or 0) for r in rows), default=0)


def apply_migrations(store: StateStore, module: str, *, actor: str = "gaia-setup") -> list[str]:
    """Apply pending migrations for ``module`` in order. Safe to run again."""
    applied: list[str] = []
    have = current_version(store, module)
    for mig in list_migrations(store.dialect, module):
        if mig.number <= have:
            continue
        sql = mig.path.read_text()
        try:
            store.execute_script(sql)
        except Exception as e:
            _explain_audit_permission(store, mig, sql, e)
            raise
        applied.append(mig.name)
        have = mig.number
    if applied or not store.select("gaia_install", {"module": module}):
        _record(store, module, have, actor)
    return applied


def _explain_audit_permission(store: StateStore, mig: Migration, sql: str, e: Exception) -> None:
    """With a separate audit schema (D-105) only its admin group may change the audit tables."""
    routed = getattr(store, "is_routed", None)
    audit = getattr(store, "audit_schema", None)
    text = str(e).upper()
    if not (callable(routed) and audit and ("PERMISSION" in text or "INSUFFICIENT" in text)):
        return
    if not any(routed(t) for t in _TABLE_RE.findall(sql)):
        return
    owner = getattr(store, "audit_owner", "") or "the audit admin group"
    raise RuntimeError(
        f"Migration {mig.name} changes audit tables in {'.'.join(audit)}, which only {owner} can change. "
        f"Run `gaia --config ... setup core` as a member of {owner}, then run gaia-core-setup again."
    ) from e


_TABLE_RE = re.compile(r"\$\{catalog\}\.\$\{schema\}\.(\w+)")


def _record(store: StateStore, module: str, version: int, actor: str) -> None:
    now = datetime.now(UTC)
    if store.select("gaia_install", {"module": module}):
        store.update(
            "gaia_install",
            {"migration_version": version, "version": __version__, "status": "installed"},
            {"module": module},
        )
    else:
        store.insert(
            "gaia_install",
            [
                {
                    "module": module,
                    "version": __version__,
                    "status": "installed",
                    "config_json": None,
                    "installed_by": actor,
                    "installed_at": now,
                    "migration_version": version,
                }
            ],
        )
