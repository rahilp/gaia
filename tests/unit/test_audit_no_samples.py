"""Audit rows record decisions, not customer values (D-122)."""

from __future__ import annotations

import json

from gaia.services import items


def _after(store, action: str, entity_type: str) -> dict:
    rows = [
        r for r in store.select("gaia_audit_log") if r["action"] == action and r["entity_type"] == entity_type
    ]
    return json.loads(rows[-1]["after_json"])


def test_dq_rule_dryrun_samples_not_audited(store) -> None:
    row = {
        "rule_id": None,
        "asset_id": "c.s.t",
        "column_name": "FST_NM",
        "rule_type": "not_null",
        "params_json": "{}",
        "dryrun_samples_json": json.dumps([{"FST_NM": "Jane"}]),
        "status": "proposed",
    }
    items.add_version(store, "dq_rule", None, row, actor="gaia-job", actor_type="service", action="propose")
    after = _after(store, "propose", "dq_rule")
    assert "dryrun_samples_json" not in after and "Jane" not in json.dumps(after)


def test_kpi_variants_not_audited(store) -> None:
    row = {
        "candidate_id": "c.s.t:revenue",
        "kpi_name": "revenue",
        "variants_json": json.dumps([{"examples": ["SELECT 1 WHERE MBR_ID = 'M1'"]}]),
        "status": "proposed",
    }
    items.add_version(
        store, "kpi_candidate", None, row, actor="gaia-job", actor_type="service", action="propose"
    )
    after = _after(store, "propose", "kpi_candidate")
    assert "variants_json" not in after and "M1" not in json.dumps(after)


def test_nested_sample_keys_stripped(store) -> None:
    items.audit(
        store,
        actor="a",
        actor_type="user",
        entity_type="x",
        entity_id="1",
        action="change",
        before={"samples": [{"a": "Jane"}]},
        after={"x": {"samples": [{"a": "Jane"}], "top_values": [{"value": "Jane"}], "sample_rows": 3}},
    )
    (row,) = [r for r in store.select("gaia_audit_log") if r["action"] == "change"]
    assert "Jane" not in row["after_json"] and "Jane" not in row["before_json"]
    assert json.loads(row["after_json"]) == {"x": {"sample_rows": 3}}
