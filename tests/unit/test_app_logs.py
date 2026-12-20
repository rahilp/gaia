"""Structured app logs (D-148): JSON lines with the audit context, shipped to gaia_app_logs, never raising."""

from __future__ import annotations

import io
import json
import logging
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain import audit_context, evidence
from gaia.jobs.core import job_setup
from gaia.services import app_logs


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


@pytest.fixture(autouse=True)
def _reset() -> Any:
    yield
    logger = logging.getLogger("gaia")
    for h in app_logs.handlers():
        logger.removeHandler(h)
        h.close()


def _record(msg: str, *args: Any, level: int = logging.INFO, exc: Any = None) -> logging.LogRecord:
    return logging.LogRecord("gaia.test", level, __file__, 1, msg, args, exc)


def test_json_line_carries_context_and_is_scrubbed() -> None:
    with audit_context.bind(channel="app", session_id="s1", request_id="r1", principal="ana@x"):
        line = app_logs.JsonFormatter().format(_record("bad value %s", "Jane.Doe@example.com"))
    d = json.loads(line)
    assert d["ts"].endswith("Z") and d["level"] == "INFO" and d["logger"] == "gaia.test"
    assert d["session_id"] == "s1" and d["request_id"] == "r1" and d["actor"] == "ana@x"
    assert d["channel"] == "app"
    assert "Jane.Doe@example.com" not in d["message"]


def test_table_handler_ships_hashed_rows(g) -> None:
    h = app_logs.TableHandler(g.store, batch_size=10, start=False)
    with audit_context.bind(channel="job", run_id="run-1"):
        h.handle(_record("started"))
        h.handle(_record("finished"))
    assert g.store.select(app_logs.TABLE) == []  # nothing written in the emitting thread
    h.flush()
    rows = g.store.select(app_logs.TABLE)
    assert sorted(r["message"] for r in rows) == ["finished", "started"]
    for r in rows:
        assert r["run_id"] == "run-1" and r["row_hash"] == evidence.row_hash(app_logs.TABLE, r)


def test_failed_ship_falls_back_to_stderr(g, monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.StringIO()
    h = app_logs.TableHandler(g.store, start=False, fallback=out)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(g.store, "insert", boom)
    h.handle(_record("lost?"))
    h.flush()  # never raises
    (line,) = out.getvalue().splitlines()
    assert json.loads(line)["shipped"] is False and json.loads(line)["message"] == "lost?"


def test_configure_is_idempotent_and_ships(g, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GAIA_LOG_LEVEL", raising=False)
    app_logs.configure(g, process="test")
    app_logs.configure(g, process="test")
    hs = app_logs.handlers()
    assert len(hs) == 2 and sum(isinstance(h, app_logs.TableHandler) for h in hs) == 1
    logging.getLogger("gaia.x").info("hello from a job")
    app_logs.flush()
    (row,) = [r for r in g.store.select(app_logs.TABLE) if r["message"] == "hello from a job"]
    assert row["process"] == "test" and row["level"] == "INFO"


def test_configure_without_g_logs_to_stderr_only() -> None:
    app_logs.configure(None, process="demo", level="INFO")
    hs = app_logs.handlers()
    assert len(hs) == 1 and not isinstance(hs[0], app_logs.TableHandler)


def test_job_entry_flushes_app_logs_even_on_failure(monkeypatch) -> None:
    import pytest

    from gaia.jobs.core import entry
    from gaia.services import app_logs

    calls: list[int] = []
    monkeypatch.setattr(app_logs, "flush", lambda: calls.append(1))

    @entry
    def job() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        job()
    assert calls == [1]
