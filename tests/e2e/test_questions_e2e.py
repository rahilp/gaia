"""D-217 in the app: one question for the columns asked the same thing, answered for some of them, by two
people, with the place kept between visits."""

from __future__ import annotations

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


def _app(g: Any, monkeypatch: Any, who: str) -> Any:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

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
    assert [b.disabled for b in at.button if b.label in ("These guesses are right", "Not personal")] == [
        True,
        True,
    ]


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
    hidden = next(m for m in at.multiselect if m.label == "Which ones is your answer for?")
    assert hidden.value == []  # "not personal" is never the answer by default
    hidden.set_value(["nota"]).run()
    _button(at, "Not personal").click().run()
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
    next(b for b in at.button if b.label == "I don’t know").click().run()  # the first question: personal data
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
    assert "Every question is answered" in _words(at) and "Answered for 7 of 7 columns" in _words(at)
