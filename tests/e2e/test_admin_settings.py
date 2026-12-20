"""Admin settings (D-071): versioned overrides, one merged config, history and revert, scope grants,
secret references, module install and removal, and the admin-only gate."""

from __future__ import annotations

import json

import pytest

from gaia.domain import Actor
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


def test_scope_preview_grants_and_waiting(g, admin) -> None:
    before = list(g.cfg.scope.include)
    p = admin.scope_preview([*before, "newcat.sales.*"], ["gaia_demo.crm.*"])
    assert p["needs_grants"] == ["newcat.sales"] and p["new_patterns"] == ["newcat.sales.*"]
    assert p["dropped"] and all(a.startswith("gaia_demo.crm.") for a in p["dropped"])
    script = admin.grant_script(p["new_patterns"])
    assert "`newcat`.`sales`" in script and "gaia_demo" not in script
    admin.save_scope([*before, "newcat.sales.*"], ["gaia_demo.crm.*"], note="add sales")
    assert admin.settings()["waiting_grants"] == ["newcat.sales"]
    assert admin.check_scope_grants() == ["newcat.sales"]  # still nothing discovered there
    g.store.insert("gaia_assets", [{"asset_id": "newcat.sales.orders", "in_scope": True}])
    assert admin.check_scope_grants() == []
    assert "GRANT" in admin.grant_script()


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
