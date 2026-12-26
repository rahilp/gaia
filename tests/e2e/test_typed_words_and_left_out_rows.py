"""What a person types stays with the item it is about and is still there when they come back, a correction counts
every row it changes, and a rule shows the rows it leaves out before anyone approves its formula."""

from __future__ import annotations

from typing import Any

import pytest
from test_corrections import not_personal, rule, world  # noqa: F401
from test_questions_e2e import ENGINEER, T, _draft
from test_review_place import _open, _words, g  # noqa: F401

from gaia.domain import Actor
from gaia.domain.business_rules import BusinessRule, RuleInput
from gaia.jobs.core import job_profile, job_setup
from gaia.jobs.quality import job_run
from gaia.services import business_rules as br
from gaia.services import items, leftout, rule_counts
from gaia.services.review import AlreadyDecided
from gaia.ui.model import AppModel


def _meaning(g: Any, col: str) -> dict[str, Any]:  # noqa: F811
    return g.store.select("gaia_column_meanings", {"asset_id": T, "column_name": col, "is_current": True})[0]


def _box(at: Any, label: str) -> Any:
    return next(x for x in [*at.text_input, *at.text_area] if x.label == label)


def _press(at: Any, label: str) -> None:
    next(b for b in at.button if b.label == label).click().run()
    assert not at.exception, at.exception


# Typed words ------------------------------------------------------------------------------------------------
def test_a_note_and_a_reason_stay_with_the_item_they_were_typed_for(g) -> None:  # noqa: F811
    at = _open(g, "Review item", {"item": ("column_meaning", str(_meaning(g, "city")["meaning_id"]))})
    said = {
        "Note (optional)": "Only for city",
        "Why is it wrong?": "City is wrong",
        "What do you want to know? (optional)": "Which city?",
    }
    for label, words in said.items():
        _box(at, label).set_value(words)
    at.run()
    at.session_state["item"] = ("column_meaning", str(_meaning(g, "state")["meaning_id"]))
    at.run()
    assert not at.exception, at.exception
    assert {label: _box(at, label).value for label in said} == dict.fromkeys(said, "")
    # and it is still there on the one it is about
    at.session_state["item"] = ("column_meaning", str(_meaning(g, "city")["meaning_id"]))
    at.run()
    assert {label: _box(at, label).value for label in said} == said


def _come_and_go(name: str) -> None:
    import streamlit as st

    from gaia.ui import screens

    screens._run().clear()
    screens._hold_typed()  # as at the start of every run of the app
    if st.session_state.get("away"):
        st.text("Another page")
    else:
        screens.render(name)


@pytest.mark.parametrize(
    ("page", "boxes"),
    [
        ("Review item", ["Description", "Name"]),
        ("Review queue", ["Description", "Name"]),
        ("Glossary", ["Term", "Definition", "Synonyms (optional)", "Owner (optional)"]),
        ("Business rules", ["Paste it here"]),
    ],
)
def test_the_last_words_typed_are_there_after_another_page(g, page, boxes) -> None:  # noqa: F811
    from streamlit.testing.v1 import AppTest

    job_setup(g, "semantics")
    for r in g.store.select("gaia_column_meanings", {"status": "needs_owner"}):
        AppModel(g, Actor(name=g.admin_principal())).approve("column_meaning", r["meaning_id"])
    at = AppTest.from_function(_come_and_go, args=(page,), default_timeout=180)
    at.session_state["act_as"] = g.admin_principal()
    at.session_state["item"] = ("column_meaning", str(_meaning(g, "city")["meaning_id"]))
    at.run()
    assert not at.exception, at.exception
    for label in boxes:
        _box(at, label).set_value(f"mine for {label}")
    at.session_state["away"] = True  # the click on the menu brings the last box along
    at.run().run()  # a box in a fragment draws only its own part of the page the first time
    assert not at.exception and [x.value for x in at.text] == ["Another page"]
    at.session_state["away"] = False
    at.run()
    assert not at.exception, at.exception
    assert [_box(at, label).value for label in boxes] == [f"mine for {label}" for label in boxes]


def test_undo_after_changing_a_draft_keeps_the_persons_words_in_the_box(g) -> None:  # noqa: F811
    row = _meaning(g, "city")
    at = _open(g, "Review item", {"item": ("column_meaning", str(row["meaning_id"]))})
    _box(at, "Description").set_value("The city the member lives in.").run()
    _press(at, "Save and approve")
    assert _meaning(g, "city")["description"] == "The city the member lives in."
    _press(at, "Undo")
    now = _meaning(g, "city")
    assert now["status"] == "proposed" and now["description"] == row["description"]  # the draft is Gaia's
    assert "What you wrote is still filled in." in _words(at)
    at.session_state["item"] = ("column_meaning", str(row["meaning_id"]))
    at.run()
    assert _box(at, "Description").value == "The city the member lives in."


# Decisions --------------------------------------------------------------------------------------------------
def test_a_decision_can_be_undone_on_the_page_the_item_was_opened_from(g) -> None:  # noqa: F811
    job_setup(g, "semantics")
    row = _meaning(g, "city")
    key = ("column_meaning", str(row["meaning_id"]), int(row["version"]))
    AppModel(g, Actor(name=g.admin_principal())).approve(*key[:2])
    last = {"text": "Approved: City.", "decided": [key], "on": "Glossary", "rejected": False}
    at = _open(g, "Glossary", {"_at": "Glossary", "item_undo": last})
    assert "Approved: City." in _words(at)
    _press(at, "Undo")
    assert _meaning(g, "city")["status"] == "proposed"
    assert "Undone. It waits for your decision again." in _words(at)


def _old_page(iid: str) -> None:
    """A page drawn before someone else decided: its button is still there."""
    import streamlit as st

    from gaia.ui import screens

    screens._header("Meanings")
    if st.button("Approve"):
        screens._guard(screens._model().approve, "column_meaning", iid)


def test_something_decided_in_another_tab_says_who_and_when(g) -> None:  # noqa: F811
    from streamlit.testing.v1 import AppTest

    iid = str(_meaning(g, "city")["meaning_id"])
    AppModel(g, Actor(name=ENGINEER)).approve("column_meaning", iid)
    at = AppTest.from_function(_old_page, args=(iid,), default_timeout=180)
    at.session_state["act_as"] = g.admin_principal()
    at.run()
    _press(at, "Approve")
    assert not at.error
    (said,) = [x.value for x in at.info]
    assert said.startswith(f"{ENGINEER} already approved this, ") and "Nothing was saved now." in said
    at.run()
    assert not at.info  # said once
    m = AppModel(g, Actor(name=g.admin_principal()))
    with pytest.raises(AlreadyDecided, match="already approved by"):
        m.reject("column_meaning", iid, "No")


def test_after_the_last_question_every_waiting_meaning_is_counted(g) -> None:  # noqa: F811
    for r in g.store.select("gaia_column_meanings", {"status": "needs_owner"}):
        AppModel(g, Actor(name=g.admin_principal())).approve("column_meaning", r["meaning_id"])
    _draft(g, "unsure")
    said = _words(_open(g, "Review queue"))
    assert (
        "Every question about your columns is answered. 4 column meanings still wait for a decision below"
        in said
    )
    assert "needs you where the data" not in said


# Rows -------------------------------------------------------------------------------------------------------
def test_a_correction_counts_every_row_it_changes_and_shows_the_zeros_it_adds(world) -> None:  # noqa: F811
    from gaia.ui.steps import _added_zeros

    t = world.table("t_n.t", "SELECT id, CAST(1000 + id % 20 AS STRING) AS code FROM range(60)")
    m = world.start()
    rid = rule(m, t, "pattern", "code", {"regex": r"^\d{5}$"})
    job_run(m.g)
    row = m.propose_correction(rid, "tidy", {"steps": ["pad_zeros:5"]})
    d = m.item("dq_correction", str(row["correction_id"]))
    assert sum(p["rows"] for p in d["preview"]) < 60  # only the most common values
    assert d["rows_total"] == 60 and "_gaia_total" not in d["rows"][0]

    pads = {"steps": ["trim", "pad_zeros:5"]}
    assert _added_zeros("9999", "99999", pads) == "09999" and _added_zeros("999", "99999", pads) == "00999"
    assert _added_zeros("1234", "01234", pads) == "01234"  # nothing is hidden
    assert _added_zeros("9999", "99999", {"steps": ["trim"]}) == "99999"


def test_a_filter_rule_shows_the_rows_it_leaves_out_before_its_formula_is_approved(world) -> None:  # noqa: F811
    t = world.table(
        "t_f.orders", "SELECT id, IF(id < 3, 'TEST', IF(id = 3, NULL, 'REAL')) AS kind FROM range(10)"
    )
    m = world.start()
    job_profile(m.g)
    not_personal(m, t)
    real = BusinessRule(
        name="Real orders",
        statement="Only real orders count.",
        rule_type="filter",
        expression_sql="{kind} = 'REAL'",
        inputs=[RuleInput(name="kind", term="Kind", column=f"{t}.kind")],
    )
    rid = str(br.propose_rule(m.g.store, real, actor="eng")["rule_id"])
    m.approve("business_rule", rid)  # the words leave nothing out yet
    with pytest.raises(leftout.LookFirst) as x:
        m.approve("business_rule", rid)
    (seen,) = x.value.parts
    assert seen.total == 4 and {r["id"] for r in seen.rows or []} == set("0123")  # a blank one too
    assert seen.masked and items.get_current(m.g.store, "business_rule", rid)["status"] == "proposed"
    with x.value.agreed():
        m.approve("business_rule", rid)
    assert items.get_current(m.g.store, "business_rule", rid)["status"] in ("approved", "published")
    assert m.rows_left_out("business_rule", rid)[0].total == 4  # and afterwards

    # a rule Gaia can't try by itself isn't stuck: the window says so
    two = {
        "rule_type": "filter",
        "expression_sql": "{a} = {b}",
        "inputs_json": items.dumps([{"name": "a", "column": f"{t}.id"}, {"name": "b", "column": "c.s.t.id"}]),
    }
    with pytest.raises(rule_counts.CantCount, match="more than one table"):
        rule_counts.left_out(m.g, two)
    with pytest.raises(leftout.CantTell):
        leftout.parts(m.g, "business_rule", two)


def test_the_query_to_copy_names_the_catalog(world) -> None:  # noqa: F811
    t = world.table("t_q.t", "SELECT id, IF(id = 1, NULL, 'x') AS v FROM range(5)")
    m = world.start()
    rid = rule(m, t, "not_null", "v", {})
    cat, sch, tab = t.split(".")
    assert f"FROM `{cat}`.`{sch}`.`{tab}`" in m.failing_query(rid, full=True)
