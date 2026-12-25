"""Guesses that answer nothing aren't approved by the first click (D-262)."""

from __future__ import annotations

import pytest

from gaia.ui.questions import says_nothing


@pytest.mark.parametrize(
    ("text", "column", "name", "empty"),
    [
        ("Coded value for company code.", "COMPANY_CODE", "Company Code", True),
        ("Category: is test.", "IS_TEST", "Is Test", True),
        ("", "X1", "", True),
        ("Customer status", "STATUS_CD", "Status", False),
        ("Gross amount before refunds", "AMT", "Amount", False),
    ],
)
def test_a_description_that_only_repeats_the_name(text: str, column: str, name: str, empty: bool) -> None:
    assert says_nothing(text, column, name) is empty


def test_an_action_that_returns_nothing_is_done() -> None:
    from gaia.ui import screens

    assert screens._guard(lambda: None) is True
    assert screens._guard(lambda: 0) == 0

    def no() -> None:
        raise ValueError("no")

    assert screens._guard(no) is None
