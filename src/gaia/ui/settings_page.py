"""Settings (D-176): one list of sections on the left, one form on the right, one Save per section."""

from __future__ import annotations

import datetime as dt
import fnmatch
import html
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable
from functools import partial
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import available_timezones

import pandas as pd
import streamlit as st

from gaia.domain.enums import Role
from gaia.domain.evidence import canonical_time
from gaia.services import module_setup, snapshot
from gaia.services import schedules as sched
from gaia.services import settings as settings_svc
from gaia.services.roles import everywhere
from gaia.ui import address, job_status, journey, need, redraw
from gaia.ui import screens as ui
from gaia.ui.browse import _draw_foot, _page_foot, chip, html_table, mono, panel_head, windows_table
from gaia.ui.build import strip
from gaia.ui.layout import bring_into_view, button_row
from gaia.ui.model import AppModel
from gaia.ui.session import behind_apps_proxy
from gaia.ui.steps import fill, lines, meta, text, title

e = html.escape
NEXT_RUN = "Jobs use this from their next run. Every change is in History."


# One Save per section ---------------------------------------------------------------------------------------
class Draft:
    """What a section's form holds now, against what is in force. Only what differs is saved."""

    def __init__(self, m: AppModel, cfg: Any, saved: dict[str, Any]) -> None:
        self.m, self.cfg, self.saved = m, cfg, saved
        self.values: dict[str, dict[str, Any]] = {}
        self.secrets: list[tuple[str, str, str, str]] = []  # section, field, secret's name, typed value
        self.first: dict[tuple[str, str], Any] = {}  # asked for beside the module's switch
        self.offered: dict[tuple[str, str], Any] = {}  # filled in by Gaia: leaving it unsaved loses nothing

    def put(self, section: str, **values: Any) -> None:
        given = {k: v for (s, k), v in self.first.items() if s == section and v}
        self.values.setdefault(section, {}).update({**values, **given})

    def changes(self) -> dict[str, dict[str, Any]]:
        out = {}
        for section, values in self.values.items():
            now = getattr(self.cfg, section).model_dump()
            if new := {k: v for k, v in values.items() if v != now.get(k)}:
                out[section] = new
        return out

    def typed(self) -> bool:
        """Whether a person changed something, and not only Gaia filled something in."""
        return any(
            (s, k) not in self.offered or self.offered[s, k] != v
            for s, vs in self.changes().items()
            for k, v in vs.items()
        )

    def in_app(self) -> dict[str, dict[str, tuple[Any, Any]]]:
        """Section -> its settings on this page that differ from the defaults: (the default, the value now)."""
        out: dict[str, dict[str, tuple[Any, Any]]] = {}
        for s, v in self.values.items():
            if mine := sorted(k for k in self.saved.get(s, {}) if k in v):
                was, now = (getattr(c, s).model_dump() for c in (self.m.base_cfg, self.cfg))
                out[s] = {k: (was.get(k), now.get(k)) for k in mine if was.get(k) != now.get(k)}
        return {s: ks for s, ks in out.items() if ks}


def _needs_note(changes: dict[str, dict[str, Any]]) -> bool:
    if set(changes) & set(settings_svc.NOTE_REQUIRED):
        return True
    return any(
        field in changes.get(section, {}) and changes[section][field] == value
        for (section, field), (value, _) in settings_svc.FIELD_NOTE_REQUIRED.items()
    )


def _zones(*first: str) -> list[str]:
    """Every time zone there is, the likely ones first, so nobody has to type one."""
    return list(dict.fromkeys([*first, *ui.TIMEZONES, *sorted(z for z in available_timezones() if "/" in z)]))


def _forget(*prefixes: str) -> None:
    """Draw the fields again from what is saved, on the next run (a widget's own value can't change now)."""
    redraw.forget(prefixes=prefixes)


def _saved(words: str, *prefixes: str) -> None:
    st.toast(words, icon=":material/check_circle:")
    _forget("note_", "dflt_", *prefixes)
    st.session_state.pop("_set_lost", None)  # said once, not again after the next save
    ui._reload()


WEBHOOK = re.compile(r"https://[^\s/]+\.[^\s/]+/\S+")
NOT_A_WEBHOOK = "That isn't a webhook's address. It starts with https:// and you copy it from Teams or Slack."


def save_bar(
    d: Draft,
    slug: str,
    prefixes: tuple[str, ...] = (),
    *,
    also: bool = False,
    must: str = "",
    must_note: bool = False,
    then: Callable[[str], bool] | None = None,
) -> None:
    """The page's one Save. ``also``: something besides settings changed, which ``then(note)`` carries out.
    ``must``: what has to be filled in before anything is saved."""
    ss = st.session_state
    changes = d.changes()
    dirty = bool(changes or d.secrets or also)
    wrong = list(ui._run().get("set_out_of_range") or [])
    for i, msg in enumerate(wrong):
        strip(f"range_{slug}{i}", e(msg))
    ss["_set_unsaved"] = ss.get("set_page") if d.typed() or d.secrets or also else None
    need = must_note or _needs_note(changes)
    for i, msg in enumerate(ss.get(f"errs_{slug}", []) if dirty else []):
        strip(f"err_{slug}{i}", e(msg))
    note = ""
    if dirty:
        note = st.text_input(
            "Why this change" if need else "Why this change (optional)",
            key=f"note_{slug}",
            placeholder="Goes in the audit log",
            width=440,
        ).strip()
    with st.container(horizontal=True, vertical_alignment="center", key=f"savebar_{slug}"):
        go = st.button("Save changes", type="primary", key=f"save_{slug}")
        st.markdown(f'<div class="gaia-meta">{NEXT_RUN}</div>', unsafe_allow_html=True)
    if go and not dirty:
        st.toast("Nothing has changed.")
    elif go and wrong:
        st.toast("Nothing was saved yet. A number is out of range.")
    elif go and (must or (need and not note)):
        why = "Say why you're making this change. It goes in the audit log." if need and not note else ""
        ss[f"errs_{slug}"] = [f"{must} {why}".strip()]
        st.rerun()
    elif go:
        ss.pop(f"errs_{slug}", None)
        try:
            with st.spinner("Saving…"):
                for _, field, _, value in d.secrets:  # all of them, before any is saved
                    if field == "notify_webhook" and not WEBHOOK.fullmatch(value):
                        raise ValueError(NOT_A_WEBHOOK)
                for section, field, name, value in d.secrets:
                    changes.setdefault(section, {})[field] = d.m.set_secret(name, value)
                if changes:
                    d.m.save_settings_all(changes, note)
        except settings_svc.SettingsError as x:
            ss[f"errs_{slug}"] = list(dict.fromkeys(x.fields.values())) or [str(x)]
            st.rerun()
        except (PermissionError, ValueError) as x:
            ss[f"errs_{slug}"] = [ui._err(x)]
            st.rerun()
        if d.secrets:
            ui._option_list.clear()
        if then is None or then(note):
            _saved("Saved.", *prefixes)
    _defaults(d, slug, prefixes)


def _defaults(d: Draft, slug: str, prefixes: tuple[str, ...]) -> None:
    mine = d.in_app()
    if not mine:
        return
    n = sum(map(len, mine.values()))
    with st.popover(f"{n} changed from the defaults", type="tertiary"):
        back: dict[str, dict[str, Any]] = {}
        clears = False
        for s, ks in mine.items():
            for k, (was, now) in ks.items():
                empty = was in (None, "", [], {})
                clears = clears or empty
                if st.checkbox(ui._plain(field_name(s, k)), not empty, key=f"dflt_{slug}_{s}_{k}"):
                    back.setdefault(s, {})[k] = was
                a, b = _change({"section": s, "field": k, "before": was, "after": now})
                meta(f"Default: {e(a)}. Now: {e(b)}")
        if clears:
            meta(
                "What starts out empty isn't ticked: putting it back clears it, and with it who sees what or where "
                "Gaia writes."
            )
        why = st.text_input(
            "Why put them back", key=f"note_reset_{slug}", placeholder="Goes in the audit log"
        ).strip()
        if need.button(
            "Put back the defaults",
            key=f"reset_{slug}",
            needs=back and (why or not _needs_note(back)),
            say=need.WHY if back else "Tick what to put back first.",
        ) and all(ui._guard(d.m.reset_settings, s, list(ks), why) for s, ks in back.items()):
            _saved("The defaults are back.", *prefixes)


# Fields -----------------------------------------------------------------------------------------------------
def switch(
    label: str, on: bool, key: str, says: str = "", *, disabled: bool = False, note: Any = None
) -> bool:
    """A row with its name and a line about it on the left, and a toggle on the right."""
    with st.container(
        key=f"swrow_{key}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            f'<div class="swname">{e(label)}</div>'
            + (f'<div class="gaia-meta">{says}</div>' if says else ""),
            unsafe_allow_html=True,
        )
        if note is not None:
            note()
        return bool(st.toggle(label, on, key=key, disabled=disabled, label_visibility="collapsed"))


def pct(
    where: Any, label: str, now: float, key: str, *, points: bool = False, help: str | None = None
) -> float:
    """A share typed as whole percent. A finer saved value stays as it is until someone changes it."""
    shown = round(now * 100)
    unit = "points" if points else "%"
    got = where.number_input(f"{label} ({unit})", 0, 100, shown, 1, key=key, help=help)
    return now if got == shown else got / 100


def whole(
    where: Any, label: str, now: Any, key: str, low: int, high: int | None, step: int = 1, **kw: Any
) -> int:
    """A whole number. The box takes any, and Save says which one is out of range: a box with limits keeps the old
    value without telling Gaia, and Save then said that nothing had changed."""
    got = int(where.number_input(label, value=int(now), step=step, key=key, **kw))
    if got < low or (high is not None and got > high):
        most = f"between {low:,} and {high:,}" if high is not None else f"{low:,} or more"
        ui._run().setdefault("set_out_of_range", []).append(f"{label} has to be {most}, not {got:,}.")
    return got


def webhook(d: Draft, section: str, label: str, says: str, key: str, name: str) -> str:
    """A webhook's address. It goes to Databricks secrets; Gaia keeps only where (D-155). Returns what to send
    a test to: the typed address, else the saved reference."""
    now = str(getattr(d.cfg, section).notify_webhook or "")
    typed = st.text_input(
        label,
        key=f"{key}_newval",
        type="password",
        placeholder="Saved. Type a new address to replace it." if now else "https://",
        autocomplete="off",
    ).strip()
    st.markdown(f'<div class="gaia-meta under">{says}</div>', unsafe_allow_html=True)
    ref = now
    if now and not typed:
        m = ui.SECRET_RE.match(now)
        where = f"{m.group(1)}/{m.group(2)}" if m else "your settings file"
        if not st.checkbox(
            f"Send messages (the address is kept as the secret {where})", True, key=f"{key}_on"
        ):
            ref = ""
    if not now and not typed:
        with st.expander("Use a secret you already have"):
            c = st.columns(2)
            scope = ui._pick("Secret scope", "secret_scopes", "", f"{key}_scope", blank="None", where=c[0])
            if scope:
                secret = ui._pick("Secret", "secret_keys", "", f"{key}_key", arg=scope, where=c[1])
                ref = f"{{{{secrets/{scope}/{secret}}}}}" if secret else ""
    if typed:
        d.secrets.append((section, "notify_webhook", name, typed))
        return typed
    d.put(section, notify_webhook=ref)
    return ref


# The page ---------------------------------------------------------------------------------------------------
def page() -> None:
    m = ui._model()
    ss = st.session_state
    try:
        s = m.settings()
    except PermissionError:
        ui._header("Settings", "These settings apply to everyone who uses Gaia.")
        st.info("Only Gaia admins see settings.")
        return
    goal = ui._from_goal("Settings")
    if goal["_fresh"] and (want := FROM_GOAL.get(str(goal.get("section")))):
        ss["set_page"] = want
    if goal["_fresh"] and goal.get("include"):
        ss["scope_seed"] = [*s["cfg"].scope.include, *[str(p) for p in goal["include"]]]
        ss.pop("scope_sel", None)
        ss["_scope_from_goal"] = True
    said = address.opened(ui._URLS["Settings"], _address)
    if said is not None and not goal["_fresh"]:
        ss["set_page"] = said.get("section", "tables")
    if ss.get("set_page") not in PAGES:
        ss["set_page"] = "tables"
    address.update()
    here = ss["set_page"]
    left, right = st.columns([1, 3.7], gap="large")
    with left, st.container(key="setnav"):
        for group, slugs in GROUPS.items():
            st.markdown(f'<div class="setnav-group">{group}</div>', unsafe_allow_html=True)
            for slug in slugs:
                if slug == "demo" and not m.demo_selected():
                    continue
                st.button(
                    PAGES[slug][0],
                    key=f"setnav_on_{slug}" if slug == here else f"setnav_{slug}",
                    on_click=_go,
                    args=(slug,),
                    type="tertiary",
                    width="stretch",
                )
    name, says, draw = PAGES[here]
    with right, st.container(key="setbody"):
        ui._header(name, says, leaf=name)
        journey.back(m)
        left_open, ss["_set_unsaved"] = ss.get("_set_unsaved"), None
        # its picks outlive the page, and the next Save took the ones along that nobody saved
        left_tables = ss.get("_scope_here") and (here != "tables" or "scope_adv" not in ss)
        if left_tables:
            for k in ("_scope_here", *(k for k in ui._SCOPE_KEYS if k not in ("scope_tree", "scope_built"))):
                ss.pop(k, None)
        if left_open in PAGES and (left_open != here or left_tables):
            ss["_set_lost"] = (here, PAGES[left_open][0])
        lost = ss.get("_set_lost")
        if lost and lost[0] == here:
            strip("set_lost", f"You left {e(lost[1])} without saving, so your changes there weren't kept.")
        else:
            ss.pop("_set_lost", None)
        draw(m, s, Draft(m, s["cfg"], s["saved"]))


def _address() -> dict[str, str]:
    here = str(st.session_state.get("set_page") or "")
    return {"section": "" if here == "tables" else here}


def _go(slug: str) -> None:
    st.session_state["set_page"] = slug


def _reading(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    ctx, pr = d.cfg.context, d.cfg.profile
    with st.container(key="panel_set_reading"):
        d.put(
            "context",
            query_history_days=whole(st, "Days of query history", ctx.query_history_days, "ctx_days", 1, 365),
            lineage_hops=whole(
                st,
                "Steps to follow upstream",
                ctx.lineage_hops,
                "ctx_hops",
                0,
                3,
                help="How far back Gaia follows where a table's data comes from.",
            ),
        )
        d.put(
            "profile",
            max_rows=whole(st, "Most rows to read in a table", pr.max_rows, "pr_rows", 1000, None, 100000),
        )
        st.markdown('<div class="gaia-meta under">Bigger tables are sampled.</div>', unsafe_allow_html=True)
        d.put(
            "profile",
            top_k_values=whole(st, "Common values to keep for a column", pr.top_k_values, "pr_top", 0, 20),
        )
    with st.expander("Fine tuning"):
        d.put(
            "context",
            query_history_table=ui._pick(
                "Query history table",
                "tables",
                ctx.query_history_table,
                "ctx_qh",
                blank="system.query.history (default)",
                help="Leave on the default unless your query history is copied to another table.",
            ),
        )
    save_bar(d, "reading", ("ctx_", "pr_"))


def _review(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    rv, pb, de, ks = d.cfg.review, d.cfg.publish, d.cfg.descriptions, d.cfg.keys
    with st.container(key="panel_set_sure"):
        title("When Gaia counts as sure")
        a, b = st.columns(2)
        d.put(
            "review",
            bulk_approve_min_confidence=pct(
                a,
                "Sure at or above",
                rv.bulk_approve_min_confidence,
                "rv_bulk",
                help="Drafts this sure can be approved together.",
            ),
            high_confidence=pct(b, "Never approved together below", rv.high_confidence, "rv_high"),
            owner_threshold=pct(
                a,
                "Ask the business owner when below",
                rv.owner_threshold,
                "rv_owner",
                help="When Gaia is less sure than this, the draft is assigned to the table's business owner.",
            ),
            close_alternative_gap=pct(
                b,
                "Two answers are too close to call within",
                rv.close_alternative_gap,
                "rv_gap",
                points=True,
                help="When two answers are this close, Gaia asks the business owner to pick.",
            ),
        )
    with st.container(key="panel_set_publish"):
        title("Publishing")
        auto = switch(
            "Publish as soon as something is approved",
            pb.mode == "auto_on_approve",
            "pub_auto",
            "Otherwise it waits until someone starts the publish job.",
        )
        d.put("publish", mode="auto_on_approve" if auto else "manual")
        d.put(
            "publish",
            beside_sources=switch(
                "Keep what Gaia makes in the catalog its data comes from",
                pb.beside_sources,
                "pub_beside",
                "For tables, KPIs, masks and pipelines, when the place in Modules is in another catalog that Gaia "
                "also reads. The schema keeps its name.",
            ),
        )
        d.put(
            "descriptions",
            draft=switch(
                "Suggest table descriptions",
                de.draft,
                "ds_draft",
                "Drafted with the meanings. People approve each one.",
            ),
            write_to_catalog=switch(
                "Write approved descriptions as catalog comments", de.write_to_catalog, "ds_write"
            ),
        )
        d.put(
            "keys",
            propose=switch(
                "Suggest keys",
                ks.propose,
                "ky_propose",
                "Primary keys and links between tables, from meanings and joins.",
            ),
            write_to_catalog=switch(
                "Declare approved keys in the catalog",
                ks.write_to_catalog,
                "ky_write",
                "Key columns stop accepting blanks, so a load that leaves a key blank fails. Gaia's jobs need the "
                "Manage permission on the table.",
            ),
        )
    with st.expander("What Gaia may overwrite, and how comments look"):
        d.put(
            "publish",
            overwrite_existing_column_comments=switch(
                "Replace column comments someone else wrote",
                pb.overwrite_existing_column_comments,
                "pub_over",
                "Off: a comment that is already there stays.",
            ),
        )
        d.put(
            "descriptions",
            overwrite_existing=switch(
                "Replace table comments someone else wrote",
                de.overwrite_existing,
                "ds_over",
                "Off: a comment that is already there stays, and the description stays in Gaia.",
            ),
        )
        d.put(
            "publish",
            governed_mode=switch("Only Gaia changes comments", pb.governed_mode, "pub_gov"),
            write_tags=switch("Also write tags", pb.write_tags, "pub_tags"),
            comment_template=st.text_input("Comment format", pb.comment_template, key="pub_tpl").strip(),
            batch_size=whole(st, "Items written at once", pb.batch_size, "pub_batch", 1, 1000),
        )
    save_bar(d, "review", ("rv_", "pub_", "ds_", "ky_"))


def _big(n: int) -> str:
    for size, word in ((1_000_000_000, "billion"), (1_000_000, "million")):
        if n >= size:
            return f"{n / size:.1f}".removesuffix(".0") + f" {word}"
    return f"{n:,}"


def _ai(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    c = d.cfg.llm
    used, top = m.month_tokens(), int(c.max_tokens_per_month)
    share = used / top if top else 0.0
    with st.container(key="panel_set_month"):
        title("This month")
        said = "Less than 1%" if 0 < share < 0.01 else f"{share:.0%}"
        st.markdown(
            f'<div class="budget"><div><b>{_big(used)}</b> of {_big(top)} tokens</div><span>{said} used</span></div>'
            f'<div class="budget-bar{" bad" if share >= 0.9 else ""}"><i style="width:{min(share, 1):.1%}"></i></div>',
            unsafe_allow_html=True,
        )
    with st.container(key="panel_set_models"):
        title("Models")
        a, b = st.columns(2)
        chat = ui._pick(
            "Model that writes",
            "chat_endpoints",
            c.chat_endpoint,
            "llm_chat",
            blank=None if c.chat_endpoint else "Pick an endpoint",
            where=a,
        )
        embed = ui._pick(
            "Model that finds similar columns",
            "embed_endpoints",
            c.embed_endpoint,
            "llm_embed",
            blank="None",
            where=b,
        )
        second = ui._pick(
            "Model that checks drafts",
            "chat_endpoints",
            c.review_endpoint,
            "llm_review",
            blank="The model that writes",
            where=a,
            help="A different model from the one that writes is a more independent check.",
        )
        d.put("llm", chat_endpoint=chat, embed_endpoint=embed, review_endpoint=second or "")
        if st.button("Test the connection", key="test_llm"):
            with st.spinner("Asking each model for one word…"):
                res = m.test_endpoints(chat, embed)
            for name, outcome in res.items():
                (st.success if outcome.startswith("ok") else st.error)(f"{name}: {outcome}")
        meta("The lists come from this workspace's Serving page.")
    with st.container(key="panel_set_budget"):
        title("Budget")
        a, b = st.columns(2)
        d.put(
            "llm",
            max_tokens_per_run=whole(
                a, "Most tokens in one run", c.max_tokens_per_run, "llm_run", 1000, None, 100000
            ),
            max_tokens_per_month=whole(
                b, "Most tokens in a month", c.max_tokens_per_month, "llm_month", 1000, None, 1000000
            ),
        )
        b.markdown(
            f'<div class="gaia-meta under">Now {_big(int(c.max_tokens_per_run))} a run and '
            f"{_big(int(c.max_tokens_per_month))} a month. Jobs stop at the limit and pick up the rest later.</div>",
            unsafe_allow_html=True,
        )
        d.put(
            "llm",
            help_chat=switch(
                "Let the help chat use AI",
                c.help_chat,
                "llm_help",
                "It answers questions about Gaia from the written help, and never sees your data. It stops before the "
                "budget runs out, so drafting comes first. Off, people get the written help itself.",
            ),
        )
    with st.expander("Fine tuning"):
        a, b = st.columns(2)
        fmts = ["none", "json_object", "json_schema"]
        d.put(
            "llm",
            concurrency=whole(a, "Calls at once", c.concurrency, "llm_conc", 1, 16),
            max_columns_per_call=whole(b, "Columns in one call", c.max_columns_per_call, "llm_cols", 1, 500),
            response_format=a.selectbox(
                "Structured output",
                fmts,
                fmts.index(c.response_format),
                key="llm_fmt",
                format_func={"none": "None", "json_object": "JSON", "json_schema": "JSON schema"}.__getitem__,
                help="Keep None for Claude endpoints. Gaia checks the answer itself.",
            ),
        )
        a, b = st.columns(2)
        for where, field, label in (
            (a, "cost_per_1k_input", "Cost per 1,000 input tokens (USD)"),
            (b, "cost_per_1k_output", "Cost per 1,000 output tokens (USD)"),
        ):
            now = float(getattr(c, field))
            got = where.number_input(label, 0.0, None, now, 0.001, format="%.4f", key=f"llm_{field}")
            d.put("llm", **{field: float(got)})
    save_bar(d, "ai", ("llm_",))


def _privacy(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    pv = d.cfg.privacy
    ms = m.masking_state()
    masked = bool(ms.get("on", True))
    with st.container(key="panel_set_sees"):
        send = switch(
            "Send a few sample values",
            pv.send_samples,
            "pv_send",
            "They help Gaia tell a date from a code. Personal values are masked first."
            if masked
            else "They help Gaia tell a date from a code. Masking is off now, so personal values are sent too.",
        )
        want = switch(
            "Mask personal data", masked, "mk_on", "Turning this off needs a reason and ends on its own."
        )
        if want != masked:
            _masking(m, ms, masked)
    with st.container(key="panel_set_limits"):
        title("Limits")
        a, b = st.columns(2)
        d.put(
            "privacy",
            send_samples=send,
            max_sample_values=whole(
                a, "Most sample values for a column", pv.max_sample_values, "pv_n", 0, 20, disabled=not send
            ),
            masking_off_max_hours=whole(
                b, "Masking can be off for at most (hours)", pv.masking_off_max_hours, "pv_maxoff", 1, 168
            ),
        )
    with st.container(key="panel_set_personal"):
        title("How Gaia knows data is personal")
        tags = list(pv.honor_platform_pii_tags)
        d.put(
            "privacy",
            honor_platform_pii_tags=st.multiselect(
                "Tags that mean personal",
                list(dict.fromkeys([*tags, "pii", "sensitive", "confidential", "personal_data"])),
                tags,
                accept_new_options=True,
                key="pv_tags",
                help="Columns with these Unity Catalog tags count as personal. Gaia also looks at names and values.",
            ),
            data_viewer_group=ui._pick(
                "Group that sees real values when Governance names nobody",
                "principals",
                pv.data_viewer_group,
                "pv_viewers",
                blank="None",
                help="Governance → Who sees real values comes first. Changes the grant script. Run it from Settings → "
                "Grants.",
            ),
        )
    save_bar(d, "privacy", ("pv_",))
    if windows := m.masking_windows():
        with st.expander("When masking was off"):
            st.markdown(windows_table(windows), unsafe_allow_html=True)


def _masking(m: AppModel, ms: dict[str, Any], masked: bool) -> None:
    """Off only with a reason and a time limit; back on by hand or when the time is up (D-150)."""
    with st.container(key="g-inset-masking"):
        if not masked:
            note = st.text_input("Note (optional)", key="mk_note")
            if (
                st.button("Turn masking back on", type="primary", key="mk_go_on")
                and ui._guard(m.turn_masking_on, note) is not None
            ):
                _saved("Personal data is masked again.", "mk_")
            return
        reason = st.text_area("Why masking needs to be off", key="mk_reason", height=80)
        top = int(ms.get("max_hours") or 24)
        hours = st.number_input("Turn it back on after (hours)", 1, top, min(24, top), key="mk_hours")
        who = st.text_input(
            "Who approved showing personal data unmasked" + (" (optional)" if m.alone() else ""),
            key="mk_who",
            help="The audit log keeps the name, and lists this as an exception either way."
            if m.alone()
            else "Someone other than you who has a role in Gaia. The audit log keeps the name and lists this as "
            "an exception.",
        )
        if (
            need.button(
                "Turn masking off",
                key="mk_go_off",
                needs=(who.strip() or m.alone()) and reason.strip(),
                say="Say why." if m.alone() else "Say why, and who approved it.",
            )
            and ui._guard(m.turn_masking_off, reason, float(hours), who) is not None
        ):
            _saved("Masking is off. It comes back on by itself.", "mk_")


LEVELS = {"DEBUG": "Detailed", "INFO": "Normal", "WARNING": "Problems only", "ERROR": "Errors only"}


def _audit(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    au, base, logs = d.cfg.audit, m.base_cfg.audit, d.cfg.logs
    levels = list(LEVELS)
    with st.container(key="panel_set_audit"):
        lines(
            [
                ("Audit log, AI calls, job runs and settings are kept for", "6 years"),
                ("Archive folder", mono(au.archive_path) if au.archive_path else "Gaia's own archive volume"),
                ("Last check of the log", e(m.audit_status(ui._near))),
            ]
        )
        if st.button("Open the check of the log", key="au_see", type="tertiary"):
            st.session_state["logtab"] = "Is the log intact?"
            st.switch_page(ui._pages()["Audit"])
        d.put(
            "audit",
            auditor_group=ui._pick(
                "Group that can read the log",
                "principals",
                au.auditor_group,
                "au_auditors",
                blank="None",
                help="Changes the grant script. Run it from Settings → Grants.",
            ),
        )
        d.put(
            "logs",
            level=st.selectbox(
                "App log detail",
                levels,
                levels.index(logs.level),
                key="lg_level",
                format_func=LEVELS.__getitem__,
            ),
        )
        d.put(
            "audit",
            legal_hold=switch(
                "Legal hold",
                bool(base.legal_hold or au.legal_hold),
                "au_hold",
                "It was turned on when Gaia was installed, so it can't be lifted here."
                if base.legal_hold
                else "Nothing in the log is deleted while this is on.",
                disabled=bool(base.legal_hold),
            ),
        )
    with st.expander("Fine tuning"):
        a, b = st.columns(2)
        d.put(
            "audit",
            history_retention_days=whole(
                a,
                "Keep table profiles for (days)",
                au.history_retention_days,
                "au_hist",
                30,
                3650,
                help="What Gaia saw when it drafted something. The latest one always stays.",
            ),
            run_timeout_hours=whole(
                b, "Report a job that still runs after (hours)", au.run_timeout_hours, "au_timeout", 1, 168
            ),
            known_principals=ui._lines(
                st.text_area(
                    "Who else may write to the audit tables, one per line",
                    "\n".join(au.known_principals),
                    height=80,
                    key="au_known",
                    help="A write by anyone else is reported. A change here is sent to the summary webhook.",
                )
            ),
            reconcile_since=st.text_input(
                "Check items against the log from (UTC, blank for everything)",
                au.reconcile_since,
                key="au_since",
                help="A change here is sent to the summary webhook.",
            ).strip(),
        )
        d.put(
            "logs",
            console_level=st.selectbox(
                "Detail in a job's own output",
                levels,
                levels.index(logs.console_level),
                key="lg_console",
                format_func=LEVELS.__getitem__,
            ),
        )
    save_bar(d, "audit", ("au_", "lg_"))
    with st.expander("Approvals outside the usual rules"):
        ui._approval_exceptions(m)
    ui._delta_retention(m)


def _own_address() -> str:
    """Gaia's own web address, when Databricks Apps runs it. Empty anywhere else."""
    if not behind_apps_proxy():
        return ""
    at = urlsplit(os.environ.get("DATABRICKS_APP_URL") or str(st.context.url or ""))
    return f"https://{at.netloc}" if at.scheme == "https" and at.netloc else ""


def _alerts(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    with st.container(key="panel_set_summary"):
        title("Daily summary")
        hook = webhook(
            d,
            "databricks",
            "Send to this webhook",
            "Works with Teams and Slack. Sent when a run leaves something to decide. Leave empty to turn it off.",
            "nt_review",
            "teams_webhook",
        )
        url = d.cfg.databricks.app_url
        # someone who saved it empty wants no link
        own = "" if url or "app_url" in d.saved.get("databricks", {}) else _own_address()
        link = st.text_input(
            "Link to Gaia in the message", url or own, key="nt_url", placeholder="https://"
        ).strip()
        d.put("databricks", app_url=link)
        if own and link == own:
            d.offered["databricks", "app_url"] = own
            meta("This is Gaia's own address. Press Save changes to put it in the messages.")
        if st.button("Send a test", key="nt_test"):
            try:
                with st.spinner("Sending…"):
                    m.send_test_message(hook)
            except (PermissionError, ValueError) as x:
                st.error(ui._err(x))
            else:
                st.success("Sent. Look for it in your channel.")
    with st.container(key="panel_set_breaks"):
        title("When something breaks")
        webhook(
            d,
            "quality",
            "Problem webhook",
            "Data problems and failed pipelines, as they happen.",
            "q_hook",
            "incident_webhook",
        )
        emails = st.text_input(
            "Email when a job fails",
            ", ".join(d.cfg.notifications.failure_emails),
            key="nt_fail",
            placeholder="name@company.com",
            help="Separate people with commas. Set on every Gaia job the next time schedules are applied.",
        )
        d.put("notifications", failure_emails=[x.strip() for x in emails.split(",") if x.strip()])
    save_bar(d, "alerts", ("nt_", "q_hook"))


# Tables -----------------------------------------------------------------------------------------------------
def _tables(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    busy = False
    if s["waiting_grants"] and (job := job_status.state(m, "gaia-core-discover")).busy:
        strip(
            "scope_looking",
            f"<b>Find and describe tables</b> is {'running' if job.state == job_status.RUNNING else 'queued'} "
            f"{e(job_status.sentence(m, job))}. This page looks again by itself when it's done, usually within ten "
            "minutes. The list below says what it can't read then.",
            "notestrip",
        )
        job_status.watch(m, {"gaia-core-discover": None})
        busy = True
    ui._scope_waiting(m, s["waiting_grants"])
    if s["waiting_grants"] and not busy:
        meta(
            "When Gaia has to look at the tables again, Try again starts the job <b>Find and describe tables</b>. It "
            "also drafts what the tables it can now read mean. This page then says that it runs, and when it's done."
        )
    if st.session_state.pop("_scope_from_goal", False):
        strip("scope_goal", "Your goal's tables are ticked below. Nothing is saved yet.", "notestrip")
    inc, exc = ui._scope_picker(m, d.cfg, None)
    st.session_state["_scope_here"] = True
    st.session_state["_set_unsaved"] = "tables" if ui._scope_changed(d.cfg, inc, exc) else None
    preview, note = None, ""
    if not ui._scope_changed(d.cfg, inc, exc):
        ui._not_there(m, inc)
    else:
        with st.container(key="panel_set_scope"):
            title("What changes")
            preview, note = ui._scope_preview(m, inc, exc)
    with st.container(horizontal=True, vertical_alignment="center", key="savebar_scope"):
        go = st.button("Save changes", type="primary", key="scope_save")
        meta(NEXT_RUN)
    journey.not_here(m)
    if go and preview is None:
        wrong = ui._scope_changed(d.cfg, inc, exc)
        st.toast(
            "Nothing was saved. Correct the patterns first."
            if wrong
            else "Nothing has changed."
            if inc
            else "Tick a table or a schema first."
        )
    elif go and preview is not None:
        st.session_state.pop("_set_lost", None)
        ui._commit_scope(m, inc, exc, preview, note)


# Modules ----------------------------------------------------------------------------------------------------
MODULES = {
    "quality": ("Data quality", "Rules, daily checks and problems"),
    "mapping": ("Mapping", "Build new tables from your sources"),
    "pipelines": ("Pipelines", "Production pipelines, tested and watched. Needs Mapping."),
    "semantics": ("KPIs", "One official way to calculate each KPI"),
    "governance": (
        "Governance",
        "Changes who can see tables, after an admin or the security team approves. Needs the Manage permission.",
    ),
}
BUSY_STATES = {*module_setup.BUSY, module_setup.WAITING}
NOT_ON = {
    "blocked": "Not turned on, because {0} couldn't be set up. Turn on {0} first.",
    "not_started": "{0} is ready, but this didn't start. Turn it on again.",
}


def _modules(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    on = {r["module"] for r in s["installed"] if r.get("status") == "installed"}
    rows = {r["module"]: r for r in s["installed"]}
    try:
        pending = {r["module"] for r in m.updates(schedules=False)["modules"] if r["needs_update"]}
    except Exception:
        pending = set()
    if "core" in pending:  # it goes first, which only the Updates page does
        pending = set()
        strip("core_first", "An update of Gaia is ready. Start it on the <b>Updates</b> page.", "notestrip")
    m.modules_ahead()
    todo: list[tuple[str, str, bool, str, str]] = []
    ready = True
    going: dict[str, None] = {}
    with st.container(key="panel_set_modules"):
        for mod, (label, says) in MODULES.items():
            run = m.last_module_action(mod) or {}
            busy = run.get("state") in BUSY_STATES
            line = says
            if busy:
                job = "teardown" if run["action"] == "uninstall" else "setup"
                going[f"gaia-{run['after'] or mod}-{job}"] = None
                line += " · " + (
                    f"Turns on when {MODULES[run['after']][0]} is ready"
                    if run["state"] == module_setup.WAITING
                    else "Being turned " + ("on" if run["action"] == "install" else "off") + " now"
                )
            elif mod in on and run.get("state") == "started" and run.get("action") == "uninstall":
                line += f" · Asked to turn it off {ui._near(run['at'])}. Its job hasn't finished"
            elif mod in on:
                line += f" · version {rows[mod].get('version')}"
                if mod == "quality" and not d.cfg.quality.corrected_schema:
                    line += " · Say below where corrected copies go, and Gaia can fix bad values too"
            elif mod not in on and run.get("state") == "started" and run.get("action") == "install":
                line += f" · Asked to turn it on {ui._near(run['at'])}. Its job hasn't finished"
            elif run.get("state") in NOT_ON:
                line += " · " + NOT_ON[run["state"]].format(MODULES[run["after"]][0])

            def update(mod: str = mod) -> None:
                if mod in pending and st.button("Apply update", key=f"upd_{mod}"):
                    ui._guard(m.apply_update, mod)

            # its own key while busy, so the switch starts from the new state once the job has finished
            key = f"mod_{mod}{'_busy' if busy else ''}"
            want = switch(label, mod in on, key, line, disabled=busy, note=update)
            if want and mod not in on:
                _where_first(d, mod)
                todo.append((mod, "install", False, "", ""))
            elif not want and mod in on:
                ok, purge, confirm, why = _turn_off(m, mod, label)
                ready = ready and ok
                todo.append((mod, "uninstall", purge, confirm, why))
    if d.first:
        meta(
            "If one of these schemas isn't there yet, a Databricks admin makes it with the script in Settings, under "
            "<b>Grants</b>."
        )
    if going:  # the page and the menu follow by themselves
        job_status.watch(m, going)
    st.markdown('<div class="gaia-section">Settings for each module</div>', unsafe_allow_html=True)
    # open while Gaia waits for it: corrections can't be approved before corrected tables have a place
    with st.expander("Data quality", expanded="quality" in on and not d.cfg.quality.corrected_schema):
        _quality_fields(d)
    with st.expander("Mapping"):
        _mapping_fields(d)
    with st.expander("KPIs"):
        _kpi_fields(d)
    with st.expander("Pipelines"):
        _pipeline_fields(d)
    with st.expander("Governance"):
        _governance_fields(d)
    with st.expander("Set when Gaia was installed"):
        meta(
            "Gaia needs these to find its own tables, so they can't change here. Changing them means a new install."
        )
        lines([(k, mono(v)) for k, v in s["deploy_only"].items()])

    def carry_out(note: str) -> bool:
        if not ready:
            st.error("Type the module's name in the box under its switch to turn it off.")
            return False
        first = {"mapping": 0, "pipelines": 1}  # Pipelines builds on Mapping
        order = sorted(todo, key=lambda t: first.get(t[0], 2) * (1 if t[1] == "install" else -1))
        fine, done = True, []
        for mod, action, purge, confirm, why in order:
            if not fine and action == "install" and module_setup.NEEDS.get(mod) in {t[0] for t in todo}:
                continue  # the module it builds on wasn't turned on, and that is the message
            said = partial(_module_said, mod, action)
            out = ui._guard(m.module_action, mod, action, purge, confirm, why or note, _said=said)
            if out is None:
                fine = False
            else:
                done.append(said(out))
                _forget(f"mod_{mod}", f"conf_{mod}", f"purge_{mod}", f"why_{mod}")
        for words in done if fine else []:  # the page is drawn again, so its own messages don't stay
            st.toast(words, icon=":material/check_circle:")
        return fine

    save_bar(
        d,
        "modules",
        ("first_", "ql_", "qw_", "mp_", "map_", "mw_", "sem_", "pb_", "tb_", "pl_", "gs_"),
        also=bool(todo),
        must=_no_place([t[0] for t in todo if t[1] == "install"], d),
        then=carry_out,
    )


# Where a module writes, asked beside its switch: it can't be turned on without one (D-228).
FIRST = {
    "mapping": ("target_schema", "Write mapped tables to", "curated"),
    "semantics": ("metric_view_schema", "Publish metric views to", "metrics"),
    "pipelines": ("prod_schema", "Production tables go to", "curated_prod"),
    "governance": ("policy_schema", "Where mask functions live", "governance"),
}


def _where_first(d: Draft, mod: str) -> None:
    if mod not in FIRST:
        return
    field, label, name = FIRST[mod]
    conf = getattr(d.cfg, mod)
    if getattr(conf, field) or (mod == "governance" and conf.protect_with == "policy_tags"):
        return
    like = _place_for(d, name)
    with st.container(key=f"g-inset-first-{mod}"):
        got = ui._pick(label, "schemas", like, f"first_{mod}", blank="Pick a schema or type a new name")
        if got == like:
            meta("Gaia suggests this one. It is apart from the tables Gaia reads.")
    d.first[mod, field] = got


def _place_for(d: Draft, name: str) -> str:
    """The schema Gaia suggests to write to: in the catalog most of the chosen tables are in, and never one it reads."""
    chosen = [*d.m.assets(), *d.cfg.scope.include]
    catalogs = Counter(c for x in chosen if (c := x.split(".")[0]) and "*" not in c)
    catalog = catalogs.most_common(1)[0][0] if catalogs else d.cfg.state.catalog
    read = {".".join(x.split(".")[:2]).lower() for x in chosen}
    return next(
        x for i in range(1, 100) if (x := f"{catalog}.{name}{'' if i == 1 else f'_{i}'}").lower() not in read
    )


def _no_place(mods: list[str], d: Draft) -> str:
    """One message for every module that is being turned on without a place to write to."""
    asked = [(m, FIRST[m][0]) for m in mods if m in FIRST and (m, FIRST[m][0]) in d.first]
    without = [m for m, field in asked if not d.values.get(m, {}).get(field)]
    if not without:
        return ""
    return (
        f"Say where Gaia may write first: {', '.join(f'{FIRST[m][1]} ({MODULES[m][0]})' for m in without)}."
    )


def _module_said(mod: str, action: str, out: Any) -> str:
    """What happened to one module, by its name: several can change in one save."""
    label = MODULES[mod][0]
    if action != "install":
        return f"{label} is being turned off."
    if out == module_setup.WAITING:
        return f"{label} turns on by itself when {MODULES[module_setup.NEEDS[mod]][0]} is ready."
    return f"{label} is being turned on."


def _turn_off(m: AppModel, mod: str, label: str) -> tuple[bool, bool, str, str]:
    with st.container(key=f"g-inset-off-{mod}"):
        hold = m.legal_hold()
        purge = (
            st.checkbox("Also delete its tables and history", key=f"purge_{mod}", disabled=hold) and not hold
        )
        expected = f"purge {mod}" if purge else mod
        if n := m.waiting_in(mod):
            one = n == 1
            meta(
                f"<b>{n:,} draft{' waits' if one else 's wait'} for a decision.</b> "
                + (
                    f"{'It is' if one else 'They are'} deleted too."
                    if purge
                    else f"{'It leaves' if one else 'They leave'} To review and {'comes' if one else 'come'} back when you "
                    f"turn {e(label)} on again."
                )
            )
        meta(
            f"The jobs of {e(label)} stop and its screens go away. "
            + (
                "Its tables are copied to an archive, then deleted. This can't be undone."
                if purge
                else "Its tables stay, so turning it on again picks up where you left off."
            )
            + (
                " Masks, row filters and access already in place stay as they are."
                if mod == "governance"
                else ""
            )
            + (" A legal hold is on, so its tables can't be deleted." if hold else "")
        )
        why = st.text_input("Why", key=f"why_{mod}", placeholder="Goes in the audit log") if purge else ""
        typed = st.text_input(f'Type "{f"purge {label}" if purge else label}" to confirm', key=f"conf_{mod}")
        said = typed.strip().lower()
        confirm = (
            expected if said in (expected, f"purge {label}".lower() if purge else label.lower()) else typed
        )
    return confirm.strip().lower() == expected and (not purge or bool(why.strip())), purge, confirm, why


def _quality_fields(d: Draft) -> None:
    q = d.cfg.quality
    a, b = st.columns(2)
    d.put(
        "quality",
        max_dryrun_fail_rate=pct(
            a, "Flag a draft rule that fails more than", q.max_dryrun_fail_rate, "ql_dry"
        ),
        default_freshness_hours=float(
            b.number_input(
                "Data is late after (hours)",
                1.0,
                720.0,
                float(q.default_freshness_hours),
                1.0,
                format="%g",
                key="ql_fresh",
            )
        ),
        anomaly_window_runs=whole(a, "Runs to compare with", q.anomaly_window_runs, "ql_window", 3, 60),
        monitor_min_history=whole(
            b, "Runs needed before it compares", q.monitor_min_history, "ql_min", 1, 30
        ),
        anomaly_z=float(
            a.number_input(
                "How unusual before it warns",
                1.0,
                10.0,
                float(q.anomaly_z),
                0.5,
                key="ql_z",
                help="A z-score. Lower warns more often.",
            )
        ),
        score_weights=ui._weights("What counts in the health score", dict(q.score_weights), "qw"),
    )
    d.put(
        "quality",
        suggest_fixes=switch(
            "Suggest a fix for each failing rule",
            q.suggest_fixes,
            "ql_fix",
            "After a check, Gaia works out whether the rule is behind the data or the data is wrong, and "
            "tests its suggestion on the table. No model call.",
        ),
        draft_corrections=switch(
            "Draft corrections for bad data",
            q.draft_corrections,
            "ql_correct",
            "After a check, Gaia drafts what bad values should be and looks for where they started. A person "
            "approves each correction. Gaia never changes the loaded table or its source.",
        ),
        corrected_schema=ui._pick(
            "Put corrected tables in",
            "schemas",
            q.corrected_schema,
            "ql_corrected",
            blank="Not set",
            help="A schema where Gaia may create views. Everyone who can read it will see the corrected tables, "
            "also people who can't read the originals.",
        ),
    )


def _mapping_fields(d: Draft) -> None:
    mp = d.cfg.mapping
    modes = {
        "table": "A table",
        "view": "A view",
        "merge": "A table, updated in place",
        "append": "A table, added to",
    }
    d.put(
        "mapping",
        target_schema=ui._pick(
            "Write mapped tables to", "schemas", mp.target_schema, "map_schema", blank="Not set"
        ),
        write_mode=st.selectbox(
            "Write as",
            list(modes),
            list(modes).index(mp.write_mode),
            key="mp_mode",
            format_func=modes.__getitem__,
        ),
    )
    a, b = st.columns(2)
    d.put(
        "mapping",
        row_count_tolerance=pct(a, "Row counts may differ by", mp.row_count_tolerance, "mp_tol"),
        sample_rows=whole(b, "Rows in a check's sample", mp.sample_rows, "mp_sample", 1, 100000),
        reconcile_tolerance=float(
            a.number_input(
                "Amounts may differ by (share)",
                0.0,
                0.5,
                float(mp.reconcile_tolerance),
                0.001,
                format="%.4f",
                key="mp_rtol",
            )
        ),
        reconcile_sample=whole(b, "Rows compared one by one", mp.reconcile_sample, "mp_rs", 1, 1000),
        candidate_weights=ui._weights(
            "What counts when picking a source column", dict(mp.candidate_weights), "mw"
        ),
    )
    st.markdown("**Match records**")
    a, b = st.columns(2)
    d.put(
        "mapping",
        match_max_shared=whole(
            a, "Ignore a value more records share than", mp.match_max_shared, "mp_ms", 2, 1000
        ),
        match_max_repeated=whole(
            b, "Ignore a value one table repeats more than", mp.match_max_repeated, "mp_mr", 1, 100
        ),
        match_max_group=whole(
            a, "Stop when one match has more records than", mp.match_max_group, "mp_mg", 2, 10000
        ),
        match_max_unclear=whole(b, "Unclear pairs to keep", mp.match_max_unclear, "mp_mu", 1, 5000),
        match_max_drafts=whole(a, "Rules to draft in one run", mp.match_max_drafts, "mp_md", 0, 100),
    )


def _secret_parts(ref: str) -> dict[str, str]:
    m = ui.SECRET_RE.match(ref)
    return {"secret_scope": m.group(1) if m else "", "secret_key": m.group(2) if m else ""}


def _kpi_fields(d: Draft) -> None:
    sem = d.cfg.semantics
    pb, tb = sem.powerbi, sem.tableau
    d.put(
        "semantics",
        metric_view_schema=ui._pick(
            "Publish metric views to", "schemas", sem.metric_view_schema, "sem_schema", blank="Not set"
        ),
        min_usage=whole(st, "Uses before a query counts as a KPI", sem.min_usage, "sem_use", 1, 100),
        group_by=st.radio(
            "One metric view per",
            ["fact_table", "subject_area"],
            ["fact_table", "subject_area"].index(sem.group_by),
            format_func={"fact_table": "Fact table", "subject_area": "Subject area"}.__getitem__,
            horizontal=True,
            key="sem_group",
        ),
        view_name_template=st.text_input(
            "Metric view name", sem.view_name_template, key="sem_tpl", help="Must contain {table}."
        ),
    )
    bi = switch(
        "Read KPI definitions from BI tools",
        sem.aibi_dashboards or pb.enabled or tb.enabled,
        "sem_bi",
        "Gaia compares the KPIs in your reports with the ones in query history.",
    )
    aibi, on = False, {"powerbi": False, "tableau": False}
    if bi:
        c = st.columns(3)
        aibi = c[0].toggle("AI/BI dashboards", sem.aibi_dashboards, key="sem_aibi")
        on = {
            "powerbi": c[1].toggle("Power BI", pb.enabled, key="pb_on"),
            "tableau": c[2].toggle("Tableau", tb.enabled, key="tb_on"),
        }
    power, tableau = {**pb.model_dump(), "enabled": False}, {**tb.model_dump(), "enabled": False}
    if on["powerbi"]:
        a, b = st.columns(2)
        now = f"{{{{secrets/{pb.secret_scope}/{pb.secret_key}}}}}" if pb.secret_scope else ""
        power |= {
            "enabled": True,
            "tenant_id": a.text_input("Power BI tenant id", pb.tenant_id, key="pb_tenant"),
            "client_id": b.text_input("Power BI client id", pb.client_id, key="pb_client"),
            "workspace_ids": ui._lines(
                st.text_area(
                    "Power BI workspace ids, one per line",
                    "\n".join(pb.workspace_ids),
                    height=80,
                    key="pb_ws",
                )
            ),
            **_secret_parts(ui._secret_ref("Power BI client secret", now, "pb_secret")),
        }
    if on["tableau"]:
        c = st.columns(3)
        now = f"{{{{secrets/{tb.secret_scope}/{tb.secret_key}}}}}" if tb.secret_scope else ""
        tableau |= {
            "enabled": True,
            "server": c[0].text_input(
                "Tableau server", tb.server, key="tb_server", placeholder="https://tableau.company.com"
            ),
            "site": c[1].text_input("Tableau site", tb.site, key="tb_site"),
            "pat_name": c[2].text_input("Tableau token name", tb.pat_name, key="tb_pat"),
            **_secret_parts(ui._secret_ref("Tableau token", now, "tb_secret")),
        }
    d.put("semantics", aibi_dashboards=aibi, powerbi=power, tableau=tableau)
    if bi:
        meta("Names in your BI tools that differ from the table's name in the catalog:")
        d.put("semantics", bi_table_map=ui._bi_map(sem.bi_table_map))


def _pipeline_fields(d: Draft) -> None:
    p = d.cfg.pipelines
    modes = list(ui.PROD_MODE)
    mode = st.selectbox(
        "How code reaches production",
        modes,
        modes.index(p.prod_deploy or "auto"),
        key="pl_mode",
        format_func=ui.PROD_MODE.__getitem__,
    )
    d.put("pipelines", prod_deploy=None if mode == "auto" else mode)
    if mode != "gaia":
        a, b = st.columns([3, 1])
        repo = a.text_input(
            "Git repository", p.git_remote, key="pl_git", placeholder="https://github.com/acme/data-pipelines"
        ).strip()
        d.put(
            "pipelines",
            git_remote=repo,
            release_branch=b.text_input("Release branch", p.release_branch, key="pl_branch").strip(),
        )
        if repo:  # a token only matters once there is a repository
            d.put(
                "pipelines",
                git_token_secret=ui._secret_ref(
                    "Token that opens pull requests", p.git_token_secret, "pl_tok"
                ),
            )
    a, b = st.columns(2)
    pick = ui._pick
    d.put(
        "pipelines",
        dev_schema=pick(
            "Dev tables go to",
            "schemas",
            p.dev_schema,
            "pl_dev",
            blank="Mapping's schema with _dev added",
            where=a,
        ),
        prod_schema=pick(
            "Production tables go to", "schemas", p.prod_schema, "pl_prod", blank="Not set", where=b
        ),
        run_as_dev=pick(
            "Dev runs as", "service_principals", p.run_as_dev, "pl_rdev", blank="Whoever deploys it", where=a
        ),
        run_as_prod=pick(
            "Production runs as",
            "service_principals",
            p.run_as_prod,
            "pl_rprod",
            blank="Whoever deploys it",
            where=b,
        ),
    )
    times = list(dict.fromkeys([p.schedule, *ui.SCHEDULES]))
    zones = _zones(p.timezone)
    actions = list(ui.PIPE_ACTION)
    styles = ui.PIPE_STYLE
    d.put(
        "pipelines",
        schedule=a.selectbox(
            "Runs",
            times,
            times.index(p.schedule),
            key="pl_sched",
            accept_new_options=True,
            format_func=lambda x: ui.SCHEDULES.get(x, f"Custom (Quartz): {x}"),
            help="Pick one, or type a Quartz cron expression.",
        ),
        timezone=b.selectbox("Time zone", zones, 0, key="pl_tz"),
        error_action=a.selectbox(
            "When a row breaks an error rule",
            actions,
            actions.index(p.error_action),
            key="pl_err",
            format_func=ui.PIPE_ACTION.__getitem__,
        ),
        style=b.selectbox(
            "Build as",
            list(styles),
            list(styles).index(p.style),
            key="pl_style",
            format_func=styles.__getitem__,
        ),
        monthly_cost_alert=float(
            a.number_input(
                "Cost alert, each month (USD)", 0.0, None, float(p.monthly_cost_alert), 50.0, key="pl_cost"
            )
        ),
        dbu_price=float(
            b.number_input("Price of one DBU (USD)", 0.0, None, float(p.dbu_price), 0.05, key="pl_dbu")
        ),
        quarantine_retention_days=whole(
            a, "Keep rows set aside for (days)", p.quarantine_retention_days, "pl_qdays", 1, 2190
        ),
        workspace_path=b.text_input("Pipeline files live in", p.workspace_path, key="pl_path").strip(),
        file_drops=ui._rows_editor(
            "Files that land in a volume",
            [x.model_dump() for x in p.file_drops],
            {
                "name": st.column_config.TextColumn("First table", required=True),
                "path": st.column_config.TextColumn(
                    "Folder", help="/Volumes/<catalog>/<schema>/<volume>/<folder>"
                ),
                "format": st.column_config.SelectboxColumn("Format", options=["csv", "json", "parquet"]),
                "feeds": st.column_config.TextColumn("Feeds (tables, comma-separated)"),
            },
            "pl_drops",
        ),
        external_sources=ui._rows_editor(
            "Sources that aren't in the catalog yet",
            [x.model_dump() for x in p.external_sources],
            {
                "name": st.column_config.TextColumn("Name", required=True),
                "system": st.column_config.TextColumn("System"),
                "landing_table": st.column_config.TextColumn("Lands in (catalog.schema.table)"),
                "feeds": st.column_config.TextColumn("Feeds (tables, comma-separated)"),
                "note": st.column_config.TextColumn("Note"),
            },
            "pl_ext",
        ),
        promotion_second_person=switch(
            "A second engineer releases to production",
            bool(p.promotion_second_person),
            "pl_2p",
            "Whoever approved the code can't release it. Turning this off needs a reason.",
        ),
    )


def _governance_fields(d: Draft) -> None:
    g, m = d.cfg.governance, d.m
    meta(
        "Nothing here changes a table. Each change is a proposal that someone with the security role approves."
    )
    modes = {"masks": "A mask on each column", "policy_tags": "A tag that our own access policies look for"}
    mode = st.radio(
        "Protect sensitive columns with",
        list(modes),
        list(modes).index(g.protect_with),
        format_func=modes.__getitem__,
        key="gs_mode",
        horizontal=True,
    )
    d.put(
        "governance",
        protect_with=mode,
        policy_schema=ui._pick(
            "Where mask functions live",
            "schemas",
            g.policy_schema,
            "gs_schema",
            blank="Not set",
            help="A schema only for these functions, not Gaia's own. Never delete it: tables that use the "
            "functions can't be read without them.",
        ),
    )
    a, b = st.columns(2)
    if mode == "policy_tags":
        d.put(
            "governance",
            policy_tag_key=a.text_input("Tag your policies look for", g.policy_tag_key, key="gs_tag").strip(),
            policy_tag_value=b.text_input(
                "Its value",
                g.policy_tag_value,
                key="gs_val",
                help="Empty: the kind of data, like email or ssn.",
            ).strip(),
        )
    d.put(
        "governance",
        clear_groups=ui._groups(
            a.text_input(
                "Who sees real values",
                ", ".join(g.clear_groups),
                key="gs_clear",
                placeholder=d.cfg.privacy.data_viewer_group,
                help="Databricks account groups, or people by email. Separate with commas. Empty: the group on the Privacy page.",
            )
        ),
        broad_groups=ui._groups(
            b.text_input(
                "Groups too broad for sensitive tables",
                ", ".join(g.broad_groups),
                key="gs_broad",
                help="Gaia proposes taking their access away when a table has sensitive columns without a mask.",
            )
        ),
    )
    if mode == "masks":  # a group chosen here can still see masked values: said as Governance says it
        now = d.values["governance"]["clear_groups"] or ui._groups(d.cfg.privacy.data_viewer_group or "")
        meta(e(m.who_really_sees(now)) + " Everyone else sees masked values.")
    meta("Which group should own which tables:")
    rules = st.data_editor(
        pd.DataFrame([r.model_dump() for r in g.owner_groups] or [{"tables": "", "group": ""}]),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key="gs_owners",
        column_config={
            "tables": st.column_config.TextColumn("Tables", help="A pattern, like main.sales.*"),
            "group": st.column_config.TextColumn("Group"),
        },
    )
    d.put(
        "governance",
        owner_groups=[
            {"tables": str(x["tables"]).strip(), "group": str(x["group"]).strip()}
            for x in rules.fillna("").to_dict("records")
            if str(x["tables"]).strip() or str(x["group"]).strip()
        ],
        exempt_gaia_jobs=switch(
            "Gaia's jobs see real values",
            g.exempt_gaia_jobs,
            "gs_exempt",
            "Off: profiles, quality rules and loads read masked data, which can break them.",
        ),
    )


# Schedules --------------------------------------------------------------------------------------------------
WEEK = {
    "MON": "Every Monday",
    "TUE": "Every Tuesday",
    "WED": "Every Wednesday",
    "THU": "Every Thursday",
    "FRI": "Every Friday",
    "SAT": "Every Saturday",
    "SUN": "Every Sunday",
}
HOURS = (1, 2, 3, 4, 6, 8, 12)
MINUTES = (5, 10, 15, 30, 60, 120, 360, 720, 1440)


def _every(n: int) -> str:
    if n % 60:
        return f"Every {n} minutes"
    return "Every day" if n == 1440 else "Every hour" if n == 60 else f"Every {n // 60} hours"


def _schedules(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    try:
        got = m.schedules()
    except Exception as x:
        st.error(ui._err(x))
        return
    ap = d.cfg.autopilot
    with st.container(key="panel_set_autopilot"):
        title("On its own")
        d.put(
            "autopilot",
            enabled=switch(
                "Start the next step when it's ready",
                ap.enabled,
                "sch_auto",
                "Gaia finds newly chosen tables, drafts rules, looks for KPIs and writes code without waiting "
                "for a button. It only drafts and checks. People still approve.",
            ),
            retry_failed_jobs=switch(
                "Run a failed job again before asking anyone",
                ap.retry_failed_jobs,
                "sch_retry",
                "At most twice a day for each job, and never for a job that builds, releases or changes access.",
            ),
        )
        rv = d.cfg.review
        check = switch(
            "Have a second model check what Gaia is sure about",
            rv.second_opinion,
            "sch_second",
            "One extra model call per table. A draft the second model doubts is left out of approve all and "
            "says why. It stops when the AI budget is nearly used.",
        )
        d.put(
            "review",
            second_opinion=check,
            auto_approve=switch(
                "Approve column meanings both models agree on",
                rv.auto_approve and check,
                "sch_approve",
                "Off unless you turn it on. Gaia approves a column meaning itself when it is sure, the second "
                "model agrees and the column holds nothing personal. Every one is in the audit log, and "
                "anyone who may approve can undo it.",
                disabled=not check,
            ),
        )
        gn = d.cfg.genie
        keep = switch(
            "Keep a Genie space written from approved work",
            gn.enabled,
            "sch_genie",
            "Approved descriptions, meanings, relationships, rules and official KPIs become a Genie space "
            "people can ask in plain words. Gaia rewrites it when approved work changes. No model call of "
            "Gaia's own.",
        )
        score = switch(
            "Score it with the official KPIs",
            gn.check,
            "sch_genie_check",
            "At most once a day, Gaia asks Genie each official KPI and counts how many it answers the way "
            "the official formula does.",
            disabled=not keep,
        )
        d.put("genie", enabled=keep, **({"check": score} if keep else {}))
        how = st.selectbox(
            "With more than one schema",
            list(GENIE_SCHEMAS),
            index=list(GENIE_SCHEMAS).index(gn.per_schema),
            format_func=GENIE_SCHEMAS.__getitem__,
            key="sch_genie_schemas",
            disabled=not keep,
            help="One space answers questions that cross schemas, like sales by member. A space holds "
            f"{gn.max_tables} tables, so past that each schema also gets its own.",
        )
        d.put("genie", per_schema=how)
        d.put(
            "genie",
            share_with=ui._groups(
                st.text_input(
                    "Groups that can ask it",
                    ", ".join(gn.share_with),
                    key="sch_genie_share",
                    disabled=not keep,
                    help="Separate with commas. Empty: only whoever runs Gaia's jobs, and workspace admins. "
                    "It gives no access to data: Genie answers each person from the tables they can read.",
                )
            ),
        )
    jobs = got["jobs"]
    now = {r["job"]: _schedule_now(r) for r in jobs}
    zones = [now[r["job"]]["timezone"] for r in jobs if r["kind"] == "cron"]
    zone = max(dict.fromkeys(zones), key=zones.count) if zones else "UTC"
    values: dict[str, Any] = {}
    grid = [2.2, 0.7, 1.7, 1.3]
    ss_zone = str(
        st.session_state.get("sch_tz") or ""
    )  # the next run under each name is in the reader's own zone
    with st.container(key="panel_rows_sched"):
        with st.container(key="thead_sched"):
            for cell, head in zip(
                st.columns(grid), ("Job", "On", "Runs", f"At ({ss_zone or zone})"), strict=True
            ):
                cell.markdown(head)
        for r in jobs:
            values[r["job"]] = _schedule_row(r, now[r["job"]], zone, grid)
    for r in jobs:
        if r["module_on"] and values[r["job"]]["paused"] and (why := NEEDED.get(r["job"])):
            st.warning(f"**{r['label']}** is off. {why}")
    here = job_status.zone().key
    picked = st.selectbox("Time zone", _zones(zone, here), 0, key="sch_tz", width=300)
    if here != picked:
        meta(f"The times under At are in this time zone. The next runs are shown in yours, {e(here)}.")
    _also_starts(m)
    changed = {}
    for r in jobs:
        job = r["job"]
        if not r["module_on"]:
            continue
        v = values[job]
        if r["kind"] == "cron" and picked != zone:
            v = {**v, "timezone": picked}
        if v != now[job]:
            changed[job] = v

    def apply(note: str) -> bool:
        if not changed:  # only the switches above changed: no job's schedule needs applying
            return True
        try:
            with st.spinner("Applying…"):
                run = m.save_schedules(changed, note)
        except (PermissionError, ValueError) as x:
            st.error(ui._err(x))
            return False
        if not run:
            st.toast(
                "Saved. The job that applies schedules isn't deployed, so they apply on the next update."
            )
        return True

    save_bar(d, "schedules", ("sch_",), also=bool(changed), must_note=bool(changed), then=apply)
    if last := got["last_applied"]:
        failed = sorted(
            {
                sched.LABELS.get(x, x)
                for x in (str(r.get("entity_id")) for r in last if r.get("outcome") == "failed")
            }
        )
        meta(
            f"A schedule was last changed in Databricks {e(ui._near(last[0].get('event_at')))}."
            + (f" Couldn't change: {e(', '.join(failed))}." if failed else "")
        )


# What is lost while one of these is off
NEEDED = {
    "gaia-core-audit-verify": "Nobody is told if someone changes the audit log.",
    "gaia-core-audit-archive": "New audit records are kept only in the audit log, with no second copy.",
}


def _also_starts(m: AppModel) -> None:
    """What Gaia starts without a clock: after the step before it, or after a person's decision."""
    rows = [
        (j.label, *job_status.STARTS_WHEN[j.job])
        for j in m.runnable_jobs()
        if j.job in job_status.STARTS_WHEN
    ]
    if not rows:
        return
    on = m.g.cfg.autopilot.enabled
    with st.container(key="panel_set_sched_when"):
        title("Also starts by itself")
        for label, when, auto in rows:
            off = auto and not on
            st.markdown(
                f'<div class="swname">{e(label)}</div><div class="gaia-meta">{e(when)}'
                + (". Off while “Start the next step when it's ready” is off" if off else "")
                + "</div>",
                unsafe_allow_html=True,
            )


GENIE_SCHEMAS = {
    "auto": "One space, and one per schema when it gets too big",
    "always": "One space, and always one per schema",
    "never": "One space only",
}


def _schedule_now(r: dict[str, Any]) -> dict[str, Any]:
    """What a job's schedule is today: saved over deployed, in the shape that is saved."""
    saved, dep = r["saved"] or {}, r["deployed"] or {}
    periodic = r["kind"] == "periodic"
    return {
        "paused": bool(saved["paused"] if "paused" in saved else dep.get("paused")),
        "cron": None if periodic else str(saved.get("cron") or dep.get("cron") or sched.daily(5, 0)),
        "timezone": str((saved.get("timezone") if saved.get("cron") else dep.get("timezone")) or "UTC"),
        "every_minutes": int(saved.get("every_minutes") or dep.get("every_minutes") or 15)
        if periodic
        else None,
    }


def _schedule_row(r: dict[str, Any], now: dict[str, Any], zone: str, grid: list[float]) -> dict[str, Any]:
    job, out = r["job"], dict(now)
    with st.container(key=f"schrow_{job}"):
        c = st.columns(grid, vertical_alignment="center")
        under = ""
        if not r["module_on"]:
            under = f"Off while {MODULES[r['module']][0]} is off"
        elif r["deployed"] is None:
            under = "Not deployed yet"
        elif due := sched.next_run(now):
            under = f"Next {job_status.clock(due)}"
            if now["timezone"] != zone:
                under += f". Set in {now['timezone']} time"
        elif now["timezone"] != zone:
            under = f"In {now['timezone']} time"
        c[0].markdown(
            f'<div class="swname">{e(r["label"])}</div>'
            + (f'<div class="gaia-meta">{e(under)}</div>' if under else ""),
            unsafe_allow_html=True,
        )
        if not r["module_on"]:
            return out
        out["paused"] = not c[1].toggle(
            f"{r['label']} is on", not now["paused"], key=f"sch_on_{job}", label_visibility="collapsed"
        )
        label = f"How often: {r['label']}"
        if r["kind"] == "periodic":
            mins = sorted({*MINUTES, now["every_minutes"]})
            out["every_minutes"] = c[2].selectbox(
                label,
                mins,
                mins.index(now["every_minutes"]),
                key=f"sch_runs_{job}",
                format_func=_every,
                label_visibility="collapsed",
            )
            return out
        was = sched.describe(now["cron"])
        at0 = dt.time(int(was["hh"]), int(was["mm"]))
        kinds = {"daily": "Every day", **WEEK, **{f"h{n}": _every(n * 60) for n in HOURS}, "custom": "Custom"}
        kind = {"weekly": was["day"], "hourly": f"h{was.get('every')}"}.get(was["kind"], was["kind"])
        kinds.setdefault(kind, f"Every {was.get('every')} hours")
        pick = c[2].selectbox(
            label,
            list(kinds),
            list(kinds).index(kind),
            key=f"sch_runs_{job}",
            format_func=kinds.__getitem__,
            label_visibility="collapsed",
        )
        if pick == "custom":
            out["cron"] = (
                c[3]
                .text_input(
                    f"Quartz cron: {r['label']}",
                    now["cron"],
                    key=f"sch_cron_{job}",
                    label_visibility="collapsed",
                    help="A Quartz expression, like 0 30 2 * * ?",
                )
                .strip()
            )
        elif pick.startswith("h"):
            out["cron"] = now["cron"] if pick == kind else sched.hourly(int(pick[1:]))
        else:
            at = c[3].time_input(f"At: {r['label']}", at0, key=f"sch_at_{job}", label_visibility="collapsed")
            out["cron"] = (
                sched.daily(at.hour, at.minute) if pick == "daily" else sched.weekly(pick, at.hour, at.minute)
            )
    return out


# People -----------------------------------------------------------------------------------------------------
ROLES = {
    Role.ADMIN: ("Admin", "Everything: settings, roles and every approval. Keep this to two or three people"),
    Role.ENGINEER: ("Engineer", "Reviews meanings, mappings and code"),
    Role.OWNER: ("Business owner", "Decides about their own tables and KPIs"),
    Role.SECURITY: ("Security", "Approves who can see data in Databricks"),
    Role.AUDITOR: ("Auditor", "Reads the audit log, and changes nothing"),
    Role.DATA_VIEWER: ("Data viewer", "Sees sample values in Gaia"),
    Role.VIEWER: ("Viewer", "Looks around, and changes nothing"),
}


def _chips(words: Iterable[str], cls: str = "") -> str:
    return f'<div class="chips {cls}">' + "".join(chip(x) for x in words) + "</div>"


def _where(pattern: Any) -> str:
    return "" if everywhere(pattern) else f" on {pattern}"


FEW = 3  # more admins than this and the page says so
SHOW = 50  # people drawn at once


def _roles(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    ss = st.session_state
    u = m.users()
    admins, held = u["admins"], u["people"]
    n, groups = len(admins), u["admin_groups"]
    said = f"{n} admin{'' if n == 1 else 's'}: {_few(admins)}" if n else ""
    if groups:  # a group isn't one admin, and Gaia can't say how many it is
        one = f"Everyone in {_few(groups)} is {'also ' if n else ''}an admin"
        said += (". " if said else "") + one + ", and Gaia can't see who that is"
    if n > FEW:
        strip(
            "many_admins",
            f"{n} people are admins, and an admin can do everything. Two or three is enough for most companies.",
        )
    strip(
        "roles_see",
        "A role here also lets a person see data in Gaia. Gaia reads tables with its own access, so they can see values "
        "and counts from a table they can't open in Databricks. Give roles only to people who may see that data.",
    )
    grid = [3, 3.8, 1.2]
    with st.container(key="panel_rows_people"):
        tools = panel_head("people", "People and groups", e(said))
        if tools.button("Add someone", key="people_add", type="primary"):
            _person(m, "", [])
        find = ""
        if len(held) > 8:
            with st.container(key="prow_people_find"):
                find = st.text_input(
                    "Find",
                    key="people_find",
                    placeholder="Find a person or group",
                    label_visibility="collapsed",
                )
        rows = [x for x in held if find.strip().lower() in x["name"].lower()]
        with st.container(key="thead_people"):
            for cell, head in zip(st.columns(grid), ("Name", "Can do", ""), strict=True):
                cell.markdown(head)
        cap = int(ss.get("people_cap", SHOW))
        try:
            listed = {x.lower() for x in ui._option_list("principals")}
        except Exception:
            listed = set()
        # only the names the list doesn't have are looked up one by one
        nobody = m.not_in_databricks(x["name"] for x in rows[:cap] if x["name"].lower() not in listed)
        for i, x in enumerate(rows[:cap]):
            with st.container(key=f"schrow_person_{i}"):
                c = st.columns(grid, vertical_alignment="center")
                c[0].markdown(
                    f'<div class="swname">{e(x["name"])}</div><div class="gaia-meta">{e(_who(m, x))}</div>'
                    + (
                        '<div class="gaia-meta">Databricks doesn\'t know this name, so nobody can sign in with it</div>'
                        if x["name"] in nobody
                        else ""
                    ),
                    unsafe_allow_html=True,
                )
                c[1].markdown(_held(x), unsafe_allow_html=True)
                if c[2].button("Change", key=f"person_{x['name']}"):
                    _person(m, x["name"], x["roles"])
        if not rows:
            with st.container(key="prow_people_none"):
                st.markdown("Nobody here by that name. **Add someone** gives a person their first role.")
        if len(rows) > cap and st.button(f"Show {min(SHOW, len(rows) - cap)} more", key="people_more"):
            ss["people_cap"] = cap + SHOW
            st.rerun()
    with st.container(key="panel_set_roles"):
        title("What each role can do")
        st.markdown(
            html_table(["Role", "What they do"], [[f"<b>{a}</b>", e(b)] for a, b in ROLES.values()]),
            unsafe_allow_html=True,
        )
    with st.container(key="panel_set_two"):
        two = d.cfg.review.two_people
        d.put(
            "review",
            two_people=switch(
                "Ask for two people, even for admins",
                d.cfg.review.two_people,
                "role_two",
                "Off: an admin can do every step alone, and approving their own work is marked in the audit log. "
                "On: access changes, production releases, business rules and KPIs people wrote need someone else "
                "to approve them. Turning it off again needs a reason.",
            ),
        )
        if d.values["review"]["two_people"] and not two and n < 2:
            st.warning(
                "Gaia knows of only one admin by name. Before you save, make sure someone else can approve"
                + (f": who is in {_few(groups)}?" if groups else ", or this work stays waiting.")
            )
    save_bar(d, "roles", ("role_two",))


def _few(names: list[str]) -> str:
    return ", ".join(names[:FEW]) + (f" and {len(names) - FEW} more" if len(names) > FEW else "")


def _who(m: AppModel, x: dict[str, Any]) -> str:
    if x["group"]:
        if x["members"] is None:
            return "Databricks group. Gaia can't see who is in it"
        k = len(x["members"])
        return f"Group of {k}: {_few(x['members'])}"
    return "You" if x["name"].lower() == m.actor.name.lower() else "Person"


def _held(x: dict[str, Any]) -> str:
    own = [f"{ROLES[Role(r['role'])][0]}{_where(r['scope'])}" for r in x["roles"]]
    by: dict[str, list[str]] = {}
    for v in x["via"]:
        name = ROLES[Role(v["role"])][0]
        if name not in by.setdefault(v["from"], []):
            by[v["from"]].append(name)
    out = _chips(own) if own else ""
    # one line for all areas, not one each
    owns = [x for x in by if x.endswith(AREAS)]
    if len(owns) > 1:
        first = by[owns[0]]
        by = {x: n for x, n in by.items() if x not in owns}
        by[f"Business owners: {', '.join(x.removesuffix(AREAS) for x in owns)}"] = first
    for source, names in by.items():
        out += f'<div class="gaia-meta">{e(", ".join(names))} through {e(source)}</div>'
    return out


def _person(m: AppModel, name: str, held: list[dict[str, Any]]) -> None:
    st.dialog("Change roles" if name else "Add someone", width="large", on_dismiss=redraw.closed("per_"))(
        _person_in
    )(m, name, held)


def _person_in(m: AppModel, name: str, held: list[dict[str, Any]]) -> None:
    with snapshot.page(m.g.store, "dialog", "roles", m.actor.name):  # its own when only this is redrawn
        _person_form(m, name, held)


def _person_form(m: AppModel, name: str, held: list[dict[str, Any]]) -> None:
    k = f"per_{name or 'new'}"
    if name:
        st.markdown(f'<div class="swname">{e(name)}</div>', unsafe_allow_html=True)
    else:
        name = ui._pick(
            "Person or group",
            "principals",
            "",
            f"{k}_who",
            blank="Nobody chosen yet. Type a name to find them",
            aside="They aren't in the list below: let me type the name",
        )
        have = next((x for x in m.users()["people"] if x["name"].lower() == name.lower()), None)
        if name and have and have["roles"]:
            st.info(f"{name} already has roles. Close this and use Change beside their name.")
            return
    _elsewhere(m, name)
    st.markdown("**On every table**")
    want: list[tuple[str, str]] = []
    now = {r["role"] for r in held if everywhere(r["scope"])}
    for kind, (label, says) in ROLES.items():
        if st.checkbox(f"**{label}**: {says}", kind.value in now, key=f"{k}_{kind.value}"):
            want.append(
                (
                    kind.value,
                    next(
                        (x["scope"] for x in held if x["role"] == kind.value and everywhere(x["scope"])), "*"
                    ),
                )
            )
    st.markdown("**On some tables only**")
    for i, r in enumerate(x for x in held if not everywhere(x["scope"])):
        if st.checkbox(f"{ROLES[Role(r['role'])][0]} on {r['scope']}", True, key=f"{k}_some_{i}"):
            want.append((r["role"], r["scope"]))
    a, b = st.columns(2)
    limited = [x.value for x in ROLES if x not in (Role.ADMIN, Role.AUDITOR, Role.SECURITY)]
    extra = a.selectbox(
        "Role",
        ["", *limited],
        key=f"{k}_xrole",
        format_func=lambda r: ROLES[Role(r)][0] if r else "None",
    )
    tables = b.text_input(
        "Tables",
        key=f"{k}_xscope",
        placeholder="main.sales.*",
        help="One pattern, like main.sales.* for a schema.",
    )
    if extra and tables.strip():
        want.append((extra, tables.strip()))
        if not m.matches_a_table(tables.strip()):
            st.warning(f"Gaia looks after no table that matches {tables.strip()} yet.")
    before = {(r["role"], r["scope"]) for r in held}
    changed = set(want) != before and not (extra and not tables.strip())
    if name and held and not want:
        other: list[Any] = next(
            (x["via"] for x in m.users()["people"] if x["name"].lower() == name.lower()), []
        )
        if not other:  # with a role from elsewhere they keep that one, which the line above says
            st.warning(f"{name} won't be able to use Gaia, unless a group they're in has a role.")
    is_admin = bool(name) and Role.ADMIN.value in now
    stuck = m.last_admin(name) if is_admin else ""  # said before the last press, not after it
    if name and held and (n := m.named_in_masks(name)):
        meta(
            f"{e(name)} is named in the mask or row filter of {n:,} column{'' if n == 1 else 's'} or table"
            f"{'' if n == 1 else 's'}, so they see the real values there whatever their roles are. Change that in "
            "Governance, under Who sees real values."
        )
    if is_admin and (Role.ADMIN.value not in {r for r, s in want if everywhere(s)}):
        if stuck:
            st.error(stuck)
        elif m.is_me(name):
            st.warning("You're taking the admin role from yourself. Another admin has to give it back.")
    if want:
        ui._unknown_names(m, [name])
    why = st.text_input("Why (needed to save)", key=f"{k}_why", placeholder="Goes in the audit log")
    # never grey: a button that is off can't say what is missing
    lacks = (
        "Pick a person or group first."
        if not name
        else f"Say on which tables they get the role {ROLES[Role(extra)][0]}, such as main.sales.*."
        if extra and not tables.strip()
        else "Tick at least one role first."
        if not want and not before
        else "Nothing has changed yet. Tick or untick a role first."
        if not changed
        else need.WHY
    )
    if need.button(
        "Save",
        key=f"{k}_save",
        type="primary",
        needs=bool(name and changed and why.strip()),
        say=lacks,
    ) and ui._try(m.set_roles, name, want, why):
        _saved(f"Saved the roles of {name}.", "per_", "people_")
    if stuck and (Role.ADMIN.value, "*") in want:
        meta(f"{e(name)} can't lose every role. {e(stuck)}")
    elif is_admin and not stuck and m.is_me(name):
        meta("Taking every role takes the admin role too, and another admin has to give it back.")
    if (
        name
        and held
        and not stuck
        and need.button(f"Take every role from {name}", key=f"{k}_out", type="tertiary", needs=why)
        and ui._try(m.set_roles, name, [], why)
    ):
        _saved(f"{name} has no roles of their own any more.", "per_", "people_")


def _elsewhere(m: AppModel, name: str) -> None:
    """The roles someone has through a group or an area. Said above the ticks, which are only their own roles."""
    via: dict[str, list[str]] = {}
    for v in next((x["via"] for x in m.users()["people"] if x["name"].lower() == name.lower()), []):
        roles_there = via.setdefault(str(v["from"]), [])
        if (label := ROLES[Role(v["role"])][0].lower()) not in roles_there:
            roles_there.append(label)
    if via:  # said once, however many roles come from elsewhere
        where = "; ".join(f"{' and '.join(names)} through {source}" for source, names in via.items())
        areas = [x.endswith(AREAS) for x in via]
        fix = ([] if all(areas) else ["change the group's roles, or who is in the group"]) + (
            ["edit the area under **Business owners**"] if any(areas) else []
        )
        st.info(
            f"The ticks below are the roles given to them by name. They also have: {where}. Taking roles away here "
            f"doesn't change that. To change it, {', and '.join(fix)}."
        )


AREAS = " in Business owners"  # how the model says that a role comes from an area


def _owners(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    ss = st.session_state
    o = m.ownership()
    areas = o["domains"]
    n = len(areas)
    grid = [1.2, 1.4, 2.2, 1.4, 0.8]
    with st.container(key="panel_rows_areas"):
        tools = panel_head("areas", f"{n} area{'' if n == 1 else 's'}" if n else "No areas yet")
        if tools.button("Add an area", key="own_add"):
            ss["own_open"] = n
            ss["own_show"] = True
            ss.pop("own_start", None)
        if areas:
            with st.container(key="thead_areas"):
                for cell, head in zip(
                    st.columns(grid), ("Area", "Owner", "Helpers", "Tables", ""), strict=True
                ):
                    cell.markdown(head)
        for i, a in enumerate(areas):
            who, _, job = str(a["owner"]).partition(",")
            with st.container(key=f"schrow_area_{i}"):
                c = st.columns(grid, vertical_alignment="center")
                under = f'<div class="gaia-meta">{e(job.strip() or a.get("owner_email") or "")}</div>'
                for col, x in zip(
                    c[:4],
                    (
                        f'<div class="swname">{e(a["name"])}</div>',
                        f'<div class="swname">{e(who)}</div>{under}',
                        _chips(a["stewards"]),
                        "<div>"
                        + "<br>".join(mono(x) for x in a["tables"])
                        + (
                            '<div class="gaia-meta">Gaia reads no table here yet</div>'
                            if all(x in o["empty"] for x in a["tables"])
                            else ""
                        )
                        + "</div>",
                    ),
                    strict=True,
                ):
                    col.markdown(x, unsafe_allow_html=True)
                if c[4].button("Edit", key=f"own_edit_{i}"):
                    ss.pop("own_more", None)
                    ss["own_open"] = i
                    ss["own_show"] = True
        if not areas:
            with st.container(key="prow_areas_none"):
                st.markdown(
                    "Say who answers for each part of the business, and Gaia asks them about their tables."
                )
    if (shown := ss.get("own_open")) is not None:
        _area_form(m, areas, min(int(shown), n))
        if ss.pop("own_show", False):  # it opens under the list, often out of sight
            bring_into_view("panel_set_area")
    if schemas := o["places"]:
        out = o["uncovered"]
        last = {x: x.removesuffix(".*").rsplit(".", 1)[-1] for x in schemas}  # "main.*" is all of a catalog
        short = Counter(last.values())  # two catalogs can have a schema of the same name
        where = ", ".join(mono(x if short[last[x]] > 1 else last[x]) for x in schemas[:4]) + (
            " and more" if len(schemas) > 4 else ""
        )
        one = len(out) == 1
        strip(
            "no_owner",
            f"Nobody is named yet for the tables you chose in {where}. Until then, questions about them go to the "
            "catalog owner or an admin."
            if not out
            else f"{len(out)} table{'' if one else 's'} in {where} {'has' if one else 'have'} no business owner, so "
            f"questions about {'it' if one else 'them'} go to the catalog owner or an admin.",
        )
        there = {str(a["name"]).lower(): j for j, a in enumerate(areas)}
        with st.container(horizontal=True, key="own_starts"):
            for x in schemas[:STARTS]:
                name = last[x].replace("_", " ").capitalize()
                if short[last[x]] > 1:
                    name += f" in {x.split('.')[0]}"
                if (j := there.get(name.lower())) is not None:  # that area is there, without these tables
                    if st.button(
                        f"Put {x} in {areas[j]['name']}", key=f"own_join_{x}", help=f"Adds {x}.* to the area"
                    ):
                        ss["own_open"], ss["own_more"], ss["own_show"] = j, (j, f"{x}.*"), True
                        st.rerun()
                    continue
                if st.button(f"Add {name}", key=f"own_start_{x}", help=f"Starts an area with {x}.*"):
                    ss["own_open"] = n
                    ss["own_show"] = True
                    ss["own_start"] = {"name": name, "tables": [f"{x}.*"], "stewards": [m.actor.name]}
                    st.rerun()
        if out:
            with st.expander("Show them" if len(out) > 1 else "Show it"):
                st.code("\n".join(out), language=None)


STARTS = 6  # schemas without an owner that get their own button


def _area_form(m: AppModel, areas: list[dict[str, Any]], i: int) -> None:
    new = i >= len(areas)
    ss = st.session_state
    # someone has to answer the questions: the admin who sets it up, unless they choose others
    a = (ss.get("own_start") or {"stewards": [m.actor.name]}) if new else areas[i]
    k = f"own_{'new' + str(a.get('name', '')) if new else i}"
    more = ss.get("own_more")
    if not new and more and more[0] == i:
        a, k = {**a, "tables": [*a["tables"], more[1]]}, f"{k}_{more[1]}"
    with st.container(key="panel_set_area"):
        title("Add an area" if new else f"Edit {a['name']}")
        left, right = st.columns(2)
        name = left.text_input("Area", a.get("name", ""), key=f"{k}_name", placeholder="Finance")
        tables = right.text_input(
            "Tables",
            ", ".join(a.get("tables", [])),
            key=f"{k}_tables",
            placeholder="main.finance.*",
            help="Separate them with commas. A schema's name is enough, such as crm.",
        )
        guess = m.catalog_owner(ui._groups(tables)) if new else ""
        if new:
            fill(f"{k}_owner", guess)
            fill(f"{k}_mail", guess if "@" in guess else "")
        owner = left.text_input(
            "Owner",
            a.get("owner", ""),
            key=f"{k}_owner",
            placeholder="Dana Lee, VP Finance",
            help="The leader who answers for this data. They don't need Databricks.",
        )
        mail = right.text_input("Owner's email", a.get("owner_email") or "", key=f"{k}_mail")
        if guess and owner == guess:
            meta(
                f"{e(guess)} owns these tables in Databricks. Change it if someone else in the business answers "
                "for them."
            )
        try:
            people = ui._option_list("principals")
        except Exception:
            people = []
        helpers = st.multiselect(
            "Helpers",
            sorted({*people, *a.get("stewards", [])}, key=str.lower),
            a.get("stewards", []),
            key=f"{k}_help",
            accept_new_options=True,
            placeholder="People or groups in Databricks",
            help="They answer in Gaia for the owner.",
        )
        if new and list(helpers) == [m.actor.name]:
            meta(
                "Gaia put you here, so the questions reach someone. Choose other people if they know this data better."
            )
        place = i
        if len(areas) + new > 1:
            place = (
                whole(
                    st,
                    "Place in the list",
                    i + 1,
                    f"{k}_place",
                    1,
                    len(areas) + new,
                )
                - 1
            )
            meta(
                "This matters only for a table that fits two areas: it belongs to the first one in the list."
            )
        note = st.text_input(
            "Why this change (optional)", key=f"{k}_note", placeholder="Goes in the audit log"
        )
        row, end = button_row("area", right=True)
        save = row.button("Save area", type="primary", key="own_save")
        cancel = row.button("Cancel", key="own_cancel")
        gone = False
        if not new and end.button("Remove this area", key="own_remove"):
            ss["own_ask"] = i
        if not new and ss.get("own_ask") == i:
            here = [p.lower() for p in areas[i]["tables"]]
            hit = sum(any(fnmatch.fnmatch(t.lower(), p) for p in here) for t in m.assets())
            st.warning(
                f"Remove {ui._plain(areas[i]['name'])}? {'Its table' if hit == 1 else f'Its {hit:,} tables'} then "
                f"{'has' if hit == 1 else 'have'} no business owner, unless another area covers "
                f"{'it' if hit == 1 else 'them'}. Open questions go to the catalog owner or an admin."
            )
            yes = button_row("area_gone")
            gone = yes.button(f"Yes, remove {areas[i]['name']}", key="own_remove_yes")
            if yes.button("Keep it", key="own_remove_no"):
                ss.pop("own_ask", None)
                st.rerun()
    if cancel:
        for x in ("own_open", "own_more", "own_ask"):
            ss.pop(x, None)
        _forget(k)
        st.rerun()
    if not (save or gone):
        return
    if save and not any((name.strip(), tables.strip(), owner.strip(), mail.strip())):
        st.error("An area needs a name, its tables, an owner and at least one helper.")
        return
    rest = [x for j, x in enumerate(areas) if j != i]
    if save:
        rest.insert(
            place,
            {"name": name, "tables": tables, "owner": owner, "owner_email": mail, "stewards": list(helpers)},
        )
    try:
        with st.spinner("Saving…"):
            moved = m.save_ownership(rest, note)
    except settings_svc.SettingsError as x:
        st.error("; ".join(x.fields.values()) or str(x))
    except (PermissionError, ValueError) as x:
        st.error(ui._err(x))
    else:
        for gone_key in ("own_open", "own_more", "own_ask"):
            ss.pop(gone_key, None)
        _saved(
            f"Saved. {moved} waiting item{'' if moved == 1 else 's'} moved." if moved else "Saved.", "own_"
        )


# Advanced ---------------------------------------------------------------------------------------------------
def _grants(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    with st.container(key="panel_set_grants"):
        title("Grant script")
        text(
            f"For Gaia's jobs ({e(m.job_principal())}) and this app. An admin reads it, then runs it. Gaia runs nothing."
        )
        ui.grant_reach(m)
        if "@" in m.job_principal():
            st.info(
                "Gaia's jobs run as a person. A service principal of Gaia's own is safer: the jobs keep running when the "
                "person leaves, and get only the access in this script. The install guide says how to move."
            )
        place = st.container()
        inspect = switch(
            "Also remove permissions it no longer needs",
            False,
            "grants_inspect",
            "Reads today's permissions as the app, then lists the ones to take back.",
        )
        script = m.grant_script(inspect=inspect)
        with place:
            if inspect and script.startswith("-- " + AppModel.INSPECT_WARNING):
                st.warning(AppModel.INSPECT_WARNING)
            st.code(script, language="sql", height=360)
        row = button_row("grants-actions")
        ui._download(
            row,
            "Download script",
            lambda: m.download_grant_script(inspect=inspect),
            "gaia_grants.sql",
            "text/plain",
            key="grants_dl",
            type="primary",
            icon=":material/download:",
        )
        links = m.grant_links()
        if "Open SQL editor" in links:
            row.link_button("Open SQL editor", links["Open SQL editor"])
    if others := {k: v for k, v in links.items() if k != "Open SQL editor"}:
        with st.container(key="panel_set_also"):
            title("Permissions that aren't in the script")
            st.markdown("\n".join(f"- [{k}]({v})" for k, v in others.items()))


def _schedules_differ(m: AppModel, drift: list[dict[str, Any]]) -> None:
    """Jobs that Databricks runs at another time than Settings says, each in words, and one button to set them
    right (D-227)."""
    from gaia.services import schedules

    n = len(drift)
    title(
        f"{n} job{'' if n == 1 else 's'} in Databricks {'has' if n == 1 else 'have'} another schedule than here"
    )
    off = 0
    for x in drift:
        now, want = schedules.words(x["deployed"]), schedules.words(x["expected"])
        name = e(schedules.LABELS.get(x["job"], x["job"]))
        module = schedules.SCHEDULED[x["job"]][0]
        if want == "Paused" and module != "core" and module not in m.installed():
            off += 1
            text(
                f"<b>{name}</b> runs {e(now[:1].lower() + now[1:])}, but {e(MODULES[module][0])} is off, so it has nothing to do."
            )
        elif now == want:  # the same times, but it tells other people when it fails
            text(f"<b>{name}</b> emails other people about failures than Settings, Alerts says.")
        else:
            text(f"<b>{name}</b> is set to “{e(now)}” in Databricks and to “{e(want)}” here.")
    meta(
        "This can happen after Gaia was deployed again, or when someone changed a job in Databricks. Setting them "
        "right changes only the schedules."
    )
    label = "Turn it off" if off == n == 1 else "Use the schedules set here"
    if st.button(label, type="primary", key="fix_schedules") and ui._guard(
        m.apply_update, "core", force=True
    ):
        st.info("Gaia is setting the schedules. It takes a few minutes.")


def _watch_update(m: AppModel, busy: list[str]) -> None:
    """Looks again by itself until the setup jobs that run now have ended, and then draws the page again."""

    redraw.listen()

    @st.fragment(run_every=10)
    def look() -> None:
        now = [x for x in busy if _setup_going(m, x)]
        if now != busy and redraw.when_free("setup", "There is news on this page."):
            st.rerun(scope="app")

    look()


def _setup_going(m: AppModel, module: str) -> bool:
    """Whether its setup job runs. Where the platform doesn't say, one asked for less than half an hour ago does."""
    last = m.last_setup_run(module) or {}
    if last.get("state") != "started":
        return last.get("state") in ("queued", "running")
    at = canonical_time(last.get("at"))
    return bool(at) and str(at) > str(canonical_time(dt.datetime.now(dt.UTC) - dt.timedelta(minutes=30)))


def _updates(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    try:
        u = m.updates()
    except Exception as x:
        st.error(ui._err(x))
        return
    rows = u["modules"]
    core = next(r for r in rows if r["module"] == "core")
    todo = [r["module"] for r in rows if r["needs_update"]]
    name = {"core": "Core", **{k: v[0] for k, v in MODULES.items()}}
    versions = {str(r["installed_version"] or "") for r in rows}
    busy = [x for x in todo if _setup_going(m, x)]
    if todo and not busy and not core["needs_update"] and st.session_state.pop("update_rest", False):
        for mod in todo:  # the same press asked for these too: Core had to come first
            ui._guard(m.apply_update, mod, _said=lambda _: "")
        busy = todo
    with st.container(key="panel_set_updates"):
        if busy:
            title("Gaia is being updated")
            text(
                f"{e(', '.join(name[x] for x in busy))} {'is' if len(busy) == 1 else 'are'} being updated now. "
                + (
                    "The other modules follow by themselves while this page is open. If you leave, come back and press "
                    "Apply update for them."
                    if st.session_state.get("update_rest")
                    else "You can leave this page."
                )
            )
            _watch_update(m, busy)
        elif not core["needs_update"] and u["schedules_drift"]:
            _schedules_differ(m, u["schedules_drift"])
        elif core["needs_update"]:
            title("An update is ready")
            if core.get("audit_admin"):
                strip(
                    "audit_admin",
                    "This update changes the audit tables, which only the audit admin group can change. Ask an audit "
                    "admin to run the gaia-core-setup job in Databricks, then come back here.",
                )
            text("Gaia updates Core first, and then the other modules. It takes a few minutes.")
            if st.button("Apply update", type="primary", key="apply_core") and ui._guard(
                m.apply_update, "core"
            ):
                st.session_state["update_rest"] = True
                st.rerun()
        elif todo:
            title("An update is ready")
            text(f"Core is up to date. Still to update: {e(', '.join(name[x] for x in todo))}.")
            if st.button("Apply update", type="primary", key="apply_mods"):
                started = [ui._guard(m.apply_update, mod) for mod in todo]
                if None not in started:  # else the page keeps what went wrong
                    st.rerun()
        else:
            title("Everything is up to date")
            n = len(rows) - 1
            also = {0: "Core is", 1: "Core and 1 module are"}.get(n, f"Core and {n} modules are")
            text(f"{also} on version {e(versions.pop())}." if len(versions) == 1 else f"{also} up to date.")
        with st.popover("Run setup again"):
            mod = st.selectbox(
                "For", [r["module"] for r in rows], key="repair_mod", format_func=name.__getitem__
            )
            if st.button("Run setup", key="repair_go"):
                ui._guard(m.apply_update, mod, force=True)
        meta("Safe to repeat. It keeps your data and settings.")
        if last := m.last_setup_run("core"):
            state = {"queued": "waiting", "running": "running", "done": "finished", "failed": "failed"}
            meta(
                f"Last Core setup run: {e(ui._near(last.get('at')))}, {state.get(last['state'], 'started')}"
                + (f". {e(str(last['detail']))}" if last.get("detail") else "")
            )
    if todo or len(versions) > 1:
        with st.container(key="panel_rows_versions"):
            panel_head("versions", "Versions")
            st.markdown(
                html_table(
                    ("Part", "Installed", "This code", "To apply"),
                    [
                        (
                            e(name[r["module"]]),
                            e(str(r["installed_version"] or "")),
                            e(str(r["code_version"])),
                            e(", ".join(r["pending"]) or ("New version" if r["code_newer"] else "Nothing")),
                        )
                        for r in rows
                    ],
                ),
                unsafe_allow_html=True,
            )
    meta(
        "Whoever installed Gaia brings a new version into Databricks, with the command <code>make upgrade</code>. After "
        "that it shows up here, and you choose when to apply it."
    )


RESET_CLEARS = (
    "Everything in Gaia: descriptions, rules, mappings, KPIs, reviews, comments, roles and settings changed in the app",
    "What Gaia made in Databricks: its tables and views in gaia_demo, its pipelines and all its Genie spaces",
    "The audit log. The new one starts with who reset the demo, when, and how long the old one was",
)
RESET_KEEPS = (
    "Anything in gaia_demo that Gaia and the demo didn't make. The result lists it",
    "Every other catalog, who may use gaia_demo and Gaia itself, saved passwords and keys, and Gaia's jobs",
)


def _demo(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    if not m.demo_selected():
        text("This page is for the Gaia demo only. Gaia isn't set to read the demo's tables.")
        return
    r = m.demo_reset()
    run, last = r["run"], r["last"]
    busy = bool(run) and run["state"] in BUSY_STATES
    with st.container(key="panel_set_demo"):
        title("Start the demo over")
        text("Gaia clears its work, loads fresh demo data and leaves you with a new Gaia to set up.")
        for head, points in (("This is deleted for good", RESET_CLEARS), ("This stays", RESET_KEEPS)):
            items = "".join(f"<li>{e(p)}.</li>" for p in points)
            st.markdown(f"**{head}**\n<ul>{items}</ul>", unsafe_allow_html=True)
        if busy:
            st.info(
                "The reset is running. Gaia closes for a few minutes near the end and then asks you to set it up."
            )
        elif r["problems"]:
            st.warning("The demo can't be reset now.")
            for p in r["problems"]:
                text(e(p))
        else:
            if run and run["state"] == "failed":
                st.error(f"The last reset didn't finish. {ui._err(run.get('detail') or '')}")
            typed = st.text_input(f'Type "{r["phrase"]}" to confirm', key="demo_confirm")
            note = st.text_input("Why (optional)", key="demo_note")
            if st.button(
                "Reset the demo",
                type="primary",
                key="demo_reset_go",
                disabled=typed.strip().lower() != r["phrase"],
            ) and ui._guard(m.reset_demo, typed, note):
                _forget("demo_confirm", "demo_note")
                st.rerun()
        if last:
            meta(f"Last reset {e(ui._near(last['at']))} by {e(str(last.get('requested_by') or 'an admin'))}.")
            if left := last.get("left_alone"):
                with st.expander(f"Left alone ({len(left)})"):
                    for x in left:
                        text(e(str(x)))


SECTION = {
    "scope": "Tables",
    "context": "Reading data",
    "profile": "Reading data",
    "llm": "Models and budget",
    "privacy": "Privacy",
    "audit": "Audit",
    "logs": "Logs",
    "review": "Review",
    "publish": "Publishing",
    "descriptions": "Table descriptions",
    "keys": "Keys",
    "quality": "Data quality",
    "mapping": "Mapping",
    "semantics": "KPIs",
    "pipelines": "Pipelines",
    "governance": "Governance",
    "databricks": "Alerts",
    "notifications": "Job failure emails",
    "ownership": "Business owners",
    "schedules": "Schedules",
    "autopilot": "On its own",
    "genie": "On its own",
    "module": "Modules",
}
FIELDS = {
    ("scope", "include"): "Tables included",
    ("scope", "exclude"): "Tables left out",
    ("review", "bulk_approve_min_confidence"): "Sure at or above",
    ("review", "high_confidence"): "Never approved together below",
    ("review", "owner_threshold"): "Ask the business owner when below",
    ("review", "close_alternative_gap"): "Two answers are too close to call within",
    ("publish", "mode"): "Publish as soon as something is approved",
    ("llm", "chat_endpoint"): "Model that writes",
    ("llm", "embed_endpoint"): "Model that finds similar columns",
    ("llm", "max_tokens_per_run"): "Most tokens in one run",
    ("llm", "max_tokens_per_month"): "Most tokens in a month",
    ("llm", "models_approved"): "AI models approved",
    ("llm", "help_chat"): "Let the help chat use AI",
    ("privacy", "phi_store_acknowledged"): "Copies of sensitive data agreed",
    ("privacy", "data_viewer_group"): "Group that sees real values when Governance names nobody",
    ("privacy", "masking"): "Masking of personal data",
    ("privacy", "honor_platform_pii_tags"): "Tags that mean personal",
    ("privacy", "send_samples"): "Send a few sample values",
    ("pipelines", "monthly_cost_alert"): "Cost alert, each month (USD)",
    ("pipelines", "promotion_second_person"): "A second engineer releases to production",
    ("databricks", "notify_webhook"): "Daily summary webhook",
    ("databricks", "app_url"): "Link to Gaia in the message",
    ("quality", "notify_webhook"): "Problem webhook",
    ("quality", "suggest_fixes"): "Suggest a fix for each failing rule",
    ("quality", "draft_corrections"): "Draft corrections for bad data",
    ("quality", "corrected_schema"): "Put corrected tables in",
    ("notifications", "failure_emails"): "Email when a job fails",
    ("genie", "enabled"): "Keep a Genie space written from approved work",
    ("genie", "check"): "Score the Genie space with the official KPIs",
    ("genie", "share_with"): "Groups that can ask the Genie space",
    ("genie", "per_schema"): "Genie spaces with more than one schema",
    ("genie", "title"): "Genie space name",
    ("genie", "parent_path"): "Workspace folder for the Genie space",
    ("genie", "max_tables"): "Most tables in the Genie space",
    ("genie", "max_benchmarks"): "Most questions when scoring the Genie space",
    ("genie", "check_hours"): "Hours between two scorings of the Genie space",
    ("autopilot", "enabled"): "Start the next step when it's ready",
    ("autopilot", "retry_failed_jobs"): "Run a failed job again before asking anyone",
    ("autopilot", "max_retries_per_day"): "Most automatic retries of a job in a day",
    ("autopilot", "explain_failures"): "Let the model explain a failed job",
    ("review", "two_people"): "Ask for two people, even for admins",
    ("review", "second_opinion"): "Have a second model check what Gaia is sure about",
    ("review", "auto_approve"): "Approve column meanings both models agree on",
    ("llm", "review_endpoint"): "Model that checks drafts",
    ("llm", "reserve_for_drafts"): "Share of the AI budget kept for drafting",
    ("ownership", "domains"): "Areas and their owners",
    ("governance", "policy_schema"): "Where mask functions live",
    ("governance", "clear_groups"): "Who sees real values",
    ("governance", "protect_with"): "Protect sensitive columns with",
    ("governance", "broad_groups"): "Groups too broad for sensitive tables",
    ("governance", "owner_groups"): "Which group should own which tables",
    ("governance", "mask_styles"): "What others see instead of the value",
    ("governance", "exempt_gaia_jobs"): "Gaia's jobs see real values",
    ("governance", "policy_tag_key"): "Tag your policies look for",
    ("governance", "policy_tag_value"): "Value of the tag your policies look for",
    ("context", "query_history_days"): "Days of query history",
    ("context", "query_history_table"): "Query history table",
    ("context", "lineage_hops"): "Steps to follow upstream",
    ("profile", "max_rows"): "Most rows to read in a table",
    ("profile", "top_k_values"): "Common values to keep for a column",
    ("profile", "exact_distinct_max_rows"): "Count different values exactly up to this many rows",
    ("llm", "max_columns_per_call"): "Columns in one call",
    ("llm", "concurrency"): "Calls at once",
    ("llm", "cost_per_1k_input"): "Cost per 1,000 input tokens (USD)",
    ("llm", "cost_per_1k_output"): "Cost per 1,000 output tokens (USD)",
    ("privacy", "max_sample_values"): "Most sample values for a column",
    ("privacy", "max_value_chars"): "Longest sample value",
    ("privacy", "mask_pii"): "Mask personal data",
    ("privacy", "masking_off_max_hours"): "Masking can be off for at most (hours)",
    ("privacy", "allow_masking_off"): "Masking can be turned off for a while",
    ("publish", "write_tags"): "Also write tags",
    ("publish", "overwrite_existing_column_comments"): "Replace column comments someone else wrote",
    ("descriptions", "draft"): "Suggest table descriptions",
    ("descriptions", "write_to_catalog"): "Write approved descriptions as catalog comments",
    ("descriptions", "overwrite_existing"): "Replace table comments someone else wrote",
    ("keys", "propose"): "Suggest keys",
    ("keys", "write_to_catalog"): "Declare approved keys in the catalog",
    ("mapping", "target_schema"): "Write mapped tables to",
    ("semantics", "metric_view_schema"): "Publish metric views to",
    ("pipelines", "prod_deploy"): "How code reaches production",
    ("pipelines", "dev_schema"): "Dev tables go to",
    ("pipelines", "prod_schema"): "Production tables go to",
    ("pipelines", "git_remote"): "Git repository",
    ("pipelines", "release_branch"): "Release branch",
    ("pipelines", "quarantine_retention_days"): "Keep rows set aside for (days)",
    ("pipelines", "dbu_price"): "Price of one DBU (USD)",
    ("audit", "legal_hold"): "Legal hold",
    ("audit", "auditor_group"): "Group that can read the log",
    ("audit", "history_retention_days"): "Keep table profiles for (days)",
    ("audit", "archive_path"): "Where the audit evidence is kept",
    ("logs", "level"): "App log detail",
    ("publish", "beside_sources"): "Keep what Gaia makes in the catalog its data comes from",
    ("publish", "governed_mode"): "Only Gaia changes comments",
    ("publish", "comment_template"): "Comment format",
    ("publish", "batch_size"): "Items written at once",
    ("pipelines", "git_token_secret"): "Token that opens pull requests",
    ("pipelines", "run_as_dev"): "Dev runs as",
    ("pipelines", "run_as_prod"): "Production runs as",
    ("pipelines", "schedule"): "When new pipelines run",
    ("pipelines", "timezone"): "Time zone of new pipelines",
    ("pipelines", "error_action"): "When a row breaks an error rule",
    ("pipelines", "style"): "Build as",
    ("pipelines", "workspace_path"): "Pipeline files live in",
    ("pipelines", "file_drops"): "Files that land in a volume",
    ("pipelines", "external_sources"): "Sources that aren't in the catalog yet",
    ("llm", "response_format"): "Structured output",
    ("mapping", "write_mode"): "Write mapped tables as",
    ("mapping", "row_count_tolerance"): "Row counts may differ by",
    ("mapping", "sample_rows"): "Rows in a check's sample",
    ("mapping", "reconcile_tolerance"): "Amounts may differ by (share)",
    ("mapping", "reconcile_sample"): "Rows compared one by one",
    ("mapping", "candidate_weights"): "What counts when picking a source column",
    ("mapping", "match_max_shared"): "Ignore a value more records share than",
    ("mapping", "match_max_repeated"): "Ignore a value one table repeats more than",
    ("mapping", "match_max_group"): "Stop when one match has more records than",
    ("mapping", "match_max_unclear"): "Unclear pairs to keep",
    ("mapping", "match_max_drafts"): "Rules to draft in one run",
    ("quality", "max_dryrun_fail_rate"): "Flag a draft rule that fails more than",
    ("quality", "default_freshness_hours"): "Data is late after (hours)",
    ("quality", "anomaly_window_runs"): "Runs to compare with",
    ("quality", "monitor_min_history"): "Runs needed before it compares",
    ("quality", "anomaly_z"): "How unusual before it warns",
    ("quality", "score_weights"): "What counts in the health score",
    ("semantics", "min_usage"): "Uses before a query counts as a KPI",
    ("semantics", "group_by"): "One metric view per",
    ("semantics", "view_name_template"): "Metric view name",
    ("semantics", "aibi_dashboards"): "KPI definitions from AI/BI dashboards",
    ("semantics", "powerbi"): "KPI definitions from Power BI",
    ("semantics", "tableau"): "KPI definitions from Tableau",
    ("semantics", "bi_table_map"): "Names in your BI tools that differ from the table's name in the catalog",
    ("audit", "run_timeout_hours"): "Report a job that still runs after (hours)",
    ("audit", "known_principals"): "Who else may write to the audit tables",
    ("audit", "reconcile_since"): "Check items against the log from",
    ("logs", "console_level"): "Detail in a job's own output",
}


PERCENT = {("mapping", "row_count_tolerance"), ("quality", "max_dryrun_fail_rate")}
SAID_AS: dict[str, dict[str, str]] = {  # what the form calls a value that is a choice
    "mode": {"auto_on_approve": "On", "manual": "Off"},
    "level": LEVELS,
    "console_level": LEVELS,
    "prod_deploy": ui.PROD_MODE,
    "error_action": ui.PIPE_ACTION,
    "per_schema": GENIE_SCHEMAS,
}


def field_name(section: str, field: str) -> str:
    if section == "module":
        return f"{MODULES.get(field, (field,))[0]} module"
    if section == "schedules":
        return sched.LABELS.get(field, field)
    return FIELDS.get((section, field)) or f"{SECTION.get(section, section)}: {field.replace('_', ' ')}"


def _value(section: str, field: str, v: Any) -> str:
    """A setting's value in a few words."""
    if v in (None, "", [], {}):
        return "Not set"
    if isinstance(v, bool):
        return "On" if v else "Off"
    if section == "schedules" and isinstance(v, dict):
        if v.get("paused") and (v.get("cron") or v.get("every_minutes")):
            return f"Paused ({sched.words({**v, 'paused': False})})"
        return sched.words(v)
    if field == "close_alternative_gap":
        return f"{round(v * 100)} points"
    if isinstance(v, int | float) and (section == "review" or (section, field) in PERCENT):
        return f"{v:.0%}"
    if field == "monthly_cost_alert":
        return f"${v:,.0f}"
    if isinstance(v, int | float):
        return f"{v:,}".removesuffix(".0")
    if field == "domains":
        return "; ".join(
            f"{x.get('name')} ({x.get('owner')}, with {', '.join(x.get('stewards') or [])})" for x in v
        )
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return ", ".join(v[:3]) + (f" and {len(v) - 3} more" if len(v) > 3 else "")
    if field in SAID_AS:
        return SAID_AS[field].get(str(v), str(v))
    said = v if isinstance(v, str) else json.dumps(v, default=str)
    return said if len(said) <= 80 else said[:77] + "…"


def _areas_changed(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> str:
    """What differs between two lists of business areas, in words."""
    was, now = ({str(x.get("name")): x for x in v} for v in (a, b))
    said = [f"Added {_value('ownership', 'domains', [now[n]])}" for n in now if n not in was]
    said += [f"Took out {n}" for n in was if n not in now]
    for n in now:
        if n not in was:
            continue
        for key, word in (("owner", "owner"), ("owner_email", "email"), ("stewards", "helpers"), ("tables", "tables")):  # fmt: skip
            old, new = (
                [x] if isinstance(x, str) else list(x or []) for x in (was[n].get(key), now[n].get(key))
            )
            if old != new:
                said.append(f"{n}: {word} {', '.join(new) or 'emptied'}, was {', '.join(old) or 'empty'}")
    return ". ".join(said) or "Another order"


def _change(r: dict[str, Any]) -> tuple[str, str]:
    """A change's two sides. For a list, what came in and what went out: its first entries say neither."""
    a, b = r["before"], r["after"]
    if r["field"] == "domains" and (a or b):
        a, b = a or [], b or []
        return _areas(len(a)), f"{_areas(len(b))}. {_areas_changed(a, b)}"
    if (
        isinstance(a, list)
        and isinstance(b, list)
        and max(len(a), len(b)) > 3
        and all(isinstance(x, str) for x in [*a, *b])
    ):
        new, gone = [x for x in b if x not in a], [x for x in a if x not in b]
        said = ([f"Added {', '.join(new)}"] if new else []) + (
            [f"Took out {', '.join(gone)}"] if gone else []
        )
        return f"{len(a)} in the list", f"{len(b)} in the list. {'. '.join(said) or 'Another order'}"
    if r["section"] == "schedules":  # with nothing stored, the job keeps the schedule it was installed with
        said = [
            "As installed" if x in (None, "", {}) else _value("schedules", str(r["field"]), x) for x in (a, b)
        ]
        return said[0], said[1]
    return _value(r["section"], str(r["field"]), a), _value(r["section"], str(r["field"]), b)


def _areas(n: int) -> str:
    return f"{n} area{'' if n == 1 else 's'}"


HISTORY_ROWS = 25


def _history(m: AppModel, s: dict[str, Any], d: Draft) -> None:
    rows = m.settings_changes()
    if not rows:
        with st.container(key="panel_set_nohist"):
            title("No changes yet")
            text("Everything is as it was when Gaia was installed.")
        return
    have = sorted({r["section"] for r in rows}, key=lambda x: SECTION.get(x, x))
    with st.container(key="panel_rows_hist"):
        place = st.container()
        with place:
            head = st.session_state.get("hist_section") or ""
            n = sum(not head or r["section"] == head for r in rows)
            tools = panel_head("hist", f"{n} change{'' if n == 1 else 's'}")
        pick = tools.selectbox(
            "Section",
            ["", *have],
            key="hist_section",
            format_func=lambda x: SECTION.get(x, x) if x else "All sections",
            label_visibility="collapsed",
            width=220,
        )
        rows = [r for r in rows if not pick or r["section"] == pick]
        start, end = _page_foot("hist", len(rows), HISTORY_ROWS)
        st.markdown(
            html_table(
                ("When", "Who", "What changed", "Before", "After"),
                [
                    (
                        e(ui._near(r["at"])),
                        e(str(r["who"] or "")),
                        e(field_name(r["section"], str(r["field"])))
                        + (f'<div class="gaia-meta">{e(r["note"])}</div>' if r["note"] else ""),
                        *(e(x) for x in _change(r)),
                    )
                    for r in rows[start:end]
                ],
            ),
            unsafe_allow_html=True,
        )
        if len(rows) > HISTORY_ROWS:
            _draw_foot("hist", len(rows), HISTORY_ROWS)
    meta("Who has which role is on its own page, Users and roles. Its changes are in the audit log.")
    with st.expander("Go back to an older version"):
        _go_back(m, d, pick)


def _older(d: Draft, rows: list[dict[str, Any]], full: Callable[..., dict[str, Any]]) -> list[dict[str, Any]]:
    """The versions that differ from what is in force, the one replaced last first: the section changed last leads.
    With each, until when it was in force. ``rows``: every saved version, newest first."""
    out = []
    for sec in dict.fromkeys(str(r["section"]) for r in rows if r["section"] != "module"):
        mine = [r for r in reversed(rows) if r["section"] == sec]
        # and as it was before anyone changed the section, which has no version of its own
        for v, then in zip([{"section": sec, "version": 0, "values": {}}, *mine], mine, strict=False):
            if full(sec, v["values"]) != full(sec, d.saved.get(sec, {})):
                out.append({**v, "until": then.get("updated_at")})
    return sorted(out, key=lambda v: str(v["until"]), reverse=True)


def _went_back(rows: list[dict[str, Any]], v: dict[str, Any], full: Callable[..., dict[str, Any]]) -> bool:
    """The change after ``v`` only put back what was in force before it."""
    sec = str(v["section"])
    mine = [{"version": 0, "values": {}}, *(r for r in reversed(rows) if r["section"] == sec)]
    at = next((i for i, r in enumerate(mine) if r["version"] == v["version"]), 0)
    if not at or at + 1 >= len(mine):
        return False
    return full(sec, mine[at + 1]["values"]) == full(sec, mine[at - 1]["values"])


def _does(sec: str, changes: list[dict[str, Any]]) -> str:
    """What the button would do, by name when it is one short change."""
    if len(changes) != 1:
        return f"Change these {len(changes)} settings"
    to = _change({"section": sec, **changes[0]})[1]
    return f"Set {field_name(sec, changes[0]['field'])} to {to}" if len(to) <= 40 else "Change this setting"


def _go_back(m: AppModel, d: Draft, section: str) -> None:
    if section == "module":
        meta("Modules are turned on and off on the Modules page.")
        return
    rows = m.settings_history(section or None)
    defaults = {x: m.settings_defaults(x) for x in {str(r["section"]) for r in rows}}
    names = {x: {k for r in rows if r["section"] == x for k in r["values"]} for x in defaults}

    def full(sec: str, values: dict[str, Any]) -> dict[str, Any]:
        """Every setting that was ever saved in the section, with its default where this version says nothing."""
        return {k: values.get(k, defaults[sec].get(k)) for k in names[sec]}

    versions = {f"{v['section']}:{v['version']}": v for v in _older(d, rows, full)}
    if not versions:
        meta("Nothing to go back to: everything is as it was before.")
        return

    def named(x: str) -> str:
        v = versions[x]
        what = f"version {v['version']}" if v["version"] else "as Gaia was installed"
        return f"{SECTION.get(v['section'], v['section'])}, {what}, in use until {ui._near(v['until'])}"

    # a box of its own after every save: one that stays keeps showing the version it had, over another's preview
    pick = st.selectbox("Version", list(versions), key=f"hist_pick_{section}_{len(rows)}", format_func=named)
    v = versions[pick]
    sec = str(v["section"])
    changes = settings_svc.diff(full(sec, d.saved.get(sec, {})), full(sec, v["values"]))
    st.markdown(
        html_table(
            ("Setting", "Now", "After"),
            [
                (e(field_name(sec, c["field"])), *(e(x) for x in _change({"section": sec, **c})))
                for c in changes
            ],
        ),
        unsafe_allow_html=True,
    )
    if _went_back(rows, v, full):
        meta("You went back from this version already. The button brings it back.")
    note = st.text_input("Why go back", key="note_revert", placeholder="Goes in the audit log")
    if st.button(_does(sec, changes), type="primary", key="hist_revert") and ui._guard(
        m.revert_settings, sec, v["version"], note
    ):
        _saved(f"Done. {SECTION.get(sec, sec)} is as it was in that version.", *ALL_KEYS)


ALL_KEYS: tuple[str, ...] = (
    "ctx_",
    "pr_",
    "rv_",
    "pub_",
    "ds_",
    "ky_",
    "llm_",
    "pv_",
    "au_",
    "lg_",
    "nt_",
    "q_hook",
    "ql_",
    "qw_",
)
ALL_KEYS += ("mp_", "map_", "mw_", "sem_", "pb_", "tb_", "pl_", "gs_", "sch_", "own_")

Drawer = Callable[[AppModel, dict[str, Any], Draft], None]
PAGES: dict[str, tuple[str, str, Drawer]] = {
    "tables": ("Tables", "The tables Gaia reads. Reading them changes nothing.", _tables),
    "modules": ("Modules", "Turn on what you want help with. Meanings always stays on.", _modules),
    "schedules": ("Schedules", "When Gaia's jobs run.", _schedules),
    "alerts": ("Alerts", "Where Gaia sends a message when it needs someone.", _alerts),
    "roles": (
        "Users and roles",
        "Everyone who can use Gaia and what they can do. Give roles to groups, so people come and go without changes here.",
        _roles,
    ),
    "owners": ("Business owners", "Who Gaia asks about each part of the business.", _owners),
    "ai": ("Models and budget", "Which models Gaia uses and how much it may spend.", _ai),
    "privacy": ("Privacy", "What the AI is allowed to see.", _privacy),
    "review": (
        "Review and publishing",
        "When Gaia counts as sure, and what it writes to the catalog.",
        _review,
    ),
    "reading": (
        "Reading data",
        "How much of your data and query history Gaia reads before it drafts.",
        _reading,
    ),
    "audit": ("Audit and logs", "How long evidence is kept, and who can read it.", _audit),
    "grants": ("Grants", "The permissions Gaia needs, as a script for your admin.", _grants),
    "updates": ("Updates", "New versions of Gaia, applied when you choose.", _updates),
    "history": ("History", "Every settings change, with who made it.", _history),
    "demo": ("Demo", "Clear Gaia's work and start the demo over.", _demo),
}
GROUPS: dict[str, Iterable[str]] = {
    "Set up": ("tables", "modules", "schedules", "alerts"),
    "People": ("roles", "owners"),
    "AI": ("ai", "privacy"),
    "Advanced": ("review", "reading", "audit", "grants", "updates", "history", "demo"),
}
FROM_GOAL = {"scope": "tables", "modules": "modules", "owners": "owners", "roles": "roles"}
