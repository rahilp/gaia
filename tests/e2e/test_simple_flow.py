"""D-175: Home says what needs you, each role gets its own menu, and Gaia starts its next draft itself."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from gaia.domain.config import load_config
from gaia.domain.review import Actor
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.governance import job_scan
from gaia.services import roles
from gaia.ui.model import AppModel

DEMO_CONFIG = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
ENGINEER = Actor(name="data-engineers@crunchyfit.example")
OWNER = Actor(name="ops-stewards@crunchyfit.example")


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.fixture(scope="module")
def described(demo_data: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One state file with every table described; each test works on its own copy."""
    state = tmp_path_factory.mktemp("described") / "state.db"
    g = build_local(load_config(DEMO_CONFIG), demo_data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    return state


@pytest.fixture()
def core(cfg: Any, demo_data: Path, described: Path, tmp_path: Path) -> Any:
    for f in described.parent.iterdir():  # the state, its write-ahead log and the local catalog
        shutil.copy(f, tmp_path / f.name)
    return build_local(cfg, demo_data, tmp_path / "state.db")


def test_home_lists_what_needs_this_person(core) -> None:
    eng = AppModel(core, ENGINEER)
    todo = eng.needs_you(eng.command())
    review = next(t for t in todo if t["title"].startswith("Review"))
    waiting = sum(
        eng.item_counts(t)["waiting"]
        for t in ("column_meaning", "table_meaning", "table_description", "table_key")
    )
    assert f"{waiting:,}" in review["title"] and review["screen"] == "Column meanings"
    assert review["ctx"] == {"module": "core", "step": "review"}
    owner = AppModel(core, OWNER)
    mine = owner.needs_you(owner.command())
    assert [t["screen"] for t in mine] == (
        ["Review queue"] if owner.home()["assigned_to_me"]["total"] else []
    )


def test_home_says_what_is_assigned_and_counts_it_once(core) -> None:
    """D-203: the assigned line names the items and whose they are, and the module lines leave them out."""
    types = ("column_meaning", "table_meaning", "table_description", "table_key")
    total = sum(AppModel(core, ENGINEER).item_counts(t)["waiting"] for t in types)
    rows = core.store.select("gaia_column_meanings", {"is_current": True, "status": "proposed"})[:2]
    keys = [{"meaning_id": r["meaning_id"], "is_current": True} for r in rows]

    def lines(assigned: str, who: Actor) -> list[dict[str, Any]]:
        for k in keys:
            core.store.update("gaia_column_meanings", {"assigned_to": assigned}, k)
        m = AppModel(core, who)
        return m.needs_you(m.command())

    before = AppModel(core, ENGINEER).home()["assigned_to_me"]["total"]
    todo = lines(ENGINEER.name, ENGINEER)
    n = before + 2
    assert (todo[0]["title"], todo[0]["button"]) == (f"Review {n} column meanings", "Review")
    assert todo[0]["detail"] == "Assigned to you." and todo[0]["ctx"]["mine"]
    rest = next(t for t in todo[1:] if t["title"].startswith(f"Review {total - n:,} "))
    menu = AppModel(core, ENGINEER).waiting_counts()[
        "Column meanings"
    ]  # D-272: the two numbers are said to agree
    assert rest["detail"].endswith(f"With the {n:,} listed above, that makes the {menu:,} in the menu.")

    in_group = Actor(name="sam@crunchyfit.example", groups=[ENGINEER.name])
    assert lines(ENGINEER.name, in_group)[0]["detail"] == f"Assigned to {ENGINEER.name}, a group you're in."


def test_home_names_each_kind_it_asks_about_and_whose_they_are() -> None:
    """D-203: "6 columns, 2 rules and 2 KPIs", not "10 drafts"; one that is theirs alone isn't called the group's."""
    from gaia.ui.model import _kinds, _whose

    asks = {"column_meaning": 6, "dq_rule": 2, "kpi_candidate": 2}
    assert _kinds(asks, asking=True) == "6 columns, 2 quality rules and 2 KPIs"
    assert _kinds({"kpi_candidate": 1}, asking=True) == "1 KPI"
    assert _kinds({**asks, "table_key": 1}) == "11 drafts"
    group, own = {"assigned_to": "admins"}, {"assigned_to": "Sam@crunchyfit.example"}
    me = "sam@crunchyfit.example"
    assert _whose([own], me) == "Assigned to you."
    assert _whose([group, group], me) == "Assigned to admins, a group you're in."
    assert _whose([group, own], me) == "1 assigned to you, the rest to admins, a group you're in."


def test_home_keeps_questions_to_answer_apart_from_drafts_to_review(core) -> None:
    """D-203: "answer" is for a draft that asks something, and its page shows the question."""
    from gaia.domain.questions import count
    from gaia.ui.model import question

    asked = core.store.select("gaia_column_meanings", {"is_current": True, "status": "needs_owner"})
    assert asked and all(question("column_meaning", r) for r in asked)
    m = AppModel(core, Actor(name="sam@crunchyfit.example", groups=[OWNER.name]))
    line = m.needs_you({**m.command(), "modules": []})[0]
    mine = [r for r in asked if r["assigned_to"] == OWNER.name]
    n = count(mine)  # columns asked the same thing are one question (D-217)
    said = f"Gaia has {n} question{'' if n == 1 else 's'} about {len(mine)} columns"
    assert line["title"] == said and line["button"] == "Answer"

    row = {"status": "needs_owner", "business_name": "Location Name"}
    names = '[{"business_name": "Store Name", "confidence": 0.85}]'
    assert question("column_meaning", {**row, "alternatives_json": names}) == (
        "Should this be called “Location Name” or “Store Name”?"
    )
    assert "2 versions" in question("kpi_candidate", {"status": "needs_owner", "variants_json": "[{}, {}]"})
    assert question("column_meaning", {"status": "proposed"}) == ""


def test_a_step_says_when_a_job_runs_only_if_it_runs_by_itself(core) -> None:
    from gaia.ui.steps import schedule

    m = AppModel(core, ENGINEER)
    core.cfg.autopilot.enabled = True
    assert "automatically" in schedule(m, "gaia-dq-draft")
    core.cfg.autopilot.enabled = False
    assert schedule(m, "gaia-dq-draft") == ""


def test_access_changes_are_put_in_front_of_who_can_approve_them(core) -> None:
    core.cfg.governance.policy_schema = "gaia_demo.policies"
    core.cfg.governance.clear_groups = ["member-care"]
    job_setup(core, "governance")
    admin = Actor(name=core.admin_principal())
    roles.grant(core.store, "data-security", "security", "*", actor=admin, reason="approves", source="app")
    job_scan(core)

    def asked(actor: Actor) -> list[str]:
        m = AppModel(core, actor)
        return [t["title"] for t in m.needs_you(m.command()) if t["screen"] == "Governance"]

    n = AppModel(core, admin).item_counts("gov_control")["waiting"]
    assert n and asked(Actor(name="sam@crunchyfit.example", groups=["data-security"])) == [
        f"Review {n} access changes"
    ]
    assert asked(admin) == [f"Review {n} access changes"] and asked(ENGINEER) == []  # D-255
    core.cfg.review.two_people = True  # Gaia wrote these, so an admin is still the second person (D-262)
    assert asked(admin) == [f"Review {n} access changes"]


def test_a_failed_job_stops_showing_once_it_works_again(core) -> None:
    m = AppModel(core, ENGINEER)
    row = {"module": "core", "job": "gaia-core-infer-meanings", "actor": "x", "cost_json": None}
    ran = [
        {**row, "run_id": "f1", "status": "failed", "started_at": "2099-01-01T00:00:00+00:00"},
        {**row, "run_id": "f2", "status": "succeeded", "started_at": "2099-01-02T00:00:00+00:00"},
    ]
    cols = {k for r in core.store.select("gaia_runs", limit=1) for k in r}
    core.store.insert("gaia_runs", [{k: v for k, v in ran[0].items() if k in cols}])
    assert any("failed" in t["title"] for t in m.needs_you(m.command()))
    core.store.insert("gaia_runs", [{k: v for k, v in ran[1].items() if k in cols}])
    assert not any("failed" in t["title"] for t in m.needs_you(m.command()))


def test_menu_fits_the_role(core) -> None:
    from gaia.ui.screens import BUILDER_SCREENS, _menu

    for mod in ("quality", "mapping", "semantics", "pipelines"):
        job_setup(core, mod)
    owner, eng = _menu(AppModel(core, OWNER)), _menu(AppModel(core, ENGINEER))
    assert not owner & BUILDER_SCREENS and eng >= BUILDER_SCREENS
    assert owner == {"Home", "Review queue", "Asset", "Business rules", "Quality", "KPI library", "Help"}
    assert "Review item" not in eng and "Glossary" not in eng
    assert "Mapping workbench" in AppModel(core, OWNER).screens()  # a link still opens it


def test_gaia_starts_the_next_draft_once(core) -> None:
    m = AppModel(core, ENGINEER)
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == []  # tables are found and no other module is on
    job_setup(core, "quality")
    assert AppModel(core, OWNER).start_due_drafts() == []  # only people who may run jobs
    assert m.start_due_drafts() == ["gaia-dq-draft"]
    assert m.start_due_drafts() == []  # never twice, even before the run is recorded
    assert core.runtime.triggered == [("gaia-dq-draft", None)]
    log = core.store.select("gaia_audit_log", {"action": "auto_start"})
    assert [r["actor"] for r in log] == [ENGINEER.name]


def test_no_draft_starts_before_the_models_are_approved(core) -> None:
    job_setup(core, "quality")
    core.cfg.llm.models_approved = False
    assert AppModel(core, ENGINEER).due_drafts() == []


def test_code_generation_waits_for_every_mapping_decision(core) -> None:
    from gaia.services.items import now

    job_setup(core, "mapping")
    m = AppModel(core, ENGINEER)
    s = core.store
    s.insert("gaia_map_projects", [{"project_id": "p1", "name": "p1", "created_at": now()}])

    def mapping(status: str, n: int) -> dict[str, Any]:
        return {
            "mapping_id": f"m{n}", "project_id": "p1", "target_entity": "t", "target_column": f"c{n}",
            "version": 1, "is_current": True, "status": status,
        }  # fmt: skip

    s.insert("gaia_mappings", [mapping("approved", 1), mapping("proposed", 2)])
    assert not [d for d in m.due_drafts() if d[1] == "gaia-map-codegen"]
    s.update("gaia_mappings", {"status": "approved"}, {"mapping_id": "m2"})
    assert [d[2] for d in m.due_drafts() if d[1] == "gaia-map-codegen"] == [{"project": "p1"}]


def test_deciding_moves_on_to_the_next_item(core, tmp_path, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    monkeypatch.setattr(screens, "_gaia", _cached(core))
    m = AppModel(core, ENGINEER)
    first = m.waiting(["column_meaning"])[0]["item_id"]
    at = AppTest.from_function(_screen, args=("Review item",), default_timeout=180)
    at.session_state["act_as"] = ENGINEER.name
    at.session_state["item"] = ("column_meaning", first)
    at.run()
    assert not at.exception, at.exception
    next(b for b in at.button if b.label == "Approve").click().run()
    assert not at.exception, at.exception
    assert at.session_state["item"][1] != first
    assert m.review.get("column_meaning", first)["status"] in ("approved", "published")


def test_settings_is_one_list_of_sections() -> None:
    from gaia.ui import settings_page as sp

    listed = [slug for slugs in sp.GROUPS.values() for slug in slugs]
    assert sorted(listed) == sorted(sp.PAGES) and len(listed) == len(set(listed))
    assert listed[:4] == ["tables", "modules", "schedules", "alerts"]


def _cached(g: Any) -> Any:
    def get() -> Any:
        return g

    get.clear = lambda: None  # type: ignore[attr-defined]
    return get


# -- Autopilot (D-181, D-182) ----------------------------------------------------------------------------------
def _run_row(core: Any, job: str, status: str, **more: Any) -> dict[str, Any]:
    """Record a run as a job would have, a moment ago."""
    from datetime import timedelta

    from gaia.services import items

    row = {
        "run_id": items.new_id(), "module": "core", "job": job, "status": status,
        "started_at": items.now() - timedelta(seconds=1), "ended_at": items.now(), **more,
    }  # fmt: skip
    cols = {k for r in core.store.select("gaia_runs", limit=1) for k in r}
    core.store.insert("gaia_runs", [{k: v for k, v in row.items() if k in cols}])
    return row


def _asked(m: AppModel) -> list[dict[str, Any]]:
    return [t for t in m.needs_you(m.command()) if "failed" in t["title"]]


def test_gaia_looks_for_tables_again_when_the_choice_changes(core) -> None:
    from gaia.services import settings as settings_svc

    m = AppModel(core, ENGINEER)
    core.runtime.triggered.clear()
    assert not [d for d in m.due_drafts() if d[1] == "gaia-core-discover"]
    scope = core.cfg.scope.model_dump()
    settings_svc.save(core.store, core.cfg, "scope", scope, core.admin_principal(), "one more schema")
    assert m.start_due_drafts() == ["gaia-core-discover"]
    assert m.start_due_drafts() == []  # once for this choice
    assert core.runtime.triggered == [("gaia-core-discover", None)]


def test_newly_described_tables_get_rules_without_a_button(core) -> None:
    job_setup(core, "quality")
    m = AppModel(core, ENGINEER)
    assert m.start_due_drafts() == ["gaia-dq-draft"]  # the first draft covers every table
    tables = sorted({r["asset_id"] for r in core.store.select("gaia_column_meanings", {"is_current": True})})
    core.store.insert(
        "gaia_dq_rules",
        [{"rule_id": "r1", "asset_id": tables[0], "version": 1, "is_current": True, "status": "proposed"}],
    )
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == []  # the first run was asked for, and hasn't said yet that it ended
    _run_row(core, "gaia-dq-draft", "succeeded")
    assert m.start_due_drafts() == ["gaia-dq-draft"]
    assert core.runtime.triggered == [("gaia-dq-draft", {"asset": ",".join(tables[1:])})]
    assert m.start_due_drafts() == []  # each table is asked for once, rules or not


def test_a_failed_job_is_run_again_before_anyone_is_asked(core) -> None:
    m = AppModel(core, ENGINEER)
    failed = _run_row(
        core, "gaia-core-infer-meanings", "failed",
        error="Traceback ...\nDatabricksError: 429 REQUEST_LIMIT_EXCEEDED", parameters_json='{"asset": "a.b.c"}',
    )  # fmt: skip
    assert "busy" in _asked(m)[0]["detail"]  # nobody has looked yet: said in plain words
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == ["gaia-core-infer-meanings"]
    assert core.runtime.triggered == [("gaia-core-infer-meanings", {"asset": "a.b.c"})]
    assert _asked(m) == []  # Gaia is on it
    assert m.start_due_drafts() == []  # one retry per failed run
    row = core.store.select("gaia_audit_log", {"action": "auto_retry"})
    assert [(r["entity_id"], r["actor"]) for r in row] == [("gaia-core-infer-meanings", ENGINEER.name)]
    assert failed["run_id"] in row[0]["after_json"]


def test_a_failure_that_a_second_run_cant_fix_isnt_retried(core) -> None:
    m = AppModel(core, ENGINEER)
    _run_row(core, "gaia-core-drift", "failed", error="PERMISSION_DENIED: User does not have USE SCHEMA on x")
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == [] and core.runtime.triggered == []
    (ask,) = _asked(m)
    assert ask["title"] == "The job “Check for outside changes” failed"
    assert "lacks a permission" in ask["detail"] and "Settings → Grants" in ask["detail"]
    assert m.start_due_drafts() == []
    assert len(core.store.select("gaia_audit_log", {"action": "auto_gave_up"})) == 1  # recorded once


def test_a_failed_check_of_the_audit_log_isnt_about_meanings(core, monkeypatch) -> None:
    """Only an admin is asked, in words, and nobody any more once a later check passed or all was accepted."""
    from gaia.services import audit_view

    admin = Actor(name="gaia-admin@insightglobal.example")
    error = "Traceback ...\nRuntimeError: Audit check failed: 1 problem. See Audit"
    _run_row(core, "gaia-core-audit-verify", "failed", error=error)
    m = AppModel(core, admin)
    seen: dict[str, Any] = {"last_verify": None, "open_findings": [{"id": "f"}]}
    monkeypatch.setattr(audit_view, "integrity", lambda *_a, **_k: seen)

    def said(who: AppModel) -> list[str]:
        return [t["title"] for t in who.needs_you(who.command()) if "audit log" in t["title"]]

    assert said(m) == ["The check of the audit log found something"]
    assert next(x for x in m.command()["modules"] if x["key"] == "core")["failed_jobs"] == []
    assert said(AppModel(core, ENGINEER)) == []
    seen["last_verify"] = {"at": "9999", "passed": True}
    assert said(m) == []


def test_gaia_stops_after_two_tries(core) -> None:
    m = AppModel(core, ENGINEER)
    core.runtime.triggered.clear()
    for _ in range(2):
        _run_row(core, "gaia-core-drift", "failed", error="Traceback ...\nReadTimeout: Read timed out")
        assert m.start_due_drafts() == ["gaia-core-drift"]
    _run_row(core, "gaia-core-drift", "failed", error="Traceback ...\nReadTimeout: Read timed out")
    assert m.start_due_drafts() == []
    assert len(core.runtime.triggered) == 2
    (ask,) = _asked(m)
    assert ask["detail"].startswith("Gaia ran it again twice and it still failed. Databricks was busy")


def test_an_error_gaia_doesnt_recognise_gets_one_more_run_and_then_a_reason(core) -> None:
    m = AppModel(core, ENGINEER)
    core.runtime.triggered.clear()
    _run_row(core, "gaia-core-drift", "failed", error="Traceback ...\nValueError: unexpected shape")
    assert m.start_due_drafts() == ["gaia-core-drift"]
    _run_row(core, "gaia-core-drift", "failed", error="Traceback ...\nValueError: unexpected shape")
    assert m.start_due_drafts() == []
    assert len(core.runtime.triggered) == 1
    (ask,) = _asked(m)
    assert ask["detail"].startswith("Gaia ran it again and it still failed.")
    assert "unexpected shape" in ask["detail"]  # the model's sentence, from the scrubbed error
    gave_up = core.store.select("gaia_audit_log", {"action": "auto_gave_up"})
    assert '"source": "model"' in gave_up[0]["after_json"]
    assert core.store.select("gaia_llm_calls", {"purpose": "job_failure"})


@pytest.mark.parametrize(
    "error",
    [
        "[PARSE_SYNTAX_ERROR] Syntax error at or near 'FROM'",
        "KeyError: 'asset_id'",
        "Run was cancelled by user",
    ],
)
def test_a_fault_or_a_cancelled_run_isnt_run_again(core, error: str) -> None:
    m = AppModel(core, ENGINEER)
    _run_row(core, "gaia-core-infer-meanings", "failed", error=error)
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == [] and core.runtime.triggered == []  # a second run would spend AI calls
    assert len(core.store.select("gaia_audit_log", {"action": "auto_gave_up"})) == 1


def test_a_forced_run_is_run_again_with_force(core) -> None:
    m = AppModel(core, ENGINEER)
    _run_row(
        core, "gaia-core-infer-meanings", "failed",
        error="503 TEMPORARILY_UNAVAILABLE", parameters_json='{"asset": "a.b.c", "force_flag": "true"}',
    )  # fmt: skip
    core.runtime.triggered.clear()
    m.start_due_drafts()
    assert core.runtime.triggered == [("gaia-core-infer-meanings", {"asset": "a.b.c", "force": "true"})]


def test_a_start_databricks_skipped_isnt_remembered_as_done(core, monkeypatch) -> None:
    from datetime import timedelta

    from gaia.services import autopilot, items

    job_setup(core, "quality")
    m = AppModel(core, ENGINEER)
    monkeypatch.setattr(core.runtime, "run_status", lambda _id: {"state": "failed", "skipped": True})
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == []  # asked for, skipped by the platform
    assert not core.store.select("gaia_audit_log", {"action": "auto_start", "entity_id": "gaia-dq-draft"})
    assert m.start_due_drafts() == [] and len(core.runtime.triggered) == 1  # left alone for now
    (waited,) = core.store.select("gaia_audit_log", {"action": "auto_waited"})
    assert "skipped" in waited["reason"]
    monkeypatch.setattr(core.runtime, "run_status", lambda _id: None)
    monkeypatch.setattr(autopilot, "WAIT", timedelta(0))  # hours later
    assert items.now() and m.start_due_drafts() == ["gaia-dq-draft"]


def test_one_job_is_started_once_in_a_pass_and_not_while_it_runs(core, monkeypatch) -> None:
    from gaia.services import autopilot

    two = [
        autopilot.Due(f"gaia-map-codegen p{i}", "gaia-map-codegen", {"project": f"p{i}"}, "x") for i in (1, 2)
    ]
    monkeypatch.setattr(autopilot, "due", lambda _g: two)
    m = AppModel(core, ENGINEER)
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == ["gaia-map-codegen"]
    _run_row(core, "gaia-map-codegen", "running")
    assert m.start_due_drafts() == []  # the first run is still going
    core.store.update("gaia_runs", {"status": "succeeded"}, {"job": "gaia-map-codegen"})
    assert m.start_due_drafts() == ["gaia-map-codegen"]
    assert [p for _, p in core.runtime.triggered] == [{"project": "p1"}, {"project": "p2"}]


def test_jobs_that_build_or_remove_are_never_run_again(core) -> None:
    from datetime import timedelta

    from gaia.services import items

    m = AppModel(core, ENGINEER)
    for job in ("gaia-pipe-deploy", "gaia-quality-teardown", "gaia-gov-apply", "gaia-core-setup"):
        _run_row(core, job, "failed", error="503 TEMPORARILY_UNAVAILABLE")
    old = _run_row(core, "gaia-core-drift", "failed", error="503 TEMPORARILY_UNAVAILABLE")
    core.store.update("gaia_runs", {"started_at": items.now() - timedelta(days=3)}, {"run_id": old["run_id"]})
    core.runtime.triggered.clear()
    assert m.start_due_drafts() == [] and core.runtime.triggered == []  # an old failure is left alone too


def test_autopilot_can_be_turned_off(core) -> None:
    job_setup(core, "quality")
    _run_row(core, "gaia-core-drift", "failed", error="503 TEMPORARILY_UNAVAILABLE")
    core.cfg.autopilot.enabled = False
    assert AppModel(core, ENGINEER).start_due_drafts() == []
    core.cfg.autopilot.enabled, core.cfg.autopilot.retry_failed_jobs = True, False
    core.runtime.triggered.clear()
    assert AppModel(core, ENGINEER).start_due_drafts() == ["gaia-dq-draft"]


def test_the_publish_job_keeps_things_moving_with_nobody_in_the_app(core) -> None:
    from gaia.jobs.core import AUTOPILOT_JOB, job_autopilot

    assert job_autopilot(core) is None  # nothing to do: no run is recorded
    assert not core.store.select("gaia_runs", {"job": AUTOPILOT_JOB})
    job_setup(core, "quality")
    _run_row(core, "gaia-core-drift", "failed", error="Read timed out")
    core.runtime.triggered.clear()
    did = job_autopilot(core)
    assert did == {"started": ["gaia-dq-draft"], "retried": ["gaia-core-drift"], "gave_up": []}
    assert [j for j, _ in core.runtime.triggered] == ["gaia-dq-draft", "gaia-core-drift"]
    rows = core.store.select("gaia_audit_log", {"action": ["auto_start", "auto_retry"]})
    assert {r["actor_type"] for r in rows} == {"service"}
    assert [r["status"] for r in core.store.select("gaia_runs", {"job": AUTOPILOT_JOB})] == ["succeeded"]
    assert job_autopilot(core) is None


def test_a_job_that_cant_be_started_doesnt_leave_a_run_every_sweep(core, monkeypatch) -> None:
    from gaia.jobs.core import AUTOPILOT_JOB, job_autopilot

    job_setup(core, "quality")
    monkeypatch.setattr(core.runtime, "trigger_job", lambda *a, **k: None)  # the job isn't deployed
    assert job_autopilot(core) == {"started": [], "retried": [], "gave_up": []}
    assert job_autopilot(core) is None and job_autopilot(core) is None
    assert len(core.store.select("gaia_runs", {"job": AUTOPILOT_JOB})) == 1
    (waited,) = core.store.select("gaia_audit_log", {"action": "auto_waited"})
    assert "isn't deployed" in waited["reason"]


def test_what_autopilot_starts_isnt_put_down_to_whoever_approved_last(core) -> None:
    from gaia.domain import audit_context
    from gaia.jobs.core import AUTOPILOT_JOB, job_autopilot

    job_setup(core, "quality")
    core.runtime.lineage.clear()
    with audit_context.bind(requested_by="approver@crunchyfit.example", correlation_id="click-1"):
        job_autopilot(core)  # inside a publish run the app started on an approval
    assert core.runtime.lineage and "approver" not in str(core.runtime.lineage)
    assert "click-1" not in str(core.runtime.lineage)
    (run,) = core.store.select("gaia_runs", {"job": AUTOPILOT_JOB})
    assert "approver" not in str(run) and "click-1" not in str(run)


def test_what_autopilot_starts_passes_the_nightly_requester_check(core) -> None:
    """D-200: the sweep runs as the job principal with nobody behind it. The run it starts names nobody, and
    the sweep's own audit row is what confirms it; the same parameters on another platform run are reported."""
    import json
    from datetime import timedelta

    from gaia.domain import audit_context
    from gaia.jobs.core import AUTOPILOT_JOB, job_autopilot, run_job
    from gaia.services import audit_chain, items

    job_setup(core, "quality")
    core.runtime.lineage.clear()
    me = core.runtime.current_principal()

    def as_a_job(platform_run: str, **claim: str | None) -> Any:
        return audit_context.bind(channel="job", principal=me, platform_run_id=platform_run, **claim)

    with as_a_job("700"):  # the 15-minute publish job, on its schedule
        assert job_autopilot(core)["started"] == ["gaia-dq-draft"]
    (sweep,) = core.store.select("gaia_runs", {"job": AUTOPILOT_JOB})
    sent = core.runtime.lineage[-1]
    assert sent == {"correlation_id": sweep["run_id"]}  # not the job principal's name
    (start,) = core.store.select("gaia_audit_log", {"action": "auto_start"})
    started = str(json.loads(start["after_json"])["run_id"])
    assert (start["channel"], start["run_id"], start["correlation_id"]) == (
        "job",
        sweep["run_id"],
        sweep["run_id"],
    )

    def draft(platform_run: str) -> str:
        """Databricks runs gaia-dq-draft with the parameters the sweep passed."""
        rid = items.new_id()
        with as_a_job(platform_run, requested_by=None, correlation_id=sent["correlation_id"]):
            run_job(core, "quality", "gaia-dq-draft", lambda _rid: {"ok": True}, run_id=rid)
        return rid

    draft(started)
    later = items.now() + timedelta(hours=2)
    assert not audit_chain.confirm_run_requesters(core.store, now=later)
    copy = draft("999")  # someone starts the job again with the same parameters
    (found,) = audit_chain.confirm_run_requesters(core.store, now=later)
    assert (found.kind, found.subject) == ("run_requester_unconfirmed", copy)
