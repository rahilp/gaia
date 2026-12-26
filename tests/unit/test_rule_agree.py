"""A rule whose words name what its SQL never reads, and two rules that can't both be right (from the text alone)."""

from __future__ import annotations

import pytest

from gaia.domain.rule_agree import disagreement, line, opposites, unused_columns, unused_values

COLS = {"is_paid": "Paid Flag", "due_ts": "Due Time", "paid_ts": "Payment Time", "amount": "Amount"}


@pytest.mark.parametrize(
    ("name", "statement", "used", "want"),
    [
        ("Paid flag consistency", "An invoice is paid when it is paid by its due time.", ["due_ts", "paid_ts"], ["is_paid"]),
        ("Paid in time", "The paid\u2011flag says whether the payment time is before the due time.", ["due_ts", "paid_ts"], ["is_paid"]),
        ("Paid in time", "The payment time is before the due time.", ["due_ts", "paid_ts"], []),
        ("Paid in time", "The payment time is before the due time.", ["paid_ts"], ["due_ts"]),
        ("Big invoice", "The amount is large.", ["paid_ts"], []),  # one word is also just a word
        ("Paid flag", "The paid flag is set.", ["is_paid"], []),
    ],
)  # fmt: skip
def test_columns_the_words_name_and_the_sql_does_not_read(name, statement, used, want) -> None:
    assert unused_columns(name, statement, used, COLS) == want


@pytest.mark.parametrize(
    ("statement", "sql", "want"),
    [
        ("Late is more than 15 minutes after the due time.", "a > b + INTERVAL 15 MINUTES", []),
        ("Late is more than 15 minutes after the due time.", "a > b", ["15"]),
        ("Open for 24 hours.", "a > b + INTERVAL 1 DAY", []),
        ("At most 20% off.", "discount <= 0.2", []),
        ("An order over 1,000 is large.", "total > 1000", []),
        ("Status 'A' means active.", "status = 'I'", ["A"]),
        ("Status 'A' means active.", "status = 'A'", []),
    ],
)
def test_values_the_words_give_and_the_sql_does_not(statement: str, sql: str, want: list[str]) -> None:
    assert unused_values(statement, sql) == want


IN = {"p": "c.s.inv.paid_ts", "d": "c.s.inv.due_ts", "f": "c.s.inv.is_paid"}
LATE = "TIMESTAMPDIFF(MINUTE, {d}, {p}) > 15"


@pytest.mark.parametrize(
    ("late", "in_time", "says"),
    [
        (LATE, "{p} <= {d}", "0 to 15 minutes apart count for neither"),
        (LATE, "{f} = ({p} <= {d})", "0 to 15 minutes apart count for neither"),
        ("{p} > {d}", "{p} <= {d} + INTERVAL 1 HOUR", "0 to 1 hour apart count for both"),
        ("{p} > {d} + INTERVAL 15 MINUTES", "{d} >= {p} - INTERVAL 15 MINUTES", ""),
        ("{p} >= {d}", "{p} <= {d}", "count for both"),
        ("{p} > {d}", "{p} < {d}", "count for neither"),
    ],
)
def test_opposite_rules_must_share_one_line(late: str, in_time: str, says: str) -> None:
    one, two = line(late, IN), line(in_time, IN)
    assert one and two
    got = disagreement(one, two, True, {})
    assert says in got if says else got == ""
    assert disagreement(two, one, True, {}) == got  # the same on both cards


def test_one_thing_with_two_limits() -> None:
    a, b = line("{x} > 1000", {"x": "c.s.o.total"}), line("{x} >= 500", {"x": "c.s.o.total"})
    assert a and b and "between 500 and 1,000" in disagreement(a, b, False, {"c.s.o.total": "Order total"})
    assert disagreement(a, a, False, {}) == ""
    assert line("{x} IN ('A')", {"x": "c.s.o.total"}) is None
    assert line("{x} > {y}", {"x": "c.s.o.total"}) is None  # a column nobody knows


def test_what_is_an_opposite() -> None:
    assert opposites("Late payment", "On-time payment") and opposites("Active member", "Inactive member")
    assert not opposites("Large order", "Small order")  # an order can be neither
    assert not opposites("Late payment", "Late delivery")
