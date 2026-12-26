"""Help on every page (D-282): the written help matches the app, and the chat never says more than it."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.llm.gateway import AIFailed, BudgetExceeded
from gaia.services import help as svc
from gaia.services.help_content import GENERAL, PAGES, WORDS
from gaia.ui import help_panel, screens, settings_page

SRC = Path(__file__).parents[2] / "src" / "gaia"
GUIDE = screens._guide()


# The written help and the app -------------------------------------------------------------------------------
def test_every_page_has_help() -> None:
    assert set(screens.SCREEN_FNS) - {"Help"} == set(PAGES)
    for name, page in PAGES.items():
        assert page.title in (screens.TITLES.get(name, name), name)
        assert page.what and (page.do or page.steps), name
        assert set(page.words) <= set(WORDS), name


def test_every_section_of_settings_has_help() -> None:
    slugs = {s for group in settings_page.GROUPS.values() for s in group} - {"demo"}
    assert slugs <= set(PAGES["Settings"].steps)
    for slug in slugs:
        assert PAGES["Settings"].steps[slug].title == settings_page.PAGES[slug][0]


def test_the_help_names_only_what_is_on_a_screen() -> None:
    app = "\n".join(
        f.read_text()
        for d in ("ui", "services", "domain")
        for f in (SRC / d).rglob("*.py")
        if f.name not in ("help_content.py", "help.py")
    )
    said = [a for _, a in GENERAL]
    for p in PAGES.values():
        said += [p.what, *p.do, *(a for _, a in p.asked), *(x for s in p.steps.values() for x in s.do)]
    labels = {b for text in said for b in re.findall(r"\*\*(.+?)\*\*", text)}
    alike = app.replace("’", "'")
    assert labels and not [b for b in sorted(labels) if b.replace("’", "'") not in alike]


# Answers without AI -----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("asked", "page", "has"),
    [
        ("How do I undo an approval?", "Review queue", "**Undo**"),
        ("can gaia change my data", "Home", "never"),
        ("how can I take back something I approved?", "Review queue", "**Undo**"),
        ("rows went missing after the join", "Mapping workbench", "leaves rows out"),
        ("why can't I see mapping", "Home", "role"),
        ("what is a business key", "Home", "order number"),
        ("gaia got a description wrong", "Asset", "**Edit**"),
        ("how do I bring in salesforce", "Home", "**Connect a system**"),
        ("why can't I press generate and check?", "Mapping workbench", "two things"),
        ("can other people see our customers' emails?", "Governance", "until a mask"),
        ("my job failed", "Run", "Gaia already tried again"),
        ("what is this page?", "Quality", PAGES["Quality"].what),
        ("I approved the wrong thing, how do I undo?", "Column meanings", "It works for an hour"),
        ("I pressed the wrong button", "Column meanings", "**Undo**"),
        ("Can I undo it?", "Governance", "**Propose removing it**"),
        ("Is my data sent outside our company?", "Home", "**Models and budget**"),
        ("does our data leave databricks", "Settings", "ask your Databricks admin"),
        ("how much does it cost", "Home", "Databricks bill"),
        ("how do I add a person?", "Home", "**Add someone**"),
        ("how do I log out?", "Home", "no sign-out of its own"),
        ("can I use it on my mobile", "Column meanings", "phone's browser"),
        ("what happens after I approve", "Column meanings", "within minutes"),
    ],
)
def test_the_written_help_answers(asked: str, page: str, has: str) -> None:
    got = svc.written(asked, page, GUIDE)
    assert got.how == "written" and got.text and has in got.text


def test_what_the_help_does_not_cover_is_said() -> None:
    assert svc.written("what is the weather in Paris?", "Home", GUIDE).how == "none"


def test_no_answer_is_a_raw_table() -> None:
    """A question about phones once got the source of a table in the guide."""
    assert "|" in GUIDE and not [p.title for p in svc.passages(GUIDE) if "|---" in p.text]
    masks = next(p for p in svc.passages(GUIDE) if "Column mask: People outside" in p.text)
    assert help_panel.rich(masks.text).count("<li>") >= 5


def test_what_is_this_is_answered_from_the_page_with_ai_on() -> None:
    m = Model({"found": False, "answer": "", "used": []})
    assert ask(m, "what is this?", "Quality").title == "Data quality" and not m.seen


# The chat ---------------------------------------------------------------------------------------------------
class Model:
    """A gateway that gives one answer, or fails."""

    def __init__(self, answer: Any = None, room: bool = True, **llm: Any) -> None:
        self.answer, self.room, self.seen = answer, room, list[str]()
        self.cfg = SimpleNamespace(llm=SimpleNamespace(**{"help_chat": True, "models_approved": True, **llm}))

    def gateway(self, **_: Any) -> Model:
        return self

    def room_for_extras(self) -> bool:
        return self.room

    def complete_json(self, purpose: str, rendered: Any, model: Any, **_: Any) -> Any:
        self.seen.append(rendered.user)
        if isinstance(self.answer, Exception):
            raise self.answer
        return model.model_validate(self.answer)


ASKED = "how can I take back something I approved?"


def ask(m: Model, q: str = ASKED, page: str = "Review queue") -> svc.Reply:
    return svc.ask(m, q, page=page, guide=GUIDE)


def used(q: str = ASKED) -> list[str]:
    return [svc.context(q, "Review queue", "", "", [], GUIDE)["passages"][0]["id"]]


def test_an_answer_that_rests_on_the_help_is_shown_as_ai() -> None:
    said = "Press **Undo** in the line that appears after your decision. It works for an hour."
    got = ask(Model({"found": True, "answer": said, "used": used()}))
    assert (got.how, got.text) == ("ai", said)


@pytest.mark.parametrize(
    "said",
    [
        "I've approved it for you. Press **Undo** to take back your decision.",
        "Press **Rewind everything** to undo your decision after you approve.",
        "Press **Undo** within 45 days of your decision.",
        "Bake the bread slowly, then slice tomatoes and serve chilled wine.",
        "",
    ],
)
def test_an_answer_gaia_cannot_check_is_never_shown(said: str) -> None:
    got = ask(Model({"found": True, "answer": said, "used": used()}))
    assert got.how != "ai" and got.why_written == "failed" and (not said or said not in got.text)


@pytest.mark.parametrize(
    "said",
    [
        "Done. The mask is now off and the change is approved.",
        "Done: your decision is taken back.",
        "Gaia has approved the change for you in Review changes.",
        "Your mask was removed. Go to **Governance** to see the change.",
        "The approval has been undone.",
        "Your change is now published.",
        "We've approved this change for you.",
        "I went ahead and approved the change.",
        "I already approved the change.",
        "I have now approved it. When you are ready, press **Undo**.",
    ],
)
def test_an_answer_never_reports_that_something_was_done(said: str) -> None:
    """Whoever reads it would think that it happened, and the chat can't do or see anything."""
    assert svc.says_done(said)
    got = ask(Model({"found": True, "answer": said, "used": used()}))
    assert got.how != "ai" and said not in got.text


@pytest.mark.parametrize(
    "said",
    [
        "Press **Undo** in the line that appears after your decision. It works for an hour.",
        "No. I can't approve anything for you. Open the item and press **Approve**.",
        "When you approve a mask, Gaia puts it on the table. Once it is approved, the change is published.",
        "If the mask was removed outside Gaia, you can put it back.",
        "Gaia drafts and you decide. Nothing is published without an approval.",
        "After Gaia has published it, the meaning is in Catalog Explorer.",
        "Your change is waiting until a second person approves it.",
        "An admin can turn the job on in Settings. The page shows what was changed.",
        "The mask is applied by a job. It usually takes a few minutes.",
    ],
)
def test_an_answer_that_explains_is_not_taken_for_a_report(said: str) -> None:
    assert not svc.says_done(said)


def test_the_written_help_itself_passes_as_an_explanation() -> None:
    """What a model says well sounds like the help: at most a few passages may read as a report."""
    all_of_it = svc.passages(GUIDE)
    assert not [p.title for p in all_of_it if p.question and svc.says_done(p.text)]
    assert sum(svc.says_done(p.text) for p in all_of_it) <= len(all_of_it) // 50


def test_who_sees_data_is_only_said_in_the_words_of_the_help() -> None:
    q = "who sees the real values in a masked column?"
    page = "Governance"
    ids = [p["id"] for p in svc.context(q, page, "", "", [], GUIDE)["passages"]]
    for said in (
        "Anyone can see the real values in a masked column.",
        "The people you chose see the real values in a masked column, and no approval is needed.",
    ):
        got = ask(Model({"found": True, "answer": said, "used": ids[:1]}), q, page)
        assert got.how != "ai" and said not in got.text
    said = "The people you chose see the real values in a masked column. Everyone else sees the masked value."
    assert ask(Model({"found": True, "answer": said, "used": ids[:1]}), q, page).how == "ai"


def test_steps_written_on_one_line_are_steps() -> None:
    """A real model wrote its steps like this, and their numbers were taken for facts the help doesn't have."""
    said = "1. Press **Undo** in the line after your decision. 2. After an hour, open the item. 3. Choose **Change it**."
    got = ask(Model({"found": True, "answer": said, "used": used()}))
    assert got.how == "ai" and help_panel.rich(got.text).count("<li>") == 3


def test_an_answer_must_name_what_it_read() -> None:
    assert ask(Model({"found": True, "answer": "Press **Undo**.", "used": ["made-up"]})).how != "ai"


@pytest.mark.parametrize(
    ("m", "why"),
    [
        (Model(AIFailed("down")), "failed"),
        (Model(BudgetExceeded("spent")), "budget"),
        (Model(RuntimeError("bug")), "failed"),
        (Model(room=False), "budget"),
        (Model(help_chat=False), "off"),
        (Model(models_approved=False), "off"),
    ],
)
def test_without_ai_the_written_help_answers(m: Model, why: str) -> None:
    got = ask(m)
    assert got.how != "ai" and got.why_written == why
    if why == "off" or not m.room:
        assert not m.seen


def test_no_model_is_asked_what_is_already_written_or_not_about_gaia() -> None:
    m = Model(RuntimeError("asked"))
    question, answer = PAGES["Review queue"].asked[0]
    assert ask(m, question.upper()).text == answer
    assert ask(m, "what is the weather in Paris?").how == "none"
    assert not m.seen


@pytest.mark.parametrize(
    "q",
    [
        "What was our net revenue in October?",
        "How many customers do we have?",
        "show me our sales last month",
        "who are our top 10 customers",
    ],
)
def test_a_question_for_the_data_is_told_no_without_ai(q: str) -> None:
    """The button says Ask Gaia, so people will ask it for numbers (D-282)."""
    m = Model(RuntimeError("asked"))
    got = ask(m, q)
    assert (
        got.text.startswith("No. It explains how to use Gaia")
        and "can't see your tables" in got.text
        and not m.seen
    )


@pytest.mark.parametrize(
    "q",
    [
        "how much is the AI costing us this month",
        "how many tables do we have",
        "what is a business key",
        "what are the rules we approved last week",
        "how do I see our KPIs this month",
    ],
)
def test_a_question_about_gaia_is_not_taken_for_one_about_data(q: str) -> None:
    assert not svc.of_their_data(q)


def test_personal_data_in_a_question_does_not_reach_the_model() -> None:
    m = Model({"found": False, "answer": "", "used": []})
    ask(m, "why is the approval for jane.doe@example.com waiting?")
    assert m.seen and "jane.doe" not in m.seen[0]


@pytest.mark.parametrize(
    "value",
    [
        "1980-02-03",
        "2/3/1980",
        "03.02.80",
        "Feb 3, 1980",
        "3 February 1980",
        "May 3rd 1980",
        "3-Feb-80",
        "A123456",
        "MBR-00-4711",
        "ab12345c",
        "AB12CDE",
        "00482913",
        "19800203",
    ],
)
def test_dates_and_codes_in_a_question_do_not_reach_the_model(value: str) -> None:
    m = Model({"found": False, "answer": "", "used": []})
    ask(m, f"why is the approval for the member {value} waiting?")
    assert m.seen and value not in m.seen[0] and "approval for the member (hidden) waiting?" in m.seen[0]


@pytest.mark.parametrize(
    "q",
    [
        "why do I need 2 people to approve a change?",
        "what does step 3 of 4 do in Governance?",
        "may 2 admins approve the same mask?",
        "how do I see Q3 and the last 90 days on the KPI page?",
        "why does it say 25,000 rows failed at 95% in 24 hours?",
        "does Gaia use gpt-5 or a 70b model for col2 and table1?",
        "can I undo it after 30-60 minutes, for example at 10:30?",
    ],
)
def test_a_plain_question_reaches_the_model_as_it_was_asked(q: str) -> None:
    assert svc.without_values(q) == q


def test_a_value_at_the_cut_is_hidden_too() -> None:
    q = "x" * (svc.MAX_QUESTION - 11) + " ann@example.com"
    assert "ann@" not in svc.without_values(q)


# How it is drawn --------------------------------------------------------------------------------------------
def test_text_is_never_run_as_html() -> None:
    assert help_panel.rich("**A** <script>x</script>") == "<p><b>A</b> &lt;script&gt;x&lt;/script&gt;</p>"
    assert help_panel.rich("1. One\n2. Two") == "<ol><li>One</li><li>Two</li></ol>"
    assert svc.plain("See [this](https://evil.example) or https://evil.example") == "See this or"


def test_the_step_that_is_open_comes_with_who_does_it() -> None:
    page = PAGES["Mapping workbench"]
    step = next(s for s in page.steps.values() if s.staff)
    assert "An engineer or admin does this step" in help_panel.about(page, step, False)
    assert "An engineer or admin does this step" not in help_panel.about(page, step, True)
