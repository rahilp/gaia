"""D-140: table descriptions are drafted by the AI, reviewed by people, and written as the table comment."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_core_e2e import ENGINEER, run_core

from gaia.domain import Actor, AssetRef
from gaia.jobs.core import job_infer, job_publish
from gaia.llm.templates import extract_context, render
from gaia.services import items
from gaia.services.publish import KEPT_COMMENT, auto_publish_hook, publish_pending
from gaia.services.review import ReviewService
from gaia.services.table_descriptions import description_context
from gaia.ui.model import AppModel

MBR = "gaia_demo.crm.mbr_mstr"
CUSTOMER = "customer-admin@crunchyfit.example"
STRANGER = Actor(name="someone@x.example")


def _review(g) -> ReviewService:
    return ReviewService(g.store, on_approved=auto_publish_hook(g))


def _publish_audit(g) -> list[dict]:
    return [
        r
        for r in g.store.select("gaia_audit_log", {"entity_type": "table_description"}, order_by="event_at")
        if str(r["action"]).startswith(("publish:", "withdraw:"))
    ]


@pytest.fixture()
def core(gaia_local):
    run_core(gaia_local)
    return gaia_local


def test_drafted_with_the_meanings_and_waiting_for_review(core) -> None:
    g = core
    cur = items.get_current(g.store, "table_description", MBR)
    assert cur and cur["status"] in ("proposed", "needs_owner") and cur["proposed_by"].startswith("ai:")
    assert cur["description"].startswith("One row per member in the CRM")
    assert "can be useful" not in cur["description"]
    assert 0 < float(cur["confidence"]) <= 1 and cur["grain"] == "one row per member"
    cols = {r["column_name"] for r in g.store.select("gaia_column_meanings", {"asset_id": MBR})}
    assert set(json.loads(cur["key_columns_json"])) <= cols
    queue = ReviewService(g.store).queue(module="core")
    assert any(r["item_type"] == "table_description" and r["item_id"] == MBR for r in queue)
    assets = {r["asset_id"] for r in g.store.select("gaia_assets", {"in_scope": True})}
    drafted = {r["asset_id"] for r in g.store.select("gaia_table_descriptions", {"is_current": True})}
    assert drafted == assets
    calls = [c for c in g.llm_backend.calls if c["purpose"] == "table_description"]
    assert len(calls) == len(assets)
    # already described: no new calls
    again = job_infer(g)
    assert again.description_calls == 0 and again.descriptions_drafted == 0


def test_approving_writes_the_table_comment_and_audits_it(core) -> None:
    g = core
    assert g.publisher.get_table_comment(AssetRef.parse(MBR)) is None
    _review(g).approve(
        "table_description", MBR, ENGINEER, edits={"description": "Gym members, one row each."}
    )
    cur = items.get_current(g.store, "table_description", MBR)
    assert cur["status"] == "published" and cur["published_hash"]
    assert g.publisher.platform.get_comment(MBR) == "Gym members, one row each."
    assert g.publisher.platform.last_actor(MBR) == "gaia-local-sp"
    (audit,) = _publish_audit(g)
    assert audit["action"] == "publish:table_comment"
    assert json.loads(audit["before_json"]) == {"comment": None}
    assert json.loads(audit["after_json"]) == {"comment": "Gym members, one row each."}
    assert job_publish(g).published == 0  # the next sweep has nothing to do


def test_a_customer_comment_is_kept_unless_overwrite_is_on(core) -> None:
    g = core
    g.publisher.platform.set_comment(MBR, "Member master, owned by CRM team.", actor=CUSTOMER)
    plan = AppModel(g, ENGINEER).table_description(MBR)["plan"]
    assert plan["action"] == "keep" and plan["current"] == "Member master, owned by CRM team."
    _review(g).approve("table_description", MBR, ENGINEER)
    cur = items.get_current(g.store, "table_description", MBR)
    assert cur["status"] == "approved" and cur["publish_error"] == KEPT_COMMENT
    assert g.publisher.platform.get_comment(MBR) == "Member master, owned by CRM team."
    assert publish_pending(g).kept_existing == 1
    assert [a["action"] for a in _publish_audit(g)] == [
        "publish:kept_existing_comment"
    ]  # once, not per sweep
    # an admin allows overwriting: written, and what was there is kept to put back
    g.cfg.descriptions.overwrite_existing = True
    assert publish_pending(g).published == 1
    cur = items.get_current(g.store, "table_description", MBR)
    assert g.publisher.platform.get_comment(MBR) == cur["description"]
    assert cur["comment_before"] == "Member master, owned by CRM team."
    # retiring it puts the customer's comment back
    AppModel(g, ENGINEER).retire_item("table_description", MBR, "Owner prefers their text")
    assert g.publisher.platform.get_comment(MBR) == "Member master, owned by CRM team."
    assert _publish_audit(g)[-1]["action"] == "withdraw:table_comment"


def test_a_rejected_draft_writes_nothing_and_is_not_redrafted(core) -> None:
    g = core
    _review(g).reject("table_description", MBR, ENGINEER, reason="Wrong grain")
    publish_pending(g)
    assert g.publisher.platform.get_comment(MBR) is None and not _publish_audit(g)
    job_infer(g, force=True, assets=[MBR])
    assert items.get_current(g.store, "table_description", MBR)["status"] == "rejected"


def test_people_edit_write_and_regenerate_from_the_app(core) -> None:
    g = core
    m = AppModel(g, ENGINEER)
    first = m.regenerate_description(MBR)
    assert first["status"] in ("proposed", "needs_owner") and int(first["version"]) == 2
    done = m.write_description(MBR, "  Members of the gym:\n one row per member. ")
    assert done["description"] == "Members of the gym: one row per member."
    assert items.get_current(g.store, "table_description", MBR)["status"] == "published"
    changed = m.write_description(MBR, "Gym members, one row per member, from the CRM.")
    assert changed["status"] in ("approved", "published")
    assert g.publisher.platform.get_comment(MBR) == "Gym members, one row per member, from the CRM."
    # a table with no description: written by hand and approved as written
    g.store.delete("gaia_table_descriptions", {"asset_id": "gaia_demo.pos.txn_hdr"})
    row = m.write_description("gaia_demo.pos.txn_hdr", "Sales receipts, one row per transaction.")
    assert row["status"] == "published" and row["proposed_by"] == f"user:{ENGINEER.name}"
    with pytest.raises(ValueError):
        m.write_description(MBR, "   ")
    with pytest.raises(PermissionError):
        AppModel(g, STRANGER).regenerate_description(MBR)
    with pytest.raises(PermissionError):
        AppModel(g, STRANGER).write_description("gaia_demo.erp.cust", "Anything")


def test_settings_turn_drafting_and_write_back_off(gaia_local) -> None:
    g = gaia_local
    g.cfg.descriptions.draft = False
    run_core(g)
    assert not g.store.select("gaia_table_descriptions")
    with pytest.raises(ValueError, match="turned off"):
        AppModel(g, ENGINEER).regenerate_description(MBR)
    g.cfg.descriptions.write_to_catalog = False
    m = AppModel(g, ENGINEER)
    m.write_description(MBR, "Gym members.")
    assert items.get_current(g.store, "table_description", MBR)["status"] == "approved"
    assert g.publisher.platform.get_comment(MBR) is None
    assert m.table_description(MBR)["plan"]["action"] == "off"


def test_admin_saves_description_settings(core) -> None:
    from gaia.services import settings as settings_svc

    new = settings_svc.save(
        core.store, core.cfg, "descriptions", {"draft": False, "overwrite_existing": True}, "a"
    )
    assert new.descriptions.draft is False and new.descriptions.overwrite_existing is True
    assert settings_svc.saved(core.store)["descriptions"] == {"draft": False, "overwrite_existing": True}


def test_the_prompt_sees_names_meanings_and_stats_but_no_values(core) -> None:
    g = core
    email = next(
        r
        for r in g.store.select("gaia_column_meanings", {"asset_id": MBR, "is_current": True})
        if "EML" in str(r["column_name"]).upper()
    )
    planted = "Contact, for example jane.doe@example.com or 555-123-4567."
    g.store.update("gaia_column_meanings", {"description": planted}, {"meaning_id": email["meaning_id"]})
    g.publisher.platform.set_comment(MBR, "Owner: jane.doe@example.com", actor=CUSTOMER)
    ctx = description_context(g, MBR)
    text = json.dumps(ctx)
    assert "jane.doe@example.com" not in text and "555-123-4567" not in text
    for col in ctx["columns"]:
        assert not {"top_values", "min", "max", "samples", "quantiles", "pattern_shapes"} & set(col)
    assert next(c for c in ctx["columns"] if c["name"] == email["column_name"])["sensitive"]
    # nothing from the table's data reaches the model
    table = g.engine.table_name(AssetRef.parse(MBR))
    values = {str(r["v"]) for r in g.engine.sql(f"SELECT {email['column_name']} AS v FROM {table}") if r["v"]}
    g.llm_backend.calls.clear()
    AppModel(g, ENGINEER).regenerate_description(MBR)
    sent = json.dumps([c["context"] for c in g.llm_backend.calls])
    assert values and not any(v in sent for v in values)
    prompt = render("table_description", ctx)
    assert extract_context(prompt.user)["table"] == MBR


def test_known_quality_caveats_reach_the_description(core) -> None:
    ctx = description_context(core, MBR)
    assert ctx["keys"] == []  # ten rows have no MBR_ID, so it isn't what identifies a row
    assert any("no Member ID" in n for n in ctx["quality_notes"]), ctx["quality_notes"]
    assert not any("%" in n for n in ctx["quality_notes"])  # the text stays when the numbers change
    row = AppModel(core, ENGINEER).regenerate_description(MBR)
    assert "Note: some rows have no Member ID" in row["description"]
    assert "identified by" not in row["description"] and json.loads(row["key_columns_json"]) == []


def test_a_model_that_names_a_broken_key_is_not_believed(core, monkeypatch) -> None:
    """A draft said a table was identified by a column that was blank in 61% of its rows."""
    from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS

    def wrong(ctx):
        return {
            "description": "One row per member record, identified by Member ID (MBR_ID). 0.5% of rows have no "
            "Member ID. Column definitions are still draft. It holds names and the join date.",
            "grain": "one row per member record",
            "key_columns": ["MBR_ID"],
            "source_system": "CRM",
            "confidence": 0.9,
            "evidence": ["row_count"],
        }

    monkeypatch.setitem(DEFAULT_RESPONDERS, "table_description", wrong)
    m = AppModel(core, ENGINEER)
    row = m.regenerate_description(MBR)
    assert row["description"] == "One row per member record. It holds names and the join date."
    assert json.loads(row["key_columns_json"]) == []
    # nor is one that is stored from before
    core.store.update("gaia_table_descriptions", {"key_columns_json": '["MBR_ID"]'}, {"asset_id": MBR})
    core.store.delete("gaia_table_keys", {"asset_id": MBR})
    assert m.table_description(MBR)["keys"] == ("", [])


def test_a_table_nobody_looked_at_yet_is_looked_at_when_someone_asks(core) -> None:
    """It said that Gaia couldn't read the table."""
    core.store.delete("gaia_profiles", {"asset_id": MBR})
    row = AppModel(core, ENGINEER).regenerate_description(MBR)
    assert row["description"] and core.store.select("gaia_profiles", {"asset_id": MBR})


def test_a_table_that_cannot_be_looked_at_says_so(core, monkeypatch) -> None:
    from gaia.services import discovery

    def no(*a, **k):
        raise RuntimeError("PERMISSION_DENIED")

    monkeypatch.setattr(discovery, "profile_table", no)
    core.store.delete("gaia_profiles", {"asset_id": MBR})
    with pytest.raises(
        ValueError, match=r"hasn't looked at the data of this table yet, and couldn't just now: .*DENIED"
    ):
        AppModel(core, ENGINEER).regenerate_description(MBR)


def test_grants_cover_table_comments(cfg) -> None:
    from gaia.adapters.databricks.grants import grant_script

    script = grant_script(cfg, "gaia-sp")
    assert "COMMENT ON TABLE needs MODIFY or ownership" in script and "GRANT MODIFY" in script


def test_core_migrations_may_leave_a_gap() -> None:
    from gaia.migrations import list_migrations

    numbers = [m.number for m in list_migrations("sqlite", "core")]
    assert numbers[0] == 1 and 8 in numbers and len(set(numbers)) == len(numbers)


def test_queue_card_reads_as_a_description(core) -> None:
    from gaia.ui.screens import _card

    row = next(r for r in AppModel(core, ENGINEER).waiting(["table_description"]) if r["asset_id"] == MBR)
    html = _card(row)
    assert "Description of" in html and "one row per member" in html.lower()


def _screen(name: str) -> None:
    from gaia.ui.screens import render as render_screen

    render_screen(name)


@pytest.mark.spark
def test_tables_screen_accepts_the_ai_suggestion(demo_data, tmp_path, monkeypatch, cfg) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.factory import build_local
    from gaia.ui import screens

    state = tmp_path / "state.db"
    g = build_local(cfg, demo_data, state)
    run_core(g)
    g.publisher.platform.set_comment(MBR, "Member master table.", actor=CUSTOMER)
    monkeypatch.setenv("GAIA_CONFIG", str(Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"))
    monkeypatch.setenv("GAIA_DATA_DIR", str(demo_data))
    monkeypatch.setenv("GAIA_STATE", str(state))
    screens._gaia.clear()
    at = AppTest.from_function(_screen, args=("Asset",), default_timeout=180)
    at.session_state["asset_pick"] = MBR
    at.session_state["act_as"] = "data-engineers@crunchyfit.example"
    at.run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    page = " ".join(str(e.proto) for e in at.get("markdown"))
    assert "Suggested name:" in page and "One row per member in the CRM" in page
    shown = {t.label: t.value for t in at.text_area}
    assert shown.get("Now") == "Member master table."
    labels = [b.label for b in at.button]
    assert {"Approve", "Regenerate", "Reject it", "Save and approve"} <= set(labels)
    next(b for b in at.button if b.label == "Approve").click().run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    cur = items.get_current(g.store, "table_description", MBR)
    assert cur["status"] == "approved" and cur["reviewer"]  # kept: someone else's comment is there
    assert g.publisher.platform.get_comment(MBR) == "Member master table."
    screens._gaia.clear()


def test_a_customer_column_comment_is_kept_on_first_publish(core) -> None:
    """D-142: the same keep-what-is-there rule applies to column comments."""
    from gaia.services.publish import KEPT_COLUMN_COMMENT

    g = core
    row = next(
        r
        for r in g.store.select("gaia_column_meanings", {"asset_id": MBR, "is_current": True})
        if r["status"] in ("proposed", "needs_owner")
    )
    key = f"{MBR}.{row['column_name']}"
    g.publisher.platform.set_comment(key, "Written by the CRM team.", actor=CUSTOMER)
    _review(g).approve("column_meaning", row["meaning_id"], ENGINEER)
    cur = items.get_current(g.store, "column_meaning", row["meaning_id"])
    assert cur["status"] == "approved" and cur["publish_error"] == KEPT_COLUMN_COMMENT
    assert g.publisher.platform.get_comment(key) == "Written by the CRM team."
    assert publish_pending(g).kept_existing >= 1
    kept = [
        a
        for a in g.store.select("gaia_audit_log", {"entity_id": row["meaning_id"]})
        if a["action"] == "publish:kept_existing_comment"
    ]
    assert len(kept) == 1  # once, not per sweep
    g.cfg.publish.overwrite_existing_column_comments = True
    publish_pending(g)
    cur = items.get_current(g.store, "column_meaning", row["meaning_id"])
    assert (
        cur["status"] == "published" and g.publisher.platform.get_comment(key) != "Written by the CRM team."
    )
