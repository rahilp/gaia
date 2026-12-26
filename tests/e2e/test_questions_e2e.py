"""D-217 in the app: one question for the columns asked the same thing, answered for some of them, by two
people, with the place kept between visits."""

from __future__ import annotations

import re
from typing import Any

import pytest

from gaia.domain import questions as q
from gaia.jobs.core import job_setup
from gaia.services import items

OWNER = "crm-stewards@crunchyfit.example"
SECOND = "second.steward@crunchyfit.example"
ENGINEER = "data-engineers@crunchyfit.example"
T = "gaia_demo.crm.members"
SECRET = "Garcia-Lopez"


def _draft(
    g: Any, col: str, *, unclear: bool = False, blank: str = "", hidden: bool = False
) -> dict[str, Any]:
    question = q.compose(
        None,
        unclear=q.UNCLEAR_QUESTION.format(column=col) if unclear else None,
        blank=q.BLANK_QUESTION.format(values=blank, column=col) if blank else None,
        hidden=hidden,
    )
    row = {
        "asset_id": T,
        "column_name": col,
        "data_type": "string",
        "business_name": f"Guess {col}",
        "description": f"Gaia thinks {col} is something.",
        "semantic_type": "code",
        "unit": None,
        "pii": "none",
        "alternatives_json": "[]",
        "question_for_owner": question,
        "status": "needs_owner" if question else "proposed",
        "confidence": 0.95 if not unclear else 0.6,
        "evidence_json": items.dumps([q.UNCLEAR_NOTE] if unclear else []),
        "rationale": None,
        "proposed_by": "ai:fake",
        "proposed_at": items.now(),
        "assigned_role": "owner" if question else "engineer",
        "assigned_to": OWNER if question else None,
        "reviewer": None,
        "reviewed_at": None,
        "review_note": None,
        "published_at": None,
        "published_hash": None,
        "publish_error": None,
    }
    return items.add_version(
        g.store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose"
    )


@pytest.fixture()
def g(gaia_local: Any) -> Any:
    g = gaia_local
    job_setup(g, "core")
    g.store.insert(
        "gaia_roles",
        [
            {
                "principal": SECOND,
                "principal_type": "user",
                "role": "owner",
                "scope_pattern": "gaia_demo.crm.*",
                "created_by": "t",
                "created_at": items.now(),
            }
        ],
    )
    for col in ("mdvis", "lfam", "idp"):
        _draft(g, col, unclear=True)
    for col in ("apellidos", "nota"):
        _draft(g, col, hidden=True)
    for col in ("dep_delay", "lg"):
        _draft(g, col, blank="NA")
    _draft(g, "city")
    # a profile with a real value in a column Gaia hides: it must not reach the question
    prof = {"column_name": "apellidos", "data_type": "string", "top_values": [{"value": SECRET, "count": 3}]}
    g.store.insert(
        "gaia_profiles",
        [
            {
                "asset_id": T,
                "column_name": "apellidos",
                "profile_json": items.dumps({**prof, "sensitive": True}),
                "profiled_at": items.now(),
            },
            {
                "asset_id": T,
                "column_name": "lg",
                "profile_json": items.dumps(
                    {
                        **prof,
                        "column_name": "lg",
                        "sensitive": False,
                        "top_values": [{"value": "AL", "count": 9}],
                    }
                ),
                "profiled_at": items.now(),
            },
        ],
    )
    return g


def _screen() -> None:
    from gaia.ui import screens, workbench

    screens._run().clear()  # as the app does at the start of every run
    workbench.meanings_review(screens._model(), "t")


def _app(g: Any, monkeypatch: Any, who: str, *, opened: bool = True) -> Any:
    """``opened``: every question is open, so all of them can be read at once. Otherwise only the first is."""
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    from gaia.ui import questions as panel
    from gaia.ui import screens

    if opened:
        monkeypatch.setattr(
            panel, "_fold", lambda label, first, k: (st.expander(label, expanded=first), True)
        )

    def get() -> Any:
        return g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(_screen, default_timeout=180)
    at.session_state["act_as"] = who
    at.run()
    assert not at.exception, at.exception
    return at


def _words(at: Any) -> str:
    return " ".join(str(x.value) for x in at.markdown)


def _folds(at: Any) -> list[str]:
    return [x.label for x in at.expander]


def _button(at: Any, label: str) -> Any:
    return next(b for b in at.button if b.label == label)


def _group(b: Any) -> bool:
    """A button for the columns picked, not a row's own."""
    # A row names its column in the help. The keys hold hashes of random ids, so they can read like anything.
    return not b.help and b.label in ("These guesses are right", "Not personal", "Personal")


def _own(at: Any, label: str, col: str) -> Any:
    """The button of one row. Its help names the column."""
    return next(b for b in at.button if b.label == label and str(b.help).endswith(col))


def _now(g: Any, col: str) -> dict[str, Any]:
    return g.store.select("gaia_column_meanings", {"asset_id": T, "column_name": col, "is_current": True})[0]


def test_one_question_for_the_columns_asked_the_same_thing(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER)
    assert _folds(at) == [  # whether a column may be shown comes before what it means
        "Are 2 columns in crm.members personal data?",
        "What do 3 column names in crm.members mean?",
        "Does NA mean “no value” in 2 columns of crm.members?",
    ]
    words = _words(at)
    assert "Gaia has 3 questions for you" in words and "Answered for 0 of 7 columns" in words
    assert "Gaia’s guess" in words and "Guess mdvis" in words
    # a hidden column shows no value, not even its shape; one that may be shown does
    assert SECRET not in words and "Aaaaaa" not in words and "Hidden" in words and "AL" in words
    # who was shown values is written down, once for each question, and only for the columns shown
    logged = g.store.select("gaia_access_log", {"purpose": "question_values"})
    assert logged and {r["asset_id"] for r in logged} == {T}
    assert "apellidos" not in "".join(str(r["columns_json"]) for r in logged)
    # the columns a question covers aren't listed a second time below it
    assert "7 waiting" not in words
    # nothing is picked for a guess or for personal data until the person picks it
    picks = {m.label: m.value for m in at.multiselect}
    assert picks["Which guesses are right?"] == []
    several = [b for b in at.button if b.label in ("These guesses are right", "Not personal") and _group(b)]
    assert [b.disabled for b in several] == [True, True]


def test_answer_some_stop_and_a_second_person_goes_on(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER)
    next(m for m in at.multiselect if m.label == "Which guesses are right?").set_value(["mdvis", "idp"]).run()
    _button(at, "These guesses are right").click().run()
    assert not at.exception, at.exception
    done = ("approved", "published")  # the demo publishes on approval
    assert _now(g, "mdvis")["status"] in done and _now(g, "idp")["status"] in done
    assert _now(g, "lfam")["status"] == "needs_owner"
    words = _words(at)
    assert "Approved Gaia’s guess for 2 columns." in words and "Answered for 2 of 7 columns" in words
    # one column of that question is left: it is asked alone now, in the list
    assert _folds(at)[0] == "Are 2 columns in crm.members personal data?"
    hidden = next(m for m in at.multiselect if m.label == "Which ones does your answer apply to?")
    assert hidden.value == []  # "not personal" is never the answer by default
    hidden.set_value(["nota"]).run()
    next(b for b in at.button if b.label == "Not personal" and _group(b)).click().run()
    assert _now(g, "nota")["question_for_owner"] is None and _now(g, "nota")["status"] == "proposed"
    assert q.HIDDEN_QUESTION in _now(g, "apellidos")["question_for_owner"]  # not picked: still asked

    # another person opens the page later: the same progress, and the next open question first
    other = _app(g, monkeypatch, SECOND)
    words = _words(other)
    assert "Answered for 3 of 7 columns" in words
    assert _folds(other)[0] == "Does NA mean “no value” in 2 columns of crm.members?"
    assert other.multiselect[0].value == ["dep_delay", "lg"]
    _button(other, "NA means no value").click().run()
    assert not other.exception, other.exception
    assert f"{SECOND} said NA means there is no value here" in items.loads(_now(g, "lg")["evidence_json"])
    assert "Answered for 5 of 7 columns" in _words(other)

    # the first person comes back: the answers are there, and one can be opened again
    back = _app(g, monkeypatch, OWNER)
    assert "Answers given (3)" in _folds(back)
    next(b for b in back.button if b.label == "Ask again").click().run()
    assert not back.exception, back.exception
    assert "Answered for 4 of 7 columns" in _words(back)
    audit = [a["action"] for a in g.store.select("gaia_audit_log", {"entity_type": "column_meaning"})]
    assert (
        sum(a.startswith("answer:") for a in audit) == 3
        and sum(a.startswith("ask_again:") for a in audit) == 1
    )


def test_not_knowing_moves_the_question_to_the_end_and_decides_nothing(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER)
    next(
        b for b in at.button if b.label == "I don’t know any of these"
    ).click().run()  # the first question: personal data
    assert not at.exception, at.exception
    assert (
        q.HIDDEN_QUESTION in _now(g, "nota")["question_for_owner"]
        and "know" in _now(g, "nota")["review_note"]
    )
    assert _folds(at)[0] == "What do 3 column names in crm.members mean?"  # the next one they may know
    assert _folds(at)[2] == "Are 2 columns in crm.members personal data?  ·  You said you don’t know"


def test_a_guess_for_a_hidden_column_cant_be_marked_right_before_the_personal_question(
    g, monkeypatch
) -> None:
    from gaia.domain.review import Actor
    from gaia.services import questions as qs
    from gaia.services.review import ReviewService

    _draft(g, "zper", unclear=True, hidden=True)
    at = _app(g, monkeypatch, OWNER)
    guesses = next(m for m in at.multiselect if m.label == "Which guesses are right?")
    assert "zper" not in guesses.options and "mdvis" in guesses.options
    assert "Say first whether it is personal data" in _words(at)
    out = qs.confirm(ReviewService(g.store), Actor(name=OWNER), [_now(g, "zper")["meaning_id"]])
    assert not out.done and out.kept == {"zper": q.FIRST} and _now(g, "zper")["status"] == "needs_owner"


def test_when_everything_is_answered_the_page_says_so(g, monkeypatch) -> None:
    from gaia.domain.review import Actor
    from gaia.services.review import ReviewService

    rv = ReviewService(g.store)
    for r in g.store.select("gaia_column_meanings", {"asset_id": T, "is_current": True}):
        if r["status"] == "needs_owner":
            said = (
                {"pii": "none"} if q.asks_if_hidden(r["question_for_owner"]) else None
            )  # has to be answered
            rv.approve("column_meaning", r["meaning_id"], Actor(name=OWNER), edits=said)
    at = _app(g, monkeypatch, OWNER)
    assert "All questions about your columns are answered" in _words(
        at
    ) and "Answered for 7 of 7 columns" in _words(at)


def test_what_gaia_only_guesses_is_said_when_no_question_is_left(g, monkeypatch) -> None:
    """The page said that every question was answered above drafts Gaia was 60% sure of."""
    g.store.update("gaia_column_meanings", {"status": "approved"}, {"asset_id": T, "status": "needs_owner"})
    g.store.update("gaia_column_meanings", {"confidence": 0.6}, {"asset_id": T, "column_name": "city"})
    words = _words(_app(g, monkeypatch, g.admin_principal()))
    assert "Every question about your columns is answered" not in words
    assert "Gaia has no more questions, but it isn't sure about one column meaning" in words
    assert "Its best guess stands in each draft below, for you to approve or change" in words
    assert "This is Gaia's best guess" in words and "Gaia recommends approving it if" in words


def test_each_question_says_what_is_wrong_why_it_matters_and_what_to_do(g, monkeypatch) -> None:
    words = _words(_app(g, monkeypatch, OWNER))
    for said in ("The problem", "Why it matters", "What to do"):
        assert words.count(said) == 3
    assert "choose <b>Personal</b> if it holds anything about a person" in words
    assert "Choose <b>Approve</b> if it is right" in words
    assert "choose <b>No value</b> if NA means nothing was filled in" in words


def test_each_column_is_approved_edited_or_rejected_on_its_own(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER)
    done = ("approved", "published")
    _own(at, "Approve", "mdvis").click().run()
    assert not at.exception, at.exception
    assert _now(g, "mdvis")["status"] in done and "Approved: mdvis." in _words(at)
    assert _now(g, "lfam")["status"] == _now(g, "idp")["status"] == "needs_owner"  # nothing else was decided
    _button(at, "Undo").click().run()
    assert _now(g, "mdvis")["status"] == "needs_owner"

    _own(at, "Edit", "lfam").click().run()
    next(x for x in at.text_input if x.label == "Column name in business terms").set_value("Family size")
    next(x for x in at.text_area if x.label == "What does it hold?").set_value("Its logarithm")
    at.run()
    _button(at, "Save and approve").click().run()
    assert not at.exception, at.exception
    now = _now(g, "lfam")
    assert (
        now["status"] in done
        and now["business_name"] == "Family size"
        and now["description"] == "Its logarithm"
    )
    assert now["semantic_type"] == "other"  # nothing of the guess stays

    _own(at, "Reject", "idp").click().run()
    _button(at, "Reject it").click().run()  # a reason first
    assert (
        any("Enter a reason first" in w.value for w in at.warning) and _now(g, "idp")["status"] != "rejected"
    )
    next(x for x in at.text_input if x.label == "Reason for rejecting").set_value("No idea").run()
    _button(at, "Reject it").click().run()
    assert not at.exception, at.exception
    assert _now(g, "idp")["status"] == "rejected" and "Rejected: idp." in _words(at)
    _button(at, "Undo").click().run()
    assert _now(g, "idp")["status"] == "needs_owner"


def test_each_column_is_personal_or_not_and_empty_or_not_on_its_own(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER)
    _own(at, "Personal", "apellidos").click().run()
    assert not at.exception, at.exception
    assert _now(g, "apellidos")[
        "pii"
    ] == "likely" and "Marked as personal: apellidos. To undo, see" in _words(at)
    assert q.HIDDEN_QUESTION in _now(g, "nota")["question_for_owner"]
    _own(at, "Real value", "lg").click().run()
    assert f"{OWNER} said NA is a real value here" in items.loads(_now(g, "lg")["evidence_json"])
    assert _now(g, "dep_delay")["question_for_owner"]


def test_a_guess_for_a_hidden_column_takes_the_personal_answer_first_on_its_own_row(g, monkeypatch) -> None:
    _draft(g, "zper", unclear=True, hidden=True)
    at = _app(g, monkeypatch, OWNER)
    assert not [b for b in at.button if b.label == "Approve" and str(b.help).endswith("zper")]
    _own(at, "Not personal", "zper").click().run()
    assert not at.exception, at.exception
    assert q.HIDDEN_QUESTION not in _now(g, "zper")["question_for_owner"]
    _own(at, "Approve", "zper").click().run()
    assert _now(g, "zper")["status"] in ("approved", "published")


def test_a_question_that_is_closed_draws_none_of_its_buttons(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER, opened=False)
    assert len(_folds(at)) == 3
    assert {b.label for b in at.button} >= {"Personal", "Not personal"}
    assert "Approve" not in {b.label for b in at.button}


def test_a_long_question_shows_its_columns_a_part_at_a_time(g, monkeypatch) -> None:
    for n in range(30):
        _draft(g, f"q{n:02}x", unclear=True)
    at = _app(g, monkeypatch, OWNER)
    assert sum(b.label == "Approve" for b in at.button) == 25
    assert "q29x" not in _words(at)
    logged = "".join(
        str(r["columns_json"]) for r in g.store.select("gaia_access_log", {"purpose": "question_values"})
    )
    assert "q29x" not in logged  # what isn't drawn wasn't seen
    _button(at, "Show 8 more of 8").click().run()
    assert sum(b.label == "Approve" for b in at.button) == 33


def test_only_an_engineer_can_send_a_question_on(g, monkeypatch) -> None:
    from gaia.domain.review import Actor
    from gaia.ui.model import AppModel

    rows = [_now(g, "mdvis")]
    assert AppModel(g, Actor(name=ENGINEER)).can_hand_on(rows)
    assert not AppModel(g, Actor(name=OWNER)).can_hand_on(rows)
    assert not any(b.label == "Send" and "_q_" in b.key for b in _app(g, monkeypatch, OWNER).button)


def test_questions_about_one_column_each_stay_in_the_box_until_answered(g, monkeypatch) -> None:
    g.store.update(
        "gaia_column_meanings",
        {"status": "rejected"},
        {"asset_id": T, "column_name": ["mdvis", "lfam", "nota", "lg"]},
    )
    at = _app(g, monkeypatch, OWNER)
    assert "Gaia has 3 questions for you" in _words(at)
    assert "3 questions about one column each" in [x.label for x in at.expander]

    def asked() -> set[str]:  # D-256: each has its own buttons, whichever question it asks
        return {m[1] for b in at.button if (m := re.match(r".*_q_alone_([0-9a-f]{8})_", str(b.key)))}

    assert len(asked()) == 3
    said = _words(at)
    assert (
        len(
            re.findall(
                "Gaia asks because|The name and the values don|This text can also be a real value|No comment, query or approved meaning confirms",
                said,
            )
        )
        == 3
        and said.count("Gaia recommends: ") == 2
    )  # the third is its guess
    next(b for b in at.button if b.label == "Approve" and "_q_alone_" in b.key).click().run()
    assert not at.exception, at.exception
    assert len(asked()) == 2


def test_the_answer_for_several_never_picks_a_column_that_isnt_on_the_screen(g, monkeypatch) -> None:
    for n in range(30):
        _draft(g, f"z{n:02}x", blank="NA")
    at = _app(g, monkeypatch, OWNER)
    assert max(len(m.value) for m in at.multiselect) == 25


def test_a_click_on_a_guess_that_changed_since_it_was_drawn_approves_nothing(g, monkeypatch) -> None:
    at = _app(g, monkeypatch, OWNER)
    now = _now(g, "mdvis")
    items.add_version(g.store, "column_meaning", now, {**now, "business_name": "Something else"},
                      actor="job", actor_type="service", action="propose:link")  # fmt: skip
    _own(at, "Approve", "mdvis").click().run()
    assert not at.exception, at.exception
    assert _now(g, "mdvis")["status"] == "needs_owner" and "Something else" in _words(at)


def test_what_a_model_writes_cant_put_a_link_or_a_picture_on_the_page(g, monkeypatch) -> None:
    now = _now(g, "mdvis")
    bad = "Total.\n\n[Open it](https://example.com/login) ![x](https://example.com/p.png)\n\n# BIG"
    g.store.update("gaia_column_meanings", {"description": bad}, {"meaning_id": now["meaning_id"]})
    at = _app(g, monkeypatch, OWNER)
    row = next(str(x.value) for x in at.markdown if "Open it" in str(x.value))
    assert "\n" not in row and row.startswith("<div")  # one block of HTML, which Markdown leaves alone


def test_the_questions_stay_where_they_are_while_someone_answers(g, monkeypatch) -> None:
    # a key uses mdvis, so its question comes first, until mdvis is answered
    g.store.insert("gaia_table_keys", [{
        "key_id": "k", "asset_id": T, "kind": "primary", "columns_json": '["mdvis"]', "status": "proposed",
        "checks_json": "{}", "version": 1, "is_current": True,
    }])  # fmt: skip
    at = _app(g, monkeypatch, OWNER)
    before = [x.split(" ", 1)[0] for x in _folds(at)]
    assert before == ["What", "Are", "Does"]
    _own(at, "Approve", "mdvis").click().run()
    assert not at.exception, at.exception
    assert [x.split(" ", 1)[0] for x in _folds(at)] == before
    assert _folds(at)[0] == "What do 2 column names in crm.members mean?"
    # a new visit starts with what is most urgent now
    assert _folds(_app(g, monkeypatch, OWNER))[0].startswith("Are 2 columns")
