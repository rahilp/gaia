"""D-263: the browser's Back goes to the table someone looked at before."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest


def _page() -> None:
    import streamlit as st

    from gaia.ui.browse import _back_and_forth

    _back_and_forth(["a", "b", "c"])
    st.session_state["_page_drawn"] = "asset"


def test_back_returns_to_the_table_before() -> None:
    at = AppTest.from_function(_page)

    def pick(x: str) -> None:
        at.session_state["asset_pick"] = x
        at.run()

    def address(x: str | None) -> str:  # what Back and Forward do: only the address changes
        if x is None:
            del at.query_params["table"]
        else:
            at.query_params["table"] = x
        return str(at.run().session_state["asset_pick"])

    at.run()
    assert at.session_state["asset_pick"] == "a" and "table" not in at.query_params
    pick("b")
    pick("c")
    assert list(at.query_params["table"]) == ["c"]
    assert address("b") == "b" and address(None) == "a" and address("c") == "c"
    assert address("gone") == "a"


def test_coming_back_from_another_page_keeps_the_table() -> None:
    at = AppTest.from_function(_page)
    at.session_state["asset_pick"] = "b"
    at.session_state["_page_drawn"] = "quality"
    assert at.run().session_state["asset_pick"] == "b" and "table" not in at.query_params
