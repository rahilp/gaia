"""Gaia repairs a mapping whose SQL doesn't run before asking the owner (D-163)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items
from gaia.services.mapping.project import create_project, load_project
from gaia.services.mapping.propose import mapping_id, propose

pytestmark = pytest.mark.spark
SRC = "gaia_demo.crm.mbr_mstr"
TARGET = """target: member
description: One row per member.
grain: one row per member
columns:
  - {name: member_id, type: string, required: true, business_key: true}
  - {name: member_status, type: string}
"""


@pytest.fixture()
def g(gaia_local):
    job_setup(gaia_local, "core")
    job_discover(gaia_local)
    job_profile(gaia_local)
    job_infer(gaia_local)
    job_setup(gaia_local, "mapping")
    create_project(gaia_local, "member", TARGET, [SRC], "eng")
    return gaia_local


def _run(g, broken, fixes):
    """Propose with ``member_status`` mapped to ``broken`` and scripted repairs."""
    script = list(fixes)

    def mappings(ctx):
        out = DEFAULT_RESPONDERS["mappings"](ctx)
        for m in out["mappings"]:
            if m["target_column"] == "member_status":
                m.update(_answer(broken, 0.95))
        return out

    def fix(ctx):
        a = script.pop(0)
        return {"target_entity": "member", "mappings": [a if isinstance(a, dict) else _answer(a, 0.99)]}

    backend = FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": mappings, "mapping_fix": fix})
    g = dataclasses.replace(g, llm_backend=backend)
    stats = propose(g, ["member"])
    pid = load_project(g, "member").project_id
    row = items.get_current(g.store, "mapping", mapping_id(pid, "member_status"))
    return stats, row, [c["context"] for c in backend.calls if c["purpose"] == "mapping_fix"]


def _answer(expr, conf):
    return {
        "target_column": "member_status",
        "source_refs": [f"{SRC}.MBR_STS_CD"],
        "transform_type": "derive",
        "transform_expr": expr,
        "ref_table": None,
        "rationale": "Fixed the function name.",
        "confidence": conf,
        "question_for_owner": None,
    }


def test_a_broken_expression_is_repaired(g):
    stats, row, calls = _run(
        g, "NO_SUCH_FN(MBR_STS_CD)", ["mbr_mstr.NOPE", "NULLIF(MBR_STS_CD, MBR_STS_CD)", "UPPER(MBR_STS_CD)"]
    )
    assert stats.repaired == 1 and not stats.invalid_expressions and not stats.errors
    assert row["transform_expr"] == "UPPER(mbr_mstr.MBR_STS_CD)" and row["confidence"] == 0.85
    assert row["proposed_by"] == "ai:fake:mapping_fix.v1" and not row["question_for_owner"]
    assert "NO_SUCH_FN" in row["evidence_json"]
    assert [c["name"] for c in calls[0]["columns"]] == ["member_status"]
    tried = [t["error"] for t in calls[2]["failed"][0]["tried"]]
    assert len(tried) == 3 and "unknown column" in tried[1] and "NULL for every" in tried[2]
    used = g.store.select("gaia_llm_calls", {"purpose": "mapping_fix"})
    assert len(used) == 3 and SRC in used[0]["tables_json"]


def test_the_owner_is_asked_when_no_repair_runs(g):
    stats, row, calls = _run(
        g, "NO_SUCH_FN(MBR_STS_CD)", ["BAD_A(MBR_STS_CD)", "BAD_B(MBR_STS_CD)", "BAD_C(1)"]
    )
    assert stats.repaired == 0 and stats.invalid_expressions == 1 and len(calls) == 3
    assert row["status"] == "needs_owner" and "tried 4 ways" in row["question_for_owner"]
    assert row["confidence"] <= 0.4 and len(json.loads(row["validation_json"])["tried"]) == 4


def test_the_models_question_reaches_the_owner(g):
    ask = {**_answer(None, 0.2), "transform_type": "unmapped", "source_refs": []}
    ask["question_for_owner"] = "Is the status in another table?"
    _, row, calls = _run(g, "NO_SUCH_FN(MBR_STS_CD)", [ask])
    assert len(calls) == 1 and row["question_for_owner"] == "Is the status in another table?"
    assert row["status"] == "needs_owner"


def test_nothing_broken_means_no_repair_call(g):
    stats, _, calls = _run(g, "UPPER(MBR_STS_CD)", [])
    assert not calls and stats.repaired == 0
