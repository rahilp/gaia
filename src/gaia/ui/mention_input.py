"""`@` and `/` autocomplete for the intent box (spec 12, D-097). A pure editor: it sends back one string with
canonical tokens (`@[kind:id]`, leading `/type`); the server parses and resolves it again, trusting nothing."""

from __future__ import annotations

import os
from typing import Any

import streamlit as st

from gaia.domain.intent import GOALS, KIND_LABEL, MAX_TEXT, GoalType
from gaia.services.intent.catalog import Catalog

MAX_INDEX = 5000

CSS = """
.gm { position: relative; font-family: var(--st-font, inherit); }
.gm-row { display: flex; gap: 10px; align-items: flex-start; }
.gm textarea { flex: 1; min-width: 0; resize: none; min-height: 46px; max-height: 160px; box-sizing: border-box;
  padding: 11px 14px; border-radius: 10px; font: inherit; font-size: 1rem; line-height: 1.45;
  color: var(--st-text-color, #111); background: var(--st-secondary-background-color, #F7F7FA);
  border: 1px solid var(--st-border-color, #E6E6EC); outline: none; }
.gm textarea:focus { border-color: var(--st-primary-color, #E3306F);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--st-primary-color, #E3306F) 18%, transparent); }
.gm button.gm-go { flex: 0 0 auto; height: 46px; min-width: 112px; border: 0; border-radius: 10px; padding: 0 20px;
  font: inherit; font-weight: 600; color: #fff; cursor: pointer;
  background: linear-gradient(90deg, #E3306F, #EE5A2F); }
.gm button.gm-go:focus-visible { outline: 3px solid color-mix(in srgb, #E3306F 40%, transparent); }
.gm-list { position: absolute; left: 0; top: calc(100% + 6px); z-index: 1000; width: min(560px, 100%);
  max-height: 320px; overflow-y: auto; background: var(--st-background-color, #fff);
  border: 1px solid var(--st-border-color, #E6E6EC); border-radius: 12px; padding: 6px;
  box-shadow: 0 12px 32px rgba(23,20,42,.14); }
.gm-list[hidden] { display: none; }
.gm-head { font-size: .72rem; font-weight: 600; letter-spacing: .08em; text-transform: uppercase;
  color: var(--st-text-color, #5C5C66); opacity: .7; padding: 8px 10px 4px; }
.gm-opt { display: flex; justify-content: space-between; gap: 12px; padding: 8px 10px; border-radius: 8px;
  cursor: pointer; font-size: .93rem; color: var(--st-text-color, #111); }
.gm-opt small { opacity: .6; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.gm-opt[aria-selected="true"] { background: color-mix(in srgb, var(--st-primary-color, #E3306F) 12%, transparent); }
.gm-empty { padding: 10px; font-size: .9rem; opacity: .7; }
@media (max-width: 640px) {
  .gm-row { flex-direction: column; gap: 8px; align-items: stretch; }
  .gm button.gm-go { width: 100%; height: 44px; }
  .gm-list { width: 100%; }
}
"""

JS = r"""
const KIND_RANK = {table: 0, schema: 1, domain: 2, project: 3, pipeline: 4, kpi: 5, rule: 6};

export function rank(items, q, limit = 8) {
  const s = q.toLowerCase();
  const hits = [];
  for (const it of items) {
    const label = it.label.toLowerCase();
    const at = label.indexOf(s);
    if (s && at < 0 && !it.id.toLowerCase().includes(s)) continue;
    // exact, then prefix, then the start of a name part (after . or _), then anywhere
    const seg = at > 0 && ".-_ ".includes(label[at - 1]);
    const score = label === s ? 0 : at === 0 ? 1 : seg ? 2 : 3;
    hits.push([score, KIND_RANK[it.kind] ?? 9, label.length, it]);
  }
  hits.sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);
  return hits.slice(0, limit).map((h) => h[3]);
}

export function serialize(text, picks) {
  let out = text;
  const labels = Object.keys(picks).sort((a, b) => b.length - a.length);
  for (const label of labels) {
    const esc = label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    out = out.replace(new RegExp("@" + esc + "(?![\\w.\\-])", "g"), "@[" + picks[label] + "]");
  }
  return out;
}

export function query(before) {
  const slash = before.match(/^\s*\/(\w*)$/);
  if (slash) return {type: "slash", q: slash[1], len: slash[0].trimStart().length};
  const at = before.match(/(^|\s)@([\w.\-]*)$/);
  if (at) return {type: "mention", q: at[2], len: at[2].length + 1};
  return null;
}

export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  let box = parentElement.querySelector(".gm");
  if (!box) {
    box = document.createElement("div");
    box.className = "gm";
    const row = document.createElement("div");
    row.className = "gm-row";
    const ta = document.createElement("textarea");
    ta.rows = 1;
    ta.setAttribute("aria-label", "Your goal");
    ta.setAttribute("aria-autocomplete", "list");
    ta.setAttribute("aria-controls", "gm-list");
    const go = document.createElement("button");
    go.className = "gm-go";
    go.type = "button";
    go.textContent = "Plan it";
    const list = document.createElement("div");
    list.className = "gm-list";
    list.id = "gm-list";
    list.setAttribute("role", "listbox");
    list.hidden = true;
    row.append(ta, go);
    box.append(row, list);
    parentElement.appendChild(box);
    box._picks = {};
    box._seq = null;
  }
  const ta = box.querySelector("textarea");
  const go = box.querySelector("button");
  const list = box.querySelector(".gm-list");
  const index = (data.index || []).map(([kind, id, label, group]) => ({kind, id, label, group}));
  const types = (data.goal_types || []).map(([id, label]) => ({kind: "goal", id, label, group: ""}));
  const kindLabel = data.kind_label || {};
  ta.placeholder = data.placeholder || "";
  ta.maxLength = data.max_len || 500;
  if (box._seq !== data.seq) {  // a new value from Python (an example, or a reopened goal)
    box._seq = data.seq;
    ta.value = data.initial || "";
    box._picks = {};
    for (const [label, ref] of data.picks || []) box._picks[label] = ref;
  }

  let shown = [];
  let active = 0;
  let current = null;

  const grow = () => { ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 160) + "px"; };
  const close = () => { list.hidden = true; current = null; ta.setAttribute("aria-expanded", "false"); };
  const render = () => {
    list.replaceChildren();
    if (!shown.length) {
      const e = document.createElement("div");
      e.className = "gm-empty";
      e.textContent = current.type === "slash" ? "No goal type matches" : "Nothing in scope matches";
      list.append(e);
    }
    let lastKind = null;
    shown.forEach((it, i) => {
      if (it.kind !== lastKind && current.type === "mention") {
        const h = document.createElement("div");
        h.className = "gm-head";
        h.textContent = kindLabel[it.kind] || it.kind;
        list.append(h);
        lastKind = it.kind;
      }
      const o = document.createElement("div");
      o.className = "gm-opt";
      o.setAttribute("role", "option");
      o.setAttribute("aria-selected", i === active ? "true" : "false");
      const name = document.createElement("span");
      name.textContent = current.type === "slash" ? "/" + it.id : it.label;
      const hint = document.createElement("small");
      hint.textContent = current.type === "slash" ? it.label : it.group || "";
      o.append(name, hint);
      o.addEventListener("mousedown", (ev) => { ev.preventDefault(); pick(i); });
      list.append(o);
    });
    list.hidden = false;
    ta.setAttribute("aria-expanded", "true");
  };
  const refresh = () => {
    const before = ta.value.slice(0, ta.selectionStart);
    current = query(before);
    if (!current) return close();
    shown = current.type === "slash" ? rank(types, current.q, 8) : rank(index, current.q, 8);
    active = 0;
    render();
  };
  const pick = (i) => {
    const it = shown[i];
    if (!it || !current) return;
    const pos = ta.selectionStart;
    const start = pos - current.len;
    const insert = current.type === "slash" ? "/" + it.id + " " : "@" + it.label + " ";
    if (current.type === "mention") box._picks[it.label] = it.kind + ":" + it.id;
    ta.value = ta.value.slice(0, start) + insert + ta.value.slice(pos);
    const caret = start + insert.length;
    ta.setSelectionRange(caret, caret);
    close();
    grow();
    ta.focus();
  };
  const submit = () => {
    const text = serialize(ta.value.trim(), box._picks);
    if (text) setTriggerValue("submit", text);
  };
  const onKey = (ev) => {
    if (!list.hidden && shown.length) {
      if (ev.key === "ArrowDown") { active = (active + 1) % shown.length; render(); ev.preventDefault(); return; }
      if (ev.key === "ArrowUp") { active = (active - 1 + shown.length) % shown.length; render(); ev.preventDefault(); return; }
      if (ev.key === "Enter" || ev.key === "Tab") { pick(active); ev.preventDefault(); return; }
    }
    if (ev.key === "Escape") { close(); return; }
    if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); submit(); }
  };
  const onInput = () => { grow(); refresh(); };
  const onPaste = (ev) => {  // plain text only
    ev.preventDefault();
    const t = (ev.clipboardData || window.clipboardData).getData("text/plain");
    ta.setRangeText(t, ta.selectionStart, ta.selectionEnd, "end");
    onInput();
  };
  const onBlur = () => setTimeout(close, 120);
  ta.addEventListener("keydown", onKey);
  ta.addEventListener("input", onInput);
  ta.addEventListener("click", refresh);
  ta.addEventListener("paste", onPaste);
  ta.addEventListener("blur", onBlur);
  go.addEventListener("click", submit);
  grow();
  return () => {
    ta.removeEventListener("keydown", onKey);
    ta.removeEventListener("input", onInput);
    ta.removeEventListener("click", refresh);
    ta.removeEventListener("paste", onPaste);
    ta.removeEventListener("blur", onBlur);
    go.removeEventListener("click", submit);
  };
}
"""


def enabled() -> bool:
    """The component is used when this Streamlit has components v2 and no one switched it off."""
    if os.environ.get("GAIA_MENTION_INPUT", "auto").lower() == "off":
        return False
    return hasattr(getattr(st, "components", None), "v2")


_renderer: Any = None


def _component() -> Any:
    global _renderer
    if _renderer is None:
        _renderer = st.components.v2.component("gaia_mention_input", css=CSS, js=JS)
    return _renderer


def index_for(cat: Catalog) -> list[list[str]]:
    return [[o.kind, o.id, o.label, o.group] for o in cat.objects if o.in_scope][:MAX_INDEX]


def mention_input(cat: Catalog, *, initial: str, seq: int, placeholder: str, key: str) -> str | None:
    """The submitted text (canonical tokens), once per submit; None otherwise."""
    result = _component()(
        key=key,
        data={
            "index": index_for(cat),
            "goal_types": [[t.value, GOALS[t].label] for t in GoalType if t != GoalType.UNCLEAR],
            "kind_label": {k: v for k, v in KIND_LABEL.items()},
            "initial": initial,
            "seq": seq,
            "placeholder": placeholder,
            "max_len": MAX_TEXT,
        },
        on_submit_change=lambda: None,
    )
    text = getattr(result, "submit", None)
    return str(text)[:MAX_TEXT] if text else None
