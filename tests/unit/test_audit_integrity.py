"""Audit integrity (D-102..D-104): append-only evidence, row hashes, sealed chains, verify, run events."""

from __future__ import annotations

import json
import random
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from gaia.domain import Actor, evidence, load_config
from gaia.services import audit_chain, items
from gaia.services.container import Gaia

LAG = timedelta(hours=6)


def _audit_row(store: Any, at: datetime, action: str = "x") -> dict[str, Any]:
    row = {
        "event_id": items.new_id(),
        "event_at": at,
        "actor": "someone@x",
        "actor_type": "user",
        "entity_type": "thing",
        "entity_id": "1",
        "action": action,
        "before_json": None,
        "after_json": json.dumps({"n": 1}),
    }
    store.insert("gaia_audit_log", [evidence.stamp(store, "gaia_audit_log", row)])
    return row


def _llm_row(store: Any, at: datetime) -> dict[str, Any]:
    row = {
        "call_id": items.new_id(),
        "run_id": None,
        "module": "core",
        "purpose": "p",
        "backend": "fake",
        "model": "m",
        "prompt_template": "t",
        "prompt_version": "1",
        "prompt_hash": "h",
        "input_tokens": 1,
        "output_tokens": 2,
        "latency_ms": 3,
        "est_cost": 0.0,  # comes back as REAL 0.0: must hash like the int written
        "status": "ok",
        "error": None,
        "called_at": at,
    }
    store.insert("gaia_llm_calls", [evidence.stamp(store, "gaia_llm_calls", row)])
    return row


def _kinds(res: audit_chain.VerifyResult) -> set[str]:
    return {f.kind for f in res.failures}


@pytest.fixture()
def sealed(store):
    """Rows over three days, sealed once at T. Returns (store, T, rows)."""
    t = items.now()
    rows = [_audit_row(store, t - timedelta(days=d, hours=1)) for d in (3, 2, 1)]
    _llm_row(store, t - timedelta(days=2))
    assert audit_chain.seal(store, actor="test", lag=LAG, now=t)
    return store, t, rows


# --- append-only ------------------------------------------------------------------------------------
@pytest.mark.parametrize("table", evidence.APPEND_ONLY_TABLES)
def test_append_only_tables_refuse_update_and_delete(store, table) -> None:
    key = {
        "gaia_audit_log": "event_id",
        "gaia_llm_calls": "call_id",
        "gaia_settings": "section",
        "gaia_run_events": "event_id",
        "gaia_audit_seals": "seal_id",
        "gaia_role_history": "event_id",
        "gaia_access_log": "access_id",
        "gaia_export_log": "export_id",
        "gaia_app_logs": "log_id",
        "gaia_archive_log": "archive_id",
        "gaia_masking_windows": "window_id",
    }[table]
    store.insert(table, [{key: "k1"}])
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.update(table, {key: "k2"}, {key: "k1"})
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.delete(table, {key: "k1"})
    assert store.select(table, {key: "k1"})


def test_drift_events_keep_evidence(store) -> None:
    store.insert("gaia_drift_events", [{"drift_id": "d1", "platform_value": "a", "status": "open"}])
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store.delete("gaia_drift_events", {"drift_id": "d1"})
    assert (
        store.update("gaia_drift_events", {"status": "resolved", "changed_by": "x"}, {"drift_id": "d1"}) == 1
    )
    with pytest.raises(sqlite3.DatabaseError, match="only status"):
        store.update("gaia_drift_events", {"platform_value": "x"}, {"drift_id": "d1"})


# --- row hashes -------------------------------------------------------------------------------------
def test_row_hash_survives_storage(store) -> None:
    items.audit(
        store, actor="a", actor_type="user", entity_type="t", entity_id="1", action="x", before={"a": 1}
    )
    row = store.select("gaia_audit_log")[0]
    assert row["row_hash"] and evidence.row_hash("gaia_audit_log", row) == row["row_hash"]
    naive = datetime(2026, 1, 1, 12, 0, 0)
    assert evidence.canonical("t", {"n": 0, "event_at": naive, "x": None}) == evidence.canonical(
        "t", {"n": 0.0, "event_at": "2026-01-01T12:00:00+00:00"}
    )
    assert evidence.canonical_time("2026-01-01T12:00:00Z") == evidence.canonical_time(
        naive.replace(tzinfo=UTC)
    )
    assert evidence.row_hash("a", {"x": 1}) != evidence.row_hash("b", {"x": 1})  # table is part of it


# --- seal and verify --------------------------------------------------------------------------------
def test_seal_and_verify_pass_on_clean_data(sealed) -> None:
    store, t, _ = sealed
    res = audit_chain.verify(store, lag=LAG, now=t)
    assert res.ok and res.seals_checked == 1 and res.rows_checked >= 4
    first = audit_chain.load_seals(store)[0]
    assert first["seq"] == 1 and first["prev_seal_hash"] == evidence.GENESIS
    assert json.loads(first["counts_json"])["gaia_audit_log"] == 3
    assert audit_chain.seal(store, actor="test", lag=LAG, now=t) is None  # nothing new is due
    _audit_row(store, t - timedelta(hours=3))
    # A shorter lag later seals more; old seals keep their own windows, so they still verify.
    second = audit_chain.seal(store, actor="test", lag=timedelta(hours=1))
    assert second and second["seq"] == 2 and second["prev_seal_hash"] == first["seal_hash"]
    assert second["row_count"] == 1
    assert audit_chain.verify(store, lag=LAG).ok


def test_verify_fails_after_tampered_row(sealed) -> None:
    store, t, rows = sealed
    store.raw_query("DROP TRIGGER gaia_audit_log_no_update")
    store.raw_query("UPDATE gaia_audit_log SET action = 'approve' WHERE event_id = ?", [rows[1]["event_id"]])
    res = audit_chain.verify(store, lag=LAG, now=t)
    assert not res.ok
    mismatch = [f for f in res.failures if f.kind == "seal_mismatch"]
    assert mismatch and "gaia_audit_log" in mismatch[0].table
    assert any(f.kind == "row_changed" and f.subject == rows[1]["event_id"] for f in res.failures)


def test_verify_fails_after_deleted_row(sealed) -> None:
    store, t, rows = sealed
    store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = ?", [rows[0]["event_id"]])
    res = audit_chain.verify(store, lag=LAG, now=t)
    (f,) = [f for f in res.failures if f.kind == "seal_mismatch"]
    assert "gaia_audit_log has 1 fewer row" in f.detail


def test_verify_fails_after_backdated_insert(sealed) -> None:
    store, t, _ = sealed
    _audit_row(store, t - timedelta(days=2, hours=5))  # the triggers allow inserts
    res = audit_chain.verify(store, lag=LAG, now=t)
    (f,) = [f for f in res.failures if f.kind == "seal_mismatch"]
    assert "gaia_audit_log has 1 more row" in f.detail


def test_interleaved_writers_still_verify(tmp_path) -> None:
    from gaia.adapters.local.state import SQLiteStateStore
    from gaia.migrations import apply_migrations

    path = tmp_path / "state.db"
    apply_migrations(SQLiteStateStore(path), "core")
    now = items.now()
    rnd = random.Random(7)

    def writer(seed: int) -> None:
        s = SQLiteStateStore(path)  # its own connection, like the app and a job
        r = random.Random(seed)
        for _ in range(200):
            at = now - timedelta(hours=8) + timedelta(minutes=r.uniform(-30, 30))  # out of time order
            _audit_row(s, at)
            _llm_row(s, at)

    with ThreadPoolExecutor(2) as ex:
        list(ex.map(writer, (1, 2)))
    late = SQLiteStateStore(path)
    _audit_row(late, now - timedelta(hours=9, minutes=rnd.random()))  # committed last, earliest stamp
    store = SQLiteStateStore(path)
    s1 = audit_chain.seal(store, actor="test", lag=LAG)
    assert s1 and s1["row_count"] == 801
    assert audit_chain.verify(store, lag=LAG).ok
    _audit_row(late, now - timedelta(hours=3))
    assert audit_chain.seal(store, actor="test", lag=timedelta(hours=1))
    res = audit_chain.verify(store, lag=LAG)
    assert res.ok and res.seals_checked == 2


def test_future_dated_row_is_flagged(store) -> None:
    t = items.now()
    _audit_row(store, t + 2 * LAG)
    res = audit_chain.verify(store, lag=LAG, now=t)
    assert _kinds(res) == {"future_dated"}


def test_seal_record_tamper_is_flagged(sealed) -> None:
    store, t, _ = sealed
    store.raw_query("DROP TRIGGER gaia_audit_seals_no_update")
    store.raw_query("UPDATE gaia_audit_seals SET chain_hash = 'forged'")
    assert "seal_broken" in _kinds(audit_chain.verify(store, lag=LAG, now=t))


ADMIN = Actor(name="ann@x", groups=["gaia-admins"])


def _admin_role(store: Any) -> None:
    store.insert(
        "gaia_roles",
        [{"principal": "gaia-admins", "role": "admin", "scope_pattern": "*", "created_by": "test"}],
    )


def test_acknowledged_finding_passes_until_more_tampering(sealed) -> None:
    store, t, rows = sealed
    _admin_role(store)
    store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = ?", [rows[0]["event_id"]])
    (f,) = audit_chain.verify(store, lag=LAG, now=t).failures
    with pytest.raises(ValueError, match=r"didn.t show up when Gaia checked again"):
        audit_chain.acknowledge(store, "nope", actor=ADMIN, reason="r")
    with pytest.raises(ValueError, match="Say why"):
        audit_chain.acknowledge(store, f.finding_id, actor=ADMIN, reason=" ")
    with pytest.raises(PermissionError, match="Only a Gaia admin"):
        audit_chain.acknowledge(store, f.finding_id, actor=Actor(name="mallory@x"), reason="r")
    audit_chain.acknowledge(store, f.finding_id, actor=ADMIN, reason="test cleanup, ticket 12")
    res = audit_chain.verify(store, lag=LAG, now=t)
    assert res.ok and [(x.acknowledged, x.acked_by) for x in res.findings] == [(True, "ann@x")]
    assert "1 accepted finding" in res.summary()  # accepted findings stay visible
    store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = ?", [rows[1]["event_id"]])
    assert not audit_chain.verify(store, lag=LAG, now=t).ok  # more tampering: a new finding


def test_a_named_archive_row_keeps_the_id_it_was_accepted_under(sealed) -> None:
    """The row has a name now (D-225), but an acceptance made when it read "?" must still hold."""
    from gaia.domain import evidence

    store, t, _ = sealed
    _admin_role(store)
    row = {"archive_id": "a1", "archived_at": t, "table_name": "gaia_profile_history", "row_hash": "wrong"}
    store.insert("gaia_archive_log", [row])
    (kept,) = store.select("gaia_archive_log")
    old = audit_chain.finding_id(
        "row_changed", "gaia_archive_log", "?", evidence.row_hash("gaia_archive_log", kept)
    )
    (f,) = audit_chain.verify(store, lag=LAG, now=t).failures
    assert f.finding_id == old
    assert (
        f.subject == f"the archive of gaia_profile_history on {t:%Y-%m-%d at %H:%M} UTC"
        and f.subject in f.detail
    )
    audit_chain.acknowledge(store, old, actor=ADMIN, reason="known")
    audit_chain.acknowledge(store, old, actor=ADMIN, reason="known, again")
    assert len(store.select("gaia_audit_log", {"action": "acknowledge"})) == 1  # once is enough
    assert audit_chain.verify(store, lag=LAG, now=t).ok


def test_open_findings_are_recorded_first_and_a_lost_acceptance_opens_one_again(sealed, monkeypatch) -> None:
    from gaia.services import audit_view

    store, t, _ = sealed
    _admin_role(store)
    for i in range(3):
        row = {
            "archive_id": f"a{i}",
            "archived_at": t - timedelta(minutes=i),
            "table_name": "*",
            "row_hash": "x",
        }
        store.insert("gaia_archive_log", [row])
    first, *_ = audit_chain.verify(store, lag=LAG, now=t).failures
    assert "the failed archive run on" in first.subject
    audit_chain.acknowledge(store, first.finding_id, actor=ADMIN, reason="known")
    monkeypatch.setattr(audit_chain, "MAX_RECORDED_FINDINGS", 2)
    audit_chain.record(store, audit_chain.verify(store, lag=LAG, now=t), actor="test")
    seen = audit_view.integrity(store)
    assert len(seen["open_findings"]) == 2 and not seen["accepted"]  # the accepted one didn't take a place
    monkeypatch.setattr(audit_chain, "MAX_RECORDED_FINDINGS", 200)
    audit_chain.record(store, audit_chain.verify(store, lag=LAG, now=t), actor="test")
    assert len(audit_view.integrity(store)["accepted"]) == 1
    monkeypatch.setattr(audit_chain, "accepted_now", lambda *_a, **_k: {})  # e.g. no longer an admin
    assert len(audit_view.integrity(store)["open_findings"]) == 3


def test_only_an_admins_acceptance_counts_before_the_next_check(sealed) -> None:
    store, _, _ = sealed
    _admin_role(store)
    for who, groups, fid in (("evil", ["nobody"], "f1"), ("ann@x", ["gaia-admins"], "f2")):
        items.audit(store, actor=who, actor_type="user", entity_type="audit_finding", entity_id=fid,
                    action="acknowledge", after={"groups": groups})  # fmt: skip
    assert set(audit_chain.accepted_now(store)) == {"f2"}


def test_hand_written_ack_by_non_admin_is_ignored_and_flagged(sealed) -> None:
    store, t, _ = sealed
    _admin_role(store)
    _audit_row(store, t - timedelta(days=2, hours=5))  # back-dated insert
    (f,) = audit_chain.verify(store, lag=LAG, now=t).failures
    # INSERT is all an attacker needs to write an acknowledgement row; ids are public.
    items.audit(store, actor="evil", actor_type="user", entity_type="audit_finding", entity_id=f.finding_id,
                action="acknowledge", after={"groups": ["nobody"]})  # fmt: skip
    res = audit_chain.verify(store, lag=LAG, now=t)
    assert not res.ok and _kinds(res) == {"seal_mismatch", "ack_not_admin"}


def test_new_acknowledgements_reach_the_webhook(sealed) -> None:
    from gaia.jobs.core import job_audit_verify

    store, _, rows = sealed
    _admin_role(store)
    g = _gaia(store, databricks__notify_webhook="https://hooks.example/gaia")
    sent: list[dict[str, Any]] = []
    store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = ?", [rows[0]["event_id"]])
    with pytest.raises(audit_chain.AuditVerifyFailed):
        job_audit_verify(g, sender=lambda u, p: sent.append(p))
    (f,) = audit_chain.verify(store, lag=LAG).failures
    audit_chain.acknowledge(store, f.finding_id, actor=ADMIN, reason="restored from backup")
    sent.clear()
    out = job_audit_verify(g, sender=lambda u, p: sent.append(p))
    assert out["acknowledged"][0]["by"] == "ann@x"
    assert len(sent) == 1 and "accepted since the last check" in sent[0]["text"]
    sent.clear()
    job_audit_verify(g, sender=lambda u, p: sent.append(p))
    assert not sent  # told once


# --- seals anchored in the audit log and outside GAIA's tables ----------------------------------------
def test_dropped_seals_table_is_flagged(sealed) -> None:
    store, t, rows = sealed
    store.raw_query("DROP TABLE gaia_audit_seals")
    store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = ?", [rows[0]["event_id"]])
    res = audit_chain.verify(store, lag=LAG, now=t)
    assert res.seals_checked == 0 and "seal_missing" in _kinds(res)


def test_truncated_seal_chain_is_flagged(sealed) -> None:
    store, t, _ = sealed
    _audit_row(store, t - timedelta(hours=3))
    second = audit_chain.seal(store, actor="test", lag=timedelta(hours=1))
    assert second
    store.raw_query("DROP TRIGGER gaia_audit_seals_no_delete")
    store.raw_query("DELETE FROM gaia_audit_seals WHERE seq = 2")
    store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    store.raw_query("DELETE FROM gaia_audit_log WHERE event_at > ? AND entity_type = 'thing'",
                    [(t - timedelta(hours=4)).isoformat()])  # fmt: skip
    res = audit_chain.verify(store, lag=LAG)
    assert [f.subject for f in res.failures if f.kind == "seal_missing"] == [second["seal_hash"][:32]]


def test_anchor_file_catches_a_consistent_rewrite(sealed, tmp_path) -> None:
    store, t, rows = sealed
    anchor = str(tmp_path / "anchor.jsonl")
    _audit_row(store, t - timedelta(hours=3))
    assert audit_chain.seal(store, actor="test", lag=timedelta(hours=1), anchor_path=anchor)
    assert audit_chain.verify(store, lag=LAG, anchor_path=anchor).ok
    assert len((tmp_path / "anchor.jsonl").read_text().splitlines()) == 2  # a new file gets the whole chain
    # Rewrite everything consistently: edit a row, recompute its hash, rebuild the seals from GENESIS.
    for trig in ("gaia_audit_log_no_update", "gaia_audit_log_no_delete", "gaia_audit_seals_no_delete"):
        store.raw_query(f"DROP TRIGGER {trig}")
    row = store.select("gaia_audit_log", {"event_id": rows[0]["event_id"]})[0]
    row["action"] = "forged"
    store.raw_query("UPDATE gaia_audit_log SET action = 'forged', row_hash = ? WHERE event_id = ?",
                    [evidence.row_hash("gaia_audit_log", row), rows[0]["event_id"]])  # fmt: skip
    store.raw_query("DELETE FROM gaia_audit_seals")
    store.raw_query("DELETE FROM gaia_audit_log WHERE entity_type = 'audit_chain'")
    assert audit_chain.seal(store, actor="evil", lag=timedelta(hours=1))
    assert audit_chain.verify(store, lag=LAG).ok  # without an anchor this rewrite can't be seen (D-104)
    res = audit_chain.verify(store, lag=LAG, anchor_path=anchor)
    assert "seal_missing" in _kinds(res)


def test_sealing_race_costs_one_finding(sealed) -> None:
    store, t, _ = sealed
    _admin_role(store)
    _audit_row(store, t - timedelta(hours=3))
    first = audit_chain.chain_of(audit_chain.load_seals(store))[0][-1]
    # Two sealers that read the same last seal, with windows ending in different hours.
    for lag in (timedelta(hours=2), timedelta(hours=1)):
        row = {k: first[k] for k in first}
        to_at = evidence.canonical_time(audit_chain._floor_hour(items.now() - lag))
        row.update(seal_id=f"race-{lag.seconds}", seq=2, sealed_at=items.now(), from_at=first["to_at"],
                   to_at=to_at, prev_seal_hash=first["seal_hash"])  # fmt: skip
        window = [e for e in audit_chain._entries(store) if e.t > first["to_at"] and e.t <= to_at]
        row["chain_hash"], counts = audit_chain._chain(first["seal_hash"], window)
        row["counts_json"], row["row_count"] = json.dumps(counts, sort_keys=True), sum(counts.values())
        row["seal_hash"] = audit_chain._seal_hash(row)
        store.insert("gaia_audit_seals", [row])
    res = audit_chain.verify(store, lag=LAG)
    assert [f.kind for f in res.failures] == ["seal_race"] and res.seals_checked == 2
    audit_chain.acknowledge(store, res.failures[0].finding_id, actor=ADMIN, reason="two sealers ran at once")
    _audit_row(store, items.now() - timedelta(minutes=30))
    third = audit_chain.seal(store, actor="test", lag=timedelta(0))
    assert third and third["seq"] == 3
    assert audit_chain.verify(store, lag=timedelta(0)).ok  # later seals aren't broken by the race


def test_seal_backs_off_when_another_sealer_wins(sealed, monkeypatch) -> None:
    store, t, _ = sealed
    _audit_row(store, t - timedelta(hours=3))
    real = audit_chain.load_seals
    calls = {"n": 0}

    def racing(s: Any) -> list[Any]:
        calls["n"] += 1
        if calls["n"] == 2:  # between this sealer's scan and its insert, another sealer adds seal 2
            monkeypatch.setattr(audit_chain, "load_seals", real)
            assert audit_chain.seal(s, actor="other", lag=timedelta(hours=1))
        return real(s)

    monkeypatch.setattr(audit_chain, "load_seals", racing)
    assert audit_chain.seal(store, actor="test", lag=timedelta(hours=2)) is None
    assert audit_chain.verify(store, lag=LAG).ok


def test_history_findings() -> None:
    ok = [
        {"version": 0, "operation": "CREATE TABLE", "operationParameters": {}},
        {"version": 1, "operation": "WRITE", "operationParameters": {"mode": "Append"}},
        {"version": 2, "operation": "OPTIMIZE", "operationParameters": None},
        {"version": 3, "operation": "VACUUM START", "operationParameters": "{}"},
        {"version": 4, "operation": "UPGRADE PROTOCOL", "operationParameters": []},
        {
            "version": 5,
            "operation": "SET TBLPROPERTIES",
            "operationParameters": [("properties", '{"delta.appendOnly":"true"}')],
        },
        {"version": 6, "operation": "ADD COLUMNS", "operationParameters": {}},
    ]
    assert audit_chain.history_findings("gaia_audit_log", ok, append_only=True) == []
    bad = [
        {"version": 7, "operation": "UPDATE"},
        {"version": 8, "operation": "DELETE"},
        {"version": 9, "operation": "MERGE"},
        {"version": 10, "operation": "RESTORE"},
        {"version": 11, "operation": "TRUNCATE"},
        {"version": 12, "operation": "WRITE", "operationParameters": '{"mode": "Overwrite"}'},
        {
            "version": 13,
            "operation": "SET TBLPROPERTIES",
            "operationParameters": {"properties": '{"delta.appendOnly":"false"}'},
        },
        {"version": 14, "operation": "SOMETHING NEW"},
        {"version": 15, "operation": "CREATE TABLE"},  # a re-create, not the first version
    ]
    found = audit_chain.history_findings("gaia_audit_log", bad, append_only=True)
    assert [f.subject for f in found] == [f"v{v}" for v in range(7, 16)]
    mutable = audit_chain.history_findings("gaia_runs", bad[:2], append_only=False)
    assert [f.subject for f in mutable] == ["v8"]  # UPDATE is how GAIA sets a run's status


def test_history_flags_weakened_retention_and_recreated_tables() -> None:
    def props(p: dict[str, str]) -> dict[str, Any]:
        return {
            "version": 3,
            "operation": "SET TBLPROPERTIES",
            "operationParameters": {"properties": json.dumps(p)},
        }

    keep = props({"delta.logRetentionDuration": "interval 2190 days", "delta.appendOnly": "true"})
    assert audit_chain.history_findings("gaia_runs", [keep], append_only=False) == []
    short = props({"delta.logRetentionDuration": "interval 1 hours",
                   "delta.deletedFileRetentionDuration": "interval 0 hours"})  # fmt: skip
    assert [f.kind for f in audit_chain.history_findings("gaia_runs", [short], append_only=False)] == [
        "history_operation"
    ]
    assert audit_chain.interval_days("interval 2190 days") == 2190
    assert audit_chain.interval_days("interval 1 weeks") == 7 and audit_chain.interval_days("soon") is None
    sealed_at = "2026-06-01T00:00:00.000000Z"
    recreated = [{"version": 0, "operation": "CREATE TABLE AS SELECT", "timestamp": "2026-07-01T00:00:00"}]
    (f,) = audit_chain.history_findings("gaia_audit_log", recreated, append_only=True, since=sealed_at)
    assert f.kind == "table_recreated"
    cleaned = [{"version": 40, "operation": "WRITE", "operationParameters": {"mode": "Append"},
                "timestamp": "2026-07-01T00:00:00"}]  # fmt: skip
    (f,) = audit_chain.history_findings("gaia_audit_log", cleaned, append_only=True, since=sealed_at)
    assert f.kind == "history_truncated"
    old = [{"version": 0, "operation": "CREATE TABLE", "timestamp": "2026-01-01T00:00:00"}]
    assert audit_chain.history_findings("gaia_audit_log", old, append_only=True, since=sealed_at) == []


def test_verify_checks_current_table_properties(store) -> None:
    good = {
        "delta.appendOnly": "true",
        "delta.logRetentionDuration": "interval 2190 days",
        "delta.deletedFileRetentionDuration": "interval 2190 days",
    }
    props = {t: dict(good) for t in evidence.RETAINED_TABLES}
    props["gaia_runs"]["delta.logRetentionDuration"] = "interval 1 hours"
    del props["gaia_llm_calls"]["delta.appendOnly"]
    store.table_properties = lambda t: props[t]  # type: ignore[attr-defined]
    found = {(f.kind, f.table) for f in audit_chain.verify(store, lag=LAG).failures}
    assert found == {("properties_weakened", "gaia_runs"), ("properties_weakened", "gaia_llm_calls")}


def test_stamp_follows_column_types(store) -> None:
    for v in (5, True, 1.5):
        items.audit(store, actor="a", actor_type="user", entity_type="t", entity_id=v, action="x")  # type: ignore[arg-type]
    for r in store.select("gaia_audit_log"):
        assert r["row_hash"] == evidence.row_hash("gaia_audit_log", r)


def _gaia(store: Any, **cfg_over: Any) -> Gaia:
    import conftest
    from gaia.adapters.local.context import LocalRuntime

    cfg = load_config(conftest.DEMO_CONFIG)
    for k, v in cfg_over.items():
        section, field = k.split("__")
        setattr(getattr(cfg, section), field, v)
    return Gaia(
        cfg=cfg,
        store=store,
        engine=None,  # type: ignore[arg-type]
        collector=None,  # type: ignore[arg-type]
        publisher=None,  # type: ignore[arg-type]
        runtime=LocalRuntime(),
        llm_backend=None,  # type: ignore[arg-type]
    )


def test_verify_job_seals_then_records_failure_and_notifies(sealed) -> None:
    from gaia.jobs.core import job_audit_verify

    store, _, rows = sealed
    g = _gaia(store, databricks__notify_webhook="https://hooks.example/gaia")
    sent: list[tuple[str, dict[str, Any]]] = []
    out = job_audit_verify(g, sender=lambda u, p: sent.append((u, p)))
    assert out["seals_checked"] == 1 and not sent
    n_seals = len(store.select("gaia_audit_seals"))

    store.raw_query("DROP TRIGGER gaia_audit_log_no_update")
    store.raw_query(
        "UPDATE gaia_audit_log SET actor = 'someone-else' WHERE event_id = ?", [rows[2]["event_id"]]
    )
    with pytest.raises(audit_chain.AuditVerifyFailed):
        job_audit_verify(g, sender=lambda u, p: sent.append((u, p)))
    run = store.select("gaia_runs", {"job": "gaia-core-audit-verify"}, order_by="started_at DESC", limit=1)[0]
    assert run["status"] == "failed" and "Audit check failed" in run["error"]
    events = store.select("gaia_run_events", {"run_id": run["run_id"]}, order_by="event_at")
    assert [e["status"] for e in events] == ["running", "failed"]
    verdicts = store.select("gaia_audit_log", {"entity_type": "audit_chain", "entity_id": "verify"})
    assert {v["action"] for v in verdicts} == {"verify_passed", "verify_failed"}
    assert sent and "audit check failed" in sent[-1][1]["text"] and "Latest seal:" in sent[-1][1]["text"]
    assert len(store.select("gaia_audit_seals")) == n_seals  # a failed check seals nothing


def test_run_events_record_every_status(store) -> None:
    from gaia.jobs.core import job_setup, run_job
    from gaia.ui.model import AppModel

    g = _gaia(store)
    job_setup(g, "core")
    run_job(g, "core", "gaia-ok", lambda _rid: {"n": 1})

    def boom(_rid: str) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run_job(g, "core", "gaia-boom", boom)
    store.insert(
        "gaia_runs",
        [{"run_id": "r-stuck", "module": "core", "job": "gaia-core-profile", "status": "running",
          "started_at": items.now()}],
    )  # fmt: skip
    eng = AppModel(g, Actor(name="eng@x", groups=["data-engineers@crunchyfit.example"]))
    eng.cancel_job("gaia-core-profile")

    def statuses(job: str) -> list[str]:
        return [e["status"] for e in store.select("gaia_run_events", {"job": job}, order_by="event_at")]

    assert statuses("gaia-ok") == ["running", "succeeded"]
    assert statuses("gaia-boom") == ["running", "failed"]
    cancelled = store.select("gaia_run_events", {"run_id": "r-stuck"})
    assert [(e["status"], e["actor"]) for e in cancelled] == [("cancelled", "eng@x")]
    assert store.select("gaia_runs", {"run_id": "r-stuck"})[0]["status"] == "cancelled"  # display unchanged
    for e in store.select("gaia_run_events"):
        assert e["row_hash"] == evidence.row_hash("gaia_run_events", e)


def test_drift_resolution_is_audited(store) -> None:
    from gaia.services.publish import publish_column_meaning, text_hash

    class Pub:
        def __init__(self) -> None:
            self.comments: dict[str, str] = {}

        def get_column_comment(self, asset: Any, column: str) -> str:
            return self.comments.get(column, "hand edit")

        def set_column_comment(self, asset: Any, column: str, text: str) -> None:
            self.comments[column] = text

    g = _gaia(store)
    g.publisher = Pub()  # type: ignore[assignment]
    base = {"meaning_id": "m1", "asset_id": "c.s.t", "column_name": "C", "business_name": "Col"}
    store.insert(
        "gaia_column_meanings",
        [
            {**base, "description": "old", "status": "published", "version": 1, "is_current": False,
             "published_hash": text_hash("Col: old")},
            {**base, "description": "new", "status": "approved", "version": 2, "is_current": True},
        ],
    )  # fmt: skip
    store.insert(
        "gaia_drift_events",
        [{"drift_id": "d1", "entity_type": "column_meaning", "entity_id": "m1", "platform_value": "hand edit",
          "status": "open"}],
    )  # fmt: skip
    row = items.get_current(store, "column_meaning", "m1")
    assert publish_column_meaning(g, row)["status"] == "published"
    assert store.select("gaia_drift_events", {"drift_id": "d1"})[0]["status"] == "resolved"
    (a,) = store.select("gaia_audit_log", {"entity_type": "drift_event", "entity_id": "d1"})
    assert a["action"] == "resolved" and json.loads(a["before_json"])["status"] == "open"


def test_gen_sqlite_dialect_blocks() -> None:
    import importlib.util

    import conftest

    spec = importlib.util.spec_from_file_location(
        "gen_sqlite", conftest.ROOT / "tools" / "gen_sqlite_migrations.py"
    )
    assert spec and spec.loader
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    sql = (
        "CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.t (a STRING);\n"
        "-- databricks-only\nALTER TABLE ${catalog}.${schema}.t SET TBLPROPERTIES ('x' = 'y');\n"
        "-- end databricks-only\n"
        "-- sqlite-only\n-- CREATE TRIGGER t_no BEFORE DELETE ON t\n-- BEGIN SELECT 1; END;\n"
        "-- end sqlite-only\n"
    )
    out = gen.translate(sql)
    assert (
        "TBLPROPERTIES" not in out and "CREATE TRIGGER t_no BEFORE DELETE ON t\nBEGIN SELECT 1; END;" in out
    )
    assert "a TEXT" in out
    sqlite = (conftest.ROOT / "src/gaia/migrations/sqlite/core/0009_audit_integrity.sql").read_text()
    assert "CREATE TRIGGER" in sqlite and "TBLPROPERTIES" not in sqlite
