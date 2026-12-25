"""A quality rule written by hand is asked for in fields, never as JSON (D-229)."""

from __future__ import annotations

from typing import get_args

import pytest

from gaia.domain.contracts import RuleType

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest


def _form() -> None:
    import streamlit as st

    from gaia.ui import screens

    class M:
        def table_columns(self, asset: str) -> list[str]:
            return ["amount", "created", "status"]

        def assets(self) -> list[str]:
            return ["c.sales.orders", "c.sales.customers"]

    rtype = st.session_state["kind"]
    settings, missing = screens._rule_settings(M(), "c.sales.orders", rtype, "k")  # type: ignore[arg-type]
    st.session_state["got"], st.session_state["missing"] = settings, missing


def _run(kind: str) -> AppTest:
    at = AppTest.from_function(_form)
    at.session_state["kind"] = kind
    return at.run()


def test_every_kind_of_rule_has_a_name_and_fields() -> None:
    from gaia.ui import screens

    assert set(screens.OWN_RULES) == set(get_args(RuleType))
    for kind in screens.OWN_RULES:
        at = _run(kind)
        assert not at.exception, kind
        assert not any("JSON" in x.label for x in [*at.text_area, *at.text_input])


def test_numbers_dates_and_lists_are_kept_as_what_they_are() -> None:
    at = _run("range")
    assert at.session_state["missing"]
    at.text_input[0].input("0").run()
    at.text_input[1].input("99.5").run()
    assert at.session_state["got"] == {"min": 0, "max": 99.5} and not at.session_state["missing"]
    at = _run("range")
    at.text_input[0].input("2020-01-01").run()
    assert at.session_state["got"] == {"min": "2020-01-01"}
    at = _run("accepted_values")
    at.text_area[0].input("A\nI, on hold\n\nA").run()
    assert at.session_state["got"] == {"values": ["A", "I, on hold"]}
