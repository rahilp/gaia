"""Admin settings (D-071): versioned overrides, one merged config, history and revert, scope grants,
secret references, module install and removal, and the admin-only gate."""

from __future__ import annotations

import json

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef
from gaia.domain.config import with_overrides
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_setup
from gaia.services import settings as svc
from gaia.ui.model import AppModel

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])


@pytest.fixture()
def g(gaia_local):
    job_setup(gaia_local, "core")
    job_discover(gaia_local)
    return gaia_local


@pytest.fixture()
def admin(g):
    return AppModel(g, Actor(name=g.admin_principal()))


def test_overrides_merge_over_the_file(g, admin) -> None:
    file_owner = g.cfg.review.owner_threshold
    admin.save_settings("review", {"high_confidence": 0.93}, note="tighter")
    assert g.cfg.review.high_confidence == 0.93
    assert g.cfg.review.owner_threshold == file_owner  # untouched fields keep the file's value
    assert with_overrides(g.cfg, {"review": {"owner_threshold": 0.4}}).review.owner_threshold == 0.4
    assert with_overrides(g.cfg, {"state": {"catalog": "x"}}).state.catalog == g.cfg.state.catalog


def test_invalid_values_are_rejected_in_plain_english(admin) -> None:
    with pytest.raises(svc.SettingsError) as e:
        admin.save_settings("publish", {"mode": "sometimes"})
    assert "mode" in e.value.fields and "Mode must be one of" in e.value.fields["mode"]
    with pytest.raises(svc.SettingsError) as e:
        admin.save_settings("quality", {"anomaly_z": "high"})
    assert e.value.fields["anomaly_z"].startswith("Anomaly z must be")
    with pytest.raises(svc.SettingsError):
        admin.save_settings("state", {"catalog": "elsewhere"})  # deploy-time only
    assert svc.history(admin.g.store) == []  # nothing was saved


def test_jobs_pick_up_an_override_without_a_redeploy(g, cfg, tmp_path) -> None:
    state = tmp_path / "state.db"
    first = build_local(cfg, g.engine.data_dir, state)
    job_setup(first, "core")
    AppModel(first, Actor(name=first.admin_principal())).save_settings("llm", {"max_tokens_per_run": 123456})
    rebuilt = build_local(cfg, g.engine.data_dir, state)  # what the next job run does
    assert rebuilt.cfg.llm.max_tokens_per_run == 123456
    assert cfg.llm.max_tokens_per_run != 123456  # gaia.yaml is unchanged


def test_history_diff_and_revert(g, admin) -> None:
    admin.save_settings("review", {"owner_threshold": 0.6}, note="first")
    admin.save_settings("review", {"owner_threshold": 0.7}, note="second")
    hist = admin.settings_history("review")
    assert [h["version"] for h in hist] == [2, 1]
    assert hist[0]["changes"] == [{"field": "owner_threshold", "before": 0.6, "after": 0.7}]
    assert hist[0]["updated_by"] == admin.actor.name and hist[0]["note"] == "second"
    admin.revert_settings("review", 1)
    assert g.cfg.review.owner_threshold == 0.6
    assert admin.settings_history("review")[0]["version"] == 3  # revert is a new version
    admin.reset_settings("review")
    assert g.cfg.review.owner_threshold == admin.base_cfg.review.owner_threshold
    actions = {a["action"] for a in g.store.select("gaia_audit_log", {"entity_type": "settings"})}
    assert {"update", "revert", "reset"} <= actions


def test_non_admins_cannot_see_or_change_settings(g) -> None:
    eng = AppModel(g, ENGINEER)
    assert "Settings" not in eng.screens()
    for call in (
        eng.settings,
        lambda: eng.save_settings("review", {"owner_threshold": 0.6}),
        lambda: eng.settings_history(),
        lambda: eng.revert_settings("review", 1),
        lambda: eng.grant_script(),
        lambda: eng.module_action("quality", "install"),
        lambda: eng.scope_preview(["*"], []),
    ):
        with pytest.raises(PermissionError):
            call()


def test_no_secret_value_is_ever_stored(g, admin, monkeypatch) -> None:
    with pytest.raises(svc.SettingsError) as e:
        admin.save_settings("databricks", {"notify_webhook": "https://hooks.slack.com/services/T0/B0/xyz"})
    assert "secret reference" in e.value.fields["notify_webhook"]
    admin.save_settings("databricks", {"notify_webhook": "{{secrets/gaia/teams_webhook}}"})
    admin.save_settings("quality", {"notify_webhook": "{{secrets/gaia/incidents}}"})
    stored = json.dumps(g.store.select(svc.TABLE), default=str)
    assert "https://" not in stored and "hooks." not in stored
    monkeypatch.setenv("GAIA_SECRET_GAIA_TEAMS_WEBHOOK", "https://hooks.example/real")
    assert svc.resolve_secret(g.runtime, g.cfg.databricks.notify_webhook) == "https://hooks.example/real"


def test_scope_preview_grants_and_waiting(g, admin, monkeypatch) -> None:
    before = list(g.cfg.scope.include)
    p = admin.scope_preview([*before, "newcat.sales.*"], ["gaia_demo.crm.*"])
    assert p["needs_grants"] == ["newcat.sales"] and p["new_patterns"] == ["newcat.sales.*"]
    assert p["dropped"] and all(a.startswith("gaia_demo.crm.") for a in p["dropped"])
    script = admin.grant_script(p["new_patterns"], exclude=["gaia_demo.crm.*"])
    assert "`newcat`.`sales`" in script and "gaia_demo" not in script
    # what is left out counts before it is saved: that schema isn't opened whole
    part = admin.grant_script(p["new_patterns"], exclude=["newcat.sales.pay*"])
    assert "ON SCHEMA `newcat`.`sales`" not in part and "pay" in part
    assert admin.grant_reach(p["new_patterns"], ["newcat.sales.pay*"])["partly"] == ["newcat.sales"]
    admin.save_scope([*before, "newcat.sales.*"], ["gaia_demo.crm.*"], note="add sales")
    assert admin.settings()["waiting_grants"] == ["newcat.sales"]
    assert admin.check_scope_grants() == ["newcat.sales"]  # still nothing discovered there
    g.store.insert("gaia_assets", [{"asset_id": "newcat.sales.orders", "in_scope": True}])
    assert admin.check_scope_grants() == ["newcat.sales"]  # the job reads it now, the app still can't (D-226)
    listed = g.collector.list_assets
    monkeypatch.setattr(
        g.collector, "list_assets", lambda s: [*listed(s), AssetRef.parse("newcat.sales.orders")]
    )
    g.extras.pop("closed_schemas", None)
    assert admin.settings()["waiting_grants"] == []  # read now, so nobody has to press Try again
    assert admin.check_scope_grants() == []
    assert "GRANT" in admin.grant_script()


def test_scope_catalog_lists_tables_for_the_picker(g, admin) -> None:
    out = admin.scope_catalog()
    assert out["readable"]
    demo = out["tree"]["gaia_demo"]
    assert {"crm", "erp", "pos"} <= set(demo) and demo["crm"] == sorted(demo["crm"])
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).scope_catalog()


def test_modules_install_and_remove_with_confirmation(g, admin) -> None:
    assert admin.module_action("quality", "install")
    assert g.runtime.triggered[-1] == ("gaia-quality-setup", None)
    with pytest.raises(ValueError, match='type "mapping"'):
        admin.module_action("mapping", "uninstall", confirm="yes")
    with pytest.raises(ValueError, match='type "purge mapping"'):
        admin.module_action("mapping", "uninstall", purge=True, confirm="mapping")
    with pytest.raises(ValueError, match="Say why"):
        admin.module_action("mapping", "uninstall", purge=True, confirm="purge mapping")
    admin.module_action("mapping", "uninstall", purge=True, confirm="purge mapping", reason="test cleanup")
    assert g.runtime.triggered[-1] == (
        "gaia-mapping-teardown",
        {"purge": "true", "reason": "test cleanup", "requested_by": admin.actor.name},
    )
    with pytest.raises(ValueError):
        admin.module_action("core", "uninstall", confirm="core")
    actions = {a["action"] for a in g.store.select("gaia_audit_log", {"entity_type": "module"})}
    assert {"install", "uninstall purge"} <= actions


def test_test_connection_and_finish_setup(g, admin, cfg, tmp_path) -> None:
    res = admin.test_endpoints("any-chat", "any-embed")
    assert all(v.startswith("ok") for v in res.values())
    fresh = build_local(cfg, g.engine.data_dir, tmp_path / "empty.db")
    assert not AppModel(fresh, Actor(name="someone@x.example")).setup_done()
    assert admin.setup_done()


class _Named:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _FakeWorkspace:
    """Just enough of the SDK for Settings' dropdowns."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.serving_endpoints = self
        self.secrets = self

    def list(self):
        if self.fail:
            raise PermissionError("no access")
        return [
            _Named(name="databricks-claude-sonnet", task="llm/v1/chat"),
            _Named(name="databricks-gte-large-en", task="llm/v1/embeddings"),
            _Named(name="my-custom-model", task=None),
        ]

    def list_scopes(self):
        return [_Named(name="gaia")]

    def list_secrets(self, scope):
        return [_Named(key="teams_webhook")] if scope == "gaia" else []


def test_settings_dropdowns_list_names_from_the_system(g, admin) -> None:
    schemas = admin.options("schemas")
    assert "gaia_demo.crm" in schemas  # from discovered tables when there's no workspace
    assert any(t.startswith("gaia_demo.crm.") for t in admin.options("tables"))
    assert admin.options("chat_endpoints") == []  # nothing to list locally: the field becomes a text box
    g.extras["workspace"] = _FakeWorkspace()
    assert admin.options("chat_endpoints") == ["databricks-claude-sonnet", "my-custom-model"]
    assert admin.options("embed_endpoints") == ["databricks-gte-large-en", "my-custom-model"]
    assert admin.options("secret_keys", "gaia") == ["teams_webhook"]
    g.extras["workspace"] = _FakeWorkspace(fail=True)
    assert admin.options("chat_endpoints") == []  # no permission: fall back quietly
    with pytest.raises(ValueError):
        admin.options("passwords")
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).options("schemas")


def test_pipelines_install_needs_mapping(g, admin) -> None:
    with pytest.raises(ValueError, match="install Mapping first"):
        admin.module_action("pipelines", "install")


# -- In the app (AppTest, D-155) -----------------------------------------------------------------------------


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.fixture()
def app_env(cfg, demo_data, tmp_path, monkeypatch):
    import conftest
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo_data, state)
    job_setup(g, "core")
    job_setup(g, "quality")
    monkeypatch.setenv("GAIA_CONFIG", str(conftest.DEMO_CONFIG))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    yield g
    screens._gaia.clear()


def _settings_app(g, section="tables"):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=("Settings",), default_timeout=300)
    at.session_state["act_as"] = g.admin_principal()
    at.session_state["set_page"] = section
    at.run()
    assert not at.exception, at.exception
    return at


def _live():
    from gaia.ui import screens

    return screens._gaia()


def _save(at, slug, note="a test"):
    """Fill in the note that a change asks for, then press the section's one Save."""
    at.text_input(key=f"note_{slug}").input(note)
    at.button(key=f"save_{slug}").click().run()
    assert not at.exception, (slug, at.exception)


def test_every_settings_section_draws(app_env) -> None:
    from gaia.ui.settings_page import PAGES

    at = _settings_app(app_env)
    for slug in PAGES:
        at.session_state["set_page"] = slug
        at.run()
        assert not at.exception, (slug, at.exception)
        assert not at.error, (slug, [e.value for e in at.error])


@pytest.mark.parametrize(
    ("slug", "change", "section", "field", "want"),
    [
        ("alerts", lambda at: at.text_input(key="nt_url").input("https://gaia.example"), "databricks", "app_url", "https://gaia.example"),
        ("ai", lambda at: at.number_input(key="llm_month").set_value(3_000_000), "llm", "max_tokens_per_month", 3_000_000),
        ("privacy", lambda at: at.toggle(key="pv_send").set_value(False), "privacy", "send_samples", False),
        ("audit", lambda at: at.number_input(key="au_hist").set_value(3000), "audit", "history_retention_days", 3000),
        ("audit", lambda at: at.selectbox(key="lg_level").set_value("WARNING"), "logs", "level", "WARNING"),
        ("modules", lambda at: at.number_input(key="ql_z").set_value(5.0), "quality", "anomaly_z", 5.0),
    ],
)  # fmt: skip
def test_a_settings_section_saves(app_env, slug, change, section, field, want) -> None:
    at = _settings_app(app_env, slug)
    change(at)
    at.run()
    _save(at, slug)
    assert not at.error, [e.value for e in at.error]
    assert svc.saved(app_env.store)[section][field] == want
    assert getattr(getattr(_live().cfg, section), field) == want


def test_save_settings_all_is_all_or_nothing(g, admin) -> None:
    with pytest.raises(svc.SettingsError):
        admin.save_settings_all({"review": {"owner_threshold": 0.6}, "publish": {"mode": "sometimes"}}, "x")
    assert svc.history(g.store) == []
    admin.save_settings_all({"review": {"owner_threshold": 0.6}, "llm": {"max_tokens_per_run": 5000}}, "x")
    assert g.cfg.review.owner_threshold == 0.6 and g.cfg.llm.max_tokens_per_run == 5000
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).save_settings_all({"review": {"owner_threshold": 0.5}}, "x")


def test_updates_tab_applies_core_then_modules(app_env) -> None:
    app_env.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'core'")
    at = _settings_app(app_env, "updates")
    assert any("make upgrade" in t.value for t in at.markdown)
    at.button(key="apply_core").click().run()
    assert not at.exception, at.exception
    assert _live().runtime.triggered[-1] == ("gaia-core-setup", None)
    assert app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "upgrade"})


def test_secret_value_set_in_the_app_is_never_kept(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "alerts")
    calls = _spy(monkeypatch, "put_secret")
    at.text_input(key="nt_review_newval").input("https://hooks.example/SENTINEL_HOOK_42")
    at.run()
    at.button(key="save_alerts").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert calls[-1][:2] == ("gaia", "teams_webhook")
    assert at.text_input(key="nt_review_newval").value == ""  # the box clears
    assert _live().cfg.databricks.notify_webhook == "{{secrets/gaia/teams_webhook}}"
    dump = json.dumps([app_env.store.select(t) for t in ("gaia_audit_log", "gaia_settings")], default=str)
    assert "SENTINEL_HOOK_42" not in dump


def test_grants_tab_has_the_revoke_toggle(app_env) -> None:
    at = _settings_app(app_env, "grants")
    toggle = next(t for t in at.toggle if t.key == "grants_inspect")
    toggle.set_value(True).run()
    assert not at.exception, at.exception
    assert any(AppModel.INSPECT_WARNING in w.value for w in at.warning)  # no runner locally: no REVOKEs
    assert not [b for b in at.get("link_button")]  # no workspace host locally


def test_schedules_tab_saves_and_starts_the_apply_job(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "schedules")
    calls = _spy(monkeypatch, "trigger_job")
    at.toggle(key="sch_on_gaia-core-discover").set_value(False).run()
    at.text_input(key="note_schedules").input("quiet week")
    at.button(key="save_schedules").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert calls[-1][0] == "gaia-core-schedules"
    assert svc.saved(app_env.store)["schedules"]["gaia-core-discover"]["paused"] is True


def test_schedules_tab_sets_who_can_ask_the_genie_space_and_turns_it_off(app_env) -> None:
    at = _settings_app(app_env, "schedules")
    assert _live().cfg.genie.enabled and _live().cfg.genie.check
    at.text_input(key="sch_genie_share").set_value("analysts, finance").run()
    at.toggle(key="sch_genie_check").set_value(False).run()
    at.button(key="save_schedules").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert svc.saved(app_env.store)["genie"] == {"check": False, "share_with": ["analysts", "finance"]}
    at = _settings_app(app_env, "schedules")
    assert at.selectbox(key="sch_genie_schemas").value == "auto"  # per schema only when one is too small
    at.selectbox(key="sch_genie_schemas").set_value("never").run()
    at.button(key="save_schedules").click().run()
    assert not at.error, [e.value for e in at.error]
    assert _live().cfg.genie.per_schema == "never"
    at = _settings_app(app_env, "schedules")
    at.toggle(key="sch_genie").set_value(False).run()
    at.button(key="save_schedules").click().run()
    assert not at.error, [e.value for e in at.error]
    assert not _live().cfg.genie.enabled and _live().cfg.genie.share_with == ["analysts", "finance"]


def test_schedules_tab_turns_autopilot_off(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "schedules")
    calls = _spy(monkeypatch, "trigger_job")
    assert _live().cfg.autopilot.enabled
    at.toggle(key="sch_auto").set_value(False).run()
    at.button(key="save_schedules").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert svc.saved(app_env.store)["autopilot"] == {"enabled": False}
    assert not _live().cfg.autopilot.enabled
    assert calls == []  # no schedule changed, so nothing is applied


def _spy(monkeypatch, method: str) -> list[tuple]:
    """Every call to a runtime method. Saving reloads the app, so a new runtime replaces the old one."""
    seen: list[tuple] = []
    cls = type(_live().runtime)
    real = getattr(cls, method)

    def call(self, *args, **kw):
        seen.append(args)
        return real(self, *args, **kw)

    monkeypatch.setattr(cls, method, call)
    return seen


def _no_job(monkeypatch) -> None:
    """The app can't start any job (not deployed, or no CAN_MANAGE_RUN): trigger_job returns None."""
    monkeypatch.setattr(type(_live().runtime), "trigger_job", lambda self, job, params=None: None)


def _texts(at) -> dict[str, list[str]]:
    return {
        "error": [e.value for e in at.error],
        "warning": [w.value for w in at.warning],
        "success": [s.value for s in at.success],
    }


def test_install_refusal_shows_only_the_real_reason(app_env) -> None:
    at = _settings_app(app_env, "modules")
    at.toggle(key="mod_pipelines").set_value(True).run()
    at.button(key="save_modules").click().run()
    assert not at.exception, at.exception
    t = _texts(at)
    assert any("install Mapping first" in e for e in t["error"])
    assert not [w for w in t["warning"] if "make upgrade" in w] and "Done." not in t["success"]
    assert not app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "install"})


def test_install_starts_the_module_setup_job(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "modules")
    calls = _spy(monkeypatch, "trigger_job")
    at.toggle(key="mod_semantics").set_value(True).run()
    at.button(key="save_modules").click().run()
    assert not at.exception, at.exception
    t = _texts(at)
    assert not t["error"], t
    assert calls[-1][0] == "gaia-semantics-setup"
    row = app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "install"})[-1]
    assert json.loads(row["after_json"])["run_id"]


def test_install_with_the_job_missing_says_so_and_writes_no_row(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "modules")
    _no_job(monkeypatch)
    at.toggle(key="mod_semantics").set_value(True).run()
    at.button(key="save_modules").click().run()
    assert not at.exception, at.exception
    t = _texts(at)
    assert t["error"] and "Done." not in t["success"]
    assert not app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "install"})


def test_module_apply_update_button(app_env) -> None:
    app_env.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'quality'")
    at = _settings_app(app_env, "modules")
    at.button(key="upd_quality").click().run()
    assert not at.exception, at.exception
    assert _live().runtime.triggered[-1] == ("gaia-quality-setup", None)
    row = app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "upgrade"})[-1]
    assert row["entity_id"] == "quality" and json.loads(row["after_json"])["run_id"]


def test_updates_tab_applies_pending_modules(app_env) -> None:
    app_env.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'quality'")
    at = _settings_app(app_env, "updates")
    assert not [b for b in at.button if b.key == "apply_core"]
    at.button(key="apply_mods").click().run()
    assert not at.exception, at.exception
    assert _live().runtime.triggered[-1] == ("gaia-quality-setup", None)
    assert app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "upgrade"})


def test_run_setup_again_forces_a_setup_run(app_env) -> None:
    at = _settings_app(app_env, "updates")
    core = [t.value for t in at.markdown if "Last Core setup run" in t.value]
    at.selectbox(key="repair_mod").set_value("quality")
    at.button(key="repair_go").click().run()
    assert not at.exception, at.exception
    assert _live().runtime.triggered[-1] == ("gaia-quality-setup", None)
    row = app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "upgrade"})[-1]
    assert json.loads(row["after_json"])["forced"] is True
    assert [t.value for t in at.markdown if "Last Core setup run" in t.value] == core  # quality, not core


def test_apply_update_with_the_job_missing_is_not_done(app_env, monkeypatch) -> None:
    app_env.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'core'")
    at = _settings_app(app_env, "updates")
    _no_job(monkeypatch)
    at.button(key="apply_core").click().run()
    assert not at.exception, at.exception
    t = _texts(at)
    assert (
        any("the gaia-core-setup job is not deployed" in e for e in t["error"])
        and "Done." not in t["success"]
    ), t
    assert not app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "upgrade"})
    at.selectbox(key="repair_mod").set_value("quality")
    at.button(key="repair_go").click().run()
    assert "Done." not in _texts(at)["success"]
    assert not app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "upgrade"})


def test_updates_tab_names_the_audit_admin_and_the_last_setup_run(app_env) -> None:
    from gaia.domain.config import AuditConfig

    app_env.store.raw_query("UPDATE gaia_install SET migration_version = 8 WHERE module = 'core'")
    at = _settings_app(app_env, "updates")
    at.button(key="apply_core").click().run()
    at.run()
    assert any("Last Core setup run" in t.value for t in at.markdown)
    live = _live()
    live.cfg = live.cfg.model_copy(
        update={
            "audit": AuditConfig(
                **{
                    **live.cfg.audit.model_dump(),
                    "audit_schema": "main.gaia_audit",
                    "admin_group": "audit-admins",
                }
            )
        }
    )
    rows = {
        r["module"]: r for r in AppModel(live, Actor(name=app_env.admin_principal())).updates()["modules"]
    }
    assert rows["core"]["audit_admin"] is True  # 0009+ change the audit tables


def test_a_module_turns_off_only_after_its_name_is_typed(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "modules")
    calls = _spy(monkeypatch, "trigger_job")
    at.toggle(key="mod_quality").set_value(False).run()
    at.button(key="save_modules").click().run()
    assert any("Type the module's name" in e.value for e in at.error)
    assert not app_env.store.select("gaia_audit_log", {"entity_type": "module", "action": "uninstall"})
    at.text_input(key="conf_quality").input("quality").run()
    at.button(key="save_modules").click().run()
    assert not at.exception, at.exception
    assert calls[-1][0] == "gaia-quality-teardown"


@pytest.mark.parametrize(
    ("section", "values"),
    [
        ("publish", {"overwrite_existing_column_comments": True}),
        ("audit", {"history_retention_days": 3000}),
        ("pipelines", {"promotion_second_person": False}),
    ],
)
def test_settings_cards_fields_save(g, section, values) -> None:
    new = svc.save(g.store, g.cfg, section, values, "a", "test")
    assert all(getattr(getattr(new, section), k) == v for k, v in values.items())


def test_scope_picker_ticks_a_schema_and_saves_it(app_env) -> None:
    at = _settings_app(app_env)
    assert at.session_state["scope_sel"] == {"gaia_demo.crm.*", "gaia_demo.pos.*", "gaia_demo.erp.*"}
    assert at.session_state["scope_adv"] == ""
    at.checkbox(key="sc_sch_gaia_demo.crm").uncheck().run()
    assert not at.exception, at.exception
    assert "gaia_demo.crm.*" not in at.session_state["scope_inc"]
    one = next(c for c in at.checkbox if str(c.key).startswith("sc_one_gaia_demo.crm."))
    first = str(one.key).rsplit(".", 1)[1]
    one.check().run()
    assert f"gaia_demo.crm.{first}" in at.session_state["scope_inc"].split("\n")
    assert any("Tables dropping out" in str(mt.label) for mt in at.metric)
    at.button(key="scope_save").click().run()
    assert not at.exception, at.exception
    assert f"gaia_demo.crm.{first}" in _live().cfg.scope.include
    assert "gaia_demo.crm.*" not in _live().cfg.scope.include


def test_mapping_and_pipelines_can_be_turned_on_in_one_save(app_env, monkeypatch) -> None:
    at = _settings_app(app_env, "modules")
    calls = _spy(monkeypatch, "trigger_job")
    monkeypatch.setattr(type(_live().runtime), "run_status", lambda self, rid: {"state": "running"})
    at.toggle(key="mod_pipelines").set_value(True).run()
    at.toggle(key="mod_mapping").set_value(True).run()
    at.button(key="save_modules").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert [c[0] for c in calls] == ["gaia-mapping-setup"]
    assert at.toggle(key="mod_pipelines_busy").disabled
    assert any("Turns on when Mapping is ready" in x.value for x in at.markdown)


def test_users_and_roles_changes_a_person_in_a_window(app_env) -> None:
    """D-255: every person with their roles, and a window to change them."""
    at = _settings_app(app_env, "roles")
    group = ENGINEER.groups[0]
    assert group in " ".join(str(x.value) for x in at.markdown)
    at.button(key=f"person_{group}").click().run()
    assert not at.exception, at.exception
    assert at.checkbox(key=f"per_{group}_engineer").value is True
    at.checkbox(key=f"per_{group}_data_viewer").check().run()
    at.text_input(key=f"per_{group}_why").set_value("reads values too").run()
    at.button(key=f"per_{group}_save").click().run()
    assert not at.exception, at.exception
    held = {r["role"] for r in app_env.store.select("gaia_roles") if r["principal"] == group}
    assert held == {"engineer", "data_viewer"}


def test_an_area_starts_from_a_schema_without_an_owner(app_env, monkeypatch) -> None:
    """Nobody types a pattern for tables Gaia already knows have no owner: one button fills the form."""
    from gaia.ui.model import AppModel

    monkeypatch.setattr(AppModel, "assets", lambda self: ["main.fleet_ops.trucks"])
    at = _settings_app(app_env, "owners")
    start = next(b for b in at.button if str(b.key).startswith("own_start_"))
    schema = str(start.key).removeprefix("own_start_")
    start.click().run()
    assert not at.exception, at.exception
    tables = next(x for x in at.text_input if x.label == "Tables")
    assert tables.value == f"{schema}.*"
    next(x for x in at.text_input if x.label == "Owner").set_value("Dana Lee, VP Finance").run()
    at.button(key="own_save").click().run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]
    assert [f"{schema}.*"] in [d.tables for d in _live().cfg.ownership.domains]


def test_the_versions_to_go_back_to_leave_out_the_one_in_force(app_env) -> None:
    at = _settings_app(app_env, "privacy")
    at.toggle(key="pv_send").set_value(False).run()
    _save(at, "privacy")
    at.session_state["set_page"] = "history"
    at.run()
    assert not at.exception, at.exception
    pick = next(x for x in at.selectbox if x.label == "Version")
    assert "as Gaia was installed" in pick.options[0]
    assert not any("version 1" in o and o.startswith("Privacy") for o in pick.options)


def test_save_for_a_persons_roles_says_what_is_missing(app_env) -> None:
    at = _settings_app(app_env, "roles")
    group = ENGINEER.groups[0]
    before = app_env.store.select("gaia_roles")
    at.button(key=f"person_{group}").click().run()
    save = at.button(key=f"per_{group}_save")
    assert not save.disabled
    save.click().run()
    assert any("Nothing has changed yet" in w.value for w in at.warning)
    at = _settings_app(app_env, "roles")
    at.button(key="people_add").click().run()
    at.button(key="per_new_save").click().run()
    assert any("Pick a person or group first" in w.value for w in at.warning)
    assert app_env.store.select("gaia_roles") == before


def test_help_opens_at_the_page_someone_came_from(app_env) -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=("Help",), default_timeout=300)
    at.session_state["act_as"] = app_env.admin_principal()
    at.session_state["_came_from"] = "Governance"
    at.run()
    assert not at.exception, at.exception
    first = at.expander[0]
    assert first.label == "**Governance**: about the page you came from" and first.proto.expanded


def _main() -> None:
    from gaia.ui.screens import main

    main()


def test_the_user_menu_leads_an_admin_to_users_and_roles(app_env) -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_main, default_timeout=300)
    at.session_state["act_as"] = app_env.admin_principal()
    at.run()
    assert not at.exception, at.exception
    at.button(key="who_roles").click().run()
    assert not at.exception, at.exception
    assert at.session_state["set_page"] == "roles"
