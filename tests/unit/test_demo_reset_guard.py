"""tools/demo_reset.py deletes GAIA's schema only when it is marked dev and no legal hold is on (D-108)."""

from __future__ import annotations

import importlib.util
import json
import re
from typing import Any

import pytest

from gaia.domain import load_config

MARKED = [["Catalog Name", "workspace"], ["Namespace Name", "gaia"], ["Properties", "((gaia.env,dev))"]]
UNMARKED = [["Catalog Name", "workspace"], ["Namespace Name", "gaia"], ["Properties", ""]]


def _tool() -> Any:
    import conftest

    spec = importlib.util.spec_from_file_location("demo_reset", conftest.ROOT / "tools" / "demo_reset.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeSql:
    def __init__(self, *, exists: bool = True, described: Any = UNMARKED, hold: bool | None = None) -> None:
        self.log: list[str] = []
        self.answers: list[tuple[str, Any]] = [
            (r"^SHOW SCHEMAS", [["gaia"]] if exists else []),
            (r"^DESCRIBE SCHEMA EXTENDED", described),
            (r"^SHOW TABLES", [["gaia", "gaia_install", False], ["gaia", "gaia_settings", False]]),
            (r"FROM .*gaia_settings", [[json.dumps({"legal_hold": hold})]] if hold is not None else []),
        ]

    def run(self, stmt: str) -> list[list[Any]]:
        self.log.append(stmt)
        for pattern, rows in self.answers:
            if re.search(pattern, stmt):
                return rows
        return []


@pytest.fixture()
def cfg():
    import conftest

    return load_config(conftest.DEMO_CONFIG)


def test_reset_refuses_unmarked_schema(cfg) -> None:
    sql = FakeSql()
    with pytest.raises(SystemExit, match="isn't marked as a dev schema"):
        _tool().reset_guard(sql, "workspace.gaia", cfg)
    assert not any("DROP" in s for s in sql.log)


def test_reset_refuses_under_legal_hold(cfg) -> None:
    with pytest.raises(SystemExit, match="legal hold"):
        _tool().reset_guard(FakeSql(described=MARKED, hold=True), "workspace.gaia", cfg)
    cfg.audit.legal_hold = True
    with pytest.raises(SystemExit, match="legal hold"):
        _tool().reset_guard(FakeSql(described=MARKED), "workspace.gaia", cfg)


def test_reset_refuses_a_separate_audit_schema(cfg) -> None:
    cfg.audit.audit_schema, cfg.audit.admin_group = "main.gaia_audit", "gaia-admins"
    with pytest.raises(SystemExit, match="never deletes an audit schema"):
        _tool().reset_guard(FakeSql(described=MARKED), "workspace.gaia", cfg)


def test_reset_allowed_when_marked_dev(cfg) -> None:
    _tool().reset_guard(FakeSql(described=MARKED, hold=False), "workspace.gaia", cfg)


def test_reset_ok_when_schema_missing(cfg) -> None:
    _tool().reset_guard(FakeSql(exists=False), "workspace.gaia", cfg)


def test_main_guards_before_destroy(cfg, monkeypatch) -> None:
    import gaia.domain

    tool = _tool()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(tool, "Sql", lambda _wid: FakeSql())
    monkeypatch.setattr(tool, "cli", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(tool, "app_principal", lambda: calls.append(("app_principal",)) or "")
    monkeypatch.setattr(gaia.domain, "load_config", lambda _p: cfg)
    with pytest.raises(SystemExit, match="isn't marked"):
        tool.main(["--warehouse-id", "w", "--confirm", "reset-demo"])
    assert calls == []  # nothing was destroyed, not even looked up
