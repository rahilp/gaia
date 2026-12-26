"""The search in the top bar (D-176). A pure editor: the browser sends what was typed, the server answers with
names, and the browser sends back which one was picked; the server looks it up again before it opens."""

from __future__ import annotations

from typing import Any

import streamlit as st

from gaia.services.search import Hit
from gaia.ui.mention_input import enabled

PLACEHOLDER = "Search tables, columns, KPIs"
MAX_QUERY = 100
KIND_WORD = {
    "table": "Table",
    "column": "Column",
    "kpi": "KPI",
    "candidate": "KPI found",
    "rule": "Business rule",
    "filter": "Row filter",
    "term": "Business term",
}

CSS = """
.gs { position: relative; font-family: var(--st-font, inherit); }
.gs-in { width: 100%; height: 38px; box-sizing: border-box; border: 1px solid var(--st-border-color, #E6E6EC);
  border-radius: 8px; background: #F7F7FA; color: #17142A; font: inherit; font-size: 13px; padding: 0 12px 0 38px;
  outline: none; }
.gs-in::placeholder { color: #5C5C66; opacity: 1; }
.gs-in:focus { background: #fff; box-shadow: 0 0 0 3px #F29ABB; }
.gs svg { position: absolute; left: 13px; top: 11px; width: 16px; height: 16px; fill: none; stroke: #5C5C66;
  stroke-width: 1.8; stroke-linecap: round; pointer-events: none; }
.gs-list { position: absolute; right: 0; top: calc(100% + 8px); width: max(100%, 420px); max-width: calc(100vw - 32px);
  max-height: 420px; overflow-y: auto; box-sizing: border-box; background: #fff; border: 1px solid #E6E6EC;
  border-radius: 12px; padding: 6px; box-shadow: 0 12px 32px rgba(23,20,42,.14); }
.gs-list[hidden] { display: none; }
.gs-opt { display: flex; justify-content: space-between; align-items: center; gap: 14px; padding: 8px 10px;
  border-radius: 8px; cursor: pointer; }
.gs-opt > div { min-width: 0; }
.gs-opt b { display: block; font-size: 14px; font-weight: 600; color: #17142A; line-height: 1.4; }
.gs-opt small { display: block; font-size: 12px; color: #5C5C66; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; }
.gs-opt span { flex: none; font-size: 12px; color: #5C5C66; }
.gs-opt[aria-selected="true"] { background: #FDF1F5; }
@media (max-width: 768px) { .gs-list { right: -46px; width: calc(100vw - 32px); max-width: none; } }
.gs-empty { padding: 10px; font-size: 13px; color: #5C5C66; }
"""

JS = r"""
// On a narrow window the menu lies over the page. Streamlit closes it after a tap only on a phone, so this
// closes it in a narrow desktop window too, and when someone taps the page beside it.
const closeMenu = () => {
  if (window.innerWidth > 768) return;
  const side = document.querySelector('[data-testid="stSidebar"]');
  if (side && side.getBoundingClientRect().right > 5)
    side.querySelector('[data-testid="stSidebarCollapseButton"] button')?.click();
};
// Where a list sits above its panel instead of beside it, opening a row moves the page down to the panel.
const showPanel = (row) => {
  const main = row.closest('[data-testid="stMain"]');
  const panel = row.closest('[data-testid="stColumn"]')?.nextElementSibling;
  if (!panel || main.clientWidth > 900 || row.className.includes("kv_")) return;  // kv_: versions to compare
  setTimeout(() => panel.scrollIntoView({ block: "start", behavior: "smooth" }), 700);
};
// Streamlit keeps a typed password to itself when focus goes to its "Show password" button, and forgets to send it
// when focus then moves on: tell the field that it was left.
const watchPasswords = () => {
  document.addEventListener("focusout", (ev) => {
    const field = ev.target.closest?.('[data-testid="stTextInputRootElement"]');
    if (!field || ev.target.tagName !== "BUTTON" || field.contains(ev.relatedTarget)) return;
    field.querySelector("input")?.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
  });
};
const watchMenu = () => {
  if (window.gaiaMenu) return;
  window.gaiaMenu = true;
  watchPasswords();
  document.addEventListener("click", (ev) => {
    if (ev.target.closest?.('[data-testid="stMain"]')) closeMenu();
    const row = ev.target.closest?.('[class*="st-key-pick_"]');
    if (row) showPanel(row);
    if (ev.target.closest?.('[data-testid="stSidebarNavLink"]')) setTimeout(closeMenu, 400);
  });
};

export default function (component) {
  watchMenu();
  const { data, parentElement, setStateValue, setTriggerValue } = component;
  let box = parentElement.querySelector(".gs");
  if (!box) {
    box = document.createElement("div");
    box.className = "gs";
    box.innerHTML = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="5"/><path d="M11 11l3.5 3.5"/></svg>';
    const input = document.createElement("input");
    input.className = "gs-in";
    input.type = "text";
    input.autocomplete = "off";
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", "gs-list");
    input.setAttribute("aria-expanded", "false");
    const list = document.createElement("div");
    list.className = "gs-list";
    list.id = "gs-list";
    list.setAttribute("role", "listbox");
    list.hidden = true;
    box.append(input, list);
    parentElement.appendChild(box);
    box._active = 0;
    box._open = false;
  }
  const input = box.querySelector("input");
  const list = box.querySelector(".gs-list");
  input.placeholder = data.placeholder;
  input.setAttribute("aria-label", data.placeholder);
  input.maxLength = data.max_len;
  const hits = data.hits || [];
  const typed = () => input.value.trim();
  const fresh = () => data.query === typed();
  // another page is open: what was searched for on the one before is done with
  if (box._page !== data.page && input.getRootNode().activeElement !== input) input.value = "";
  box._page = data.page;

  const show = (on) => { box._open = on; list.hidden = !on; input.setAttribute("aria-expanded", String(on)); };
  const pick = (i) => {
    const h = hits[i];
    if (!h || !fresh()) return;
    show(false);
    input.value = "";
    input.blur();
    setTriggerValue("pick", h.ref);
  };
  const render = () => {
    if (!box._open || !typed()) return show(false);
    if (!fresh()) return;  // the answer to what is typed now is on its way
    list.replaceChildren();
    if (!hits.length) {
      const e = document.createElement("div");
      e.className = "gs-empty";
      e.textContent = "Nothing matches “" + typed() + "” in the tables Gaia reads.";
      list.append(e);
    }
    box._active = Math.min(box._active, Math.max(hits.length - 1, 0));
    hits.forEach((h, i) => {
      const o = document.createElement("div");
      o.className = "gs-opt";
      o.id = "gs-opt-" + i;
      o.setAttribute("role", "option");
      o.setAttribute("aria-selected", String(i === box._active));
      const main = document.createElement("div");
      const name = document.createElement("b");
      name.textContent = h.label;
      main.append(name);
      if (h.sub) { const s = document.createElement("small"); s.textContent = h.sub; main.append(s); }
      const kind = document.createElement("span");
      kind.textContent = h.kind;
      o.append(main, kind);
      o.addEventListener("mousedown", (ev) => { ev.preventDefault(); pick(i); });
      list.append(o);
    });
    input.setAttribute("aria-activedescendant", hits.length ? "gs-opt-" + box._active : "");
    show(true);
  };
  const onInput = () => {
    box._active = 0;
    box._open = true;
    clearTimeout(box._timer);
    if (!typed()) return show(false);
    if (fresh()) return render();
    box._timer = setTimeout(() => setStateValue("query", typed()), 160);
  };
  const onKey = (ev) => {
    if (ev.key === "Escape") return show(false);
    if (list.hidden || !hits.length) return;
    const step = ev.key === "ArrowDown" ? 1 : ev.key === "ArrowUp" ? -1 : 0;
    if (step) { box._active = (box._active + step + hits.length) % hits.length; render(); ev.preventDefault(); }
    if (ev.key === "Enter") { pick(box._active); ev.preventDefault(); }
  };
  const onFocus = () => { if (typed()) { box._open = true; render(); } };
  const onBlur = () => { box._hide = setTimeout(() => show(false), 120); };
  input.addEventListener("input", onInput);
  input.addEventListener("keydown", onKey);
  input.addEventListener("focus", onFocus);
  input.addEventListener("blur", onBlur);
  render();
  return () => {
    input.removeEventListener("input", onInput);
    input.removeEventListener("keydown", onKey);
    input.removeEventListener("focus", onFocus);
    input.removeEventListener("blur", onBlur);
  };
}
"""

_renderer: Any = None


def _component() -> Any:
    global _renderer
    if _renderer is None:
        _renderer = st.components.v2.component("gaia_search", css=CSS, js=JS)
    return _renderer


def search_box(find: Any, key: str = "gaia_search") -> str | None:
    """What was picked (``kind:id``), once; None otherwise. ``find``: the query's matches, best first."""
    if not enabled():
        return _plain(find, key)
    state = st.session_state.get(key) or {}
    query = str(state.get("query") or "")[:MAX_QUERY]
    hits: list[Hit] = find(query) if query else []
    out = _component()(
        key=key,
        data={
            "query": query,
            "hits": [
                {"ref": h.ref, "label": h.label, "sub": h.sub, "kind": KIND_WORD.get(h.kind, h.kind)}
                for h in hits
            ],
            "placeholder": PLACEHOLDER,
            "max_len": MAX_QUERY,
            "page": str(st.session_state.get("_at") or ""),
        },
        on_query_change=lambda: None,
        on_pick_change=lambda: None,
    )
    ref = getattr(out, "pick", None)
    return str(ref) if ref else None


def _plain(find: Any, key: str) -> str | None:
    """The same search without the component: type, press Enter, pick from the list."""
    query = st.text_input(
        PLACEHOLDER,
        key=f"{key}_text",
        placeholder=PLACEHOLDER,
        label_visibility="collapsed",
        max_chars=MAX_QUERY,
    ).strip()
    if not query:
        return None
    hits: list[Hit] = find(query)
    with st.container(border=True, key=f"{key}_list"):
        if not hits:
            st.caption("Nothing matches in the tables Gaia reads.")
        for i, h in enumerate(hits):
            where = f" · {h.sub}" if h.sub else ""
            if st.button(
                f"{h.label}{where} · {KIND_WORD.get(h.kind, h.kind)}", key=f"{key}_{i}", type="tertiary"
            ):
                return h.ref
    return None
