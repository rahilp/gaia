"""Structured app logs (D-148): one JSON line per record, shipped to ``gaia_app_logs``.

``configure`` sets up the ``gaia`` logger for the app, the CLI and every job: a stderr handler writing JSON lines
(UTC time, level, logger, scrubbed message, and the audit context's run, actor, session, request and correlation
ids and channel), and, when the table exists, a handler that ships records to ``gaia_app_logs`` (append-only,
row-hashed, sealed, 6 years) in batches from a background thread. A failed write goes to stderr as JSON lines
marked ``"shipped": false``; logging never raises into the app.
"""

from __future__ import annotations

import atexit
import collections
import json
import logging
import os
import sys
import threading
import time
from datetime import UTC, datetime
from typing import IO, Any

from gaia.domain import audit_context, evidence
from gaia.domain.scrub import scrub_error

TABLE = "gaia_app_logs"
MAX_TEXT = 4000
QUEUE_CAP = 10_000
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_SELF = __name__
_STATE = threading.local()
_PROCESS = {"name": "gaia"}

_CTX_FIELDS = (
    ("run_id", "run_id"),
    ("actor", "principal"),
    ("session_id", "session_id"),
    ("request_id", "request_id"),
    ("correlation_id", "correlation_id"),
    ("channel", "channel"),
    ("platform_run_id", "platform_run_id"),
)


class ContextFilter(logging.Filter):
    """Stamps each record, in the emitting thread, with the audit context and the process name."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "gaia_stamped", False):
            return True
        c = audit_context.current()
        for name, attr in _CTX_FIELDS:
            v = getattr(c, attr, None)
            setattr(record, f"gaia_{name}", None if v in (None, "") else str(v))
        record.gaia_process = _PROCESS["name"]
        record.gaia_logged_at = datetime.fromtimestamp(record.created, UTC)
        record.gaia_stamped = True
        return True


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _message(record: logging.LogRecord) -> str:
    try:
        msg = record.getMessage()
    except Exception:
        msg = str(record.msg)
    return scrub_error(msg)[:MAX_TEXT]


def _exc(record: logging.LogRecord) -> str | None:
    if not record.exc_info:
        return None
    text = logging.Formatter().formatException(record.exc_info)
    return scrub_error(text)[-MAX_TEXT:]


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    ContextFilter().filter(record)
    out: dict[str, Any] = {
        "ts": _iso(record.gaia_logged_at),  # type: ignore[attr-defined]
        "level": record.levelname,
        "logger": record.name,
        "message": _message(record),
    }
    for name, _ in _CTX_FIELDS:
        out[name] = getattr(record, f"gaia_{name}", None)
    out["process"] = getattr(record, "gaia_process", None)
    out["exc"] = _exc(record)
    return {k: v for k, v in out.items() if v is not None}


class JsonFormatter(logging.Formatter):
    """One JSON object per line; message and traceback scrubbed of data values (D-121)."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(_fields(record), ensure_ascii=False, default=str)


def _row(record: logging.LogRecord) -> dict[str, Any]:
    f = _fields(record)
    row = {
        "log_id": audit_context.new_id(),
        "logged_at": record.gaia_logged_at,  # type: ignore[attr-defined]
        "level": f["level"],
        "logger": f["logger"],
        "message": f["message"],
        "exc_text": f.get("exc"),
        "process": f.get("process"),
        **{name: f.get(name) for name, _ in _CTX_FIELDS},
    }
    return {k: v for k, v in row.items() if v is not None}


class TableHandler(logging.Handler):
    """Ships records to ``gaia_app_logs`` in batches from a daemon thread; never writes in the emitting thread
    (so never inside an item transaction) and never raises."""

    def __init__(
        self,
        store: Any,
        *,
        batch_size: int = 100,
        flush_seconds: float = 5.0,
        fallback: IO[str] | None = None,
        start: bool = True,
    ) -> None:
        super().__init__()
        self.store = store
        self.batch_size = batch_size
        self.flush_seconds = flush_seconds
        self.fallback = fallback
        self._q: collections.deque[dict[str, Any]] = collections.deque()
        self._qlock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.dropped = 0
        self._backoff = 0.0
        self._retry_at = 0.0
        self._thread: threading.Thread | None = None
        self.addFilter(ContextFilter())
        if start:
            self._thread = threading.Thread(target=self._loop, name="gaia-app-logs", daemon=True)
            self._thread.start()

    def _out(self) -> IO[str]:
        return self.fallback if self.fallback is not None else sys.stderr

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(_STATE, "shipping", False) or record.name == _SELF or record.name.startswith(_SELF + "."):
            return
        try:
            row = _row(record)
        except Exception:
            return
        warn = False
        with self._qlock:
            if len(self._q) >= QUEUE_CAP:
                self.dropped += 1
                warn = self.dropped == 1
            else:
                self._q.append(row)
            full = len(self._q) >= self.batch_size
        if warn:
            self._write_fallback(
                [{"level": "WARNING", "message": "app log queue full: records are being dropped"}]
            )
        if full:
            self._wake.set()

    def handleError(self, record: logging.LogRecord) -> None:
        return

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.flush_seconds)
            self._wake.clear()
            if time.monotonic() >= self._retry_at:
                self.flush()

    def _write_fallback(self, rows: list[dict[str, Any]]) -> None:
        try:
            out = self._out()
            for r in rows:
                line = {k: (_iso(v) if isinstance(v, datetime) else v) for k, v in r.items()}
                out.write(json.dumps({**line, "shipped": False}, ensure_ascii=False, default=str) + "\n")
            out.flush()
        except Exception:
            pass

    def flush(self) -> None:
        """Insert what is queued, in one call. On failure the batch goes to stderr and the next try waits
        (doubling, up to 5 minutes)."""
        with self._flush_lock:
            with self._qlock:
                batch = list(self._q)
                self._q.clear()
            if not batch:
                return
            _STATE.shipping = True
            try:
                from gaia.services import items

                rows = [
                    evidence.stamp(self.store, TABLE, items.existing(self.store, TABLE, dict(r)))
                    for r in batch
                ]
                self.store.insert(TABLE, rows)
                self._backoff = 0.0
                self._retry_at = 0.0
            except Exception:
                self._write_fallback(batch)
                self._backoff = min(300.0, (self._backoff or self.flush_seconds) * 2)
                self._retry_at = time.monotonic() + self._backoff
            finally:
                _STATE.shipping = False

    def close(self) -> None:
        try:
            self._stop.set()
            self._wake.set()
            self.flush()
        except Exception:
            pass
        super().close()


def _level(name: str) -> int:
    return int(logging.getLevelName(str(name).upper())) if str(name).upper() in LEVELS else logging.WARNING


def configure(g: Any = None, *, process: str, level: str | None = None) -> logging.Logger:
    """Set up the ``gaia`` logger (idempotent): JSON to stderr at ``logs.console_level`` (``GAIA_LOG_LEVEL``
    wins), and to ``gaia_app_logs`` at ``logs.level`` when ``g`` is given and the table exists."""
    _PROCESS["name"] = process
    logger = logging.getLogger("gaia")
    for h in list(logger.handlers):
        if getattr(h, "_gaia_handler", False):
            logger.removeHandler(h)
            if isinstance(h, TableHandler):
                h.close()
    cfg = getattr(getattr(g, "cfg", None), "logs", None)
    console = os.environ.get("GAIA_LOG_LEVEL") or level or (cfg.console_level if cfg else "WARNING")
    ship_level = cfg.level if cfg else "INFO"
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(JsonFormatter())
    stream.addFilter(ContextFilter())
    stream.setLevel(_level(console))
    stream._gaia_handler = True  # type: ignore[attr-defined]
    logger.addHandler(stream)
    levels = [_level(console)]
    if g is not None and cfg is not None and cfg.ship:
        try:
            ok = bool(g.store.table_exists(TABLE))
        except Exception:
            ok = False
        if ok:
            th = TableHandler(g.store, batch_size=cfg.batch_size, flush_seconds=cfg.flush_seconds)
            th.setLevel(_level(ship_level))
            th._gaia_handler = True  # type: ignore[attr-defined]
            logger.addHandler(th)
            levels.append(_level(ship_level))
    logger.setLevel(min(levels))
    logger.propagate = True  # pytest's caplog and a host's root handlers still see records
    return logger


def handlers() -> list[logging.Handler]:
    return [h for h in logging.getLogger("gaia").handlers if getattr(h, "_gaia_handler", False)]


def flush() -> None:
    for h in handlers():
        h.flush()


@atexit.register
def _close_all() -> None:
    for h in handlers():
        if isinstance(h, TableHandler):
            h.close()
