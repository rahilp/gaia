"""Gaia repairs generated code that fails its checks by changing the mapping behind it (D-165)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_codegen
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items
from gaia.services.mapping.codefix import hides
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import mapping_id, propose
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
SRC = "gaia_demo.crm.mbr_mstr"
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
TARGET = """target: member
description: One row per member.
grain: one row per member
columns:
  - {name: member_id, type: string, required: true, business_key: true}
  - {name: member_status, type: string(4), required: %s}
"""


@pytest.fixture()
def g(gaia_local):
    job_setup(gaia_local, "core")
    job_discover(gaia_local)
    job_profile(gaia_local)
    job_infer(gaia_local)
    job_setup(gaia_local, "mapping")
    return gaia_local


def _answer(target, expr, question=None):
    return {
        "target_column": target,
        "source_refs": [f"{SRC}.MBR_STS_CD"] if expr else [],
        "transform_type": "derive" if expr else "unmapped",
        "transform_expr": expr,
        "ref_table": None,
        "rationale": "Removed the extra spaces.",
        "confidence": 0.99,
        "question_for_owner": question,
    }


def _run(g, approved, fixes, required="false"):
    """Approve ``member_status`` as ``approved``, then generate code with scripted repairs."""
    script = list(fixes)

    def mappings(ctx):
        out = DEFAULT_RESPONDERS["mappings"](ctx)
        out["mappings"] = [
            _answer("member_status", approved) if m["target_column"] == "member_status" else m
            for m in out["mappings"]
        ]
        return out

    def fix(ctx):
        a = script.pop(0)
        key = ctx["failed"][0]["target_column"]
        return {"target_entity": "member", "mappings": [_answer(key, *(a if isinstance(a, tuple) else (a,)))]}

    backend = FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": mappings, "code_fix": fix})
    g = dataclasses.replace(g, llm_backend=backend)
    create_project(g, "member", TARGET % required, [SRC], "eng")
    propose(g, ["member"])
    m = AppModel(g, ADMIN)
    pid = load_project(g, "member").project_id
    for r in g.store.select("gaia_mappings", {"project_id": pid, "is_current": True}):
        m.review.approve("mapping", r["mapping_id"], ADMIN)
    stats = job_codegen(g, projects=["member"])
    row = items.get_current(g.store, "mapping", mapping_id(pid, "member_status"))
    arts = g.store.select("gaia_map_artifacts", {"project_id": pid, "is_current": True})
    return m, stats, row, arts, [c["context"] for c in backend.calls if c["purpose"] == "code_fix"]


def test_a_failed_check_becomes_a_changed_mapping_to_approve(g, monkeypatch):
    padded = "CONCAT(MBR_STS_CD, '     ')"
    m, stats, row, arts, calls = _run(g, padded, [f"LEFT({padded}, 4)", "NOPE(1)", f"TRIM({padded})"])
    assert stats.repaired == ["member.member_status"] and not stats.failed_validation and not arts
    assert "approve the new mappings" in stats.waiting["member"][0]
    assert row["status"] == "proposed" and row["confidence"] == 0.85 and "TRIM(" in row["transform_expr"]
    assert row["proposed_by"] == "ai:fake:code_fix.v1" and "longer than" in row["evidence_json"]
    errors = [t["error"] for t in calls[2]["failed"][0]["tried"]]
    assert "longer than" in errors[0] and "loses data" in errors[1] and len(errors) == 3
    used = g.store.select("gaia_llm_calls", {"purpose": "code_fix"})
    assert len(used) == 3 and SRC in used[0]["tables_json"]
    assert "top_values" not in json.dumps(calls)

    # until it's approved no code is written with the column left empty
    again = job_codegen(m.g, projects=["member"])
    assert "approve the new mapping first" in again.waiting["member"][0]
    assert [r["target_column"] for r in m.code_fixes(row["project_id"])] == ["member_status"]
    started = []
    monkeypatch.setattr(m, "start_job", lambda job, params, again: started.append(params["project"]))
    m.approve("mapping", row["mapping_id"])
    assert started == [row["project_id"]]
    assert job_codegen(m.g, projects=["member"]).generated == ["member"]
    art = g.store.select("gaia_map_artifacts", {"is_current": True})[0]
    assert art["validation_status"] == "passed" and art["status"] == "proposed"


def test_a_rejected_change_keeps_the_approved_mapping_and_isnt_repeated(g):
    padded = "CONCAT(MBR_STS_CD, '     ')"
    trim = f"TRIM({padded})"
    m, _, row, _, _ = _run(g, padded, [trim, trim, (None, "May codes be longer than 4?")])
    m.reject("mapping", row["mapping_id"], "keep the spaces")
    kept = items.get_current(g.store, "mapping", row["mapping_id"])
    assert kept["status"] == "approved" and "TRIM" not in kept["transform_expr"]
    stats = job_codegen(m.g, projects=["member"])
    assert stats.failed_validation == ["member"] and not stats.repaired
    art = g.store.select("gaia_map_artifacts", {"is_current": True})[0]
    assert "May codes be longer" in art["evidence_json"]
    tried = json.loads(art["validation_report_json"])["repair"]["tried"]["member_status"]
    assert "keep the spaces" in tried[1]["error"] and "already rejected" in tried[2]["error"]


def test_a_made_up_default_is_refused_and_the_owner_is_asked(g):
    _, stats, row, arts, calls = _run(
        g,
        "NULLIF(MBR_STS_CD, 'A')",
        ["COALESCE(NULLIF(MBR_STS_CD, 'A'), '?')", (None, "What is the status of these members?")],
        required="true",
    )
    assert not stats.repaired and stats.failed_validation == ["member"] and len(calls) == 2
    assert "made-up value" in calls[1]["failed"][0]["tried"][1]["error"]
    assert row["status"] == "approved"  # the approved mapping is untouched
    assert arts[0]["status"] == "needs_owner" and "What is the status" in arts[0]["evidence_json"]
    assert json.loads(arts[0]["validation_report_json"])["repair"]["question"]


@pytest.mark.parametrize(
    ("old", "new", "hidden"),
    [
        ("a.X", "TRIM(a.X)", False),
        ("a.X", "COALESCE(a.X, a.Y)", False),
        ("a.X", "COALESCE(a.X, 'none')", True),
        ("COALESCE(a.X, 'none')", "COALESCE(TRIM(a.X), 'none')", False),
        ("a.X", "CASE WHEN a.X IS NULL THEN 0 ELSE a.X END", True),
        ("a.X", "SUBSTRING(a.X, 1, 5)", True),
        ("a.X", "ROUND(a.X, 2)", True),
        ("a.X", "'x'", True),
        ("RULE('net-sales')", "a.X", True),
    ],
)
def test_what_counts_as_hiding_the_problem(old, new, hidden):
    assert bool(hides(old, new)) is hidden


def test_whether_a_blank_means_zero_is_asked_not_decided(g):
    """``amount - refund`` is blank without a refund. The SQL stays as drafted and the owner is asked (D-229)."""
    txn = "gaia_demo.pos.txn_hdr"
    target = """target: sale
description: One row per sale.
grain: one row per sale
columns:
  - {name: transaction_id, type: string, required: true, business_key: true}
  - {name: net_amount, type: "decimal(18,2)", required: true}
"""

    def mappings(ctx):
        out = DEFAULT_RESPONDERS["mappings"](ctx)
        answer = {
            **_answer("net_amount", "CAST(txn_hdr.AMT - txn_hdr.RFND_AMT AS DECIMAL(18,2))"),
            "source_refs": [f"{txn}.AMT", f"{txn}.RFND_AMT"],
        }
        out["mappings"] = [answer if m["target_column"] == "net_amount" else m for m in out["mappings"]]
        return out

    backend = FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": mappings})
    g = dataclasses.replace(g, llm_backend=backend)
    create_project(g, "sale", target, [txn], "eng")
    propose(g, ["sale"])
    pid = load_project(g, "sale").project_id
    mid = mapping_id(pid, "net_amount")
    row = items.get_current(g.store, "mapping", mid)
    assert "COALESCE" not in row["transform_expr"] and row["status"] == "needs_owner"
    asked = [str(v) for k, v in row.items() if v and "mean 0?" in str(v)]
    assert asked and "COALESCE(txn_hdr.RFND_AMT, 0)" in asked[0], row
