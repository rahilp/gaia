"""A forgotten field is set back to its starting value, not only deleted: the browser needs to be told."""

from streamlit.testing.v1 import AppTest


def _app() -> None:
    import streamlit as st

    from gaia.ui import redraw

    def page() -> None:
        st.text_input("Name", st.session_state.get("saved", "start"), key="f_name")
        st.checkbox("On", True, key="f_on")
        st.text_input("Other", key="other")
        if st.button("Save", key="f_save"):
            st.session_state["saved"] = "saved"
            redraw.forget(prefixes=("f_",))
            st.rerun()

    st.session_state["_sets"] = sorted(st.session_state.get("_redraw_set") or {})
    redraw.drawn(page)


def test_forgotten_fields_are_set_to_their_starting_values() -> None:
    at = AppTest.from_function(_app).run()
    at.text_input(key="f_name").set_value("typed")
    at.checkbox(key="f_on").uncheck()
    at.text_input(key="other").set_value("kept").run()
    at.button(key="f_save").click().run()
    assert not at.exception
    assert at.text_input(key="f_name").value == "saved"
    assert at.checkbox(key="f_on").value is True
    assert at.text_input(key="other").value == "kept"
    assert at.session_state["_sets"] == ["f_name", "f_on"]  # sent to the browser; the button is left alone
    at.text_input(key="f_name").set_value("again").run()
    assert at.text_input(key="f_name").value == "again"  # and typing works as before
