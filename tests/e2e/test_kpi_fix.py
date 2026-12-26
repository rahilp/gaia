"""Gaia repairs a KPI that failed to publish; the owner approves the fix (D-164)."""

from __future__ import annotations

import dataclasses
import json
import shutil

import pytest

from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover as core_discover
from gaia.jobs.core import job_infer, job_profile, job_publish, job_setup
from gaia.jobs.semantics import job_discover
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
FINANCE = Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"])
REVENUE = "gaia_demo.pos.txn_hdr:revenue"


@pytest.fixture(scope="module")
def base(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("kpi_fix_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    core_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "semantics")
    job_discover(g)
    AppModel(g, FINANCE).approve("kpi_candidate", REVENUE)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


def _break(g, answers, monkeypatch, expr=None):
    """The current Revenue KPI fails in the metric view (``BADFN`` stands for SQL only the view refuses)."""
    script = list(answers)

    def fix(ctx):
        a = script.pop(0)
        return {
            "fixable": a is not None,
            "expression_sql": a,
            "dimensions": ctx["tried"][0]["dimensions"],
            "rationale": "The view can't use the first function.",
            "confidence": 0.9,
            "question_for_owner": None if a else "Which column holds revenue now?",
        }

    backend = FakeBackend(responders={**DEFAULT_RESPONDERS, "kpi_fix": fix})
    g = dataclasses.replace(g, llm_backend=backend)
    kpi = _revenue(g)
    good = str(kpi["expression_sql"]).replace(" + 0", "")
    bad = expr or f"{good} + 0"
    g.store.update(
        "gaia_kpis",
        {
            "expression_sql": bad,
            "status": "approved",
            "publish_error": "[X] failed at 12",
            "publish_fix_json": None,
        },
        {"kpi_id": kpi["kpi_id"], "version": kpi["version"]},
    )
    real = g.publisher.create_metric_view

    def create(view, text):
        if "+ 0" in text:
            raise RuntimeError("[PARSE_SYNTAX_ERROR] the view can't use + 0")
        real(view, text)

    monkeypatch.setattr(g.publisher, "create_metric_view", create)
    return g, good, backend


def _revenue(g):
    return next(k for k in g.store.select("gaia_kpis", {"is_current": True}) if "txn_hdr" in k["kpi_id"])


def _calls(backend):
    return [c["context"] for c in backend.calls if c["purpose"] == "kpi_fix"]


def test_a_failed_kpi_gets_a_tested_fix_the_owner_approves(base, monkeypatch):
    g, good, backend = _break(base, ["COUNT(*)", "SUM(NOPE)", None], monkeypatch)
    g, good, backend = _break(base, ["COUNT(*)", "SUM(NOPE)", good], monkeypatch)
    stats = job_publish(g)
    assert stats.failed >= 1 and stats.fixes_found == 1
    m = AppModel(g, FINANCE)
    failed = m.kpi_library()["publishing"]["failed"][0]
    assert failed["fix"]["expression_sql"] == good and failed["fix"]["same_number"] is True
    errors = [t["error"] for t in _calls(backend)[2]["tried"]]
    assert "+ 0" in errors[0] and "different number" in errors[1] and "NOPE" in errors[2]
    before = _revenue(g)
    assert before["status"] == "approved" and before["expression_sql"].endswith("+ 0")  # nothing changed yet

    n = len(_calls(backend))
    job_publish(g)  # the same failure isn't looked at twice
    assert len(_calls(backend)) == n

    fixed = m.accept_kpi_fix(before["kpi_id"])
    assert fixed["version"] == before["version"] + 1 and fixed["expression_sql"] == good
    assert fixed["reviewer"] == FINANCE.name and not fixed["publish_fix_json"]
    row = [
        r
        for r in g.store.select("gaia_audit_log", {"entity_id": before["kpi_id"], "action": "fix"})
        if json.loads(r["after_json"]).get("version") == fixed["version"]
    ]
    assert row and row[0]["ai_call_id"] == failed["fix"]["call_id"]
    job_publish(g)
    assert _revenue(g)["status"] == "published"
    with pytest.raises(ValueError, match="out of date"):
        m.accept_kpi_fix(before["kpi_id"])


def test_the_owner_is_asked_when_there_is_no_fix(base, monkeypatch):
    g, _, backend = _break(base, [None], monkeypatch, expr="SUM(GONE_COLUMN) + 0")
    m = AppModel(g, FINANCE)
    fix = m.find_kpi_fix(_revenue(g)["kpi_id"])
    assert fix["question"] == "Which column holds revenue now?" and "expression_sql" not in fix
    assert _calls(backend)[0]["certified_runs_on_the_table"] is False
    with pytest.raises(ValueError, match="out of date"):
        m.accept_kpi_fix(_revenue(g)["kpi_id"])


def test_nothing_to_compare_with_is_said(base, monkeypatch):
    g, _, _ = _break(base, ["COUNT(*)"], monkeypatch, expr="SUM(GONE_COLUMN) + 0")
    fix = AppModel(g, FINANCE).find_kpi_fix(_revenue(g)["kpi_id"])
    assert fix["expression_sql"] == "COUNT(*)" and fix["same_number"] is False


def test_a_fix_the_app_may_not_try_is_offered_for_the_job_to_check(base, monkeypatch):
    """The app may not make a view here, so every fix it wrote was thrown away and the page didn't say why."""
    g, _, _ = _break(base, ["COUNT(*)"], monkeypatch, expr="SUM(GONE_COLUMN) + 0")

    def refuse(view, text):
        raise RuntimeError("[PERMISSION_DENIED] User does not have CREATE TABLE on schema metrics")

    monkeypatch.setattr(g.publisher, "create_metric_view", refuse)
    m = AppModel(g, FINANCE)
    fix = m.find_kpi_fix(_revenue(g)["kpi_id"])
    assert fix["expression_sql"] == "COUNT(*)" and fix["built"] is False
    assert "no column called GONE_COLUMN" in fix["tried"][0]["error"] or "failed" in fix["tried"][0]["error"]


def test_a_missing_grant_is_not_a_formula_problem(base, monkeypatch):
    g, _, backend = _break(base, [], monkeypatch)
    kpi = _revenue(g)
    g.store.update(
        "gaia_kpis",
        {"publish_error": "PERMISSION_DENIED: no CREATE TABLE"},
        {"kpi_id": kpi["kpi_id"], "version": kpi["version"]},
    )
    m = AppModel(g, FINANCE)
    assert not m.kpi_library()["publishing"]["failed"][0]["repairable"]
    with pytest.raises(ValueError, match="no failed calculation"):
        m.find_kpi_fix(kpi["kpi_id"])
    assert not _calls(backend)
