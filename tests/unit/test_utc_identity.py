"""Times in UTC, one id per person, and versioned prompt names (D-149)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gaia.adapters.databricks.sql import WarehouseRunner
from gaia.llm.templates import REGISTRY, versioned
from gaia.services import identity
from gaia.ui import session


def test_app_identity_is_the_lower_cased_email() -> None:
    a = session.databricks_actor({"X-Forwarded-Email": "  Ana.Lee@Example.com "})
    assert a.name == "ana.lee@example.com"
    with pytest.raises(PermissionError):
        session.databricks_actor({"X-Forwarded-User": "123@456"})  # the user id header alone isn't enough


def test_group_lookup_failure_keeps_the_user(caplog: pytest.LogCaptureFixture) -> None:
    def boom(_t: str) -> list[str]:
        raise RuntimeError("token expired")

    a = session.databricks_actor({"X-Forwarded-Email": "ana@x", session.TOKEN_HEADER: "tok"}, groups_for=boom)
    assert a.name == "ana@x" and a.groups == []
    assert any("group lookup failed" in r.getMessage() for r in caplog.records)


def test_principals_with_at_are_lower_cased() -> None:
    assert identity._norm(" Ana@X.com ") == "ana@x.com"
    assert identity._norm("Service-Principal") == "Service-Principal"


def test_warehouse_sessions_run_in_utc() -> None:
    seen: list[str] = []

    class Cur:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def execute(self, sql: str, params: Any) -> None:
            seen.append(sql)

        def fetchall(self) -> list[Any]:
            return []

    r = WarehouseRunner(
        "h", "/p", "tok", connect=lambda **kw: SimpleNamespace(cursor=Cur, close=lambda: None)
    )
    r._connection()
    assert seen == ["SET TIME ZONE 'UTC'"]


def test_prompt_names_carry_their_version() -> None:
    purpose = next(iter(REGISTRY))
    assert versioned(purpose) == f"{purpose}.v{REGISTRY[purpose][0]}"


def test_times_shown_in_utc() -> None:
    from gaia.ui import screens

    assert screens._when("2026-12-18T11:03:27.123456+02:00") == "2026-12-18 09:03 UTC"
    assert screens._when("2026-12-18T11:03:27Z", suffix=False) == "2026-12-18 11:03"
    assert screens._day("2026-12-18T23:30:00-02:00") == "2026-12-19 (UTC)"
    assert screens._when("not a time") == "not a time"
