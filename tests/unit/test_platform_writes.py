"""Platform writes: an attempt row before, a done or failed row after (D-128), reported by verify if unresolved."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from gaia.services import audit_chain, items
from gaia.services.platform_writes import PlatformWriteInTransaction, platform_write


def _rows(store: Any, action: str) -> list[dict[str, Any]]:
    return sorted(store.select("gaia_audit_log", {"action": action}), key=lambda r: str(r["event_at"]))


def _write(store: Any, **kw: Any) -> Any:
    return platform_write(
        store,
        actor="gaia:test",
        entity_type="column_meaning",
        entity_id="m1",
        op=kw.pop("op", "set_column_comment"),
        target={"object": "c.s.t.col", "kind": "column"},
        before={"comment": "old"},
        intended={"comment_sha256": "x"},
        **kw,
    )


def test_done_write_has_attempt_and_outcome(store: Any) -> None:
    with _write(store) as w:
        w.note(written=True, rows_written=3)
    rows = _rows(store, "platform:set_column_comment")
    assert [r["outcome"] for r in rows] == ["attempt", "done"]
    attempt, done = rows
    after = items.loads(done["after_json"], {})
    assert after["attempt"] == attempt["event_id"]
    assert after["written"] is True and after["rows_written"] == 3
    assert after["target"]["object"] == "c.s.t.col"
    assert items.loads(attempt["before_json"], {}) == {"comment": "old"}
    assert all(r.get("row_hash") for r in rows)


def test_failed_write_is_recorded_scrubbed_and_reraised(store: Any) -> None:
    with pytest.raises(RuntimeError), _write(store) as w:
        w.note(statement="ALTER")
        raise RuntimeError("cannot cast 'John Smith' to INT")
    rows = _rows(store, "platform:set_column_comment")
    assert [r["outcome"] for r in rows] == ["attempt", "failed"]
    after = items.loads(rows[1]["after_json"], {})
    assert after["attempt"] == rows[0]["event_id"]
    assert "John Smith" not in after["error"] and after["statement"] == "ALTER"


def test_no_attempt_row_means_no_write() -> None:
    class Broken:
        def insert(self, *a: Any) -> None:
            raise OSError("store down")

    called = []
    with pytest.raises(OSError), _write(Broken()):
        called.append(1)
    assert not called  # fails closed


def test_platform_write_refused_inside_a_transaction(store: Any) -> None:
    with pytest.raises(PlatformWriteInTransaction), items.atomic(store), _write(store):
        pass
    assert not _rows(store, "platform:set_column_comment")


def test_critical_handler_runs_on_failure(store: Any) -> None:
    seen: list[str] = []
    with (
        pytest.raises(ValueError),
        _write(store, op="reprotect_pipeline", critical=lambda e, w: seen.append(w.attempt_id)),
    ):
        raise ValueError("no")
    assert seen and seen[0] == _rows(store, "platform:reprotect_pipeline")[0]["event_id"]


def test_unresolved_platform_attempt_is_a_verify_finding(store: Any) -> None:
    items.audit(
        store,
        actor="gaia:test",
        actor_type="service",
        entity_type="kpi",
        entity_id="k1",
        action="platform:replace_metric_view",
        outcome="attempt",
        after={"target": {"object": "c.s.mv"}},
    )
    found = audit_chain.unresolved_attempts(store, now=items.now() + timedelta(hours=2))
    assert [f.kind for f in found] == ["platform_write_unconfirmed"]
    assert "c.s.mv" in found[0].detail


def test_resolved_attempt_is_not_reported(store: Any) -> None:
    with _write(store):
        pass
    assert not audit_chain.unresolved_attempts(store, now=items.now() + timedelta(hours=2))


def test_failed_reprotect_is_a_protection_finding_until_redone(store: Any) -> None:
    def reprotect(fail: bool) -> None:
        with platform_write(
            store,
            actor="gaia:pipelines",
            entity_type="pipeline",
            entity_id="p1",
            op="reprotect_pipeline",
            target={"object": "p1", "env": "prod"},
        ):
            if fail:
                raise RuntimeError("deploy failed")

    with pytest.raises(RuntimeError):
        reprotect(True)
    assert [f.kind for f in audit_chain.protection_findings(store)] == ["history_protection_off"]
    reprotect(False)
    assert not audit_chain.protection_findings(store)
