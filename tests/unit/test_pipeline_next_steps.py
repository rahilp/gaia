"""Pipelines as a first-time customer meets them: what comes after a build, one press for one admin, and texts that
say what really happens."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from slice2_fakes import gaia
from streamlit.testing.v1 import AppTest

from gaia.domain import Actor
from gaia.jobs.core import job_setup
from gaia.services import items
from gaia.services.leftout import Seen
from gaia.ui import asks, control, evidence_words, screens
from gaia.ui.model import AppModel

ADMIN = Actor(name="gaia-admin@insightglobal.example")


@pytest.fixture()
def g(store: Any) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    return gg


def _breaking(g: Any) -> str:
    items.add_version(
        g.store,
        "pipeline_artifact",
        None,
        {
            "artifact_id": "pl:x:code",
            "pipeline_id": "pl:x",
            "pipeline_version": 2,
            "code_hash": "h",
            "change_class": "breaking",
            "approvals_needed_json": json.dumps(["owner", "engineer"]),
            "status": "needs_owner",
            "confidence": 1.0,
            "evidence_json": "[]",
            "proposed_by": "gaia:pipelines",
            "proposed_at": items.now(),
            "assigned_role": "owner",
        },
        actor="gaia",
        actor_type="service",
        action="x",
    )
    return "pl:x:code"


def test_an_admin_alone_approves_a_breaking_change_in_one_press(g: Any) -> None:
    m, aid = AppModel(g, ADMIN), _breaking(g)
    assert m.alone()
    out = m.approve("pipeline_artifact", aid)
    assert out["status"] == "approved"
    acts = [r["approval_kind"] for r in g.store.select("gaia_audit_log", {"entity_id": aid})]
    assert "pipeline_impact" in acts and len([a for a in acts if a]) >= 2  # both halves are on record


def test_with_two_people_the_first_press_is_half(g: Any) -> None:
    g.cfg.review.two_people = True
    m, aid = AppModel(g, ADMIN), _breaking(g)
    assert m.approve("pipeline_artifact", aid)["status"] == "proposed"


def test_what_one_press_does_is_said() -> None:
    row = {"approvals_needed_json": '["owner", "engineer"]', "status": "needs_owner"}
    ask = asks.ask_for("pipeline_artifact", row)
    assert ask is not None and "engineer is asked" in ask.approve
    assert "also approves the code" in asks.in_one(ask, row).approve
    later = {**row, "approvals_needed_json": '["engineer"]'}
    two = asks.ask_for("pipeline_artifact", later)
    assert two is not None and asks.in_one(two, later) == two


def test_the_release_window_says_copies_are_left_out(monkeypatch: Any) -> None:
    import streamlit as st

    monkeypatch.setattr(st, "session_state", {})
    from gaia.services.mapping.copies import ENDS

    row = {"item_type": "map_filter", "item_id": "f", "filter_id": f"p{ENDS}", "asset_id": "c.s.orders"}
    m = SimpleNamespace(
        pipeline_narrows=lambda pid: [{**row, "filter_sql": "TRUE"}],
        rows_left_out=lambda k, i: [Seen("a", 40, [])],
    )
    ((what, seen),) = control._mapping_leaves_out(m, "p")
    assert "extra copies of the same row are left out" in what and "TRUE" not in what
    assert control._out_words(seen) == "It leaves out 40 rows today."


def _project(g: Any, pid: str, name: str, status: str) -> None:
    g.store.insert("gaia_map_projects", [{"project_id": pid, "name": name, "created_at": items.now()}])
    g.store.insert(
        "gaia_map_artifacts",
        [{"artifact_id": f"{pid}:t", "project_id": pid, "status": status, "version": 2, "is_current": True}],
    )


def test_a_built_table_without_a_pipeline_is_named(g: Any) -> None:
    for x in ("mapping", "pipelines"):
        job_setup(g, x)
    _project(g, "a", "orders", "published")
    _project(g, "b", "stores", "published")
    _project(g, "c", "loads", "proposed")
    _project(g, "d", "drafts", "proposed")
    g.store.insert(
        "gaia_pipelines",
        [
            {
                "pipeline_id": "pl:x",
                "project_ids_json": '["a", "c"]',
                "status": "approved",
                "version": 1,
                "is_current": True,
            }
        ],
    )
    m = AppModel(g, ADMIN)
    assert m.outside_pipelines() == {"new": ["stores"], "newer": ["loads"], "retired": []}
    assert (m.pipeline_of("a") or {})["pipeline_id"] == "pl:x" and m.pipeline_of("b") is None
    # what the last draft said is over for a table that loads now, and for code approved since
    not_yet = ["the mapping's code isn't approved yet"]
    said = {"orders": not_yet, "stores": not_yet, "drafts": not_yet, "Sales": ["nothing to build"]}
    assert m.not_ready(said) == {"drafts": not_yet, "Sales": ["nothing to build"]}
    g.store.update("gaia_pipelines", {"status": "retired"}, {"pipeline_id": "pl:x"})
    got = m.outside_pipelines()
    assert got["new"] == ["stores"] and sorted(got["retired"]) == ["loads", "orders"]


def test_approved_code_of_a_loaded_table_starts_a_new_draft(g: Any, monkeypatch: Any) -> None:
    from gaia.services.pipelines import draft

    m, started = AppModel(g, ADMIN), []
    monkeypatch.setattr(m, "pipeline_of", lambda pid: {"pipeline_id": "pl:x"} if pid == "a" else None)
    monkeypatch.setattr(m, "start_job", lambda job, *a, **k: started.append(job))
    monkeypatch.setattr(draft, "out_of_step", lambda g, pid: True)
    m._redraft(
        "map_artifact", {"project_id": "b", "status": "approved"}
    )  # in no pipeline: the page offers it
    m._redraft("map_artifact", {"project_id": "a", "status": "rejected"})
    assert started == []
    m._redraft("map_artifact", {"project_id": "a", "status": "approved"})
    assert started == ["gaia-pipe-draft"]


def test_deployments_say_who_and_when_in_words(monkeypatch: Any) -> None:
    said: list[str] = []
    monkeypatch.setattr(control.st, "markdown", lambda x, **k: said.append(x))
    row = {"env": "dev", "deployed_at": "2026-12-26T04:01:00Z", "release_state": None, "pr_url": None}
    control._deployments(
        [
            {**row, "result": "deployed", "deployed_by": "gaia:pipe-deploy"},
            {
                **row,
                "env": "prod",
                "result": "pr_opened",
                "release_state": "pending",
                "deployed_by": "ana@x",
                "pr_url": "https://git/1",
            },
        ]
    )
    (out,) = said
    assert "gaia:pipe-deploy" not in out and "Gaia" in out and "ana@x" in out
    assert "Pull request opened" in out and "Not merged yet" in out and "Production" in out and "Dev" in out


def test_evidence_written_before_counts_in_words() -> None:
    assert evidence_words.said("1 tables from 0 approved mapping(s)") == "1 table"
    assert evidence_words.said("2 tables from 1 approved mapping(s)") == "2 tables from 1 approved mapping"


def _show() -> None:
    from gaia.ui.screens import render

    render("Settings")


def test_settings_opens_the_section_in_its_address(g: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(screens, "_gaia", lambda: g)
    at = AppTest.from_function(_show, default_timeout=60)
    at.session_state["act_as"] = ADMIN.name
    at.query_params["section"] = "schedules"
    at.run()
    assert not at.exception and at.session_state["set_page"] == "schedules"
    at.button(key="setnav_reading").click().run()
    assert at.query_params["section"] in ("reading", ["reading"])
    at.button(key="setnav_tables").click().run()
    assert "section" not in at.query_params and at.session_state["set_page"] == "tables"
