"""D-216: hidden values need a clear answer, Home counts what To review shows, and Pipelines waits for Mapping."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from gaia.domain.enums import Role
from gaia.domain.review import Actor
from gaia.jobs.core import job_setup
from gaia.services import items, module_setup
from gaia.services.meanings import HIDDEN_QUESTION
from gaia.services.review import ReviewService, asks_if_personal
from gaia.ui.model import AppModel

ADMIN = Actor(name="admins@crunchyfit.example")
OWNER = Actor(name="owner@customer.example")
ASSET = "gaia_demo.crm.members"


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.fixture()
def g(gaia_local: Any) -> Any:
    job_setup(gaia_local, "core")
    gaia_local.store.insert(
        "gaia_roles",
        [
            {
                "principal": who,
                "principal_type": "user",
                "role": role,
                "scope_pattern": "*",
                "created_by": "t",
                "created_at": items.now(),
            }
            for who, role in ((OWNER.name, Role.OWNER.value), (ADMIN.name, Role.ADMIN.value))
        ],
    )
    return gaia_local


def _ask(g: Any, col: str = "spieler", **over: Any) -> dict[str, Any]:
    """A drafted meaning that asks whether its hidden column is personal."""
    iid = f"{ASSET}.{col}"
    row = {
        "meaning_id": iid,
        "asset_id": ASSET,
        "column_name": col,
        "data_type": "string",
        "business_name": col.title(),
        "description": "The player.",
        "semantic_type": "identifier",
        "pii": "none",
        "question_for_owner": HIDDEN_QUESTION,
        "status": "needs_owner",
        "confidence": 0.95,
        "evidence_json": '["a"]',
        "proposed_by": "ai:fake",
        "proposed_at": items.now(),
        "assigned_role": "owner",
        "assigned_to": "catalog-owner@customer.example",
        **over,
    }
    return items.add_version(
        g.store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose"
    )


def _now(g: Any, row: dict[str, Any]) -> dict[str, Any]:
    out = items.get_current(g.store, "column_meaning", row["meaning_id"])
    assert out is not None
    return out


# -- Is this column personal? ------------------------------------------------------------------------------


@pytest.mark.parametrize("edits", [None, {"business_name": "Player"}, {"pii": ""}])
def test_a_bare_approval_never_says_a_hidden_column_is_not_personal(g: Any, edits: Any) -> None:
    row = _ask(g)
    with pytest.raises(ValueError, match="First say whether this column is personal"):
        ReviewService(g.store).approve("column_meaning", row["meaning_id"], OWNER, edits=edits)
    assert _now(g, row)["status"] == "needs_owner"


@pytest.mark.parametrize(("pii", "said"), [("none", "isn't"), ("likely", "is")])
def test_an_answer_approves_and_is_kept_as_evidence(g: Any, pii: str, said: str) -> None:
    row = _ask(g, question_for_owner=f"Is it the player or the team? {HIDDEN_QUESTION}")
    rv = ReviewService(g.store)
    rv.approve("column_meaning", row["meaning_id"], OWNER, edits={"pii": pii})
    now = _now(g, row)
    assert (now["status"], now["pii"]) == ("approved", pii)
    assert now["question_for_owner"] == "Is it the player or the team?"
    assert f"{OWNER.name} said this {said} personal data" in items.loads(now["evidence_json"])
    rv.undo("column_meaning", row["meaning_id"], OWNER, version=int(row["version"]))
    assert asks_if_personal("column_meaning", _now(g, row))  # taken back: it asks again


def test_nothing_approves_it_without_a_person(g: Any) -> None:
    row = _ask(g, status="proposed", assigned_role="engineer")
    rv = ReviewService(g.store)
    res = rv.bulk_approve("column_meaning", [row["meaning_id"]], ADMIN)
    assert not res.approved and "personal" in res.skipped[row["meaning_id"]]
    from gaia.services import second_opinion as so

    opinion = {"verdict": so.AGREE, "draft_hash": so.draft_hash(row)}
    with pytest.raises(ValueError, match="personal"):
        rv.auto_approve("column_meaning", row["meaning_id"], opinion=opinion)
    assert _now(g, row)["status"] == "proposed"


def _app(g: Any, monkeypatch: Any, page: str, who: Actor, **state: Any) -> Any:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def cached() -> Any:
        return g

    cached.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", cached)
    at = AppTest.from_function(_screen, args=(page,), default_timeout=180)
    at.session_state["act_as"] = who.name
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception, at.exception
    return at


@pytest.mark.parametrize("page", ["Review item", "Review queue"])
def test_the_page_asks_before_it_approves(g: Any, monkeypatch: Any, page: str) -> None:
    row = _ask(g)
    at = _app(g, monkeypatch, page, OWNER, item=("column_meaning", row["meaning_id"]))

    def approve() -> Any:
        return next(b for b in at.button if b.label == "Approve")

    if page == "Review queue":  # asked in the question box, with a button for each answer (D-256)
        next(b for b in at.button if b.label == "Personal").click().run()
        assert not at.exception, at.exception
        assert _now(g, row)["pii"] == "likely" and "Ask again" in [b.label for b in at.button]
        return
    ask = next(r for r in at.radio if r.label == "Is this personal data?")
    assert ask.value is None and approve().disabled
    shown = " ".join(x.value for x in at.markdown)
    assert "Needs your answer" in shown and ">Sure" not in shown
    ask.set_value("Personal").run()
    assert not at.exception, at.exception
    approve().click().run()
    assert not at.exception, at.exception
    now = _now(g, row)
    assert now["status"] in ("approved", "published") and now["pii"] == "likely"


# -- Home, the menu and To review --------------------------------------------------------------------------


def test_home_counts_what_the_menu_and_to_review_count(g: Any) -> None:
    """An owner sees the questions their role decides, also when Gaia sent them to the catalog's owner."""
    for c in ("a", "b", "c"):
        _ask(g, c)
    m = AppModel(g, OWNER)
    todo = m.needs_you(m.command())
    assert [t["title"] for t in todo] == ["Gaia has 1 question about 3 columns"]
    assert todo[0]["detail"] == "About tables you decide on."
    assert m.waiting_counts()["Review queue"] == len(m.queue(mine=True)) == 3
    assert m.home()["assigned_to_me"]["total"] == 3
    nobody = AppModel(g, Actor(name="someone@customer.example"))
    assert not nobody.home()["assigned_to_me"]["total"] and not nobody.queue(mine=True)


def test_home_does_not_say_caught_up_before_any_table_was_read(g: Any, monkeypatch: Any) -> None:
    at = _app(g, monkeypatch, "Home", OWNER)
    shown = " ".join(str(x.value) for x in at.markdown) + " ".join(str(x.value) for x in at.title)
    assert "Nothing needs attention" not in shown and "Nothing is waiting for you" not in shown
    assert "No tables read yet" in shown.replace("&#x27;", "'").replace("&#39;", "'")


def test_while_gaia_reads_the_tables_the_pages_say_so(g: Any, monkeypatch: Any) -> None:
    runs = [
        {"run_id": "1", "job": "gaia-core-discover", "state": "running"},
        {"run_id": "2", "job": "gaia-kpi-discover", "state": "running"},
    ]
    monkeypatch.setattr(AppModel, "active_jobs", lambda self: runs)
    was = AppModel.job_state
    monkeypatch.setattr(
        AppModel,
        "job_state",
        lambda self, job, params=None: replace(was(self, job, params), state="running"),
    )
    home = " ".join(str(x.value) for x in _app(g, monkeypatch, "Home", OWNER).markdown)
    assert "find KPIs" in home and "kpis" not in home
    queue = _app(g, monkeypatch, "Review queue", OWNER)
    assert any("Your tables are being read" in x.value for x in queue.info) and not queue.success


# -- Mapping and Pipelines together ------------------------------------------------------------------------


@pytest.fixture()
def admin(g: Any, monkeypatch: Any) -> AppModel:
    """Setup jobs have a state here, as on Databricks: ``g.extras["runs"]``, running unless set."""
    g.extras["runs"] = {}
    runs = g.extras["runs"]
    monkeypatch.setattr(type(g.runtime), "run_status", lambda self, rid: {"state": runs.get(rid, "running")})
    return AppModel(g, ADMIN)


def _setups(g: Any) -> list[str]:
    return [job for job, _ in g.runtime.triggered if job.endswith("-setup")]


def test_pipelines_turned_on_with_mapping_starts_when_mapping_is_ready(g: Any, admin: AppModel) -> None:
    run = admin.module_action("mapping", "install")
    assert admin.module_action("pipelines", "install") == module_setup.WAITING
    assert _setups(g) == ["gaia-mapping-setup"]
    last = admin.last_module_action("pipelines")
    assert last and (last["state"], last["after"]) == ("waiting", "mapping")
    job_setup(g, "mapping")  # what the job does
    g.extras["runs"][run] = "done"
    assert _setups(g) == ["gaia-mapping-setup", "gaia-pipelines-setup"]
    last = admin.last_module_action("pipelines")
    assert last and last["state"] == "running"
    job_setup(g, "pipelines")
    assert {"mapping", "pipelines"} <= set(items.installed_modules(g.store))
    job_setup(g, "mapping")  # a later update of Mapping starts nothing
    assert _setups(g) == ["gaia-mapping-setup", "gaia-pipelines-setup"]


def test_pipelines_says_why_it_was_not_turned_on(g: Any, admin: AppModel, monkeypatch: Any) -> None:
    with pytest.raises(ValueError, match="install Mapping first"):
        admin.module_action("pipelines", "install")
    run = admin.module_action("mapping", "install")
    admin.module_action("pipelines", "install")
    g.extras["runs"][run] = "failed"
    assert (admin.last_module_action("pipelines") or {})["state"] == "blocked"
    with pytest.raises(ValueError, match="install Mapping first"):
        admin.module_action("pipelines", "install")
    # Mapping is there but Pipelines' job couldn't be started: Mapping's setup still counts as done
    monkeypatch.setattr(type(g.runtime), "trigger_job", lambda self, job, params=None, **kw: None)
    job_setup(g, "mapping")
    assert "mapping" in items.installed_modules(g.store)
    assert (admin.last_module_action("pipelines") or {})["state"] == "not_started"


def test_mapping_alone_starts_nothing_else(g: Any, admin: AppModel) -> None:
    admin.module_action("mapping", "install")
    job_setup(g, "mapping")
    assert _setups(g) == ["gaia-mapping-setup"]
    row = g.store.select("gaia_audit_log", {"entity_type": "module", "action": "install"})[-1]
    assert "waits_for" not in json.loads(row["after_json"])


def test_each_module_is_named_in_what_the_page_says() -> None:
    from gaia.ui.settings_page import _module_said

    assert _module_said("mapping", "install", "run-1") == "Mapping is being turned on."
    assert _module_said("pipelines", "install", "waiting") == (
        "Pipelines turns on automatically when Mapping is ready."
    )
    assert _module_said("semantics", "uninstall", "run-2") == "KPIs is being turned off."


def test_half_finished_mappings_are_not_offered_for_approval(g: Any, monkeypatch: Any) -> None:
    """D-240: the first system's drafts look like a whole table while the second system's are still being written."""
    from types import SimpleNamespace

    from gaia.ui import workbench

    said: list[str] = []
    drawn: list[str] = []
    state = {"busy": True, "status": "proposed"}
    monkeypatch.setattr(workbench.st, "info", lambda text, icon: said.append(text))
    monkeypatch.setattr(workbench.job_status, "state", lambda *_: SimpleNamespace(busy=state["busy"]))
    monkeypatch.setattr(workbench.job_status, "watch", lambda *_: None)
    monkeypatch.setattr(workbench.ui, "_waiting_rows", lambda *_: ([], None))
    monkeypatch.setattr(workbench.ui, "_undo_strip", lambda *_: None)
    monkeypatch.setattr(workbench.ui, "_sure_banner", lambda *_, **__: None)
    monkeypatch.setattr(workbench, "_target", lambda *_: drawn.append("table"))
    m: Any = SimpleNamespace(
        mapping_workbench=lambda _: {"mappings": [{"status": state["status"]}], "joins": [], "choices": []},
        project=lambda _: {"sources_json": "[]"},
        key_gap=lambda _: None,
        open_conditions=lambda _: [],
        tables_without_join=lambda _: ("", []),
        can_run_jobs=lambda: True,
        read_only=lambda: False,
    )
    workbench.mapping_review(m, "p", "k")
    assert "being drafted" in said[0] and not drawn
    state["status"] = "approved"  # proposing again leaves what was approved in sight
    workbench.mapping_review(m, "p", "k")
    assert drawn == ["table"]
    state.update(busy=False, status="proposed")
    workbench.mapping_review(m, "p", "k")
    assert len(said) == 2 and drawn == ["table", "table"]
