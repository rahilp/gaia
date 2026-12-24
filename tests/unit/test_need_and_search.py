"""Smaller things people ran into on the live app (D-228)."""

from streamlit.testing.v1 import AppTest

from gaia.adapters.databricks.grants import plain
from gaia.services.search import _hit, find


def _page() -> None:
    import streamlit as st

    from gaia.ui import need

    why = st.text_input("Why", key="why")
    if need.button("Reject it", key="go", needs=why):
        st.success("done")


def test_a_button_that_needs_a_text_says_so_instead_of_being_off() -> None:
    at = AppTest.from_function(_page).run()
    assert not at.button(key="go").disabled
    at.button(key="go").click().run()
    assert [w.value for w in at.warning] == ["Say why first. The reason is kept in the audit log."]
    assert not at.success
    # the text and the click arrive together, as they do in a browser
    at.text_input(key="why").input("It is a phone number")
    at.button(key="go").click().run()
    assert [s.value for s in at.success] == ["done"] and not at.warning


def test_search_finds_a_name_written_as_one_word() -> None:
    index = [
        _hit("column", "1", "ZIP Code", "ZIP_CD", ["ZIP_CD"], ""),
        _hit("column", "2", "City", "", [], ""),
    ]
    assert [h.label for h in find(index, "zipcode")] == ["ZIP Code"]
    assert [h.label for h in find(index, "zip code")] == ["ZIP Code"]
    assert not find(index, "ziptown")


def test_the_grant_script_has_no_references_to_our_design_notes() -> None:
    script = "\n".join(
        [
            "-- GAIA does not run these itself (spec 13.1).",
            "-- 0. Jobs as a service principal (bundle target customer_sp, D-113)",
            "-- if GAIA should learn from query history (DECISIONS D-041).",
            "GRANT SELECT ON TABLE `a`.`b`.`c (D-113)` TO `x`;",
        ]
    )
    assert plain(script).split("\n") == [
        "-- GAIA does not run these itself.",
        "-- 0. Jobs as a service principal (bundle target customer_sp)",
        "-- if GAIA should learn from query history.",
        "GRANT SELECT ON TABLE `a`.`b`.`c (D-113)` TO `x`;",
    ]
