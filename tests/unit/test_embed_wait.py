"""An embedding endpoint that doesn't answer holds a job for a minute at most, not for five (D-228)."""

import time

import pytest

from gaia.llm.backends import databricks


def test_an_endpoint_that_does_not_answer_is_left_behind() -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        databricks._within(0.05, lambda: time.sleep(2) or {})
    assert time.monotonic() - started < 1


def test_an_answer_and_an_error_come_through() -> None:
    assert databricks._within(5, lambda: {"data": []}) == {"data": []}
    with pytest.raises(ZeroDivisionError):
        databricks._within(5, lambda: {"x": 1 / 0})
