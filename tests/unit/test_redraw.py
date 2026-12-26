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


def test_a_window_that_is_closed_forgets_only_its_own_fields() -> None:
    def app() -> None:
        import streamlit as st

        from gaia.ui import redraw

        st.button("Close", key="shut", on_click=redraw.closed("per_", endings=("_pickmany",)))
        st.session_state.setdefault("wiz_pickmany", [1])
        if st.session_state.get("open", True):
            st.checkbox("Admin", key="per_new_admin")
        st.text_input("Other", key="other")

    at = AppTest.from_function(app).run()
    at.checkbox(key="per_new_admin").check()
    at.text_input(key="other").set_value("kept").run()
    at.button(key="shut").click().run()
    assert not at.exception and at.checkbox(key="per_new_admin").value is False
    assert at.text_input(key="other").value == "kept"


def test_every_window_with_fields_forgets_them_when_closed() -> None:
    """Streamlit keeps what was typed in a window that is closed with its cross (the default ``on_dismiss``)."""
    import ast
    import inspect
    from pathlib import Path

    from gaia.ui import redraw

    fields = {"text_input", "text_area", "checkbox", "selectbox", "multiselect", "radio", "data_editor"}
    fields |= {"_pick", "segmented_control", "number_input", "toggle"}
    left = []
    for f in Path(inspect.getfile(redraw)).parent.glob("*.py"):
        for fn in ast.walk(ast.parse(f.read_text())):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for d in fn.decorator_list:
                if ast.unparse(d).startswith("st.dialog(") and "on_dismiss" not in ast.unparse(d):
                    used = {getattr(c.func, "attr", "") for c in ast.walk(fn) if isinstance(c, ast.Call)}
                    left += [f"{f.name}:{fn.name}"] if used & fields else []
    assert left == []
