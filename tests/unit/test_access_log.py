"""Who saw customer values (D-123) and who may (D-125): one access row per person, item and session."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia, proposed_meaning

from gaia.domain import Actor, evidence
from gaia.domain import audit_context as ac
from gaia.jobs.core import job_setup
from gaia.services import access_log, items

ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])
STEWARD = Actor(name="priya@x", groups=["crm-stewards@crunchyfit.example"])
VIEWER = Actor(name="nobody@x")
MSTR = "gaia_demo.crm.mbr_mstr"
POS = "gaia_demo.pos.orders"


@pytest.fixture()
def g(store) -> Any:
    access_log.DEDUPE.clear()
    gg = gaia(store)
    job_setup(gg, "core")
    yield gg
    access_log.DEDUPE.clear()


def _profile(store: Any, asset: str, col: str, values: list[str], **flags: Any) -> None:
    prof = {
        "column_name": col,
        "data_type": "string",
        "top_values": [{"value": v, "count": 5} for v in values],
        **flags,
    }
    store.insert(
        "gaia_profiles",
        [{"asset_id": asset, "column_name": col, "data_type": "string", "profile_json": json.dumps(prof)}],
    )


def _model(g: Any, actor: Actor, session: str) -> Any:
    from gaia.ui.model import AppModel

    return AppModel(g, actor, session_id=session)


def _rows(store: Any) -> list[dict[str, Any]]:
    return store.select("gaia_access_log")


def _denied(store: Any) -> list[dict[str, Any]]:
    return store.select("gaia_audit_log", {"action": "denied:view_values"})


def test_engineer_view_logged_once_per_session(g) -> None:
    _profile(g.store, MSTR, "ZIP", ["30301", "30302"], sensitive=True, values_masked=True)
    m = proposed_meaning(g.store, col="ZIP")
    d = _model(g, ENGINEER, "s1").item("column_meaning", m["meaning_id"])
    assert d["samples"] and "values_withheld" not in d
    (row,) = _rows(g.store)
    assert json.loads(row["columns_json"]) == [{"column": "ZIP", "masked": True, "sensitive": True}]
    assert row["masked"] == 1 and row["masking_on"] == 1 and row["row_count"] == len(d["samples"])
    assert row["channel"] == "app" and row["session_id"] == "s1" and row["auth_method"] == ac.AUTH_LOCAL
    assert row["request_id"] and row["purpose"] == "column_samples" and row["actor"] == "eng@x"
    assert row["entity_type"] == "column_meaning" and row["entity_id"] == m["meaning_id"]
    assert row["roles_json"] == '["engineer"]' and row["asset_id"] == MSTR
    assert row["row_hash"] == evidence.row_hash("gaia_access_log", row)

    _model(g, ENGINEER, "s1").item("column_meaning", m["meaning_id"])  # a rerun in the same session
    assert len(_rows(g.store)) == 1
    _model(g, ENGINEER, "s2").item("column_meaning", m["meaning_id"])  # a new browser session
    assert [r["session_id"] for r in _rows(g.store)] == ["s1", "s2"]


def test_dq_failing_rows_per_column_flags(g) -> None:
    job_setup(g, "quality")
    _profile(g.store, MSTR, "MBR_STS_CD", ["A"], sensitive=False, values_masked=True)
    _profile(g.store, MSTR, "FST_NM", ["Aaaa"], sensitive=True, values_masked=True)
    rule = items.add_version(
        g.store,
        "dq_rule",
        None,
        {
            "asset_id": MSTR,
            "column_name": "MBR_STS_CD",
            "rule_type": "not_null",
            "params_json": "{}",
            "dryrun_samples_json": json.dumps([{"MBR_STS_CD": "A", "FST_NM": "Jane"}]),
            "status": "proposed",
            "assigned_role": "engineer",
        },
        actor="gaia-job",
        actor_type="service",
        action="propose",
    )
    d = _model(g, ENGINEER, "s1").item("dq_rule", rule["rule_id"])
    assert d["dry_run"]["samples"] == [{"MBR_STS_CD": "A", "FST_NM": "Aaaa"}]
    (row,) = _rows(g.store)
    assert row["purpose"] == "dq_failing_rows" and row["masked"] == 0
    assert json.loads(row["columns_json"]) == [
        {"column": "FST_NM", "masked": True, "sensitive": True},
        {"column": "MBR_STS_CD", "masked": False, "sensitive": False},
    ]


def _ref_table(g: Any) -> str:
    job_setup(g, "mapping")
    r = items.add_version(
        g.store,
        "ref_table",
        None,
        {
            "ref_table_id": "status",
            "name": "status",
            "source_asset": MSTR,
            "source_column": "MBR_STS_CD",
            "status": "proposed",
            "assigned_role": "engineer",
        },
        actor="gaia-job",
        actor_type="service",
        action="propose",
    )
    g.store.insert(
        "gaia_ref_values",
        [
            {"ref_table_id": "status", "ref_version": r["version"], "source_code": c, "target_value": t}
            for c, t in (("A", "Active"), ("X", None))
        ],
    )
    return "status"


def test_ref_codes_logged(g) -> None:
    rid = _ref_table(g)
    d = _model(g, ENGINEER, "s1").item("ref_table", rid)
    assert [v["source_code"] for v in d["ref"]["values"]] == ["A", "X"]
    (row,) = _rows(g.store)
    assert row["purpose"] == "ref_codes" and row["row_count"] == 2


def test_viewer_gets_no_values_and_one_denial(g) -> None:
    _profile(g.store, MSTR, "ZIP", ["30301"], sensitive=True, values_masked=True)
    m = proposed_meaning(g.store, col="ZIP")
    for _ in range(2):
        d = _model(g, VIEWER, "s1").item("column_meaning", m["meaning_id"])
        assert d["samples"] == [] and d["values_withheld"]
    assert _rows(g.store) == []
    (den,) = _denied(g.store)
    assert den["actor"] == "nobody@x" and den["entity_id"] == m["meaning_id"]
    assert json.loads(den["after_json"])["required"] == "data_viewer, engineer, owner or admin"


def test_viewer_ref_codes_counts_only(g) -> None:
    rid = _ref_table(g)
    d = _model(g, VIEWER, "s1").item("ref_table", rid)
    assert d["ref"]["values"] == [] and d["ref"]["withheld"] == {"codes": 2, "untranslated": 1}


def test_data_viewer_role_sees_values(g) -> None:
    g.store.insert(
        "gaia_roles",
        [{"principal": "analysts@x", "principal_type": "group", "role": "data_viewer", "scope_pattern": "*"}],
    )
    _profile(g.store, MSTR, "ZIP", ["30301"], sensitive=True, values_masked=True)
    m = proposed_meaning(g.store, col="ZIP")
    d = _model(g, Actor(name="ann@x", groups=["analysts@x"]), "s1").item("column_meaning", m["meaning_id"])
    assert d["samples"] and "values_withheld" not in d
    (row,) = _rows(g.store)
    assert json.loads(row["roles_json"]) == ["data_viewer"]


def test_steward_sees_values_in_own_domain_only(g) -> None:
    _profile(g.store, MSTR, "ZIP", ["30301"], sensitive=True, values_masked=True)
    _profile(g.store, POS, "STORE_ZIP", ["30301"], sensitive=True, values_masked=True)
    mine = proposed_meaning(g.store, col="ZIP")
    other = proposed_meaning(g.store, asset=POS, col="STORE_ZIP")
    m = _model(g, STEWARD, "s1")
    assert m.item("column_meaning", mine["meaning_id"])["samples"]
    d = m.item("column_meaning", other["meaning_id"])
    assert d["samples"] == [] and d["values_withheld"]
    assert len(_rows(g.store)) == 1 and len(_denied(g.store)) == 1


def test_fail_closed_when_log_cannot_be_written(g, monkeypatch: pytest.MonkeyPatch) -> None:
    _profile(g.store, MSTR, "ZIP", ["30301"], sensitive=True, values_masked=True)
    m = proposed_meaning(g.store, col="ZIP")
    real = g.store.insert

    def insert(table: str, rows: Any) -> Any:
        if table == "gaia_access_log":
            raise RuntimeError("disk full")
        return real(table, rows)

    monkeypatch.setattr(g.store, "insert", insert)
    d = _model(g, ENGINEER, "s1").item("column_meaning", m["meaning_id"])
    assert d["samples"] == [] and "could not be recorded" in d["values_withheld"]


def test_unknown_column_fails_closed_in_the_app(g) -> None:
    # No stored flag (profile written before this release) and a plain name: shaped, not raw.
    _profile(g.store, MSTR, "NOTE_TXT", ["Jane called"])
    m = proposed_meaning(g.store, col="NOTE_TXT")
    d = _model(g, ENGINEER, "s1").item("column_meaning", m["meaning_id"])
    assert d["samples"][0]["value"] != "Jane called"


def test_tables_join_evidence_scheme() -> None:
    assert evidence.SEALED_TABLES["gaia_access_log"] == "accessed_at"
    assert evidence.SEALED_TABLES["gaia_export_log"] == "exported_at"
    assert {"gaia_access_log", "gaia_export_log"} <= set(evidence.APPEND_ONLY_TABLES)
    sql = (
        Path(__file__).parents[2] / "src/gaia/migrations/databricks/core/0011_access_export_log.sql"
    ).read_text()
    for t in ("gaia_access_log", "gaia_export_log"):
        assert (
            f"ALTER TABLE ${{catalog}}.${{schema}}.{t} SET TBLPROPERTIES ('delta.appendOnly' = 'true', "
            "'delta.logRetentionDuration' = 'interval 2190 days'"
        ) in sql


def test_access_log_is_append_only(g) -> None:
    access_log.record_view(
        g.store, "a@x", purpose="p", entity_type="t", entity_id="1", shown=[], row_count=0, masking_on=True
    )
    with pytest.raises(Exception, match="append-only"):
        g.store.delete("gaia_access_log", {"actor": "a@x"})


def _accepted_rule(g: Any, values: list[str], **extra: Any) -> dict[str, Any]:
    job_setup(g, "quality")
    return items.add_version(
        g.store,
        "dq_rule",
        None,
        {
            "asset_id": MSTR,
            "column_name": "MBR_FLAG",
            "rule_type": "accepted_values",
            "params_json": json.dumps({"values": values}),
            "dryrun_samples_json": json.dumps([{"MBR_FLAG": "Q"}]),
            "status": "proposed",
            "assigned_role": "engineer",
            **extra,
        },
        actor="gaia-job",
        actor_type="service",
        action="propose",
    )


def test_masked_accepted_values_are_not_editable(g) -> None:
    # unknown column (never profiled): values are shown masked, so the editor must not save the masks
    rule = _accepted_rule(g, ["Y", "N", "U"])
    m = _model(g, ENGINEER, "s1")
    d = m.item("dq_rule", rule["rule_id"])
    assert d["locked_fields"] == ["params_json"]
    shown = d["row"]["params_json"]
    assert json.loads(shown)["values"] != ["Y", "N", "U"]
    with pytest.raises(ValueError, match="masked"):
        m.approve("dq_rule", rule["rule_id"], edits={"params_json": json.dumps({"values": ["A", "A", "U"]})})
    # the unchanged (masked) text is dropped from the edits, so the stored values stay
    assert m._unlocked("dq_rule", rule["rule_id"], {"params_json": shown, "severity": "warn"}) == {
        "severity": "warn"
    }
    stored = items.get_current(g.store, "dq_rule", rule["rule_id"])
    assert json.loads(stored["params_json"])["values"] == ["Y", "N", "U"]


def test_plain_accepted_values_stay_editable(g) -> None:
    _profile(g.store, MSTR, "MBR_FLAG", ["Y"], sensitive=False, values_masked=False)
    rule = _accepted_rule(g, ["Y", "N"])
    d = _model(g, ENGINEER, "s1").item("dq_rule", rule["rule_id"])
    assert "locked_fields" not in d and json.loads(d["row"]["params_json"])["values"] == ["Y", "N"]


def test_withheld_values_leave_no_raw_copy_in_row_or_history(g) -> None:
    rule = _accepted_rule(g, ["Y", "N", "U"])
    d = _model(g, VIEWER, "s1").item("dq_rule", rule["rule_id"])
    blob = json.dumps(d, default=str)
    assert d["values_withheld"] and d["dry_run"]["samples"] == []
    assert "dryrun_samples_json" not in d["row"] and '"Q"' not in blob and '"U"' not in blob
    assert d["history"] and set(d["history"][0]) == {
        "version",
        "status",
        "proposed_by",
        "proposed_at",
        "reviewer",
        "reviewed_at",
        "review_note",
    }
    assert d["locked_fields"] == ["params_json"]


def test_precedence_flags_follow_column_verdict(g) -> None:
    job_setup(g, "mapping")
    p = items.add_version(
        g.store,
        "map_precedence",
        None,
        {
            "precedence_id": "p1:tier",
            "project_id": "p1",
            "target_entity": "member",
            "target_column": "TIER",
            "strategy": "system_of_record",
            "evidence_json": json.dumps(["2 keys differ", "for example <masked>: crm: GOLD | pos: SILVER"]),
            "status": "needs_owner",
            "assigned_role": "owner",
        },
        actor="rule:precedence",
        actor_type="service",
        action="propose",
    )
    _model(g, ENGINEER, "s1").item("map_precedence", p["precedence_id"])
    (row,) = _rows(g.store)
    assert json.loads(row["columns_json"]) == [
        {"column": "(business key)", "masked": True, "sensitive": True},  # no project: fails closed
        {"column": "TIER", "masked": False, "sensitive": False},
    ]


def test_generated_code_values_gated_and_logged(g) -> None:
    job_setup(g, "mapping")
    a = items.add_version(
        g.store,
        "map_artifact",
        None,
        {
            "artifact_id": "p1:member",
            "project_id": "p1",
            "target_entity": "member",
            "target_object": "gaia_demo.curated.member",
            "code": "SELECT CASE WHEN STS = 'X' THEN 'closed' END AS status FROM t",
            "status": "proposed",
            "assigned_role": "engineer",
        },
        actor="gaia-job",
        actor_type="service",
        action="propose",
    )
    d = _model(g, VIEWER, "s1").item("map_artifact", a["artifact_id"])
    assert "'X'" not in d["row"]["code"] and "'closed'" not in d["row"]["code"] and d["code_withheld"]
    assert d["locked_fields"] == ["code"] and _rows(g.store) == []
    assert _denied(g.store)
    d = _model(g, ENGINEER, "s1").item("map_artifact", a["artifact_id"])
    assert "'closed'" in d["row"]["code"] and "locked_fields" not in d
    (row,) = _rows(g.store)
    assert row["purpose"] == "generated_code"
