"""The review app (spec 12) on the local demo: the screen model, then every screen rendered with AppTest."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.quality import job_draft, job_run
from gaia.services import snapshot
from gaia.ui.model import AppModel, PublishTrigger, on_approved_hook
from gaia.ui.session import databricks_actor

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
OWNER = Actor(name="ops-stewards@crunchyfit.example")
APP = Path(__file__).resolve().parents[2] / "src" / "gaia" / "ui" / "app.py"


@pytest.fixture()
def demo(gaia_local):
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    job_draft(g, assets=["gaia_demo.erp.cust"])
    return g


def test_screens_follow_installed_modules(demo) -> None:
    m = AppModel(demo, ENGINEER)
    assert m.screens() == [
        "Home",
        "Run",
        "Review queue",
        "Review item",
        "Asset",
        "Business rules",
        "Column meanings",
        "Quality",
        "Help",
    ]
    assert "Settings" in AppModel(demo, Actor(name=demo.admin_principal())).screens()


def test_home_and_queue(demo) -> None:
    m = AppModel(demo, ENGINEER)
    h = m.home()
    assert h["assets_in_scope"] == 6 and h["columns"] > 40
    assert h["pending_by_module"]["core"] > 0 and h["pending_by_module"]["quality"] > 0
    assert h["ai_calls_month"] > 0
    mine = AppModel(demo, OWNER).queue(mine=True)
    assert mine and all(r["assigned_to"] == OWNER.name for r in mine)


def test_review_item_actions_attributed_to_user(demo) -> None:
    m = AppModel(demo, ENGINEER)
    row = next(
        r for r in m.queue(module="core") if r["status"] == "proposed" and r["item_type"] == "column_meaning"
    )
    d = m.item("column_meaning", row["item_id"])
    assert len(d["evidence"]) >= 2 and d["bulk_allowed"]
    with pytest.raises(ValueError):
        m.reject("column_meaning", row["item_id"], "  ")
    m.approve("column_meaning", row["item_id"], note="looks right")
    after = m.review.get("column_meaning", row["item_id"])
    assert (
        after["status"] == "published" and after["reviewer"] == ENGINEER.name
    )  # local: publishes in-process
    rule = next(r for r in m.queue(module="quality"))
    assert m.item("dq_rule", rule["item_id"])["dry_run"]["rows_checked"] is not None
    with pytest.raises(ValueError):
        m.bulk_approve("kpi", ["x"])


def test_owner_items_need_owner_and_samples_are_masked(demo) -> None:
    status = next(r for r in AppModel(demo, OWNER).queue(mine=True) if r["title"] == "STATUS")
    with pytest.raises(PermissionError):
        AppModel(demo, Actor(name="someone@x.example")).approve("column_meaning", status["item_id"])
    m = AppModel(demo, ENGINEER)
    email_col = next(r for r in m.queue(module="core") if r["title"] == "C_EML")
    samples = m.item("column_meaning", email_col["item_id"])["samples"]
    # shapes only: letters become a/A, digits 9 (spec 13.2)
    assert samples and all(set(str(s["value"])) <= set("aA9@._-+ ") for s in samples), samples


def _approve_rules(g) -> None:
    admin = AppModel(g, Actor(name=g.admin_principal()))
    for r in admin.queue(module="quality"):
        admin.approve("dq_rule", r["item_id"])


def test_asset_quality_settings_roles(demo) -> None:
    _approve_rules(demo)
    job_run(demo, assets=["gaia_demo.erp.cust"])
    m = AppModel(demo, ENGINEER)
    a = m.asset("gaia_demo.erp.cust")
    assert a["columns"] and "rules" in a and "lineage" in a
    assert m.quality()["results"]
    admin = AppModel(demo, Actor(name=demo.admin_principal()))
    assert admin.is_admin()
    with pytest.raises(PermissionError):
        m.add_role("new@x.example", "owner")
    admin.add_role("new@x.example", "owner", "gaia_demo.crm.*", "new CRM owner")
    assert any(r["principal"] == "new@x.example" for r in admin.settings()["roles"])
    admin.remove_role("new@x.example", "owner", "gaia_demo.crm.*", "left the team")
    assert not any(r["principal"] == "new@x.example" for r in admin.settings()["roles"])


def test_databricks_hook_triggers_publish_job_once(demo, monkeypatch) -> None:
    demo.cfg.adapter = "databricks"
    hook = on_approved_hook(demo)
    assert isinstance(hook, PublishTrigger) and hook.aside
    monkeypatch.setattr(snapshot, "aside", lambda run, name: run())  # beside the page (D-228); here in turn
    hook("column_meaning", {})
    hook("column_meaning", {})  # debounced
    assert demo.runtime.triggered == [("gaia-core-publish", None)]


def test_a_publish_run_waiting_to_start_is_enough(demo) -> None:
    """Sixty approvals in a few minutes started some twenty runs, one after another, each on its own compute.
    A run that hasn't started publishes them all; one that has started may have read too early."""
    demo.cfg.adapter = "databricks"
    hook = PublishTrigger(demo, min_interval_s=0)
    waiting: list[bool] = [False]
    demo.runtime.job_waiting = lambda job: waiting[0]
    hook("column_meaning", {})  # nothing waiting: starts one
    waiting[0] = True
    hook("column_meaning", {})
    hook.withdraw("column_meaning", {})
    assert demo.runtime.triggered == [("gaia-core-publish", None)]
    waiting[0] = False  # that run has started: the next approval needs its own
    hook("column_meaning", {})
    hook.withdraw("column_meaning", {})
    assert len(demo.runtime.triggered) == 3

    def broken(job: str) -> bool:
        raise RuntimeError("jobs API unreachable")

    demo.runtime.job_waiting = broken  # can't tell: starts one, as before
    hook("column_meaning", {})
    assert len(demo.runtime.triggered) == 4


def test_two_approvals_at_once_start_one_publish_run(demo) -> None:
    demo.cfg.adapter = "databricks"
    hook = PublishTrigger(demo, min_interval_s=0)
    demo.runtime.job_waiting = lambda job: bool(demo.runtime.triggered)
    started = demo.runtime.trigger_job

    def slow(job: str, *a, **kw):
        time.sleep(0.2)
        return started(job, *a, **kw)

    demo.runtime.trigger_job = slow
    at_once = [threading.Thread(target=hook.withdraw, args=("column_meaning", {})) for _ in range(3)]
    for t in at_once:
        t.start()
    for t in at_once:
        t.join()
    assert demo.runtime.triggered == [("gaia-core-publish", None)]


def test_the_app_says_how_soon_the_publish_job_runs_as_the_bundle_set_it(demo, monkeypatch) -> None:
    m = AppModel(demo, Actor(name="data-engineers@crunchyfit.example"))
    monkeypatch.delenv("GAIA_SWEEP_MINUTES", raising=False)
    assert m.publish_wait() == "within 15 minutes"
    for minutes, words in (("30", "within 30 minutes"), ("60", "within an hour"), ("90", "within 2 hours")):
        monkeypatch.setenv("GAIA_SWEEP_MINUTES", minutes)
        assert m.publish_wait() == words
    monkeypatch.setenv("GAIA_SWEEP_MINUTES", "soon")
    assert m.publish_wait() == "within 15 minutes"


def test_identity_from_apps_headers() -> None:
    a = databricks_actor(
        {"x-forwarded-email": "ana@x.example", "x-forwarded-access-token": "tok"}, lambda tok: ["stewards"]
    )
    assert a.name == "ana@x.example" and a.groups == ["stewards"]
    with pytest.raises(PermissionError):
        databricks_actor({})


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.mark.spark
def test_every_screen_renders(demo, tmp_path, monkeypatch, cfg) -> None:
    """Streamlit AppTest: each screen runs top to bottom with no exception, on a state file the jobs filled."""
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    data = demo.engine.data_dir
    g = build_local(cfg, data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    job_draft(g, assets=["gaia_demo.erp.cust"])
    _approve_rules(g)
    job_run(g, assets=["gaia_demo.erp.cust"])
    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    item = g.store.select("gaia_column_meanings", {"is_current": True}, limit=1)[0]
    assert "Mapping workbench" not in AppModel(g, ENGINEER).screens()
    job_setup(g, "mapping")
    job_setup(g, "semantics")
    job_setup(g, "pipelines")
    job_setup(g, "governance")
    visible = AppModel(g, ENGINEER).screens()
    assert visible == [s for s in screens.SCREEN_FNS if s not in ("Settings", "Audit")]
    for name in [*visible, "Settings", "Audit"]:
        at = AppTest.from_function(_screen, args=(name,), default_timeout=180)
        at.session_state["item"] = ("column_meaning", item["meaning_id"])
        at.run()
        assert not at.exception, (name, at.exception)
        assert not at.error, (name, [e.value for e in at.error])
    home = AppTest.from_function(_screen, args=("Home",), default_timeout=180).run()
    panel = " ".join(str(e.proto) for e in home.get("html"))
    top = " ".join(x.value for x in home.markdown)
    assert any(x in top for x in ("need you", "needs you", "all caught up"))
    assert "Data health" in panel and "Decisions" in panel
    item_page = AppTest.from_function(_screen, args=("Review item",), default_timeout=180)
    item_page.session_state["item"] = ("column_meaning", item["meaning_id"])
    item_page.run()  # as a business owner: this one waits for an engineer, so there is nothing to press
    assert "Approve" not in [b.label for b in item_page.button]
    assert "An engineer decides it" in " ".join(x.value for x in item_page.markdown)
    item_page.session_state["act_as"] = "data-engineers@crunchyfit.example"
    item_page.run()
    approve = next(b for b in item_page.button if b.label == "Approve")
    approve.click().run()
    assert not item_page.exception
    screens._gaia.clear()


def test_jobs_start_from_the_app_and_are_audited(demo) -> None:
    m = AppModel(demo, ENGINEER)
    assert {j.job for j in m.runnable_jobs()} >= {"gaia-core-discover", "gaia-dq-draft"}
    assert "gaia-map-propose" not in {j.job for j in m.runnable_jobs()}  # mapping not installed
    assert m.start_job("gaia-dq-draft")
    assert ("gaia-dq-draft", None) in demo.runtime.triggered
    audit = demo.store.select("gaia_audit_log", {"entity_type": "job", "entity_id": "gaia-dq-draft"})
    assert audit and audit[0]["actor"] == ENGINEER.name
    with pytest.raises(ValueError):
        m.start_job("gaia-map-propose")
    with pytest.raises(PermissionError):
        AppModel(demo, OWNER).start_job("gaia-dq-draft")


def test_mapping_project_from_the_app_form(demo) -> None:
    from gaia.ui.model import target_yaml_from_rows

    job_setup(demo, "mapping")
    m = AppModel(demo, ENGINEER)
    assert "gaia_demo.erp.cust" in m.mapping_sources()
    text = target_yaml_from_rows(
        "customer",
        "One row per customer",
        [
            {"name": "customer_id", "type": "string", "required": True, "business_key": True},
            {"name": "email", "type": "string", "description": "Contact email"},
            {"name": "", "type": "string"},
        ],
    )
    with pytest.raises(ValueError):
        target_yaml_from_rows("customer", "", [{"name": ""}])
    p = m.create_mapping_project("Customer 360", text, ["gaia_demo.erp.cust", "gaia_demo.crm.mbr_addr"])
    assert p["name"] == "Customer 360"
    assert any(x["project_id"] == p["project_id"] for x in m.mapping_projects())
    with pytest.raises(PermissionError):
        AppModel(demo, OWNER).create_mapping_project("x", text, ["gaia_demo.erp.cust"])


def test_settings_saved_in_the_app_override_the_file(demo) -> None:
    from gaia.services import settings as svc

    admin = AppModel(demo, Actor(name=demo.admin_principal()))
    with pytest.raises(PermissionError):
        AppModel(demo, ENGINEER).save_settings("review", {"owner_threshold": 0.6})
    with pytest.raises(ValueError):
        admin.save_settings("state", {"catalog": "x"})  # not editable in the app
    with pytest.raises(ValueError):
        admin.save_settings("review", {"owner_threshold": "lots"})  # invalid value
    admin.save_settings("scope", {"include": ["gaia_demo.erp.*"]})
    admin.save_settings("review", {"owner_threshold": 0.6})
    assert demo.cfg.scope.include == ["gaia_demo.erp.*"] and demo.cfg.review.owner_threshold == 0.6
    # a job started later builds its config from the file plus the saved settings
    fresh = svc.effective(
        demo.cfg.model_copy(update={"scope": demo.cfg.scope.model_copy(update={"include": ["*"]})}),
        demo.store,
    )
    assert fresh.scope.include == ["gaia_demo.erp.*"]
    audit = demo.store.select("gaia_audit_log", {"entity_type": "settings"})
    assert {a["entity_id"] for a in audit} == {"scope", "review"}
    admin.reset_settings("scope")
    assert "scope" not in svc.saved(demo.store) and "review" in svc.saved(demo.store)
    svc.save(
        demo.store, demo.cfg, "quality", {"anomaly_z": 5.0, "notify_webhook": "{{secrets/gaia/hook}}"}, "a"
    )
    svc.reset(demo.store, "quality", "a", ["notify_webhook"])
    assert svc.saved(demo.store)["quality"] == {"anomaly_z": 5.0}


def test_guided_steps_follow_the_work(demo) -> None:
    """D-062: each module's steps show what's done, and confident items are approved from the list."""
    m = AppModel(demo, ENGINEER)
    titles = [s.title for s in m.steps("core")]
    assert titles[:3] == ["Choose tables", "Find and describe", "Review meanings"]
    job_discover(demo)
    job_profile(demo)
    job_infer(demo)
    steps = {s.key: s for s in m.steps("core")}
    assert steps["scope"].done and steps["find"].done and not steps["review"].done
    waiting = m.waiting(["column_meaning"])
    assert waiting and waiting[0]["business_name"]  # full proposal fields, not just the queue summary
    thr = demo.cfg.review.bulk_approve_min_confidence
    confident = sum(1 for r in waiting if float(r["confidence"] or 0) >= thr)
    res = m.approve_confident("column_meaning")
    assert len(res.approved) == confident
    assert m.item_counts("column_meaning")["waiting"] == len(waiting) - confident


def test_navigation_groups_follow_the_engagement_order() -> None:
    """D-175: every screen once, in three groups, Build in engagement order (D-096), Review item off the menu."""
    from gaia.ui.screens import NAV, OFF_MENU, SCREEN_FNS

    assert list(NAV) == ["", "Build", "Manage"]
    names = [n for pages in NAV.values() for n, _ in pages]
    assert sorted(names) == sorted(SCREEN_FNS) and len(names) == len(set(names))
    assert [n for n, _ in NAV["Build"]] == [
        "Column meanings", "Mapping workbench", "Match records", "Quality", "Pipelines", "KPI library",
        "Governance",
    ]  # fmt: skip
    assert {"Review item", "Glossary"} == OFF_MENU


def _main() -> None:
    from gaia.ui.screens import main

    main()


def _app_env(cfg, data, state, monkeypatch) -> None:
    from gaia.ui import screens

    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()


def test_finish_setup_in_the_app(demo, tmp_path, monkeypatch, cfg) -> None:
    """No setup yet: an admin from gaia.yaml finishes it with a button; others are told to ask (D-155)."""
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    _app_env(cfg, demo.engine.data_dir, tmp_path / "fresh.db", monkeypatch)
    admin = cfg.roles[0].principal
    at = AppTest.from_function(_main, default_timeout=180)
    at.session_state["act_as"] = admin
    at.run()
    assert not at.exception, at.exception
    assert not at.code  # no command line
    button = next(b for b in at.button if b.label == "Finish setup")
    button.click().run()
    assert not at.exception, at.exception
    assert screens._gaia().runtime.triggered[-1][0] == "gaia-core-setup"
    assert any("Setup is running" in i.value for i in at.info)
    assert not [b for b in at.button if b.key == "finish_setup"]  # nothing to press while it runs
    # a reload, or someone else, sees the same run; when it fails they see why and can try again
    runtime = screens._gaia().runtime
    runtime.runs["gaia-core-setup"] = {"run_id": "7", "state": "running", "started_at": datetime.now(UTC)}
    again = AppTest.from_function(_main, default_timeout=180)
    again.session_state["act_as"] = admin
    again.run()
    assert any("Setup is running" in i.value for i in again.info) and not again.button
    runtime.runs["gaia-core-setup"] = {"run_id": "7", "state": "failed", "detail": "no compute"}
    again.run()
    assert any("no compute" in x.value for x in again.error)
    assert [b.label for b in again.button if b.key == "finish_setup"] == ["Try again"]
    other = AppTest.from_function(_main, default_timeout=180)
    other.session_state["act_as"] = "(other)"
    other.run()
    assert not other.exception, other.exception
    assert any("Ask your Gaia admin" in i.value for i in other.info)
    assert not [b for b in other.button if b.label == "Finish setup"] and not other.code
    screens._gaia.clear()


def test_home_tells_admins_about_a_pending_update(demo, tmp_path, monkeypatch, cfg) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo.engine.data_dir, state)
    job_setup(g, "core")
    g.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'core'")
    _app_env(cfg, demo.engine.data_dir, state, monkeypatch)
    at = AppTest.from_function(_screen, args=("Home",), default_timeout=180)
    at.session_state["act_as"] = cfg.roles[0].principal
    at.run()
    assert not at.exception, at.exception
    assert any("Settings → Updates" in i.value for i in at.info)
    screens._gaia.clear()


def test_a_stopped_warehouse_is_not_a_first_setup(demo, monkeypatch) -> None:
    """Live, the app offered "Finish setup" on a workspace full of decisions (D-228)."""
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    monkeypatch.setattr(screens, "_gaia", lambda: demo)
    monkeypatch.setattr(screens, "_actor", lambda g: admin.actor)
    store = demo.store
    admin = AppModel(demo, Actor(name=demo.admin_principal()))
    assert admin.setup_done() and not admin.no_answer

    def refuse(*_: object, **__: object) -> None:
        raise RuntimeError("The request could not be processed by the warehouse.")

    with monkeypatch.context() as mp:
        mp.setattr(store, "table_exists", refuse)
        assert not admin.setup_done() and "could not be processed by the warehouse" in admin.no_answer
        with pytest.raises(ValueError, match="doesn't answer"):
            admin.finish_setup()
        at = AppTest.from_function(_main, default_timeout=60)
        at.run()
        assert not at.exception, at.exception
        page = " ".join(x.value for x in at.markdown)
        assert "reach its data right now" in page and "Finish setting up" not in page
        assert [b.key for b in at.button] == ["entry_retry"]
    assert admin.setup_done() and not admin.no_answer


def test_settings_an_app_could_not_read_when_it_started_are_read_later(demo) -> None:
    """The app starts while the warehouse is stopped: what admins saved must count once it answers (D-228)."""
    from gaia.services import settings as svc

    admin = AppModel(demo, Actor(name=demo.admin_principal()))
    file_cfg = demo.cfg.model_copy(deep=True)
    hours = file_cfg.quality.default_freshness_hours + 7
    admin.save_settings("quality", {"default_freshness_hours": hours}, "slower loads")
    real, unread = demo.store, []

    class Down:
        def __getattr__(self, name: str) -> object:
            raise RuntimeError("The request could not be processed by the warehouse.")

    demo.cfg = svc.effective(file_cfg, Down(), unread)
    assert unread and demo.cfg.quality.default_freshness_hours != hours
    demo.store = real
    demo.extras.update({"file_cfg": file_cfg, "settings_unread": unread})
    demo.extras.pop("installed_at", None)
    assert admin.setup_done()
    assert demo.cfg.quality.default_freshness_hours == hours and not demo.extras["settings_unread"]


def test_a_table_gone_between_two_reads_is_a_reset(demo, monkeypatch) -> None:
    admin = AppModel(demo, Actor(name=demo.admin_principal()))

    def gone(*_: object, **__: object) -> None:
        raise RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] The table or view `gaia_install` cannot be found.")

    monkeypatch.setattr(demo.store, "select", gone)
    assert not admin.setup_done() and not admin.no_answer
