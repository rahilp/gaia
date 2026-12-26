"""What a pipeline's check says to people. The SQL it runs stays as it was."""

from __future__ import annotations

import pytest

from gaia.ui import check_words


def wrapped(fail: str) -> str:
    return f"NOT COALESCE({fail}, FALSE)"


@pytest.mark.parametrize(
    ("sql", "words"),
    [
        (
            wrapped("(open_date IS NOT NULL AND open_date > current_date())"),
            "open_date is empty or not after today",
        ),
        (
            wrapped("(`ts` IS NOT NULL AND `ts` > current_timestamp())"),
            "ts is empty or not after now",
        ),
        ("`gross_amount` IS NOT NULL", "gross_amount is filled in"),
        (wrapped("(`id` IS NULL)"), "id is filled in"),
        (wrapped("(`id` IS NULL OR trim(CAST(`id` AS STRING)) = '')"), "id is filled in and not blank"),
        (
            wrapped("(`st` IS NOT NULL AND CAST(`st` AS STRING) NOT IN ('A', 'B'))"),
            "st is empty or one of A, B",
        ),
        (
            wrapped("(`n` IS NOT NULL AND (NOT (`n` >= 0) OR NOT (`n` <= 10.5)))"),
            "n is empty or (n is at least 0 and at most 10.5)",
        ),
        (
            wrapped("(`d` IS NOT NULL AND (NOT (`d` >= CAST('2020-01-01' AS DATE))))"),
            "d is empty or on or after 2020-01-01",
        ),
        (
            wrapped("(`e` IS NOT NULL AND NOT (CAST(`e` AS STRING) RLIKE '^[0-9]{5}$'))"),
            "e is empty or matches the pattern ^[0-9]{5}$",
        ),
        (wrapped("(length(CAST(`c` AS STRING)) > 20)"), "c is not more than 20 characters long"),
        (
            wrapped("(`a` IS NOT NULL AND `b` IS NOT NULL AND NOT (`a` >= `b`))"),
            "a is empty or b is empty or a >= b",
        ),
        ("rows_per_key = 1", "each key is there once"),
    ],
)
def test_the_condition_in_words(sql: str, words: str) -> None:
    assert check_words.said(sql) == words


def test_a_long_list_is_cut_short() -> None:
    values = ", ".join(f"'{x}'" for x in "ABCDEFGHIJ")
    said = check_words.said(wrapped(f"(s IS NOT NULL AND s NOT IN ({values}))"))
    assert said == "s is empty or one of A, B, C, D, E, F and 4 more"


def test_sql_without_words_loses_only_the_wrapper() -> None:
    own = "(NOT coalesce((abs(a - b) < 0.01), false))"
    assert check_words.said(wrapped(own)) == "ABS(a - b) < 0.01"
    assert check_words.said("abs(a) < 1") == "abs(a) < 1"
    assert check_words.said("not sql at all (") == "not sql at all ("


def test_a_double_no_reads_as_a_yes() -> None:
    assert check_words.said("NOT (a <> 1)") == "a is 1"
