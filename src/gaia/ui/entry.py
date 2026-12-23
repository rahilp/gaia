"""What people see before the app itself: no sign-in, no role yet, and setup not finished (D-176)."""

from __future__ import annotations

import contextlib
import html
from typing import TYPE_CHECKING, Any

import streamlit as st

from gaia.ui import brand, mention_input
from gaia.ui import screens as ui
from gaia.ui.steps import meta

if TYPE_CHECKING:
    from gaia.ui.model import AppModel

e = html.escape

COPY_JS = """
export default function (component) {
  const { data, parentElement } = component;
  let button = parentElement.querySelector("button");
  if (!button) {
    button = document.createElement("button");
    button.type = "button";
    const live = document.createElement("span");
    live.setAttribute("role", "status");
    live.className = "said";
    parentElement.append(button, live);
  }
  const live = parentElement.querySelector(".said");
  button.textContent = data.label;
  let timer = 0;
  const copy = async () => {
    let ok = true;
    try {
      await navigator.clipboard.writeText(data.text);
    } catch {
      const area = document.createElement("textarea");
      area.value = data.text;
      parentElement.append(area);
      area.select();
      ok = document.execCommand("copy");
      area.remove();
    }
    button.textContent = ok ? "Copied" : data.label;
    live.textContent = ok ? "Copied. Paste it in a message to your Gaia admin." : "Couldn't copy it.";
    clearTimeout(timer);
    timer = setTimeout(() => { button.textContent = data.label; }, 2500);
  };
  button.addEventListener("click", copy);
  return () => { clearTimeout(timer); button.removeEventListener("click", copy); };
}
"""
COPY_CSS = """
button { min-height: 44px; padding: 0 16px; border: 0; border-radius: 8px; cursor: pointer; color: #fff;
  background: linear-gradient(90deg, #D81F62 0%, #D63F14 100%); font: 600 14px/1 var(--st-font); }
button:focus-visible { outline: 3px solid rgba(216, 31, 98, .35); outline-offset: 2px; }
.said { display: block; font: 400 13px/1.4 var(--st-font); color: #5C5C66; margin-top: 6px; }
.said:empty { display: none; }
textarea { position: absolute; opacity: 0; }
"""
_copy: Any = None


def _copy_button(label: str, text: str) -> None:
    """A button that puts ``text`` on the clipboard, or the text itself with Streamlit's own copy icon."""
    global _copy
    if not mention_input.enabled():
        st.code(text, language=None, wrap_lines=True)
        return
    if _copy is None:
        _copy = st.components.v2.component("gaia_copy", css=COPY_CSS, js=COPY_JS)
    _copy(key="copy_request", data={"label": label, "text": text})


def _card(title: str, says: str) -> Any:
    """The logo and one card in the middle of an empty page."""
    page = st.container(key="entry")
    page.markdown(f'<div class="entry-logo">{brand.mark(34, on_dark=True)}</div>', unsafe_allow_html=True)
    card = page.container(key="panel_entry")
    card.markdown(
        f'<h1 class="entry-title">{e(title)}</h1><p class="entry-says">{e(says)}</p>', unsafe_allow_html=True
    )
    return card


def signed_out(message: str) -> None:
    """No signed-in user reached the app."""
    with _card(
        "Gaia can't tell who you are", "Open Gaia from its Databricks App page, so it knows it's you."
    ):
        meta(e(message))


def no_role(m: AppModel) -> None:
    """Signed in, but no role: nothing in Gaia is shown until an admin gives one."""
    name = m.actor.name
    _log_once(m)
    with _card(
        "You don't have access yet",
        "You are signed in, but nobody has given you a role in Gaia. Ask an admin to add you, then try again.",
    ):
        st.markdown(
            f'<div class="entry-who"><span>Signed in as</span><b>{e(name)}</b></div>', unsafe_allow_html=True
        )
        with st.container(horizontal=True, vertical_alignment="top", key="entry_go"):
            with st.container(width="content"):
                _copy_button("Copy a request for the admin", request_text(name))
            if st.button("Try again", key="entry_again"):
                st.session_state["_groups_again"] = True  # a group joined just now counts at once
                st.rerun()


def request_text(name: str) -> str:
    return (
        f"Could you give me access to Gaia? I'm signed in as {name}.\n"
        "In Gaia, open Settings, then Roles, and add me under Give someone a role. "
        "Viewer is enough to look around."
    )


def _log_once(m: AppModel) -> None:
    from gaia.services import access

    if st.session_state.get("_no_role_logged") == m.actor.name:
        return
    st.session_state["_no_role_logged"] = m.actor.name
    with contextlib.suppress(Exception):  # logging must not hide the page
        access.record(
            m.g.store,
            m.actor,
            action="open_app",
            required="any role",
            entity_type="app",
            entity_id="gaia-review",
            message="signed in without a role",
        )


STEP_ICON = {True: "check", False: "schedule"}


def finish_setup(m: Any) -> None:
    """Gaia's own tables aren't there yet."""
    with _card(
        "Finish setting up Gaia",
        "Gaia needs a few tables of its own to keep drafts and decisions. This takes a few minutes and does not "
        "touch your data.",
    ):
        catalog = m.g.cfg.state.catalog
        started = bool(st.session_state.get("setup_run"))
        steps = [
            (True, "Connected to the workspace" if m.g.cfg.adapter == "databricks" else "Connected", "Done"),
            (bool(catalog), "Catalog chosen", catalog or "Not yet"),
            (False, "Create Gaia's own tables", "Running" if started else "Next"),
        ]
        st.markdown(
            '<ul class="entry-steps">'
            + "".join(
                f'<li><span class="gmi {"ok" if ok else ""}" aria-hidden="true">{STEP_ICON[ok]}</span>'
                f"<span>{e(name)}</span><small>{e(state)}</small></li>"
                for ok, name, state in steps
            )
            + "</ul>",
            unsafe_allow_html=True,
        )
        if not m.can_finish_setup():
            st.info("Ask your Gaia admin to finish setup.")
            return
        if started:
            st.info("Setup is running. This takes a few minutes; reload when it's done.")
        if st.button(
            "Run it again" if started else "Finish setup",
            type="secondary" if started else "primary",
            key="finish_setup",
            width="stretch",
        ):
            run = ui._guard(m.finish_setup)
            if run:
                st.session_state["setup_run"] = run
                st.rerun()


RESET_SLOW = 20  # minutes after which a reset has most likely stopped


def resetting(m: Any, minutes: float) -> None:
    """The demo is being started over: Gaia's own tables are gone and not back yet (D-195)."""
    with _card("The demo is being reset", "Gaia is making its own tables again. This takes a few minutes."):
        if minutes < RESET_SLOW:
            st.info("Reload this page in a few minutes.")
        elif not m.can_finish_setup():
            st.info("It's taking longer than it should. Ask your Gaia admin to continue the reset.")
        else:
            st.info("It's taking longer than it should, so it may have stopped halfway.")
        if m.can_finish_setup() and minutes >= RESET_SLOW:
            go = st.button("Continue the reset", type="primary", key="continue_reset", width="stretch")
            if go and ui._guard(m.continue_demo_reset):
                st.success("Started. Reload this page in a few minutes.")
        elif st.button("Reload", key="reset_reload", width="stretch"):
            st.rerun()
