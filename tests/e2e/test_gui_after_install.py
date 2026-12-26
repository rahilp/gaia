"""Everything after install happens in the app (D-155): setup, updates, secrets, audit actions, schedules."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import zipfile
from datetime import timedelta

import pytest

from gaia.domain import Actor
from gaia.domain.config import RoleGrant
from gaia.factory import build_local
from gaia.jobs.core import job_audit_archive, job_audit_verify, job_setup
from gaia.services import access, items, roles
from gaia.services import settings as svc
from gaia.services.audit_chain import AuditVerifyFailed
from gaia.ui.model import READ_ONLY_MESSAGE, AppModel

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
AUDITOR = "aud@crunchyfit.example"


@pytest.fixture()
def g(gaia_local):
    job_setup(gaia_local, "core")
    return gaia_local


@pytest.fixture()
def admin(g):
    return AppModel(g, Actor(name=g.admin_principal()))


@pytest.fixture()
def auditor(g):
    roles.grant(g.store, AUDITOR, "auditor", "*", actor=g.admin_principal(), reason="year-end audit")
    return AppModel(g, Actor(name=AUDITOR))


def _audit(g, **where):
    return g.store.select("gaia_audit_log", where)


# -- Finish setup ------------------------------------------------------------------------------------------


def test_finish_setup_before_any_table_exists(gaia_local) -> None:
    g = gaia_local
    admin = AppModel(g, Actor(name=g.admin_principal()))  # an admin in gaia.yaml, no roles table yet
    assert not admin.setup_done() and admin.can_finish_setup()
    assert admin.finish_setup()
    assert g.runtime.triggered[-1][0] == "gaia-core-setup"
    assert g.runtime.lineage[-1]["requested_by"] == admin.actor.name
    eng = AppModel(g, ENGINEER)
    assert not eng.can_finish_setup()
    with pytest.raises(PermissionError):
        eng.finish_setup()
    job_setup(g, "core")
    with pytest.raises(ValueError, match="already set up"):
        admin.finish_setup()


def test_setup_is_not_started_twice(gaia_local) -> None:
    g = gaia_local
    admin = AppModel(g, Actor(name=g.admin_principal()))
    g.runtime.runs["gaia-core-setup"] = {"run_id": "7", "state": "running"}
    assert admin.setup_state()["state"] == "running" and admin.job_busy("gaia-core-setup")
    with pytest.raises(ValueError, match="already running"):
        admin.finish_setup()
    g.runtime.runs["gaia-core-setup"] = {"run_id": "7", "state": "failed", "detail": "no compute"}
    assert admin.setup_state()["state"] == "failed"
    assert admin.finish_setup()


def test_an_admin_of_some_tables_cannot_finish_setup(cfg, demo_data) -> None:
    # Before the roles table exists gaia.yaml is all there is to go by, and setup reaches every table.
    some = RoleGrant(principal="crm-admins@crunchyfit.example", role="admin", scope="gaia_demo.crm.*")
    g = build_local(cfg.model_copy(update={"roles": [*cfg.roles, some]}), demo_data)
    part = AppModel(g, Actor(name="pat@crunchyfit.example", groups=[some.principal]))
    assert not part.setup_done() and not part.can_finish_setup()
    with pytest.raises(PermissionError):
        part.finish_setup()
    assert not g.runtime.triggered
    assert AppModel(g, Actor(name=g.admin_principal())).can_finish_setup()


# -- Updates -----------------------------------------------------------------------------------------------


def test_updates_and_apply_update(g, admin) -> None:
    u = admin.updates()
    core = u["modules"][0]
    assert core["module"] == "core" and core["pending"] == [] and not u["pending"]
    with pytest.raises(ValueError, match="up to date"):
        admin.apply_update("core")
    assert admin.apply_update("core", force=True)  # Run setup again (repair)
    g.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'core'")
    u = admin.updates()
    assert u["pending"] and u["modules"][0]["pending"]
    job_setup(g, "quality")
    g.store.raw_query("UPDATE gaia_install SET migration_version = 1 WHERE module = 'core'")
    with pytest.raises(ValueError, match="Update Core first"):
        admin.apply_update("quality", force=True)
    assert admin.apply_update("core")
    assert g.runtime.triggered[-1] == ("gaia-core-setup", None)
    row = _audit(g, entity_type="module", entity_id="core", action="upgrade")[-1]
    after = json.loads(row["after_json"])
    assert after["job"] == "gaia-core-setup" and after["pending"]
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).apply_update("core")
    assert _audit(g, action="denied:apply_update")


def test_module_install_needs_its_target_schema(g, admin) -> None:
    admin.save_settings("semantics", {"metric_view_schema": ""}, note="clear")
    if g.cfg.semantics.metric_view_schema:  # the file's value wins when the override is blank
        pytest.skip("demo config always sets a metric view schema")
    with pytest.raises(ValueError, match="Settings → Modules → KPIs → Publish metric views to"):
        admin.module_action("semantics", "install")


# -- Accept audit findings ---------------------------------------------------------------------------------


def _finding(g):
    """A sealed audit row deleted outside Gaia: a finding at the next check."""
    old = items.now() - timedelta(days=2)
    row = {"event_id": "e-old", "event_at": old, "actor": "x", "actor_type": "user", "entity_type": "dq_rule"}
    g.store.insert("gaia_audit_log", [{**row, "entity_id": "r1", "action": "edit"}])
    job_audit_verify(g)  # seals it
    g.store.raw_query("DROP TRIGGER gaia_audit_log_no_delete")
    g.store.raw_query("DELETE FROM gaia_audit_log WHERE event_id = 'e-old'")


def test_accept_a_finding_with_a_reason(g, admin, auditor) -> None:
    _finding(g)
    with pytest.raises(AuditVerifyFailed):
        job_audit_verify(g)
    found = admin.audit_integrity()["open_findings"]
    assert found
    fid = found[0]["finding_id"]
    with pytest.raises(ValueError, match="Enter why"):
        admin.acknowledge_finding(fid, " ")
    with pytest.raises(PermissionError, match="read-only"):
        auditor.acknowledge_finding(fid, "ok")
    with pytest.raises(ValueError, match=r"was not found when checked again"):
        admin.acknowledge_finding("nope", "cause found")
    admin.acknowledge_finding(fid, "cause found: test edit")
    assert _audit(g, action="acknowledge")


def test_auditor_cannot_accept(g, auditor) -> None:
    with pytest.raises(PermissionError) as e:
        auditor.acknowledge_finding("x", "y")
    assert READ_ONLY_MESSAGE in str(e.value)


# -- Secrets -----------------------------------------------------------------------------------------------


def test_set_secret_never_stores_the_value(g, admin, auditor, caplog) -> None:
    value = "https://hooks.example/SENTINEL_SECRET_77"
    caplog.set_level(logging.DEBUG)
    ref = admin.set_secret("teams_webhook", value)
    assert ref == "{{secrets/gaia/teams_webhook}}"
    assert g.runtime.secret_writes == [("gaia", "teams_webhook")]
    assert svc.resolve_secret(g.runtime, ref) == value
    rows = _audit(g, entity_type="secret")
    assert {r["outcome"] for r in rows} == {"attempt", "done"} and rows[0][
        "entity_id"
    ] == "gaia/teams_webhook"
    tables = [r["name"] for r in g.store.raw_query("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for t in [t for t in tables if t.startswith("gaia_")]:
        assert "SENTINEL_SECRET_77" not in json.dumps(g.store.select(t), default=str), t
    assert "SENTINEL_SECRET_77" not in caplog.text
    with pytest.raises(ValueError, match="key name"):
        admin.set_secret("bad key/x", value)
    with pytest.raises(ValueError, match="Enter the value"):
        admin.set_secret("k", "")
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).set_secret("k", "v")
    with pytest.raises(PermissionError, match="read-only"):
        auditor.set_secret("k", "v")


def test_a_put_secret_error_quoting_the_value_is_redacted(g, admin, monkeypatch, caplog) -> None:
    value = "pAsSw0rdXYZ_plain_token"

    def boom(scope, key, v):
        raise RuntimeError(f"bad string_value {v}")

    monkeypatch.setattr(g.runtime, "put_secret", boom)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ValueError, match="Couldn't save the secret") as e:
        admin.set_secret("k", value)
    assert value not in str(e.value)
    assert {r["outcome"] for r in _audit(g, entity_type="secret")} == {"attempt", "failed"}
    tables = [r["name"] for r in g.store.raw_query("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for t in [t for t in tables if t.startswith("gaia_")]:
        assert value not in json.dumps(g.store.select(t), default=str), t
    assert value not in caplog.text


# -- Audit jobs, archive, export ---------------------------------------------------------------------------


def test_audit_jobs_are_admin_only(g, admin) -> None:
    assert admin.start_job("gaia-core-audit-verify")
    assert g.runtime.triggered[-1] == ("gaia-core-audit-verify", None)
    assert _audit(g, entity_type="job", entity_id="gaia-core-audit-verify", action="start")
    eng = AppModel(g, ENGINEER)
    assert "gaia-core-audit-verify" not in {j.job for j in eng.runnable_jobs()}
    with pytest.raises(PermissionError):
        eng.start_job("gaia-core-audit-archive")


def test_check_archive_files(g, admin, auditor, tmp_path) -> None:
    root = tmp_path / "archive"
    g.cfg = g.cfg.model_copy(update={"audit": g.cfg.audit.model_copy(update={"archive_path": str(root)})})
    job_audit_verify(g)
    job_audit_archive(g)
    names = auditor.archive_manifests()["manifests"]
    assert names
    res = auditor.verify_archive()
    assert res["ok"], res["problems"]
    row = _audit(g, entity_type="archive", action="archive_verify")[-1]
    assert row["outcome"] == "ok" and row["actor"] == AUDITOR
    data = next(p for p in root.rglob("*.jsonl"))
    data.write_text(data.read_text() + '{"x": 1}\n')
    bad = admin.verify_archive(names[0])
    assert not bad["ok"] and bad["problems"]
    assert _audit(g, entity_type="archive", action="archive_verify")[-1]["outcome"] == "failed"
    with pytest.raises(PermissionError):
        AppModel(g, ENGINEER).verify_archive()


def test_download_everything_zip(g, auditor) -> None:
    data = auditor.audit_download_all({}, "csv")
    z = zipfile.ZipFile(io.BytesIO(data))
    manifest = json.loads(z.read("manifest.json"))
    assert manifest["format"] == "gaia-audit-export/1"
    assert manifest["generated_by"]["channel"] == "app"
    names = {f["file"] for f in manifest["files"]}
    assert "gaia_audit_integrity.json" in names and names | {"manifest.json"} == set(z.namelist())
    for f in manifest["files"]:
        assert hashlib.sha256(z.read(f["file"])).hexdigest() == f["sha256"]
    logs = g.store.select("gaia_export_log", {"what": "audit_export_all"})
    assert len(logs) == 1 and logs[0]["actor"] == AUDITOR


# -- Settings that were file-only --------------------------------------------------------------------------


def test_sensitive_audit_settings_need_a_note_and_send_a_notice(g, admin, monkeypatch) -> None:
    sent: list[dict] = []
    g.extras["sender"] = lambda url, body: sent.append(body)
    monkeypatch.setenv("GAIA_SECRET_GAIA_TEAMS_WEBHOOK", "https://hooks.example/x")
    admin.save_settings("databricks", {"notify_webhook": "{{secrets/gaia/teams_webhook}}"})
    with pytest.raises(svc.SettingsError):
        admin.save_settings("audit", {"known_principals": ["etl@acme.example"]})
    admin.save_settings("audit", {"known_principals": ["etl@acme.example"]}, note="ETL backfill account")
    assert g.cfg.audit.known_principals == ["etl@acme.example"]
    assert sent and "known_principals" in sent[-1]["text"]
    res = job_audit_verify(g)
    assert "audit_setting_changed" in json.dumps(res, default=str)


@pytest.mark.parametrize(
    ("section", "values"),
    [
        ("mapping", {"sample_rows": 500, "reconcile_tolerance": 0.01, "reconcile_sample": 10}),
        ("semantics", {"group_by": "subject_area", "view_name_template": "{table}_kpis", "bi_table_map": {"Sales": "a.b.c"}}),
        ("llm", {"cost_per_1k_input": 0.002, "cost_per_1k_output": 0.01, "max_columns_per_call": 40}),
        ("publish", {"batch_size": 20, "overwrite_existing_column_comments": True}),
        ("profile", {"max_rows": 100000, "top_k_values": 10}),
        ("logs", {"level": "DEBUG", "console_level": "ERROR"}),
        ("privacy", {"data_viewer_group": "phi-readers"}),
        ("pipelines", {"quarantine_retention_days": 14, "file_drops": [{"name": "raw_x", "path": "/Volumes/a/b/c/d", "format": "json", "feeds": ["t"]}]}),
        ("notifications", {"failure_emails": ["ops@acme.example"]}),
    ],
)  # fmt: skip
def test_new_forms_save(g, admin, section, values) -> None:
    admin.save_settings(section, values)
    saved = svc.saved(g.store)[section]
    assert set(values) <= set(saved)


def test_turning_off_second_person_promotion_needs_a_note(g, admin) -> None:
    with pytest.raises(svc.SettingsError) as e:
        admin.save_settings("pipelines", {"promotion_second_person": False})
    assert "promotion_second_person" in e.value.fields
    admin.save_settings("pipelines", {"promotion_second_person": False}, note="one-engineer team")
    assert g.cfg.pipelines.promotion_second_person is False


def test_retention_sql_runs_nothing(admin) -> None:
    sql = admin.retention_sql(3650)
    assert "gaia_audit_log" in sql and "interval 3650 days" in sql and sql.count("ALTER TABLE") > 5


# -- Schedules ---------------------------------------------------------------------------------------------


def test_save_schedules_starts_the_apply_job(g, admin) -> None:
    run = admin.save_schedules({"gaia-core-discover": {"paused": True}}, note="quiet week")
    assert run and g.runtime.triggered[-1] == ("gaia-core-schedules", None)
    assert g.cfg.schedules["gaia-core-discover"].paused is True
    assert _audit(g, entity_type="settings", entity_id="schedules")
    assert _audit(g, entity_type="job", entity_id="gaia-core-schedules", action="start")
    with pytest.raises(ValueError, match="not a scheduled"):
        admin.save_schedules({"gaia-nope": {"paused": True}}, note="x")
    assert next(r["job"] for r in admin.schedules()["jobs"]) == "gaia-core-discover"


# -- Grants ------------------------------------------------------------------------------------------------


class _Runner:
    def __init__(self, rows=None, fail=False):
        self.rows, self.fail = rows or [], fail

    def query(self, sql):
        if self.fail:
            raise RuntimeError("PERMISSION_DENIED")
        return self.rows


def test_grant_script_inspect_never_writes_partial_revokes(g, admin) -> None:
    g.cfg = g.cfg.model_copy(update={"publish": g.cfg.publish.model_copy(update={"governed_mode": True})})
    g.extras["runner"] = _Runner(fail=True)
    text = admin.grant_script(inspect=True)
    assert text.startswith("-- " + AppModel.INSPECT_WARNING)
    others = text.split("-- 10. ")[0]  # section 10 only takes back Gaia's own earlier grants
    assert not [ln for ln in others.splitlines() if ln.startswith("REVOKE")]
    g.extras["runner"] = _Runner([{"Principal": "etl-team", "ActionType": "MODIFY"}])
    text = admin.grant_script(inspect=True)
    assert any(ln.startswith("REVOKE") and "etl-team" in ln for ln in text.splitlines())
    assert admin.grant_links() == {}  # no workspace locally


def test_downloaded_grant_script_matches_the_one_shown(g, admin) -> None:
    import hashlib

    g.cfg = g.cfg.model_copy(update={"publish": g.cfg.publish.model_copy(update={"governed_mode": True})})
    g.extras["runner"] = _Runner([{"Principal": "etl-team", "ActionType": "MODIFY"}])
    data = admin.download_grant_script(inspect=True)
    assert data.decode() == admin.grant_script(inspect=True)
    assert b"REVOKE" in data
    log = g.store.select("gaia_export_log", {"what": "grant_script"})
    assert log and hashlib.sha256(data).hexdigest() in str(log[-1])


def test_new_actions_are_classified() -> None:
    from gaia.ui.model import READ_ACTIONS, WRITE_ACTIONS

    assert {
        "finish_setup",
        "apply_update",
        "acknowledge_finding",
        "set_secret",
        "save_schedules",
    } <= WRITE_ACTIONS
    assert {
        "updates",
        "verify_archive",
        "audit_download_all",
        "schedules",
        "can_finish_setup",
    } <= READ_ACTIONS
    assert access  # imported for refusal rows


# -- Get started (D-157) ------------------------------------------------------------------------------------


def test_jobs_wait_until_an_admin_finishes_get_started(g, admin) -> None:
    """A fresh install has no approvals: data jobs are recorded as skipped and nothing reaches a model. The
    admin approves on Home; the next run goes ahead, and each approval is a versioned, audited setting."""
    from gaia.factory import make_backend
    from gaia.jobs.core import job_discover, setup_pending
    from gaia.llm.backends.base import ModelsNotApproved, NotApprovedBackend

    g.cfg.llm.models_approved = False
    g.cfg.privacy.phi_store_acknowledged = False
    admin.g.cfg = g.cfg
    assert setup_pending(g, "gaia-core-setup") == []  # setup itself never waits
    assert job_discover(g) == {
        "skipped": "setup isn't finished: an admin needs to approve the AI models and agree that GAIA keeps "
        "copies of sensitive data in GAIA (Home, Get started)"
    }
    cfg = g.cfg.model_copy(deep=True)
    cfg.llm.backend = "databricks"
    backend = make_backend(cfg, workspace=object())
    assert isinstance(backend, NotApprovedBackend)
    with pytest.raises(ModelsNotApproved, match="until an admin approves"):
        backend.embed(["x"])

    steps = {x["key"]: x["done"] for x in admin.get_started()}
    assert steps["models"] is False and steps["sensitive"] is False
    assert AppModel(g, ENGINEER).get_started() == []  # only admins see the card
    admin.approve_models()
    admin.acknowledge_sensitive_copies()
    assert admin.g.cfg.llm.models_approved and admin.g.cfg.privacy.phi_store_acknowledged
    saved = svc.saved(g.store)
    assert saved["llm"]["models_approved"] is True and saved["privacy"]["phi_store_acknowledged"] is True
    g.cfg = svc.effective(g.cfg, g.store)  # what the next job starts with
    assert setup_pending(g, "gaia-core-discover") == []
    assert not isinstance(job_discover(g), dict)  # ran: real stats, not a skip
