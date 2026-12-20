"""Every file that leaves GAIA is logged with the sha256 of the bytes served (D-124); value files are gated (D-125)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia

from gaia.domain import Actor, evidence
from gaia.jobs.core import job_setup
from gaia.services import access_log
from gaia.services.review import PermissionDenied

ADMIN = Actor(name="admin@x", groups=["gaia-admin@insightglobal.example"])
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])
VIEWER = Actor(name="nobody@x")
MSTR = "gaia_demo.crm.mbr_mstr"


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    for m in ("core", "quality"):
        job_setup(gg, m)
    return gg


def _model(g: Any, actor: Actor) -> Any:
    from gaia.ui.model import AppModel

    return AppModel(g, actor, session_id="s1")


def _exports(store: Any) -> list[dict[str, Any]]:
    return store.select("gaia_export_log")


def test_grant_script_logged_without_values(g) -> None:
    data = _model(g, ADMIN).download_grant_script()
    (row,) = _exports(g.store)
    assert row["what"] == "grant_script" and row["format"] == "sql" and row["includes_values"] == 0
    assert row["sha256"] == hashlib.sha256(data).hexdigest() and row["size_bytes"] == len(data)
    assert row["channel"] == "app" and row["session_id"] == "s1" and row["actor"] == "admin@x"
    assert json.loads(row["items_json"])[0]["type"] == "config"
    assert row["row_hash"] == evidence.row_hash("gaia_export_log", row)


def test_rules_file_logged_for_engineer(g) -> None:
    data = _model(g, ENGINEER).download_rules(MSTR, include_proposed=True)
    (row,) = _exports(g.store)
    assert row["what"] == "dq_rules" and row["includes_values"] == 1
    assert row["sha256"] == hashlib.sha256(data).hexdigest()


def test_value_file_denied_for_viewer(g) -> None:
    with pytest.raises(PermissionDenied):
        _model(g, VIEWER).download_rules(MSTR)
    assert _exports(g.store) == []
    (den,) = g.store.select("gaia_audit_log", {"action": "denied:export_values"})
    assert den["actor"] == "nobody@x" and den["entity_id"] == MSTR


def test_nothing_served_if_not_logged(g, monkeypatch: pytest.MonkeyPatch) -> None:
    real = g.store.insert

    def insert(table: str, rows: Any) -> Any:
        if table == "gaia_export_log":
            raise RuntimeError("down")
        return real(table, rows)

    monkeypatch.setattr(g.store, "insert", insert)
    with pytest.raises(RuntimeError, match=r"couldn.t record this export"):
        _model(g, ADMIN).download_text("target_yaml", "yaml", "t.yaml", "target: x\n")


def test_download_button_is_lazy() -> None:
    from gaia.ui.screens import _download

    calls: list[dict[str, Any]] = []
    made: list[int] = []

    class _Target:
        def download_button(self, label: str, **kw: Any) -> None:
            calls.append(kw)

    def make() -> bytes:
        made.append(1)
        return b"x"

    _download(_Target(), "Download", make, "f.sql", "text/plain", key="k")
    (kw,) = calls
    assert callable(kw["data"]) and kw["on_click"] == "ignore" and made == []
    assert kw["data"]() == b"x" and made == [1]


def test_download_disabled_with_reason() -> None:
    from gaia.ui.screens import _download

    calls: list[dict[str, Any]] = []

    class _Target:
        def download_button(self, label: str, **kw: Any) -> None:
            calls.append(kw)

    _download(_Target(), "Download", lambda: b"", "f", "m", key="k", disabled_reason="needs data_viewer")
    assert calls[0]["disabled"] is True and calls[0]["help"] == "needs data_viewer"


def test_cli_dq_export_logs_stdout(
    g, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import conftest
    from gaia import cli

    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: g)
    base = ["--config", str(conftest.DEMO_CONFIG), "--state", ":memory:"]
    assert cli.main([*base, "dq-export", MSTR, "--as", "eng@x", "--groups", ENGINEER_GROUP]) == 0
    out = capsys.readouterr().out
    (row,) = _exports(g.store)
    assert row["destination"] == "stdout" and row["channel"] == "cli" and row["includes_values"] == 1
    assert row["sha256"] == hashlib.sha256(out.encode()).hexdigest()


def test_cli_dq_export_denied_without_role(g, monkeypatch: pytest.MonkeyPatch) -> None:
    import conftest
    from gaia import cli

    monkeypatch.setattr("gaia.factory.build_from_args", lambda _a: g)
    base = ["--config", str(conftest.DEMO_CONFIG), "--state", ":memory:"]
    assert cli.main([*base, "dq-export", MSTR, "--as", "nobody@x"]) != 0
    assert _exports(g.store) == []
    assert g.store.select("gaia_audit_log", {"action": "denied:export_values"})


def test_record_export_hashes_utf8() -> None:
    _, digest = access_log.fingerprint("é")
    assert digest == hashlib.sha256("é".encode()).hexdigest()
