"""The way through Gaia, from the first table to numbers people agree on (D-218): what an admin does first, and
after that where the company stands and the one thing that comes next."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from gaia.ui import handoff
from gaia.ui import screens as ui
from gaia.ui.model import AppModel

e = html.escape


def setup(m: AppModel, steps: list[dict[str, Any]]) -> None:
    """The first page of a new install: one list, one next step. Nothing else is on Home until Gaia has read a
    table, because nothing else can be done yet."""
    at = next((i for i, s in enumerate(steps) if not s["done"] and not s.get("later")), len(steps))
    left = sum(1 for s in steps if not s["done"])
    ui._header(
        "Get started",
        "Gaia reads your tables and drafts what every column means, so people can agree on it. It needs a few "
        f"decisions from you first, and never changes your data. {left} of {len(steps)} steps left.",
    )
    with st.container(key="panel_rows_setup"):
        for i, s in enumerate(steps):
            _step(m, s, i, i == at)


def _step(m: AppModel, s: dict[str, Any], i: int, now: bool) -> None:
    mark = '<span class="gmi">check</span>' if s["done"] else str(i + 1)
    cls = "done" if s["done"] else "next" if now else ""
    with st.container(
        horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", key=f"prow_setup_{i}"
    ):
        st.markdown(
            f'<div class="goal-step"><span class="goal-n {cls}" aria-hidden="true">{mark}</span>'
            f'<div><div class="need-title">{e(s["title"])}</div>'
            f'<div class="gaia-meta">{e(s["detail"])}</div></div>'
            f'<span class="goal-who">{"Done" if s["done"] else "Can wait" if s.get("later") else ""}</span></div>',
            unsafe_allow_html=True,
        )
        key, kind = str(s["key"]), "primary" if now else "secondary"
        if key == "start":
            if not s["done"]:
                _reading(m, now, bool(s.get("locked")))
            return
        if s["done"] and key in ("models", "sensitive"):
            return
        label = "Change" if s["done"] else s["button"]
        if not st.button(label, key=f"gs_{key}", type="tertiary" if s["done"] else kind):  # type: ignore[arg-type]
            return
        if key == "models":
            done = ui._try(m.approve_models)
        elif key == "sensitive":
            done = ui._try(m.acknowledge_sensitive_copies)
        else:
            go_settings(key)
            return
        if done:
            ui._reload()


def _reading(m: AppModel, now: bool, locked: bool) -> None:
    from gaia.ui import job_status

    job = "gaia-core-discover"
    if not now:
        return
    if job_status.state(m, job).busy:
        st.markdown('<span class="cc-spin"></span> Working on it', unsafe_allow_html=True)
        job_status.watch(m, {job: None})
        return
    if locked and st.button("Get the script", key="gs_script", type="primary"):
        go_settings("scope")
    # reading is also how Gaia finds out that the script has been run
    label, kind = ("Try again", "secondary") if locked else ("Read them now", "primary")
    if m.can_run_jobs() and job_status.button(m, job, label, key="gs_start", type=kind):
        ui._start(m, job, "Read the tables")


def go_settings(section: str) -> None:
    handoff.go("Settings", {"section": section, "quiet": True}, ui._pages())


def back(m: AppModel) -> None:
    """On a settings page opened while setting up: how far along it is, and the way back to the list."""
    steps = m.get_started()
    if not steps:
        return
    done = sum(1 for s in steps if s["done"])
    with st.container(
        key="notestrip_setup", horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"
    ):
        st.markdown(
            f"You're setting Gaia up: {done} of {len(steps)} steps done. Save here, then go back to the list."
        )
        if st.button("Back to Get started", key="setup_back"):
            st.switch_page(ui._pages()["Home"])


def not_here(m: AppModel) -> None:
    """Beside choosing tables: the data a person is looking for may not be in Databricks yet."""
    with (
        st.container(key="panel_rows_nothere"),
        st.container(
            key="prow_nothere",
            horizontal=True,
            horizontal_alignment="distribute",
            vertical_alignment="center",
        ),
    ):
        ready = {"mapping", "pipelines"} <= set(m.installed())
        st.markdown(
            '<div class="need-title">Don\'t see your data?</div><div class="gaia-meta">'
            + (
                "If it is still in Salesforce, a database or another system, Gaia drafts how to bring it in."
                if ready
                else "Gaia can draft how to bring it in from Salesforce, a database or another system. That needs "
                "Mapping and Pipelines turned on."
            )
            + "</div>",
            unsafe_allow_html=True,
        )
        if (m.can_connect() if ready else m.is_admin()) and st.button(
            "My data isn't here yet" if ready else "Turn them on", key="nothere_go"
        ):
            if ready:
                from gaia.ui import connect

                connect.ask(m)  # here, at once: Pipelines first reads everything it shows
            else:
                go_settings("modules")
    if ready and "Pipelines" in ui._menu(m):
        _on_the_way(m)


def _on_the_way(m: AppModel) -> None:
    """The systems somebody is connecting: their tables aren't in the list above yet, and the rest is done in
    Pipelines."""
    left = [r for r in m.systems() if r["state"][0] not in ("Rejected", "Retired") and not _all_here(r)]
    if not left:
        return
    said = ", ".join(f"<b>{e(str(r['name']))}</b> ({e(str(r['state'][0]).lower())})" for r in left)
    with st.container(
        key="notestrip_connecting",
        horizontal=True,
        horizontal_alignment="distribute",
        vertical_alignment="center",
    ):
        st.markdown(
            f"Being connected: {said}. The next steps are on the first page of Pipelines. Tables show in the list above "
            "once they are in Databricks.",
            unsafe_allow_html=True,
            width="stretch",
        )
        if st.button("Go to Pipelines", key="nothere_systems"):
            st.session_state["wizard_pipelines"] = 0
            st.switch_page(ui._pages()["Pipelines"])


def _all_here(r: dict[str, Any]) -> bool:
    got = r.get("arrived")  # None for a whole schema: how many tables to expect isn't known
    return got[0] >= got[1] if got else r["state"][0] == "Set up"


def path(m: AppModel, c: dict[str, Any]) -> None:
    """Where the company stands, stage by stage, on Home."""
    stages = m.journey(c)
    menu = ui._menu(m)
    # a stage with a problem is where the work is, even though it isn't "next"
    at = next((i for i, s in enumerate(stages) if s["state"] in ("now", "bad")), None)
    sub = (
        f"Step {at + 1} of {len(stages)}: {stages[at]['title']}"
        if at is not None
        else "Every step you use is done"
    )
    with st.container(key="panel_rows_way"):
        st.html(
            f'<div class="stand-head"><div class="panel-title">Your way through<span>{e(sub)}</span></div></div>'
        )
        for i, s in enumerate(stages):
            mark = '<span class="gmi">check</span>' if s["state"] == "done" else str(i + 1)
            cls = {"done": "done", "now": "next", "bad": "bad"}.get(s["state"], "")
            off = " off" if s["state"] == "off" else ""
            current = ' aria-current="step"' if i == at else ""
            with st.container(key=f"wayrow_{i}"):
                st.html(
                    f'<div class="way{off}"{current}>'
                    f'<span class="goal-n {cls}" aria-hidden="true">{mark}</span><div><b>{e(s["title"])}</b>'
                    f'<span class="{"bad" if s["state"] == "bad" else ""}">{e(s["line"])}</span></div></div>'
                )
                # not a link: that would load the whole app again and lose the focus and the filters
                if s["screen"] in menu and s["state"] != "off" and st.button(s["title"], key=f"wayto_{i}"):
                    if s["key"] == "data":  # its own first step, not where Meanings would open
                        ui._open_step(s["screen"], "core", "scope")
                    st.switch_page(ui._pages()[s["screen"]])
