"""Counting the rows a join finds: one row for each key, whatever the key is compared by."""

from __future__ import annotations

import pytest

from gaia.services.mapping.sqlbuild import ExprError, _count_join


def _sql(on: str) -> str:
    return _count_join(on, "c.s.lines", "l", "")


def test_rows_are_counted_by_what_the_join_compares() -> None:
    assert "GROUP BY UPPER(TRIM(l.ORDER_ID))" in _sql("TRIM(o.ID) = UPPER(TRIM(l.ORDER_ID))")
    both = _sql("o.a = l.a AND l.st = 'A'")
    assert "WHERE (l.st = 'A')" in both and both.endswith("ON o.a = l_count.`a`")


@pytest.mark.parametrize("on", ["o.a BETWEEN l.x AND l.y", "o.a = l.a OR o.b = l.b", "l.a = 1"])
def test_a_join_that_finds_several_keys_isnt_counted(on: str) -> None:
    with pytest.raises(ExprError):
        _sql(on)
