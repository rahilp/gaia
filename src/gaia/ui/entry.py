"""What people see before the app itself: no sign-in, no role yet, and setup not finished (D-176)."""

from __future__ import annotations

import contextlib
import datetime as dt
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


RELOAD_JS = """
export default function(component) {
  const { parentElement } = component;
  const button = document.createElement("button");
  button.textContent = "Reload the page";
  button.addEventListener("click", () => window.location.reload());
  parentElement.replaceChildren(button);
  const timer = setTimeout(() => window.location.reload(), 1500);
  return () => clearTimeout(timer);
}
"""
_reload: Any = None


def expired() -> None:
    """The page was open so long that Databricks' sign-in on it ran out. Loading it again signs in by itself."""
    global _reload
    with _card(
        "Signing you in again",
        "This page was open for a while, so Databricks needs to check who you are. It reloads by itself. "
        "Everything you saved or approved is kept.",
    ):
        if _reload is None:
            _reload = st.components.v2.component("gaia_reload", css=COPY_CSS, js=RELOAD_JS)
        _reload(key="reload_page")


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
        "In Gaia, open Settings, then Users and roles, and add me there. "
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


WATCH_SECONDS = 5
STARTED_HERE = dt.timedelta(minutes=10)  # how long a run nobody can look up is taken to be going


def not_ready(m: Any) -> None:
    """Gaia's own tables aren't there: first setup, or a demo reset that is putting them back (D-195)."""
    now = _under_way(m)
    if m.no_answer and now["what"] != "reset":
        no_answer(m)
        return
    (resetting if now["what"] == "reset" else finish_setup)(m, now)


def no_answer(m: Any) -> None:
    """Databricks doesn't answer: the warehouse is stopped or gone, or the account reached its limit (D-228).
    Not asked again by itself, since each question can start a warehouse that someone stopped."""
    with _card(
        "Gaia can't reach its data right now",
        "Gaia keeps its drafts and decisions in Databricks, and Databricks isn't answering. Nothing you saved is "
        "lost, and Gaia opens as usual once it answers again.",
    ):
        st.info(
            "Wait a few minutes and try again. If it stays like this, ask whoever manages Databricks to check that "
            "the SQL warehouse Gaia uses can start, and that the account hasn't reached its usage limit."
        )
        with st.expander("What Databricks said"):
            meta(e(m.no_answer))
        if st.button("Try again", type="primary", key="entry_retry", width="stretch"):
            ui._run().clear()
            st.rerun()


def _under_way(m: Any) -> dict[str, Any]:
    now = m.setup_state()
    if now["state"] == "running" or "entry_run" not in st.session_state:
        return now
    job, run, at = st.session_state["entry_run"]
    if job != now["job"] or run == now.get("run_id"):
        return now
    if dt.datetime.now(dt.UTC) - at > STARTED_HERE:
        return now
    # started here a moment ago: the platform's list of runs doesn't show it yet, or can't be read
    return {"what": now["what"], "job": job, "state": "running", "started_at": at}


def _watch(m: Any, now: dict[str, Any], text: str) -> None:
    """Follow the job and open Gaia when it is over. While it runs only the job is asked, not the warehouse."""
    began = now.get("started_at")

    @st.fragment(run_every=WATCH_SECONDS)
    def look() -> None:
        if not m.job_busy(now["job"]) and (m.setup_done() or _under_way(m)["state"] != "running"):
            ui._run().clear()
            st.rerun()
        so_far = ""
        if began is not None:
            minutes = int((dt.datetime.now(dt.UTC) - began).total_seconds() // 60)
            so_far = f" Started {minutes} min ago." if minutes else " Started just now."
        with st.container(key="entry_watch"):
            st.info(f"{text}{so_far}", icon=":material/progress_activity:")
            meta("You don't need to reload. Gaia opens here by itself when it's done.")

    look()


def _started(job: str, run: str) -> None:
    st.session_state["entry_run"] = (job, run, dt.datetime.now(dt.UTC))


def _steps(steps: list[tuple[bool, str, str]]) -> None:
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


def finish_setup(m: Any, now: dict[str, Any]) -> None:
    """Gaia's own tables were never made."""
    with _card(
        "Finish setting up Gaia",
        "Gaia needs a few tables of its own to keep drafts and decisions. This takes a few minutes and does not "
        "touch your data.",
    ):
        catalog, state = m.g.cfg.state.catalog, now["state"]
        _steps(
            [
                (
                    True,
                    "Connected to the workspace" if m.g.cfg.adapter == "databricks" else "Connected",
                    "Done",
                ),
                (bool(catalog), "Catalog chosen", catalog or "Not yet"),
                (
                    False,
                    "Create Gaia's own tables",
                    {"running": "Running", "failed": "Didn't finish"}.get(state, "Next"),
                ),
            ]
        )
        if state == "running":
            _watch(m, now, "Setup is running. It usually takes 2 to 3 minutes.")
            return
        if state == "failed":
            st.error(f"Setup didn't finish. {ui._err(str(now.get('detail') or ''))}")
        if not m.can_finish_setup():
            st.info("Ask your Gaia admin to finish setup.")
            return
        if st.button(
            "Try again" if state == "failed" else "Finish setup",
            type="primary",
            key="finish_setup",
            width="stretch",
        ) and (run := ui._guard(m.finish_setup)):
            _started(now["job"], run)
            st.rerun()


def resetting(m: Any, now: dict[str, Any]) -> None:
    """The demo is being started over: Gaia's own tables are gone and not back yet (D-195)."""
    with _card(
        "The demo is being reset",
        "The demo data is new. Now Gaia is making its own tables again, and then you set it up from the start.",
    ):
        if now["state"] == "running":
            _watch(m, now, "The reset is running. It usually takes about 9 minutes in all.")
            return
        st.error(f"The reset stopped before it was done. {ui._err(str(now.get('detail') or ''))}")
        if not m.can_finish_setup():
            st.info("Ask your Gaia admin to continue it.")
            return
        if st.button("Continue the reset", type="primary", key="continue_reset", width="stretch") and (
            run := ui._guard(m.continue_demo_reset)
        ):
            _started(now["job"], run)
            st.rerun()
