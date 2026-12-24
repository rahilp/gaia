"""D-218: the box on Home understands connecting, fixing, matching and protecting data, for any kind of record."""

from __future__ import annotations

import pytest

from gaia.domain.intent import GoalType
from gaia.services.intent.keywords import classify


@pytest.mark.parametrize(
    ("said", "goal"),
    [
        ("Connect our Salesforce", GoalType.CONNECT),
        ("My ERP isn't in Databricks yet", GoalType.CONNECT),
        ("Fix the bad values in crm.mbr_mstr", GoalType.FIX),
        ("Find the same customers across systems", GoalType.MATCH),
        ("match suppliers between the two ERPs", GoalType.MATCH),
        ("Hide personal data from analysts", GoalType.PROTECT),
        ("who can see salaries", GoalType.PROTECT),
        ("Check data quality on crm.mbr_mstr", GoalType.QUALITY),
    ],
)
def test_plain_words_find_the_goal(said: str, goal: GoalType) -> None:
    assert classify(said)[0] is goal


def test_totals_that_do_not_match_are_a_question_not_a_matching_job() -> None:
    for said in ("why don't these totals match", "the two reports do not match"):
        assert classify(said)[0] is not GoalType.MATCH
