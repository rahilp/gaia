"""What frames every page (D-176): the sidebar's waiting counts and account card, and the top bar with the
path, the search and Help."""

from __future__ import annotations

import html
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import streamlit as st

from gaia.services.search import Hit, find
from gaia.ui.layout import run_script
from gaia.ui.search_box import search_box

if TYPE_CHECKING:
    from gaia.ui.model import AppModel

INDEX_SECONDS = 60  # a new name can be found within a minute


def css_text(value: object) -> str:
    """A CSS string: names come from sign-in and settings, so nothing in them may end the string or the tag."""
    return '"' + "".join(c if c.isalnum() and c.isascii() else f"\\{ord(c):x} " for c in str(value)) + '"'


def account(name: str) -> Any:
    """The card at the bottom of the sidebar. Returns its popover, for what belongs to the account."""
    short = name.split("@")[0]
    card = st.sidebar.container(key="who").popover(_plain(short), width="stretch")
    st.sidebar.markdown(
        "<style>.st-key-who [data-testid=stPopoverButton]::before{content:"
        + css_text(short[:1].upper() or "?")
        + "}</style>",
        unsafe_allow_html=True,
    )
    return card


def modules_off(names: list[str], turn_on: Callable[[], None]) -> None:
    """For an admin: why the menu is shorter than it can be, and the way to change it (D-222)."""
    with st.sidebar.container(key="modules_off"):
        st.markdown(
            f'<div class="off-head">Turned off</div><div class="off-names">{html.escape(", ".join(names))}</div>',
            unsafe_allow_html=True,
        )
        st.button("Turn on in Settings", key="modules_off_go", on_click=turn_on, type="tertiary")


def _plain(text: str) -> str:
    """Popover labels render Markdown."""
    return "".join(f"\\{c}" if c in "\\`*_{}[]()#+-.!|~<>:$" else c for c in text)


def sidebar_css(role: str, counts: dict[str, int], urls: dict[str, str]) -> str:
    """The role under the name, and how much waits beside each menu entry."""
    rules = [
        ".st-key-who [data-testid=stPopoverButton] [data-testid=stMarkdownContainer]::after{content:"
        + css_text(role)
        + "}"
    ]
    for screen, n in counts.items():
        if n and screen in urls:
            rules.append(
                f'[data-testid=stSidebarNavLink][href$="/{urls[screen]}"]::after'
                f'{{content:"{n:,}" / "{n:,} waiting"}}'
            )
    return "<style>" + "".join(rules) + "</style>"


# Streamlit draws a popover at the end of the page, so Tab went on behind it. Opened from the keyboard it now takes
# the focus, Tab stays in it, and Escape closes it and goes back to its button.
POPOVER_KEYS = """(() => {
  if (window.gaiaPopoverKeys) return; window.gaiaPopoverKeys = true;
  const body = () => [...document.querySelectorAll('[data-testid="stPopoverBody"]')].filter(x => x.checkVisibility()).pop();
  const stops = b => [...b.querySelectorAll('a[href],button,input,textarea,[tabindex="0"]')]
    .filter(x => !x.disabled && x.tabIndex >= 0 && x.checkVisibility());
  let opener = null;
  document.addEventListener('keydown', e => {
    const b = body(), on = document.activeElement;
    const button = on && on.closest && on.closest('[data-testid="stPopoverButton"]');
    if (button && !b && (e.key === 'Enter' || e.key === ' ')) {
      opener = button;
      let tries = 0;
      const enter = () => { const x = body(), s = x ? stops(x) : [];
        if (s.length) s[0].focus(); else if (++tries < 20) setTimeout(enter, 100); };
      setTimeout(enter, 150);
    } else if (b && opener && e.key === 'Escape') {
      const back = opener;
      setTimeout(() => { if (!body()) { back.focus(); opener = null; } }, 300);
    } else if (b && e.key === 'Tab' && (b.contains(on) || on === opener)) {
      const s = stops(b); if (!s.length) return;
      const at = s.indexOf(on), end = e.shiftKey ? at <= 0 : at === s.length - 1 || at < 0 && on === opener;
      if (end) { e.preventDefault(); s[e.shiftKey ? s.length - 1 : 0].focus(); }
    }
  }, true);
})()"""


def top_bar(m: AppModel, path: list[str], pages: dict[str, Any], run: dict[str, Any], name: str = "") -> Any:
    """Where you are, search and Help. ``run["crumbs"]``: how a screen adds what it has open to the path.
    Returns the help panel about the page ``name``, for what the page opens; none on the Help page itself."""
    from gaia.ui import help_panel

    panel = None
    with st.container(horizontal=True, vertical_alignment="center", gap="medium", key="topbar"):
        where = st.container(key="topbar_path", width="content").empty()

        def crumbs(leaf: str = "") -> None:
            parts = [*path, *([leaf] if leaf else [])]
            where.markdown(
                '<div class="gaia-crumbs">'
                + "<i>/</i>".join(
                    f"<b>{html.escape(p)}</b>" if i == len(parts) - 1 else f"<span>{html.escape(p)}</span>"
                    for i, p in enumerate(parts)
                )
                + "</div>",
                unsafe_allow_html=True,
            )

        crumbs()
        run["crumbs"] = crumbs
        if "Asset" in pages and not m.read_only():
            with st.container(key="topbar_find", width=366):
                _search(pages)
        if "Help" in pages and name != "Help":
            with st.container(key="topbar_help", width="content"):
                panel = help_panel.Panel(m, name, pages["Help"])
    run_script("popover_keys", POPOVER_KEYS)
    return panel


def _index(m: AppModel) -> list[Hit]:
    ss = st.session_state
    at, index = ss.get("_search_index") or (0.0, None)
    if index is None or time.monotonic() - at > INDEX_SECONDS:
        index = m.search_index()
        ss["_search_index"] = (time.monotonic(), index)
    return list(index)


@st.fragment
def _search(pages: dict[str, Any]) -> None:
    """Typing reruns only this box, not the page behind it."""
    from gaia.ui.screens import _model

    m = _model()
    ref = search_box(lambda q: find(_index(m), q))
    if ref:
        open_hit(m, ref, pages)


def open_hit(m: AppModel, ref: str, pages: dict[str, Any]) -> None:
    """Open what was picked, if it is still there. An item opens by its id, also when a decision since the search
    took it off the list."""
    from gaia.ui.screens import _open_item

    ss = st.session_state
    item = {
        "column": "column_meaning",
        "kpi": "kpi",
        "candidate": "kpi_candidate",
        "rule": "business_rule",
        "filter": "map_filter",
    }
    kind, _, id_ = ref.partition(":")
    if kind in item:
        if "Review item" not in pages:
            return
        try:
            m.review.get(item[kind], id_)
        except KeyError:
            st.toast("That isn't here any more. Search again.")
            return
        _open_item(item[kind], id_)
    hit = next((h for h in _index(m) if h.ref == ref), None)
    if hit is None:
        st.toast("That isn't here any more. Search again.")
        return
    if hit.kind == "table":
        ss["asset_open"] = ss["asset_pick"] = hit.id
        st.switch_page(pages["Asset"])
    elif hit.kind == "term":
        ss["glossary_find"] = hit.label
        if "Glossary" in pages:
            st.switch_page(pages["Glossary"])
