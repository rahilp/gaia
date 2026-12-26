"""Meanings and business rules as a first customer meets them: whose words a text has, what a rule matches, what
"Approve all" takes, and what a table that Gaia builds again keeps."""

from __future__ import annotations

import shutil
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef
from gaia.domain.business_rules import BusinessRule, RuleInput
from gaia.domain.config import load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import business_rules, items, rule_counts, rule_drafting, second_opinion
from gaia.services import settings as settings_svc
from gaia.services.drift import detect_drift
from gaia.services.publish import comment_text
from gaia.ui import evidence_words
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
MSTR = "gaia_demo.crm.mbr_mstr"


@pytest.fixture(scope="module")
def g(tmp_path_factory, demo_data):
    import conftest

    data = tmp_path_factory.mktemp("meanings_round")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for m in ("quality", "mapping", "semantics", "pipelines"):
        job_setup(g, m)
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)


@pytest.fixture()
def admin(g):
    return AppModel(g, Actor(name=g.admin_principal()))


def _rule(g: Any, name: str, sql: str, statement: str = "Members with status A count.") -> dict[str, Any]:
    return business_rules.propose_rule(
        g.store,
        BusinessRule(
            name=name,
            statement=statement,
            rule_type="classification",
            expression_sql=sql,
            inputs=[RuleInput(name="status", term="Status", column=f"{MSTR}.MBR_STS_CD")],
        ),
        actor="gaia",
    )


# --- whose words ---------------------------------------------------------------------------------------
def test_a_text_someone_rewrote_has_no_percentage_and_no_old_reasons(g, admin) -> None:
    from gaia.ui.screens import _sure_chip, by_a_person

    d = next(r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed")
    mid = d["meaning_id"]
    before = admin.item("column_meaning", mid)
    assert before["evidence"] and not by_a_person("column_meaning", before["row"])
    admin.approve("column_meaning", mid, edits={"description": "What I say it is."})
    now = admin.item("column_meaning", mid)
    assert now["evidence"] == [f"{admin.actor.name} wrote these words"] and not now["row"].get("rationale")
    assert "Written by a person" in _sure_chip({**now["row"], "item_type": "column_meaning"})
    # a change to something else leaves Gaia's own reasons standing
    other = next(r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed")
    kept = admin.item("column_meaning", other["meaning_id"])["evidence"]
    admin.approve("column_meaning", other["meaning_id"], edits={"unit": "each"})
    assert set(kept) <= set(admin.item("column_meaning", other["meaning_id"])["evidence"])


def test_a_text_rewritten_before_this_was_kept_is_found_by_its_versions(g, admin) -> None:
    d = next(r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed")
    cur = items.get_current(g.store, "column_meaning", d["meaning_id"])
    items.add_version(  # as an approval with changes was saved before
        g.store,
        "column_meaning",
        cur,
        {**cur, "description": "By hand.", "proposed_by": "user:maya", "status": "approved"},
        actor="maya",
        actor_type="user",
        action="approve",
    )
    assert admin.item("column_meaning", d["meaning_id"])["evidence"] == ["maya wrote these words"]


# --- what a rule matches -------------------------------------------------------------------------------
def test_a_waiting_rule_says_how_many_rows_match(g, admin) -> None:
    row = _rule(g, "Some status", "{status} = 'A'")
    got = admin.rule_matches(row)
    want = g.engine.sql(
        f"SELECT COUNT(*) n FROM {g.engine.table_name(AssetRef.parse(MSTR))} WHERE MBR_STS_CD = 'A'"
    )
    assert got["matching"] == want[0]["n"] and got["rows"] > got["matching"] > 0 and not got["never"]
    never = admin.rule_matches(_rule(g, "No status", "{status} = 'NOPE'"))
    assert never["matching"] == 0 and "true for none of" in never["never"][0]


def test_blank_is_not_zero(monkeypatch) -> None:
    """A refund column that is blank where nothing was refunded: "refund = 0" matches nothing."""
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE sale (refund REAL, paid REAL)")
    db.executemany("INSERT INTO sale VALUES (?, ?)", [(None, 5), (None, 7), (3, 9)])
    fake: Any = SimpleNamespace(
        engine=SimpleNamespace(
            sql=lambda q: [dict(r) for r in db.execute(q).fetchall()], table_name=lambda _: "sale"
        )
    )
    row = {
        "rule_id": "r",
        "rule_type": "classification",
        "expression_sql": "{refund} = 0",
        "inputs_json": items.dumps([{"name": "refund", "term": "Refund", "column": "c.s.sale.refund"}]),
    }
    got = rule_counts.count(fake, row)
    assert got and got.matching == 0
    assert got.never == ["refund is never 0. It is blank in 2 of 3 rows, and a blank isn't 0."]
    sql, why = rule_counts.blanks_as_zero(fake, row) or ("", [])
    assert sql == "COALESCE({refund}, 0) = 0" and "counts a blank as 0" in why[0]
    again = rule_counts.count(fake, {**row, "expression_sql": sql})
    assert again and again.matching == 2
    assert rule_counts.blanks_as_zero(fake, {**row, "expression_sql": "{refund} = 4"}) is None


# --- words and SQL stay together -----------------------------------------------------------------------
def test_new_words_get_new_sql(g, admin, monkeypatch) -> None:
    row = _rule(g, "Active two", "{status} = 'A'")
    monkeypatch.setattr(
        rule_drafting,
        "sql_for",
        lambda g_, r, words: {"expression_sql": "{status} IN ('A', 'F')", "inputs_json": r["inputs_json"]},
    )
    out = admin.approve("business_rule", row["rule_id"], edits={"statement": "Status A or F counts."})
    assert out["expression_sql"] == "{status} IN ('A', 'F')" and not business_rules.sql_behind(out)
    assert "Gaia wrote the SQL again" in admin.after_note
    # an approved rule changed from its form, which sends the SQL box along unchanged
    done = admin.approve("business_rule", row["rule_id"])
    assert done["status"] == "approved"
    monkeypatch.setattr(rule_drafting, "sql_for", lambda *_: None)
    admin.change_item(
        "business_rule",
        row["rule_id"],
        {"statement": "Only status F counts.", "expression_sql": done["expression_sql"]},
    )
    now = items.get_current(g.store, "business_rule", row["rule_id"])
    assert business_rules.sql_behind(now)  # Gaia couldn't, so the page says the two may not agree
    # changing the SQL settles it
    admin.approve("business_rule", row["rule_id"])
    fixed = admin.approve("business_rule", row["rule_id"], edits={"expression_sql": "{status} = 'F'"})
    assert fixed["status"] == "approved" and not business_rules.sql_behind(fixed)


# --- sure ----------------------------------------------------------------------------------------------
def test_every_count_of_the_sure_ones_leaves_out_what_a_second_model_doubts(g, admin) -> None:
    before = admin.item_counts("column_meaning")["high"]
    home = admin.home()["one_click"]
    d = next(
        r
        for r in admin.waiting(["column_meaning"])
        if r["status"] == "proposed" and float(r["confidence"]) >= 0.9 and r["assigned_role"] == "engineer"
    )
    row = items.get_current(g.store, "column_meaning", d["meaning_id"])
    g.store.insert(
        second_opinion.TABLE,
        [
            {
                "opinion_id": "o1",
                "item_type": "column_meaning",
                "item_id": d["meaning_id"],
                "asset_id": d["asset_id"],
                "draft_hash": second_opinion.draft_hash(row),
                "verdict": "disagree",
                "reason": "It is something else.",
                "checked_at": items.now(),
            }
        ],
    )
    assert admin.item_counts("column_meaning")["high"] == before - 1
    assert admin.home()["one_click"] == home - 1


def _banner() -> None:
    import streamlit as st

    from gaia.ui import screens

    st.session_state.setdefault("approved", [])
    screens._approve_many = lambda m, key, todo, version: st.session_state["approved"].append(todo)
    screens.desk.show = lambda *a, **k: None
    screens.desk.going = lambda *a, **k: False
    from types import SimpleNamespace

    m = SimpleNamespace(
        g=SimpleNamespace(cfg=SimpleNamespace(review=SimpleNamespace(bulk_approve_min_confidence=0.9))),
        can_bulk=lambda: True,
        role_tables=lambda: [],
    )
    screens._sure_banner(m, st.session_state["rows"], "k", None)


def test_approve_all_takes_only_what_the_page_showed(monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    for name in ("_approve_many",):
        monkeypatch.setattr(screens, name, getattr(screens, name))
    for name in ("show", "going"):
        monkeypatch.setattr(screens.desk, name, getattr(screens.desk, name))

    def row(i: int, version: int = 1) -> dict[str, Any]:
        return {
            "item_type": "column_meaning",
            "item_id": f"m{i}",
            "version": version,
            "status": "proposed",
            "assigned_role": "engineer",
            "confidence": 0.95,
            "proposed_by": "ai:x",
            "evidence_json": "[]",
        }

    at = AppTest.from_function(_banner, default_timeout=60)
    at.session_state["rows"] = [row(1), row(2), row(3)]
    at.run()
    assert not at.exception
    press = next(b for b in at.button if b.label == "Approve all 3")
    # while the page was open one draft was written again and another one came in
    at.session_state["rows"] = [row(1), row(2, version=2), row(3), row(4)]
    press.click().run()
    assert not at.exception
    assert at.session_state["approved"] == [{"column_meaning": ["m1", "m3"]}]


# --- built again ---------------------------------------------------------------------------------------
def test_a_table_gaia_builds_again_gets_its_approved_texts_back(g, admin) -> None:
    d = next(r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed")
    admin.approve("column_meaning", d["meaning_id"])
    row = items.get_current(g.store, "column_meaning", d["meaning_id"])
    assert row["status"] == "published"
    asset, col = AssetRef.parse(row["asset_id"]), row["column_name"]
    text = comment_text(g.cfg.publish.comment_template, row)
    assert g.publisher.get_column_comment(asset, col) == text
    spec = {
        "datasets": [{"name": asset.table, "columns": [{"name": col, "comment": "As the pipeline says."}]}]
    }
    g.store.insert(
        "gaia_pipelines",
        [
            {
                "pipeline_id": "pl:x",
                "version": 1,
                "is_current": True,
                "status": "approved",
                "spec_json": items.dumps(spec),
            }
        ],
    )
    g.publisher.set_column_comment(asset, col, "As the pipeline says.")
    detect_drift(g)
    assert g.publisher.get_column_comment(asset, col) == text
    assert not [e for e in admin.outside_changes() if e["entity_id"] == row["meaning_id"]]
    # what a person writes in the catalog is still a change from outside
    g.publisher.set_column_comment(asset, col, "Somebody else's words.")
    detect_drift(g)
    assert [e for e in admin.outside_changes() if e["entity_id"] == row["meaning_id"]]


def test_only_what_a_build_took_off_is_put_back(g, admin) -> None:
    """A load that merges rows keeps the comments: one that is gone, or says something else, is somebody's doing."""
    from gaia.services.platform_writes import platform_write
    from gaia.services.publish import put_back_texts

    two = [
        r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed" and r["asset_id"] != MSTR
    ]
    a, b = next((x, y) for x in two for y in two if x["asset_id"] == y["asset_id"] and x is not y)
    for r in (a, b):
        admin.approve("column_meaning", r["meaning_id"])
    aid, asset = str(a["asset_id"]), AssetRef.parse(a["asset_id"])
    text = {
        str(r["column_name"]): comment_text(
            g.cfg.publish.comment_template, items.get_current(g.store, "column_meaning", r["meaning_id"])
        )
        for r in (a, b)
    }
    gone, theirs = str(a["column_name"]), str(b["column_name"])

    def build(mode: str) -> None:
        with platform_write(
            g.store, actor="gaia:test", entity_type="map_artifact", entity_id="x", op="write_target",
            target={"object": aid, "kind": "table", "mode": mode},
        ):  # fmt: skip
            g.publisher.set_column_comment(asset, gone, "")
            g.publisher.set_column_comment(asset, theirs, "Finance wrote this.")

    build("merge")
    assert put_back_texts(g, aid) == 0 and not g.publisher.get_column_comment(asset, gone)
    build("table")
    assert put_back_texts(g, aid) == 1
    assert g.publisher.get_column_comment(asset, gone) == text[gone]
    assert g.publisher.get_column_comment(asset, theirs) == "Finance wrote this."
    g.publisher.set_column_comment(asset, gone, "")  # after Gaia put it back: a person did this
    assert put_back_texts(g, aid) == 0


# --- access, step 4 and words --------------------------------------------------------------------------
def test_a_schema_that_was_left_out_later_asks_for_no_access(g, admin) -> None:
    settings_svc.set_waiting(g.store, ["newcat.sales", "othercat.hr"], "me")
    scope = g.cfg.scope
    old = list(scope.include), list(scope.exclude)
    try:
        scope.include = [*old[0], "newcat.sales.orders", "othercat.*"]
        assert admin._still_waiting() == ["newcat.sales", "othercat.hr"]
        scope.exclude = [*old[1], "othercat.hr.*"]
        assert admin._still_waiting() == ["newcat.sales"]
        scope.include = old[0]
        assert admin._still_waiting() == []
    finally:
        scope.include, scope.exclude = old
        settings_svc.set_waiting(g.store, [], "me")


def _page(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


def test_step_four_lists_a_description_that_could_not_be_published(g, admin, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens, steps

    d = next(r for r in admin.waiting(["table_description"]))
    asset = AssetRef.parse(d["asset_id"])
    g.publisher.platform.set_comment(d["asset_id"], "Somebody's own comment.", actor="someone@else.example")
    admin.approve("table_description", d["asset_id"])
    assert items.get_current(g.store, "table_description", d["asset_id"])["publish_error"]
    monkeypatch.setattr(steps, "_test_model", admin, raising=False)
    monkeypatch.setattr(steps, "side_job", lambda *a, **k: None)
    monkeypatch.setattr(steps, "genie_card", lambda *a, **k: None)
    opened: list[Any] = []
    monkeypatch.setattr(screens, "_open_item", lambda *a: opened.append(a))

    def page() -> None:
        from gaia.ui import steps

        steps.meanings_publish(steps._test_model)

    at = AppTest.from_function(page, default_timeout=120).run()
    assert not at.exception
    page_text = " ".join(x.value for x in at.markdown)
    failed = page_text[page_text.index("Could not publish") :]
    assert "Table description" in failed and asset.table in failed
    at.selectbox(key="notpublished_pick").set_value(0).run()
    at.button(key="notpublished_open").click().run()
    assert opened == [("table_description", d["asset_id"])]


def test_evidence_reads_as_words() -> None:
    said = evidence_words.said
    assert said("inherited from a.b.c (1:1 lineage)") == "Taken from a.b.c, which this column is made from."
    assert said("source status: published, version 1") == "That meaning was approved."
    assert said("drafted with the meanings of 1 columns") == "Gaia read the meanings of 1 column first."
    assert (
        said("distinct_count 9 with unique_ratio 1.0")
        == "9 different values, and 100% of the rows have their own value"
    )
    assert said("null_pct 0.125") == "12.5% blank" and said("no null values") == "no blanks"
    got = evidence_words.table_lines(
        [
            "Keys",
            "Approved column meanings",
            "upstream_tables list",
            "row_count",
            "The rows are told apart by a, b together, not by one of them",
        ]
    )
    assert got == [
        "The rows are told apart by a, b together, not by one of them",
        "Gaia wrote this from what tells its rows apart, what its columns mean, the tables it is made from and how "
        "many rows it has.",
    ]


def test_an_approved_key_opens_from_its_table(g, admin) -> None:
    k = next(
        r for r in admin.waiting(["table_key"]) if r.get("kind") != "foreign" and r["status"] == "proposed"
    )
    seen = admin.table_description(k["asset_id"])
    assert seen["key_id"] is None and seen["key_waits"] == k["key_id"]
    admin.approve("table_key", k["key_id"])
    assert admin.table_description(k["asset_id"])["key_waits"] is None
    assert admin.table_description(k["asset_id"])["key_id"] == k["key_id"]
    admin.retire_item("table_key", admin.table_description(k["asset_id"])["key_id"], "Not the key.")
    assert admin.table_description(k["asset_id"])["key_id"] is None


def test_keep_in_sync_counts_what_waits_and_what_is_not_published(g, admin) -> None:
    """The step said that 2 changed when nothing was left, and that the catalog matches while items weren't in it."""
    from gaia.ui import steps

    def told() -> str:
        return next(s.status for s in admin.steps("core") if s.key == "sync")

    row = next(r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed")
    iid = str(row["meaning_id"])
    admin.approve("column_meaning", iid)
    before = {k: len(v) for k, v in admin.to_catalog().items()}
    g.store.update("gaia_column_meanings", {"status": "approved"}, {"meaning_id": iid, "is_current": True})
    said = steps.not_there_yet(admin)
    assert said.startswith("What Gaia published is unchanged. ") and "in the catalog yet" in said
    assert f"{before['waiting'] + 1} approved item" in said
    g.store.update("gaia_column_meanings", {"status": "published"}, {"meaning_id": iid, "is_current": True})
    if not before["waiting"] and not before["failed"]:
        assert steps.not_there_yet(admin) == ""
    g.publisher.set_column_comment(
        AssetRef.parse(row["asset_id"]), str(row["column_name"]), "Somebody else's words."
    )
    detect_drift(g)
    n = len(admin.outside_changes())
    assert n and str(n) in told()
    for ev in admin.outside_changes():  # answered: nothing is left to count
        admin.reject(str(ev["entity_type"]), str(ev["entity_id"]), "The approved text is right")
    assert not admin.outside_changes() and "changed" not in told()


def test_a_table_without_an_approved_name_says_which_one_waits(g, admin) -> None:
    row = admin.name_draft(MSTR)
    assert row and row["business_name"]
    admin.approve("table_meaning", MSTR)
    assert admin.name_draft(MSTR) is None


def test_a_rejected_change_says_that_the_approved_one_stays(g, admin) -> None:
    from gaia.ui import screens

    row = next(r for r in admin.waiting(["column_meaning"]) if r["status"] == "proposed")
    iid = str(row["meaning_id"])
    admin.reject("column_meaning", iid, "Wrong")
    assert screens.back_in_use(admin, "column_meaning", iid) == ""
    admin.reopen_item("column_meaning", iid)
    admin.approve("column_meaning", iid)
    assert "stays in use" in screens.back_in_use(admin, "column_meaning", iid)
