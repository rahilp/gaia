"""Help on every page (D-282): Ask Gaia in the top bar opens a panel about the page and the step that is open, with a
chat that answers from Gaia's written help. The Help page has the same chat, the questions people ask and the guide."""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Any

import streamlit as st

from gaia.services import help as svc
from gaia.services.help_content import GENERAL, PAGES, WORDS, Page, Step

if TYPE_CHECKING:
    from gaia.ui.model import AppModel

e = html.escape
BUTTON = "Ask Gaia"
KEPT = 12  # questions a chat keeps
WHY_WRITTEN = {
    "budget": "The AI budget is nearly used up, so this comes straight from the written help.",
    "failed": "The AI had no answer Gaia could check, so this comes straight from the written help.",
}


# Text -------------------------------------------------------------------------------------------------------
def rich(text: str) -> str:
    """Bold, lists and paragraphs as HTML; everything else in ``text`` stays plain text."""
    out: list[str] = []
    kind, rows = "", list[str]()

    def close() -> None:
        nonlocal kind, rows
        if rows:
            out.append(f"<{kind}>" + "".join(f"<li>{r}</li>" for r in rows) + f"</{kind}>")
        kind, rows = "", []

    for line in text.split("\n"):
        line = line.strip()
        said = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", e(re.sub(r"^([-*•]|\d+[.)])\s+", "", line)))
        said = re.sub(r"`([^`]+)`", r"<code>\1</code>", said)
        now = "ol" if re.match(r"\d+[.)]\s", line) else "ul" if re.match(r"[-*•]\s", line) else ""
        if now != kind:
            close()
        if now:
            kind = now
            rows.append(said)
        elif said:
            out.append(f"<p>{said}</p>")
    close()
    return "".join(out)


def _bullets(lines: tuple[str, ...]) -> str:
    return "<ul>" + "".join(f"<li>{rich(x)[3:-4]}</li>" for x in lines) + "</ul>"


def questions(asked: tuple[tuple[str, str], ...]) -> str:
    return "".join(f"<details><summary>{e(q)}</summary>{rich(a)}</details>" for q, a in asked)


def words(names: tuple[str, ...]) -> str:
    return "<dl>" + "".join(f"<dt>{e(w)}</dt><dd>{e(WORDS[w])}</dd>" for w in names) + "</dl>"


def about(page: Page, step: Step | None, staff: bool) -> str:
    """The written help about one page, with the step that is open first."""
    out = [f"<p>{e(page.what)}</p>"]
    if step:
        out.append(f"<h4>{'This section' if page.title == 'Settings' else 'This step'}: {e(step.title)}</h4>")
        out.append(_bullets(step.do))
        if step.staff and not staff:
            out.append("<p><i>An engineer or admin does this step. You can look around.</i></p>")
    elif page.do:
        out.append("<h4>What to do here</h4>" + _bullets(page.do))
    if page.asked:
        out.append("<h4>Questions people ask</h4>" + questions(page.asked))
    if page.words:
        out.append(f"<details><summary>Words on this page</summary>{words(page.words)}</details>")
    return f'<div class="help-text">{"".join(out)}</div>'


# Where someone is -------------------------------------------------------------------------------------------
def step_at(name: str) -> str:
    """What is open on the page: a step, a section of Settings, or a goal on Home."""
    ss = st.session_state
    if name == "Settings":
        return str(ss.get("set_page") or "tables")
    return str(ss.get("_help_step") or "") if ss.get("_help_page") == name else ""


def arrive(name: str) -> None:
    """Before a page draws: what the page before it had open says nothing about this one."""
    st.session_state["_help_step"] = ""
    st.session_state["_help_page"] = name


# The chat ---------------------------------------------------------------------------------------------------
def _log() -> list[svc.Asked]:
    log: list[svc.Asked] = st.session_state.setdefault("_help_chat", [])
    return log


def _ask(m: AppModel, question: str) -> None:
    page = str(st.session_state.get("_help_page") or "")
    if page == "Help":
        page = ""
    log = _log()
    earlier = [(x.question, x.reply.text) for x in log if x.reply.text]
    log.append(svc.Asked(question, m.ask_help(question, page, step_at(page), earlier), page))
    del log[:-KEPT]


def _reply(m: AppModel, x: svc.Asked, i: int, last: bool) -> None:
    r = x.reply
    st.html(f'<div class="help-q">{e(x.question)}</div>')
    if r.how == "none":
        admins = m.help_admins()
        ask = f" You can also ask an admin: {', '.join(admins)}." if admins else ""
        near = [p for p in r.more if p.question][:2]
        st.html(
            "<div class=\"help-a\"><p>Gaia's help has no answer to that. This chat explains how Gaia works and can't see your data. "
            + e(("One of these may help, or try other words." if near else "Try other words.") + ask)
            + "</p></div>"
        )
        if last:
            for j, p in enumerate(near):
                st.button(
                    p.title, key=f"help_near_{i}_{j}", type="tertiary", on_click=_ask, args=(m, p.title)
                )
        return
    title = f"<p><b>{e(r.title)}</b></p>" if r.how == "written" and not svc.same(r.title, x.question) else ""
    note = WHY_WRITTEN.get(r.why_written, "") if r.how == "written" else "Written by AI from Gaia's help."
    st.html(
        f'<div class="help-a">{title}{rich(r.text)}'
        + (f"<small>{e(note)}</small>" if note else "")
        + "</div>"
    )


@st.fragment
def chat(where: str) -> None:
    """Typing and answers rerun only this, never the page behind it. The newest answer is on top, by the box."""
    from gaia.ui.screens import _model

    m = _model()
    with st.container(key=f"help_chat_{where}"):
        asked = st.chat_input("Ask how something works", key=f"help_ask_{where}", max_chars=svc.MAX_QUESTION)
        if asked and asked.strip():
            with st.spinner("Looking in Gaia's help…"):
                _ask(m, asked.strip())
        st.html('<div class="help-note">Please don\'t type personal data here.</div>')
        log = _log()
        if not log:
            st.html(
                "<div class=\"help-note\">Answers come from Gaia's help. The chat can't see your data.</div>"
            )
            return
        _reply(m, log[-1], len(log) - 1, True)
        if len(log) > 1:
            with st.expander(f"Earlier questions ({len(log) - 1})"):
                for i in range(len(log) - 2, -1, -1):
                    _reply(m, log[i], i, False)
        st.button("Clear", key=f"help_clear_{where}", type="tertiary", on_click=log.clear)


# The panel --------------------------------------------------------------------------------------------------
class Panel:
    """Ask Gaia in the top bar. Drawn before the page, so it is there while the page loads, and its text once more
    after it when the page opened another step."""

    def __init__(self, m: AppModel, name: str, help_page: Any) -> None:
        self.name, self.staff = name, m.can_run_jobs()
        self.shown: str | None = None
        page = PAGES.get(name)
        with st.popover(BUTTON, icon=":material/chat:"):
            st.html(f'<div class="help-head">{e(f"Help: {page.title}" if page else "Help")}</div>')
            chat("panel")
            self.text = st.empty()
            st.page_link(help_page, label="More help and the full guide", icon=":material/menu_book:")
        self.draw(step_at(name))

    def draw(self, step: str) -> None:
        page = PAGES.get(self.name)
        if page is None or step == self.shown:
            return
        self.shown = step
        self.text.html(about(page, page.steps.get(step), self.staff))


# The Help page ----------------------------------------------------------------------------------------------
HOW_IT_WORKS = (
    ("Gaia drafts", "It reads the tables you chose and writes meanings, quality rules, mappings and KPIs."),
    ("You decide", "Approve what's right, fix what's close, reject what's wrong. Home shows what's waiting."),
    ("Gaia publishes and watches", "Approved work goes to Unity Catalog, and Gaia checks it every day."),
)


def page() -> None:
    from gaia.ui import screens as ui
    from gaia.ui.browse import panel_head

    m = ui._model()
    ui._header(
        "Help",
        "Ask a question, or read how Gaia works. On any other page, Ask Gaia at the top does the same.",
    )
    came = str(st.session_state.get("_came_from") or "")
    guide = ui._guide()
    text = guide.split("\n", 1)[1] if guide.startswith("# ") else guide  # the page header replaces the H1
    intro, *parts = re.split(r"^## ", text, flags=re.M)

    with st.container(key="panel_help_ask"):
        st.markdown('<div class="panel-title">Ask about Gaia</div>', unsafe_allow_html=True)
        chat("page")
    if part := ui._part_about(parts, came):  # what the person was looking at when they asked
        head, _, rest = part.partition("\n")
        with (
            st.container(key="panel_rows_about"),
            st.expander(f"**{head.strip()}**: about the page you came from", expanded=True),
        ):
            st.markdown(rest)
    for col, (i, (title, says)) in zip(st.columns(3), enumerate(HOW_IT_WORKS, start=1), strict=True):
        with col, st.container(key=f"panel_how_{i}", height="stretch"):
            st.markdown(
                f'<div class="panel-title">{i}. {title}</div><div class="panel-text">{says}</div>',
                unsafe_allow_html=True,
            )

    menu = set(m.screens())
    with st.container(key="panel_rows_asked_help"):
        panel_head("help_asked", "Questions people ask")
        for title, asked in [
            ("About Gaia", GENERAL),
            *((p.title, p.asked) for name, p in PAGES.items() if name in menu and p.asked),
        ]:
            with st.expander(title):
                st.html(f'<div class="help-text">{questions(asked)}</div>')
        with st.expander("Words Gaia uses"):
            st.html(f'<div class="help-text">{words(tuple(WORDS))}</div>')
    if admins := m.help_admins():
        st.html('<div class="help-note">Still stuck? Ask a Gaia admin: ' + e(", ".join(admins)) + ".</div>")
    if not parts:
        st.markdown(intro)
        return
    with st.container(key="panel_rows_guide"):
        q = (
            panel_head("guide", "Full guide")
            .text_input(
                "Search the guide",
                key="guide_q",
                placeholder="Search the guide",
                label_visibility="collapsed",
                icon=":material/search:",
                width=240,
            )
            .strip()
            .lower()
        )
        shown = ui._in_guide(parts, q)
        if not shown:
            with st.container(key="prow_none_guide"):
                st.markdown("Nothing in the guide mentions that.")
        for part in shown:
            head, _, rest = part.partition("\n")
            with st.expander(head.strip(), expanded=bool(q) and len(shown) <= 3):
                st.markdown(rest)
