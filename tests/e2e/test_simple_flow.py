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
    assert [t["screen"] for t in mine] == (["Review queue"] if owner.home()["assigned_to_me"] else [])


def test_access_changes_are_put_in_front_of_security_only(core) -> None:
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
    assert asked(admin) == asked(ENGINEER) == []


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
