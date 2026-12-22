"""How the Databricks adapters run SQL.

Jobs run on Databricks compute and use the job's Spark session (``SparkRunner``). The review app has no
Spark; it uses a SQL warehouse through ``databricks-sql-connector`` (``WarehouseRunner``), optionally with
the signed-in user's token so Unity Catalog permissions apply to that user (spec 12).

Both take named parameters (``:name``) so values never get spliced into SQL text.
"""

from __future__ import annotations

import contextlib
import re
import threading
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

Row = dict[str, Any]
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def ident(name: str) -> str:
    """A safe, backtick-quoted identifier part."""
    if not name or "`" in name or "\x00" in name:
        raise ValueError(f"bad identifier {name!r}")
    return f"`{name}`"


def plain_ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad identifier {name!r}")
    return name


def quote_name(*parts: str) -> str:
    return ".".join(ident(p) for p in parts)


def string_literal(text: str) -> str:
    """A Spark SQL string literal. Backslash is an escape character in Spark SQL by default. ``${`` is written
    ``$\\{``, which reads back as the same two characters: a Spark session replaces ``${name}`` in the text of
    a statement, also inside a string, with a setting's or an environment variable's value (D-191)."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'").replace("${", "$\\{") + "'"


def split_statements(script: str) -> Iterator[str]:
    """Split a SQL script on ``;`` outside quotes, ``$$`` blocks and ``--`` comments."""
    buf: list[str] = []
    i, n = 0, len(script)
    quote: str | None = None
    while i < n:
        ch = script[i]
        if quote:
            buf.append(ch)
            if quote == "$$" and script.startswith("$$", i):
                buf.append("$")
                i += 2
                quote = None
                continue
            if ch == "\\" and quote != "$$" and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if script.startswith("--", i):
            j = script.find("\n", i)
            i = n if j < 0 else j + 1
            buf.append("\n")
            continue
        if script.startswith("$$", i):
            quote = "$$"
            buf.append("$$")
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                yield stmt
            buf = []
        else:
            buf.append(ch)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        yield stmt


def normalize_value(v: Any) -> Any:
    """Values as the shared code expects them (the same shapes the SQLite store returns)."""
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=UTC)  # sessions run in UTC (spec 8.10; SET TIME ZONE on warehouses, D-149)
        return v.astimezone(UTC).isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


@runtime_checkable
class SqlRunner(Protocol):
    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> list[Row]: ...

    def execute(self, sql: str, params: Mapping[str, Any] | None = None) -> int:
        """Run a statement; returns the number of affected rows when the platform reports it, else -1."""
        ...


def _affected(rows: list[Row]) -> int:
    if rows and "num_affected_rows" in rows[0]:
        return int(rows[0]["num_affected_rows"] or 0)
    return -1


# Spark replaces ${name}, ${env:NAME}, ${system:name} and ${sparkconf:name} in the text of a statement before
# it reads the SQL (spark.sql.variable.substitute, on by default): a name it doesn't know becomes nothing, an
# environment variable becomes its value. Text GAIA puts into SQL never needs that, and a description or a
# formula that someone typed must not be able to read the compute's settings (D-191).
SUBSTITUTE_SETTING = "spark.sql.variable.substitute"
_PROBE = "SELECT '${gaia.probe}' AS v"


class SubstitutionRefused(ValueError):
    """A statement that holds ``${`` on compute that would replace it with a setting's value."""

    def __init__(self) -> None:
        super().__init__(
            "this SQL holds ${ and the compute would replace ${name} with a setting's value "
            f"({SUBSTITUTE_SETTING}), so Gaia did not run it. Take ${{ out of the text it comes from"
        )


def _replaced(rows: list[Row]) -> bool:
    """Whether the probe came back changed: the engine replaces ``${...}`` in SQL text."""
    return not rows or str(next(iter(rows[0].values()), "")) != "${gaia.probe}"


class SparkRunner:
    """Runs SQL on a Spark session (jobs on Databricks; local Spark with Delta in tests)."""

    def __init__(self, spark: Any) -> None:
        self.spark = spark
        self._lock = threading.RLock()
        self._replaces: bool | None = None  # whether this session replaces ${...}; asked when first needed
        with contextlib.suppress(Exception):  # sessions in UTC (D-149); factory sets it too
            spark.conf.set("spark.sql.session.timeZone", "UTC")
        with contextlib.suppress(Exception):  # serverless compute lets a session change only a few settings
            spark.conf.set(SUBSTITUTE_SETTING, "false")

    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> list[Row]:
        with self._lock:
            if "${" in sql:
                if self._replaces is None:
                    self._replaces = _replaced([r.asDict() for r in self.spark.sql(_PROBE).collect()])
                if self._replaces:
                    raise SubstitutionRefused()
            df = self.spark.sql(sql, args=dict(params)) if params else self.spark.sql(sql)
            return [
                {k: normalize_value(v) for k, v in r.asDict(recursive=True).items()} for r in df.collect()
            ]

    def execute(self, sql: str, params: Mapping[str, Any] | None = None) -> int:
        return _affected(self.query(sql, params))


class WarehouseRunner:
    """Runs SQL on a SQL warehouse. ``access_token`` is the signed-in user's token in the app, if set."""

    def __init__(
        self,
        server_hostname: str,
        http_path: str,
        access_token: str | None = None,
        connect: Any | None = None,
    ) -> None:
        self.server_hostname = server_hostname.removeprefix("https://").rstrip("/")
        self.http_path = http_path
        self.access_token = access_token
        self._connect = connect
        self._conn: Any = None
        self._lock = threading.RLock()
        self._replaces: bool | None = None  # whether this warehouse replaces ${...}; asked when first needed

    def _connection(self) -> Any:
        if self._conn is None:
            connect = self._connect
            if connect is None:
                from databricks import sql as dbsql

                connect = dbsql.connect
            kwargs: dict[str, Any] = {"server_hostname": self.server_hostname, "http_path": self.http_path}
            if self.access_token:
                kwargs["access_token"] = self.access_token
            else:
                from databricks.sdk.core import Config

                cfg = Config()  # the app's or job's own identity (service principal)
                kwargs["credentials_provider"] = lambda: cfg.authenticate
            conn = connect(**kwargs)
            with conn.cursor() as cur:  # every session in UTC, so stored and shown times are UTC (D-149)
                cur.execute("SET TIME ZONE 'UTC'", None)
            self._conn = conn
        return self._conn

    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> list[Row]:
        with self._lock:
            if "${" in sql:  # a serverless warehouse leaves ${...} alone; another kind is asked once
                if self._replaces is None:
                    self._replaces = _replaced(self._run(_PROBE, None))
                if self._replaces:
                    raise SubstitutionRefused()
            return self._run(sql, params)

    def _run(self, sql: str, params: Mapping[str, Any] | None) -> list[Row]:
        with self._connection().cursor() as cur:
            cur.execute(sql, dict(params) if params else None)
            if cur.description is None:
                return []
            names = [d[0] for d in cur.description]
            return [
                {k: normalize_value(v) for k, v in zip(names, row, strict=False)} for row in cur.fetchall()
            ]

    def execute(self, sql: str, params: Mapping[str, Any] | None = None) -> int:
        return _affected(self.query(sql, params))

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
