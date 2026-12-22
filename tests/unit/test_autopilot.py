"""D-182: a failed job's error as a cause in plain words."""

from __future__ import annotations

import pytest

from gaia.services.autopilot import RETRYABLE, diagnose


@pytest.mark.parametrize(
    ("error", "kind", "retry"),
    [
        ("requests.exceptions.ReadTimeout: Read timed out. (read timeout=60)", "busy", True),
        ("DatabricksError: 429 REQUEST_LIMIT_EXCEEDED", "busy", True),
        ("io.delta.exceptions.ConcurrentAppendException: files were added", "busy", True),
        ("[INSUFFICIENT_PERMISSIONS] User does not have SELECT on table", "permission", False),
        ("PERMISSION_DENIED: no USE SCHEMA", "permission", False),
        ("[TABLE_OR_VIEW_NOT_FOUND] The table or view `x` cannot be found", "missing", False),
        ("ENDPOINT_NOT_FOUND: The given endpoint does not exist", "model", False),
        ("gaia.llm.gateway.BudgetExceeded: monthly token budget used", "budget", False),
        ("KeyError: 'x'", "fault", False),
        ("[PARSE_SYNTAX_ERROR] Syntax error at or near 'FROM'", "fault", False),
        ("pydantic_core.ValidationError: 1 validation error for GaiaConfig", "fault", False),
        ("Run was cancelled by user", "cancelled", False),
        ("ValueError: unexpected shape", "unknown", True),
        ("", "unknown", True),
        (None, "unknown", True),
    ],
)  # fmt: skip
def test_known_causes(error: str | None, kind: str, retry: bool) -> None:
    d = diagnose(error)
    assert (d.kind, d.retry) == (kind, retry)
    assert d.cause.endswith(".") and d.next_step.endswith(".")


def test_the_error_that_stopped_the_job_wins() -> None:
    text = "retrying after 429\n...\nPERMISSION_DENIED: no access to the warehouse"
    assert diagnose(text).kind == "permission"


def test_only_drafting_and_checking_jobs_are_retried() -> None:
    risky = ("setup", "teardown", "deploy", "release", "apply", "act", "validate", "publish", "audit")
    assert not [j for j in RETRYABLE if any(w in j for w in risky)]
