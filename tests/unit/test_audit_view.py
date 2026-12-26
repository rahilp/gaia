"""The audit sources behind the Audit screen and ``gaia audit export`` (D-145): filters, no values, files."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain import redact
from gaia.jobs.core import job_setup
from gaia.services import audit_view, items
from gaia.services.audit_view import AuditFilters


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _audit(g: Any, **kw: Any) -> None:
    base = {
        "actor": "ana@x",
        "actor_type": "user",
        "entity_type": "dq_rule",
        "entity_id": "r1",
        "action": "edit",
    }
    items.audit(g.store, **{**base, **kw})


def test_value_keys_cover_every_value_column() -> None:
    from gaia.ui.model import _RAW_VALUE_COLS

    assert items._SAMPLE_KEYS | items._NOT_AUDITED | _RAW_VALUE_COLS <= redact.VALUE_KEYS


def test_strip_values_withholds_at_any_depth() -> None:
    obj = {
        "after_json": json.dumps({"samples": ["a", "b"], "params_json": {"values": ["x"]}, "name": "ok"}),
        "sql": "CASE WHEN c = 'secret' THEN 1 END",
    }
    out = redact.strip_values(obj)
    text = json.dumps(out)
    assert "secret" not in text and '"a"' not in text and '"x"' not in text
    assert out["after_json"]["name"] == "ok" and out["after_json"]["samples"] == "<2 values withheld>"


def test_changes_hide_values_and_denials_split(g) -> None:
    _audit(g, before={"accepted_values": ["GOLD"]}, after={"accepted_values": ["GOLD", "SILVER"]})
    _audit(g, action="denied:view_values", after={"required": "data_viewer", "message": "no"})
    changes = audit_view.rows_all(g.store, "changes", AuditFilters(actor="ana"))
    assert [r["action"] for r in changes] == ["edit"]
    assert "GOLD" not in json.dumps(changes)
    (d,) = audit_view.rows_all(g.store, "denials", AuditFilters(actor="ana"))
    assert d["required"] == "data_viewer" and d["action"] == "denied:view_values"


def test_filters(g) -> None:
    _audit(g)
    _audit(g, actor="bob@x", action="approve", entity_id="r2")
    _audit(g, actor="bob@x", action="platform:grant", entity_type="settings", entity_id="s")
    assert len(audit_view.rows_all(g.store, "changes", AuditFilters(actor="BOB"))) == 2
    assert len(audit_view.rows_all(g.store, "changes", AuditFilters(action="platform:*"))) == 1
    assert len(audit_view.rows_all(g.store, "changes", AuditFilters(item_type="dq_rule", item_id="r2"))) == 1
    today = items.now().date()
    assert audit_view.rows_all(g.store, "changes", AuditFilters(since=today + timedelta(days=1))) == []
    assert (
        len(audit_view.rows_all(g.store, "changes", AuditFilters(since=today, until=today, actor="x"))) == 3
    )


def test_filters_from_dict_rejects_bad_dates() -> None:
    f = AuditFilters.from_dict({"since": "2026-01-02", "actor": " a "})
    assert f.since == date(2026, 1, 2) and f.actor == "a"
    assert AuditFilters.from_dict(f.to_dict()) == f
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        AuditFilters.from_dict({"since": "yesterday"})


def test_page_and_sort(g) -> None:
    for i in range(7):
        _audit(g, entity_id=f"r{i}")
    pg = audit_view.query(g.store, "changes", AuditFilters(actor="ana"), page=2, page_size=3)
    assert pg.total == 7 and pg.pages == 3 and pg.page == 2 and len(pg.rows) == 3
    assert pg.first_at and pg.last_at and pg.first_at <= pg.last_at
    assert all(r["event_at"].endswith("Z") for r in pg.rows)
    with pytest.raises(ValueError, match="unknown audit source"):
        audit_view.query(g.store, "nope", AuditFilters())


def test_csv_guards_formulas_and_json_round_trips() -> None:
    rows = [{"a": "=HYPERLINK(1)", "b": {"x": 1}, "c": None, "d": True}]
    text = audit_view.to_csv(rows).decode()
    assert text.splitlines() == ["a,b,c,d", '\'=HYPERLINK(1),"{""x"": 1}",,true']
    assert json.loads(audit_view.to_json(rows)) == rows
    assert json.loads(audit_view.to_jsonl(rows).decode().strip()) == rows[0]


def test_every_source_reads(g) -> None:
    for key in audit_view.SOURCES:
        assert isinstance(audit_view.rows_all(g.store, key, AuditFilters()), list)


def test_integrity_summary(g) -> None:
    out = audit_view.integrity(g.store, g)
    assert out["masking"]["on"] is True and out["seals"]["count"] == 0
    assert {"last_verify", "open_findings", "unconfirmed", "archive", "legal_hold"} <= set(out)


def test_exceptions_read_only_the_window(store) -> None:
    from datetime import UTC, datetime

    from gaia.services import separation

    assert store.table_exists("gaia_audit_log")
    seen: list[tuple] = []
    real = store.select

    def spy(table, where=None, **kw):
        seen.append((table, where))
        return real(table, where, **kw)

    store.select = spy
    try:
        separation.exceptions(
            store, since=datetime(2026, 1, 1, tzinfo=UTC), until=datetime(2026, 2, 1, tzinfo=UTC)
        )
    finally:
        store.select = real
    assert ("gaia_audit_log", None) not in seen  # a range read, not the whole log


def test_an_item_is_found_by_part_of_its_id_or_by_its_name(g) -> None:
    for eid in ("gaia_demo.crm.t.EMAIL", "gaia_demo.crm.t.PHONE"):
        _audit(g, actor="a@x", actor_type="user", entity_type="column_meaning", entity_id=eid, action="status:approved")  # fmt: skip

    def names(rows: list[Any]) -> dict[tuple[str, str], str]:
        return {(str(r["entity_type"]), str(r["entity_id"])): "Contact number" if "PHONE" in r["entity_id"] else "Mail" for r in rows}  # fmt: skip

    def found(**kw: Any) -> set[str]:
        page = audit_view.query(g.store, "changes", audit_view.AuditFilters(**kw), names=names)
        return {str(r["entity_id"]).rsplit(".", 1)[-1] for r in page.rows}

    assert found(item_id="email") == {"EMAIL"}, "part of the id, in any case"
    assert found(item_id="contact num") == {"PHONE"}, "what the page calls it"
    assert found(item_id="gaia_demo.crm.t.PHONE", item_type="column_meaning") == {"PHONE"}
    assert found(item_id="nothing") == set()
    saved = audit_view.rows_all(g.store, "changes", audit_view.AuditFilters(item_id="contact"), names=names)
    assert [r["entity_id"] for r in saved] == ["gaia_demo.crm.t.PHONE"], (
        "a download holds what the page lists"
    )


def test_a_change_shows_once_with_how_it_ended() -> None:
    from gaia.services.audit_view import _once

    rows = [
        {"event_id": "3", "outcome": "attempt", "after_json": '{"b": 1}'},
        {"event_id": "2", "outcome": "failed", "after_json": '{"attempt": "1"}', "error": "no table"},
        {"event_id": "1", "outcome": "attempt", "after_json": '{"a": 1}'},
        {"event_id": "0", "outcome": None, "after_json": None},
    ]
    got = _once(rows, "outcome")
    assert [(r["event_id"], r["outcome"]) for r in got] == [("3", "attempt"), ("1", "failed"), ("0", None)]
    assert got[1]["after_json"] == '{"a": 1}'  # what it changed, not only that it ended
    assert got[1]["error"] == "no table" and "error" not in got[0]
