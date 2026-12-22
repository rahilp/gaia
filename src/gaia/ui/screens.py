"""Gaia review app screens (spec 12.1), Streamlit. ``gaia/ui/app.py`` is the entry point.

Layout only: what to show and every action live in ``gaia.ui.model.AppModel``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import html
import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, get_args

import altair as alt
import pandas as pd
import streamlit as st

from gaia.domain import audit_context
from gaia.domain.contracts import RuleType, Severity, TransformType
from gaia.domain.enums import PII, Role, SemanticType
from gaia.domain.evidence import canonical_time
from gaia.domain.keys import approval_problem as key_problem
from gaia.domain.keys import checks_of, columns_of
from gaia.domain.review import Actor
from gaia.domain.scrub import scrub_error
from gaia.services import settings as settings_svc
from gaia.services.items import ITEM_TYPES
from gaia.services.review import PermissionDenied
from gaia.ui import brand, shell
from gaia.ui.layout import button_row
from gaia.ui.model import CODEGEN_INPUTS, DONE, PUBLISH_JOB, RUNNABLE_JOBS, WAITING, AppModel
from gaia.ui.session import (
    behind_apps_proxy,
    build_app_gaia,
    config_from_env,
    databricks_actor,
    user_groups,
)
from gaia.ui.theme import CHART_COLORS


@st.cache_resource(show_spinner="Connecting to Gaia...")
def _gaia() -> Any:
    from gaia.services import app_logs

    g = build_app_gaia(config_from_env())
    with contextlib.suppress(Exception):  # JSON logs to stderr and gaia_app_logs (D-148); never stops the app
        app_logs.configure(g, process="app")
    return g


def _actor(g: Any) -> Actor:
    if g.cfg.adapter == "databricks":
        if not behind_apps_proxy():  # D-110: only the Apps proxy's forwarded headers identify a user
            raise PermissionError(
                "no signed-in user: Gaia on Databricks trusts sign-in only as a Databricks App. Open it through "
                "its Databricks App URL; run the local demo for anything else"
            )
        headers = dict(st.context.headers)
        host = g.extras["workspace"].config.host

        @st.cache_data(ttl=600, show_spinner=False)
        def groups(token: str) -> list[str]:
            return user_groups(host, token)

        return databricks_actor(headers, groups)
    # Local demo: no sign-in. Pick a principal from gaia_roles (or type one).
    known = sorted(
        {str(r.principal) for r in g.cfg.roles}
        | (
            {str(r["principal"]) for r in g.store.select("gaia_roles")}
            if g.store.table_exists("gaia_roles")
            else set()
        )
    )
    ss = st.session_state
    for k in ("act_as", "act_groups"):  # opening another page drops the pickers' state: keep who you are
        if k not in ss and f"_{k}" in ss:
            ss[k] = ss[f"_{k}"]
    card = shell.account(str(ss.get("act_name") or ss.get("act_as") or known[0]))
    _run()["account"] = card
    with card:
        st.caption("Local demo: act as (unverified: every row is recorded as local_unverified)")
        who = st.selectbox("Principal", [*known, "(other)"], key="act_as")
        if who == "(other)":
            who = st.text_input("Name", "eng@crunchyfit.example", key="act_other")
        groups_txt = st.text_input("Groups (comma separated)", "", key="act_groups")
    ss["_act_as"], ss["_act_groups"] = ss["act_as"], groups_txt
    return Actor(name=who, groups=[x.strip() for x in groups_txt.split(",") if x.strip()])


def _run() -> dict[str, Any]:
    """This script run's model and what's derived from it. In the session, never in a module global: one
    process serves every user, and a global hands one user's sign-in to another (D-162)."""
    run: dict[str, Any] = st.session_state.setdefault("_gaia_run", {})
    return run


def _pages() -> dict[str, Any]:
    """The pages this user can open, by screen name. Per session too: the set depends on their roles."""
    pages: dict[str, Any] = st.session_state.setdefault("_gaia_pages", {})
    return pages


def _header(title: str, sub: str = "", *, leaf: str = "") -> Any:
    """The page's title. Returns the place at its right end for the page's own action (D-176).
    ``leaf``: what is open on the page, the last part of the path in the top bar."""
    if leaf:
        _crumb(leaf)
    head = st.container(
        horizontal=True,
        horizontal_alignment="distribute",
        vertical_alignment="bottom",
        gap="medium",
        key="pagehead",
    )
    head.container(width="content", key="pagehead_text").markdown(
        f'<div class="gaia-title">{html.escape(title)}</div>'
        + (f'<div class="gaia-sub">{sub}</div>' if sub else ""),
        unsafe_allow_html=True,
    )
    right = head.container(
        horizontal=True, gap="small", vertical_alignment="bottom", width="content", key="pagehead_right"
    )
    _masking_banner()
    return right


def _crumb(leaf: str) -> None:
    """Add what is open to the path in the top bar, when there is one."""
    draw = _run().get("crumbs")
    if draw is not None:
        draw(leaf)


def _masking_banner() -> None:
    """On every page while masking is off (D-150): until when, why and who turned it off."""
    if "mask" not in _run():
        try:
            _run()["mask"] = _model().masking_state()
        except Exception:  # no model yet (sign-in, setup): no banner
            _run()["mask"] = None
    ms = _run()["mask"]
    if not ms or ms.get("on", True):
        return
    st.warning(
        f"Masking is off until {_when(ms.get('expires_at'))}: {ms.get('reason') or 'no reason given'} "
        f"(turned off by {ms.get('actor') or 'an admin'}). Personal data is shown and stored unmasked.",
        icon=":material/visibility:",
    )


def _session_id() -> str:
    return str(st.session_state.setdefault("_gaia_sid", audit_context.new_id()))


def _model() -> AppModel:
    if "model" not in _run():
        g = _gaia()
        _run()["model"] = AppModel(g, _actor(g), session_id=_session_id())
    return _run()["model"]


def _signin_denied(g: Any, sid: str, message: str, state: Any = None) -> bool:
    """Log a missing sign-in once per browser session (D-114). True if this call logged it."""
    from gaia.services import access

    state = st.session_state if state is None else state
    if state.get("_signin_denied"):
        return False
    state["_signin_denied"] = True
    with audit_context.bind(channel="app", auth_method=audit_context.AUTH_NONE, session_id=sid):
        access.record(
            g.store,
            "(none)",
            action="sign_in",
            required="a signed-in Databricks user",
            entity_type="app",
            entity_id="gaia-review",
            message=message,
        )
    return True


HIDDEN_COLUMNS = {
    "mapping_id",
    "join_id",
    "artifact_id",
    "candidate_id",
    "meaning_id",
    "item_id",
    "run_id",
    "incident_id",
    "project_id",
    "kpi_id",
    "version",
    "correlation_id",
    "parameters_json",
    "platform_run_id",
    "config_hash",
    "settings_version",
    "channel",
}
COLUMN_LABELS = {
    "entity_type": "Item type",
    "entity_id": "Item",
    "actor_type": "Actor kind",
    "auth_method": "Signed in by",
    "asset_id": "Table",
    "asset": "Table",
    "column_name": "Column",
    "business_name": "Meaning",
    "semantic_type": "Kind of value",
    "scope_pattern": "Tables",
    "principal": "User or group",
    "created_by": "Granted by",
    "condition_sql": "Join condition",
    "expected_match_rate": "Match rate",
    "dryrun_fail_rate": "Would fail",
    "fail_rate": "Fail rate",
    "rows_checked": "Rows checked",
    "rows_failed": "Rows failed",
    "rule_id": "Rule",
    "migration_version": "Schema version",
    "requested_by": "Requested by",
}
RATE_COLUMNS = {"confidence", "expected_match_rate"}


def _label(col: str) -> str:
    text = COLUMN_LABELS.get(col, col.replace("_", " ").capitalize())
    return f"{text} (UTC)" if col.endswith("_at") else text


def _table(
    data: Any, *, empty: str = "Nothing here yet.", column_config: dict[str, Any] | None = None, **kw: Any
) -> Any:
    """A table people can read: plain column names, no internal ids, blanks instead of None, rates as bars."""
    df = data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
    if df.empty:
        st.caption(empty)
        return None
    df = df[[c for c in df.columns if c not in HIDDEN_COLUMNS]]
    df = df.astype(object).where(df.notna(), "")
    cfg: dict[str, Any] = {}
    for c in df.columns:
        if c.endswith("_at"):
            df[c] = df[c].map(lambda v: _when(v, suffix=False))
        elif c in WORD_COLUMNS:
            df[c] = df[c].map(lambda v: str(v).replace("_", " ").capitalize() if v != "" else v)
        elif c == "auth_method":
            from gaia.services.audit_view import AUTH_LABELS

            df[c] = df[c].map(lambda v: AUTH_LABELS.get(str(v), v))
        if c in RATE_COLUMNS:
            df[c] = pd.to_numeric(df[c], errors="coerce")
            cfg[c] = st.column_config.ProgressColumn(_label(c), min_value=0.0, max_value=1.0, format="%.2f")
        else:
            cfg[c] = _label(c)
    cfg.update(column_config or {})
    kw.setdefault("hide_index", True)
    kw.setdefault("width", "stretch")
    return st.dataframe(df, column_config=cfg, **kw)


WORD_COLUMNS = {"status", "semantic_type", "severity", "rule_type", "pii", "join_type", "transform_type"}


def _utc(v: Any) -> str:
    """Canonical UTC text of a time (``2026-12-18T11:03:00.000000Z``), or "" when it isn't one."""
    s = str(v or "")
    if len(s) < 10 or s[4:5] != "-":
        return ""
    t = canonical_time(v)
    return t if t and t.endswith("Z") else ""


def _when(v: Any, *, suffix: bool = True) -> str:
    """A time as ``2026-12-18 11:03 UTC`` (D-149); other text unchanged."""
    t = _utc(v)
    if not t:
        return str(v or "")
    return f"{t[:10]} {t[11:16]}" + (" UTC" if suffix else "")


def _day(v: Any) -> str:
    """A time as ``2026-12-18 (UTC)``."""
    t = _utc(v)
    return f"{t[:10]} (UTC)" if t else str(v or "")


def _trend(series: dict[str, list[tuple[str, float | None]]], height: int = 240) -> None:
    """Quality scores over time: dates, or run numbers when every run was on one day (as in a demo)."""
    frames = [
        pd.DataFrame(pts, columns=["scored_at", "overall"]).assign(asset=a) for a, pts in series.items()
    ]
    df = pd.concat(frames)
    df["scored_at"] = pd.to_datetime(df["scored_at"], utc=True, format="mixed")
    if df["scored_at"].dt.date.nunique() > 1:
        df["when"] = df["scored_at"].dt.strftime("%b %d")
        x_label = "Day (UTC)"
    else:
        df["when"] = df.groupby("asset").cumcount() + 1
        x_label = "run"
    df["asset"] = df["asset"].map(lambda a: str(a).split(".", 1)[-1])
    trend = df.pivot_table(index="when", columns="asset", values="overall", aggfunc="last")
    colors: list[Any] = (CHART_COLORS * (len(trend.columns) // len(CHART_COLORS) + 1))[: len(trend.columns)]
    trend = trend * 100
    long = trend.reset_index().melt(id_vars="when", var_name="table", value_name="score").dropna()
    chart = (
        alt.Chart(long)
        .mark_line(point=True, strokeWidth=2.5)
        .encode(
            x=alt.X("when:O", title=x_label or None, axis=alt.Axis(labelAngle=0)),
            y=alt.Y("score:Q", title="Score", scale=alt.Scale(domain=[0, 105], nice=False)),
            color=alt.Color(
                "table:N", title=None, scale=alt.Scale(range=colors), legend=alt.Legend(orient="bottom")
            ),
        )
        .properties(height=height)
    )
    st.altair_chart(chart, width="stretch")


def _df(rows: list[dict[str, Any]], cols: list[str] | None = None) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if cols and not df.empty:
        df = df[[c for c in cols if c in df.columns]]
    return df


BUSY = {
    "draft_target": "Gaia is drafting the target from your sources…",
    "regenerate_description": "Gaia is drafting a description of the table…",
    "fix_join": "Gaia is trying fixes and measuring each one…",
    "revise_join": "Measuring the join again…",
    "draft_row_filter": "Gaia is writing the filter and measuring it…",
    "add_row_filter": "Measuring the filter…",
    "fix_kpi": "Checking the calculation and saving…",
    "withdraw_kpi": "Removing…",
    "define_kpi": "Checking the calculation on the table…",
    "cancel_job": "Cancelling…",
    "approve": "Approving…",
    "approve_confident": "Approving the confident items…",
    "bulk_approve": "Approving the confident items…",
    "reject": "Rejecting…",
    "send_to_owner": "Sending to the owner…",
    "reassign": "Reassigning…",
    "change_item": "Saving the change…",
    "retire_item": "Retiring…",
    "reopen_item": "Reopening…",
    "save_term": "Saving the term…",
    "import_glossary": "Importing…",
    "delete_term": "Removing…",
    "import_rules": "Testing the rules on today's data…",
    "write_rule": "Testing the rule on today's data…",
    "run_for_table": "Starting…",
    "set_incident": "Updating…",
    "assign_incident": "Assigning…",
    "set_project_archived": "Updating the project…",
    "generate_code": "Starting…",
    "ask": "Adding your note…",
    "certify": "Certifying…",
    "save_settings": "Saving…",
    "reset_settings": "Restoring the defaults…",
    "create_mapping_project": "Creating the project and starting proposals…",
    "start_job": "Starting the job…",
    "propose_business_rule": "Saving the rule…",
    "draft_business_rules": "Reading it and drafting rules…",
}


def _err(e: BaseException | str) -> str:
    """Error text as shown: data values stripped (D-121)."""
    return scrub_error(e)


def _download(
    target: Any,
    label: str,
    make: Any,
    file_name: str,
    mime: str,
    *,
    key: str,
    disabled_reason: str | None = None,
    **kw: Any,
) -> None:
    """A download whose bytes are built and logged only when clicked (D-124): ``make`` runs in Streamlit's
    deferred-download call, so the export row's sha256 is of exactly the bytes served."""
    hint = kw.pop("help", None)  # always taken out of kw, or a disabled download passes help twice
    target.download_button(
        label,
        data=make,
        file_name=file_name,
        mime=mime,
        key=key,
        on_click="ignore",
        disabled=bool(disabled_reason),
        help=disabled_reason or hint,
        **kw,
    )


def _guard(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run an action under a spinner and report the outcome."""
    try:
        with st.spinner(BUSY.get(getattr(fn, "__name__", ""), "Working…")):
            out = fn(*args, **kwargs)
    except (PermissionDenied, PermissionError) as e:
        st.error(f"Not allowed: {_err(e)}")
        return None
    except (ValueError, KeyError) as e:
        st.error(_err(e))
        return None
    st.success("Done.")
    return out


def _open_item(item_type: str, item_id: str) -> None:
    st.session_state["item"] = (item_type, item_id)
    st.switch_page(_pages()["Review item"])


def _open_picker(
    m: Any, item_type: str, rows: list[dict[str, Any]], id_col: str, label: Any, key: str
) -> None:
    """Pick one row and open it on the review page: to change, retire, reopen or decide it."""
    if not rows:
        return
    row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
    pick = row.selectbox(
        f"Open {'an' if item_type == 'gov_control' else 'a'} {KIND_LABEL.get(item_type, item_type).lower()}",
        rows,
        format_func=lambda r: f"{label(r)} · {ITEM_STATUS.get(str(r['status']), r['status'])}",
        key=f"pick_{key}",
        width=420,
    )
    if row.button("Open", key=f"open_{key}"):
        _open_item(item_type, str(pick[id_col]))


# --- screens -----------------------------------------------------------------------------------------
def _step(done: bool, title: str, detail: str) -> str:
    mark = "&#10003;" if done else "&bull;"
    return (
        f'<div class="gaia-step"><div class="gaia-dot {"done" if done else "todo"}">{mark}</div>'
        f"<div><b>{title}</b><br><span>{detail}</span></div></div>"
    )


def _gauge(value: float | None, label: str, text: str, sub: str, color: str) -> str:
    """A 240-degree dial in CSS (st.html strips SVG)."""
    deg = 240 * max(0.0, min(1.0, value or 0.0))
    ring = (
        f"conic-gradient(from 240deg, {color}99 0deg, {color} {deg:.1f}deg, "
        f"#EEEDF3 {deg:.1f}deg 240deg, transparent 240deg)"
    )
    return (
        f'<div class="cc-inst"><div class="cc-dial" style="background:{ring}">'
        f'<div class="cc-dial-in"><div class="cc-val">{text}</div>'
        f'<div class="cc-unit">{html.escape(sub)}</div></div></div>'
        f'<div class="cc-label">{html.escape(label)}</div></div>'
    )


GOOD, WARN, BAD = "#16A34A", "#E59E0B", "#E3306F"


def _tone(v: float | None, good: float, ok: float, *, reverse: bool = False) -> str:
    if v is None:
        return "#A7A3BF"
    if reverse:
        return GOOD if v < ok else WARN if v < good else BAD
    return GOOD if v >= good else WARN if v >= ok else BAD


def _ago(ts: Any) -> str:
    try:
        t = pd.to_datetime(str(ts), utc=True)
    except (ValueError, TypeError):
        return ""
    mins = int((pd.Timestamp.now(tz="UTC") - t).total_seconds() // 60)
    return (
        "just now"
        if mins < 1
        else f"{mins} min ago"
        if mins < 60
        else f"{mins // 60} h ago"
        if mins < 1440
        else f"{mins // 1440} d ago"
    )


LIGHT = {
    "ok": "All good",
    "attention": "In progress",
    "alert": "Problem",
    "idle": "Not started",
    "off": "Off",
}


def _get_started(m: Any) -> None:
    """After an install, the admin's remaining steps (D-157): approvals, scope and modules."""
    steps = m.get_started()
    if not steps:
        return
    left = sum(1 for x in steps if not x["done"])
    with st.container(border=True):
        st.markdown(f"**Get started** · {left} of {len(steps)} steps left")
        if not all(x["done"] for x in steps if x["key"] in ("models", "sensitive")):
            st.caption("Gaia's jobs wait until the first two steps are done.")
        for x in steps:
            c = st.columns([4, 2], vertical_alignment="center")
            c[0].markdown(f"{'✅' if x['done'] else '⬜'} **{x['title']}**")
            c[0].caption(x["detail"])
            if x["done"]:
                continue
            if x["key"] == "models" and c[1].button("Approve", key="gs_models", type="primary"):
                if _guard(m.approve_models) is not None:
                    _reload()
            elif x["key"] == "sensitive" and c[1].button("I agree", key="gs_sensitive", type="primary"):
                if _guard(m.acknowledge_sensitive_copies) is not None:
                    _reload()
            elif x["key"] in ("scope", "modules") and "Settings" in _pages():
                c[1].page_link(_pages()["Settings"], label="Open Settings", icon=":material/settings:")


def home() -> None:
    from gaia.ui.intent import intent_panel

    m = _model()
    with contextlib.suppress(Exception):  # never breaks Home
        if m.is_admin() and m.updates(schedules=False)["pending"]:
            st.info(
                "A new Gaia version is deployed. Apply it in Settings → Advanced → Updates.",
                icon=":material/upgrade:",
            )
    with contextlib.suppress(Exception):  # never breaks Home
        _get_started(m)
    started: list[str] = []
    with contextlib.suppress(Exception):  # never breaks Home
        started = _start_due(m)
    c = m.command()
    todo = [t for t in m.needs_you(c) if not _pages() or t["screen"] in _pages()]
    _home_head(todo, c, started)
    intent_panel(m)
    _home_totals(c)
    left, right = st.columns([7, 4.8], gap="medium")
    with left:
        _needs_you(todo, c)
    with right:
        _where_things_stand(m, c)
    with st.expander("Numbers and activity", icon=":material/monitoring:"):
        _home_numbers(c)


def _start_due(m: AppModel) -> list[str]:
    """Gaia starts its next drafting job itself (D-175): at most one check per minute in a session."""
    now = time.monotonic()
    if now - float(st.session_state.get("_due_at", -1e9)) < 60:
        return []
    st.session_state["_due_at"] = now
    started = m.start_due_drafts()
    for job in started:
        st.toast(f"Gaia started: {JOB_TITLES.get(job, job)}", icon=":material/auto_awesome:")
    return started


HOME_LIMIT = 5
NEED_ICON = {
    "bad": "warning",
    "queue": "inbox",
    "core": "description",
    "quality": "check_circle",
    "mapping": "account_tree",
    "pipelines": "route",
    "semantics": "bar_chart",
    "governance": "shield",
}


def _home_head(todo: list[dict[str, Any]], c: dict[str, Any], started: list[str]) -> None:
    """The first line on Home: how much needs this person, and what Gaia is doing meanwhile."""
    head = (
        "You're all caught up"
        if not todo
        else "One thing needs you"
        if len(todo) == 1
        else f"{len(todo)} things need you"
    )
    busy = [JOB_TITLES.get(str(r["job"]), "") for r in c["recent_runs"] if r["status"] == "running"]
    busy += [JOB_TITLES.get(j, "") for j in started]
    names = list(dict.fromkeys(x for x in busy if x))
    sub = (
        f'<span class="cc-spin"></span> Gaia is working on: {html.escape(", ".join(names[:3]).lower())}.'
        if names
        else "Gaia does the drafting and checking. You decide what's right."
        if todo
        else "Gaia keeps checking on its schedule and puts anything new here."
    )
    _header(head, sub)


def _home_totals(c: dict[str, Any]) -> None:
    """Four totals in one strip."""
    problems = int(c.get("open_incidents") or 0)
    cells = [
        (
            "Decisions waiting",
            f"{c['pending']:,}",
            f"{c['one_click']:,} take one click" if c["one_click"] else "none take one click",
            "",
        ),
        (
            "Meanings approved",
            f"{c['columns_approved']:,}",
            f"of {c['columns']:,} columns",
            f'<div class="home-bar"><i style="width:{100 * c["coverage"]:.1f}%"></i></div>',
        ),
        (
            "Tables in scope",
            f"{c['assets_in_scope']:,}",
            f"in {html.escape(c['catalogs'][0])}"
            if len(c["catalogs"]) == 1
            else f"in {len(c['catalogs'])} catalogs",
            "",
        ),
    ]
    if "open_incidents" in c:
        cells.insert(
            2, ("Data quality", f"{problems:,}", f"problem{'' if problems == 1 else 's'} to look at", "")
        )
    st.html(
        f'<div class="home-totals" style="grid-template-columns:repeat({len(cells)},minmax(0,1fr))">'
        + "".join(
            f"<div><span>{k}</span><div><b>{v}</b><span>{sub}</span></div>{more}</div>"
            for k, v, sub, more in cells
        )
        + "</div>"
    )


def _needs_you(todo: list[dict[str, Any]], c: dict[str, Any]) -> None:
    """What needs this person, one line and one button each."""
    with st.container(key="panel_rows_needs"):
        head = st.container(
            horizontal=True,
            horizontal_alignment="distribute",
            vertical_alignment="center",
            key="panelhead_needs",
        )
        head.markdown('<div class="panel-title">Needs you</div>', unsafe_allow_html=True)
        if (
            c["pending"]
            and "Review queue" in _pages()
            and head.button(f"See all {c['pending']:,}", key="needs_all", type="tertiary")
        ):
            st.switch_page(_pages()["Review queue"])
        if not todo:
            with st.container(key="prow_none"):
                st.markdown('<div class="gaia-meta">Nothing waits for you.</div>', unsafe_allow_html=True)
        for i, t in enumerate(todo[:HOME_LIMIT]):
            _need_row(t, i)
        if len(todo) > HOME_LIMIT:
            with st.expander(f"{len(todo) - HOME_LIMIT} more"):
                for i, t in enumerate(todo[HOME_LIMIT:], start=HOME_LIMIT):
                    _need_row(t, i)


def _need_row(t: dict[str, Any], i: int) -> None:
    with st.container(
        horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", key=f"prow_need_{i}"
    ):
        st.markdown(
            f'<div class="gaia-lead"><div class="gaia-tile {"bad" if t["icon"] == "bad" else ""}">'
            f'<span class="gmi" aria-hidden="true">{NEED_ICON[t["icon"]]}</span></div>'
            f'<div><div class="need-title">{html.escape(t["title"])}</div>'
            f'<div class="gaia-meta">{html.escape(t["detail"])}</div></div></div>',
            unsafe_allow_html=True,
        )
        if (
            st.button(t["button"], key=f"need_go_{i}", type="primary" if i == 0 else "secondary", width=92)
            and t["screen"] in _pages()
        ):
            ctx = t["ctx"]
            if ctx.get("module"):
                keys = [s.key for s in _model().steps(ctx["module"])]
                if ctx["step"] in keys:
                    st.session_state[f"wizard_{ctx['module']}"] = keys.index(ctx["step"])
            st.switch_page(_pages()[t["screen"]])


def _where_things_stand(m: AppModel, c: dict[str, Any]) -> None:
    """Each module's steps as one segmented bar: done, the open one, still to come."""
    waiting = m.waiting_counts()
    menu = _menu(m)
    rows = []
    for x in c["modules"]:
        if x["state"] == "off" or x["screen"] not in menu:
            continue
        n = waiting.get(x["screen"], 0)
        bad = x["state"] == "alert"
        line = x["line"] if bad or not n else f"{n:,} waiting"
        at = next((i for i, done in enumerate(x["steps"]) if not done), None)
        bar = "".join(
            f'<i class="{("bad" if bad else "current") if i == at or (bad and at is None and i == len(x["steps"]) - 1) else "done" if done else ""}"></i>'
            for i, done in enumerate(x["steps"])
        )
        done = sum(x["steps"])
        rows.append(
            f'<a href="./{_URLS[x["screen"]]}" target="_self"><div class="stand-top"><b>{html.escape(x["name"])}</b>'
            f'<span class="{"bad" if bad else ""}">{html.escape(line)}</span></div>'
            f'<div class="stand-bar" role="img" aria-label="{done} of {len(x["steps"])} steps done">{bar}</div></a>'
        )
    if rows:
        st.html(
            '<div class="stand"><div class="panel-title">Where things stand</div>' + "".join(rows) + "</div>"
        )


def _home_numbers(c: dict[str, Any]) -> None:
    """Totals, activity and trend: there for whoever wants them, folded away on Home."""
    health, delta = c["health"], c["health_delta"]
    trend = (
        ""
        if delta is None
        else (
            "No change" if abs(delta) < 0.0005 else f"{'▲' if delta > 0 else '▼'} {abs(delta) * 100:.1f} pts"
        )
    )
    bars = "".join(
        f'<div class="cc-bar"><span>{MODULE_LABEL.get(k, k)}</span><i style="width:{100 * v / max(c["pending"], 1):.0f}%"></i><b>{v}</b></div>'
        for k, v in sorted(c["pending_by_module"].items(), key=lambda kv: -kv[1])
    )
    st.html(
        f"""
  <div class="cc-subhead">{c["assets_in_scope"]} tables in scope · {c["columns"]:,} columns described</div>
  <div class="cc-grid">
    {_gauge(health, "Data health", f"{health * 100:.0f}" if health is not None else "–", trend or "quality score", _tone(health, 0.9, 0.75))}
    {_gauge(c["coverage"], "Meanings approved", f"{c['coverage'] * 100:.0f}%", f"{c['columns_approved']} of {c['columns']} columns", _tone(c["coverage"], 0.8, 0.4))}
    <div class="cc-inst cc-queue">
      <div class="cc-big">{c["pending"]:,}</div>
      <div class="cc-unit2">waiting for review · <b>{c["assigned_to_me"]} for you</b></div>
      <div class="cc-bars">{bars or '<div class="cc-unit2">Nothing waiting</div>'}</div>
      <div class="cc-label">Decisions</div>
    </div>
    {_gauge(c["budget_used"], "AI budget this month", f"{c['budget_used'] * 100:.0f}%", f"{c['ai_tokens_month']:,} tokens", _tone(c["budget_used"], 0.9, 0.7, reverse=True))}
  </div>"""
    )
    left, right = st.columns([3, 2], gap="medium")
    with left:
        st.markdown('<div class="gaia-stepno">Latest jobs</div>', unsafe_allow_html=True)
        feed = "".join(
            f'<div class="cc-feed"><span class="cc-fdot {str(r["status"]).lower()}"></span>'
            f'<span class="cc-fjob">{html.escape(JOB_TITLES.get(str(r["job"]), str(r["job"])))}</span>'
            f'<span class="cc-fwhen">{STATUS_WORD.get(str(r["status"]).lower(), str(r["status"]))} · {_ago(r.get("started_at"))}</span></div>'
            for r in c["recent_runs"][:6]
        )
        st.markdown(feed or '<div class="gaia-meta">No jobs have run yet.</div>', unsafe_allow_html=True)
    with right:
        st.markdown('<div class="gaia-stepno">Data health over time</div>', unsafe_allow_html=True)
        if c.get("quality_trend"):
            _trend(c["quality_trend"], height=260)
        else:
            st.caption("Appears after the first quality checks run.")


JOB_TITLES = {
    **{j.job: j.label for j in RUNNABLE_JOBS},
    "gaia-core-setup": "Set up Core",
    "gaia-core-profile": "Profile tables",
    "gaia-quality-setup": "Set up Data quality",
    "gaia-mapping-setup": "Set up Mapping",
    "gaia-semantics-setup": "Set up KPIs",
    "gaia-pipelines-setup": "Set up Pipelines",
    "gaia-governance-setup": "Set up Governance",
    "gaia-pipe-checks": "Pipeline checks",
    "gaia-pipe-precheck": "Pipeline source check",
    "gaia-dq-monitor": "Watch for sudden changes",
    "gaia-demo-prep": "Prepare the demo",
}

STATUS_WORD = {
    "succeeded": "Finished",
    "failed": "Failed",
    "running": "Running",
    "partial": "Partly done",
    "cancelled": "Cancelled",
}


MODULE_LABEL = {
    "core": "Meanings",
    "quality": "Data quality",
    "mapping": "Mapping",
    "pipelines": "Pipelines",
    "semantics": "KPIs",
    "governance": "Governance",
}

KIND_LABEL = {
    "column_meaning": "Column meaning",
    "table_meaning": "Table name",
    "table_description": "Table description",
    "table_key": "Key or relationship",
    "dq_rule": "Quality rule",
    "map_join": "Join",
    "mapping": "Column mapping",
    "map_artifact": "Generated code",
    "kpi_candidate": "KPI found",
    "kpi": "Certified KPI",
    "map_branch": "Source rows",
    "map_filter": "Row filter",
    "map_precedence": "Which source wins",
    "map_aggregation": "Roll-up",
    "ref_table": "Code list",
    "business_rule": "Business rule",
    "pipeline": "Pipeline settings",
    "pipeline_source": "Pipeline source",
    "pipeline_expectation": "Pipeline check",
    "pipeline_artifact": "Pipeline code",
    "gov_control": "Access change",
}

ITEM_STATUS = {
    "proposed": "Waiting for review",
    "needs_owner": "Waiting for the business owner",
    "approved": "Approved",
    "published": "Published",
    "rejected": "Rejected",
    "drifted": "Changed outside Gaia",
    "superseded": "Replaced by a newer version",
    "retired": "Retired",
}

PII_LABEL = {"possible": "Possibly", "likely": "Likely", "yes": "Yes"}
CHECK_LABEL = {"passed": "Passed", "failed": "Failed", "pending": "Not run yet", "skipped": "Skipped"}

STATUS_LABEL = {
    "SUCCEEDED": "✅ Succeeded",
    "FAILED": "❌ Failed",
    "RUNNING": "⏳ Running",
    "PARTIAL": "⚠️ Partial",
}


def _validation(v: Any) -> None:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            st.write(v)
            return
    if not isinstance(v, dict):
        st.write(v)
        return
    for k, val in v.items():
        label = str(k).replace("_", " ").capitalize()
        if isinstance(val, bool):
            st.markdown(f"{'✅' if val else '❌'} {label}")
        elif isinstance(val, (dict, list)):
            with st.expander(label):
                st.json(val)
        else:
            st.markdown(f"**{label}:** {CHECK_LABEL.get(str(val), val)}")


def _impact(m: AppModel, pid: str) -> None:
    imp = m.project_impact(pid)
    if not imp:
        return
    parts = []
    for a, d in imp["assets"].items():
        bits = [f"removed {', '.join(d['removed'])}" if d["removed"] else ""]
        bits.append(
            "changed type of " + ", ".join(f"{c} ({o} → {n})" for c, (o, n) in d["type_changed"].items())
            if d["type_changed"]
            else ""
        )
        bits.append(f"added {', '.join(d['added'])}" if d["added"] else "")
        parts.append(f"**{_short(a)}**: " + "; ".join(b for b in bits if b))
    st.warning(
        "A source table changed since this project was proposed. "
        + " · ".join(parts)
        + f". Gaia sent {len(imp['mappings'])} mapping(s) and {len(imp['joins'])} join(s) back for review. "
        "The table Gaia already built stays as it is until the new code is approved.",
        icon=":material/change_circle:",
    )


def _reconciliation(report: dict[str, Any]) -> None:
    """Spec 10.8 #15: amounts by month, distinct keys, and the sample row comparison."""
    rec = (report.get("checks") or {}).get("reconciliation")
    if not rec:
        return
    st.markdown(f"**Reconciliation** {'✅' if rec.get('ok') else '❌ out of tolerance: approval is blocked'}")
    if rec.get("error"):
        st.error(rec["error"])
    if rec.get("amounts"):
        _table(
            _df(
                [
                    {
                        "Month": r["period"],
                        "Column": r["column"],
                        "Source": r["source"],
                        "Target": r["target"],
                        "Difference %": r["diff_pct"],
                        "Duplicates collapsed": r.get("collapsed_duplicates"),
                        "OK": "✅" if r["ok"] else "❌",
                    }
                    for r in rec["amounts"]
                ]
            ),
            hide_index=True,
        )
    k = rec.get("distinct_keys")
    if k:
        st.caption(
            f"Distinct keys: {k['source']:,} in the source, {k['target']:,} in the target"
            + (
                f", {k['left_out_by_null_policy']:,} left out by the null policy"
                if k["left_out_by_null_policy"]
                else ""
            )
            + "."
        )
    s = rec.get("sample")
    if s:
        st.caption(
            f"Compared {s['rows']} sample rows with the source on {', '.join(s['columns'])}: "
            + (
                "all match."
                if not s["mismatches"] and not s["keys_not_in_source"]
                else ", ".join(f"{c} differs in {n}" for c, n in s["mismatches"].items())
                + (
                    f"; {s['keys_not_in_source']} keys not found in the source"
                    if s["keys_not_in_source"]
                    else ""
                )
            )
        )


def _mapping_document(m: AppModel, pid: str, name: str) -> None:
    """Spec 10.8 #16: the source-to-target spec for sign-off, built and logged when downloaded (D-124)."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "mapping"
    reason = (
        None
        if m.can_download_values(m.project_sources(pid))
        else "The document holds values from the source tables: it needs the data_viewer, engineer, owner or admin role."
    )
    c = button_row(f"mdoc_{pid}")
    _download(
        c,
        "Download Excel",
        lambda: m.download_mapping_document(pid, "xlsx"),
        f"{safe}_mapping.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"mdoc_x_{pid}",
        disabled_reason=reason,
    )
    _download(
        c,
        "Download markdown",
        lambda: m.download_mapping_document(pid, "md"),
        f"{safe}_mapping.md",
        "text/markdown",
        key=f"mdoc_m_{pid}",
        disabled_reason=reason,
    )


def _runs_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        st.caption("No jobs have run yet.")
        return
    df = _df(rows, ["job", "status", "started_at", "ended_at", "error"])
    df["status"] = df["status"].map(lambda v: STATUS_LABEL.get(str(v).upper(), v))
    df["job"] = df["job"].map(lambda v: JOB_TITLES.get(str(v), v))
    for c in ("started_at", "ended_at"):
        if c in df:
            df[c] = pd.to_datetime(df[c], utc=True, format="mixed", errors="coerce")
    if "error" in df:
        df["error"] = df["error"].fillna("")
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        column_config={
            "job": "Job",
            "status": "Status",
            "started_at": st.column_config.DatetimeColumn("Started", format="MMM D, HH:mm"),
            "ended_at": st.column_config.DatetimeColumn("Ended", format="MMM D, HH:mm"),
            "error": "Error",
        },
    )


def review_queue() -> None:
    m = _model()
    _header("To review", "What Gaia drafted that needs a yes or no from a person.")
    goal = _from_goal("Review queue")
    f = st.columns([2, 2, 1], vertical_alignment="bottom")
    asset = f[1].text_input("Find a table", "", placeholder="e.g. crm or pos.txn_hdr")
    with f[2].popover("Filters", icon=":material/filter_list:", width="stretch"):
        who = st.selectbox(
            "Waiting for",
            ["", "engineer", "owner", *(["security"] if "governance" in m.installed() else [])],
            format_func=lambda v: WAITING_FOR.get(v, v),
            key="queue_role",
        )
        conf = st.selectbox(
            "How sure Gaia is, at least",
            [0, 50, 70, 80, 90],
            format_func=lambda v: f"{v}%" if v else "Any",
            key="queue_conf",
        )
        mine = st.toggle("Only mine", key="queue_mine")
    like = (asset if "*" in asset else f"*{asset}*") if asset else None
    role, min_conf = who or None, (conf / 100 if conf else None)
    rows = m.queue(asset_like=like, mine=mine, role=role, min_confidence=min_conf)
    if not rows:
        f[0].selectbox("What to review", ["Nothing waiting"], disabled=True, key="queue_type_none")
        st.success("Nothing is waiting for review.", icon=":material/task_alt:")
        return
    counts = Counter(r["item_type"] for r in rows)
    order = [t for t in ITEM_TYPES if counts.get(t)]
    labels = {t: f"{PLURAL[t][0].upper()}{PLURAL[t][1:]} ({counts[t]})" for t in order}
    want = (goal.get("types") or [None])[0] if goal["_fresh"] else None
    if want in order:
        st.session_state["queue_type"] = want
    if st.session_state.get("queue_type") not in order:
        st.session_state["queue_type"] = order[0]
    pick = f[0].selectbox("What to review", order, format_func=lambda t: labels[t], key="queue_type")
    _review_list(
        m,
        [pick],
        f"queue_{pick}",
        asset_like=like,
        mine=mine,
        role=role,
        min_confidence=min_conf,
        only=set(goal.get("assets") or []) or None,
    )


WAITING_FOR = {
    "": "Anyone",
    "engineer": "Engineers",
    "owner": "Business owners",
    "security": "Access approvers",
}


ITEM_LABELS = {
    "column_meaning": "Column meaning",
    "table_meaning": "Table name",
    "table_description": "Table description",
    "table_key": "Key or relationship",
    "dq_rule": "Quality rule",
    "mapping": "Mapping",
    "map_join": "Join",
    "map_artifact": "Generated code",
    "kpi": "KPI",
    "kpi_candidate": "KPI versions",
    "map_branch": "Source rows",
    "map_filter": "Row filter",
    "map_precedence": "Which source wins",
    "map_aggregation": "Roll-up",
    "ref_table": "Code list",
    "business_rule": "Business rule",
    "pipeline": "Pipeline settings",
    "pipeline_source": "Pipeline source",
    "pipeline_expectation": "Pipeline check",
    "pipeline_artifact": "Pipeline code",
    "gov_control": "Access change",
}

# Plain labels for proposal fields; anything else is shown with its name tidied up.
FIELD_LABELS = {
    "business_name": "Proposed meaning",
    "semantic_type": "Kind of value",
    "pii": "Personal data",
    "expression": "Expression",
    "rule_type": "Kind of rule",
    "column_name": "Column",
    "columns_json": "Key columns (JSON list)",
    "params_json": "Rule settings (JSON)",
    "severity": "Severity",
    "join_type": "Join",
    "condition_sql": "Join condition (SQL)",
    "source_refs_json": "Source columns (JSON list of table.column)",
    "transform_type": "Transform",
    "transform_expr": "Transform expression (SQL)",
    "code": "Code",
    "write_mode": "Write as",
    "target_object": "Target table",
    "proposed_definition": "Definition",
    "proposed_sql": "Calculation (SQL)",
    "proposed_dimensions_json": "Break it down by (JSON)",
    "recommended_variant": "Recommended version",
    "business_definition": "Business definition",
    "expression_sql": "Calculation (SQL)",
    "schedule": "Schedule (Quartz cron)",
    "timezone": "Time zone",
    "monthly_cost_alert": "Monthly cost alert ($)",
    "run_as_json": "Runs as (JSON)",
    "ingestion_path": "How the data arrives",
    "landing_table": "Landing table",
    "action": "When a row fails",
    "dimensions_json": "Break it down by (JSON)",
}

FIELD_CHOICES: dict[str, list[str]] = {
    "semantic_type": [s.value for s in SemanticType],
    "pii": [p.value for p in PII],
    "rule_type": list(get_args(RuleType)),
    "severity": list(get_args(Severity)),
    "join_type": ["left", "inner", "right", "full"],
    "transform_type": list(get_args(TransformType)),
    "write_mode": ["view", "table", "merge"],
}


# Fields edited in a text area for these item types (a paragraph, not a label).
LONG_TEXT = {"table_description": {"description"}}


def _field_editor(
    row: dict[str, Any], fields: list[str], key: str, long: set[str] | None = None
) -> dict[str, Any] | None:
    """Inputs for the editable fields: choices as dropdowns, JSON checked. Returns changed fields, or
    None when something isn't valid (the error is shown next to the field)."""
    edits: dict[str, Any] = {}
    ok = True
    for k in fields:
        label = FIELD_LABELS.get(k, k.replace("_", " ").capitalize())
        val = row.get(k)
        cur = "" if val is None else str(val)
        if k in FIELD_CHOICES:
            opts = FIELD_CHOICES[k] if cur in FIELD_CHOICES[k] or not cur else [cur, *FIELD_CHOICES[k]]
            new = st.selectbox(
                label,
                opts,
                index=opts.index(cur) if cur in opts else 0,
                key=f"{key}_{k}",
                format_func=lambda v: v.replace("_", " ").capitalize(),
            )
        elif k == "code" or k.endswith(("_sql", "_expr")):
            new = st.text_area(label, cur, key=f"{key}_{k}", height=160 if k == "code" else 80)
        elif long and k in long:
            new = st.text_area(label, cur, key=f"{key}_{k}", height=110, max_chars=1000)
        elif k.endswith("_json"):
            new = st.text_area(label, cur, key=f"{key}_{k}", height=90)
            try:
                json.loads(new or "null")
            except ValueError:
                st.error(f"{label} isn't valid JSON.")
                ok = False
        else:
            new = st.text_input(label, cur, key=f"{key}_{k}")
        if new != cur:
            edits[k] = new
    return edits if ok else None


def _editable(d: dict[str, Any]) -> list[str]:
    """Editable fields minus those shown masked (saving them would store the masks)."""
    locked = set(d.get("locked_fields") or ())
    return [f for f in d["editable"] if f not in locked]


def _item_heading(item_type: str, row: dict[str, Any], asset: str | None) -> str:
    """What is being reviewed, in words: for a column meaning, the column itself."""
    kind = KIND_LABEL.get(item_type, item_type.replace("_", " ").capitalize())
    if item_type == "column_meaning" and row.get("column_name"):
        return f"{kind} for column {row['column_name']} in {asset or row.get('asset_id') or ''}"
    if item_type == "gov_control":
        return f"{row.get('title')} in {row.get('asset_id')}"
    if item_type == "table_key":
        what = "Primary key of" if row.get("kind") == "primary" else "Relationship from"
        return f"{what} {asset or row.get('asset_id') or ''}"
    if item_type in ("table_meaning", "table_description"):
        return f"{kind} for {asset or row.get('asset_id') or ''}"
    return f"{kind}: {asset or ''}"


def _is_code(key: str) -> bool:
    return key == "code" or key.endswith("_sql")


def _show_fields(fields: dict[str, Any]) -> None:
    for k, v in fields.items():
        if v in (None, "", [], {}):
            continue
        label = FIELD_LABELS.get(k, k.replace("_", " ").capitalize())
        if k in FIELD_CHOICES:
            v = str(v).replace("_", " ").capitalize()
        if _is_code(k) and v not in (None, ""):
            st.markdown(f"**{label}:**")
            st.code(
                str(v), language="python" if str(v).lstrip().startswith(("import ", "from ", "#")) else "sql"
            )
        elif isinstance(v, dict | list):
            st.markdown(f"**{label}:**")
            st.json(v)
        else:
            st.markdown(f"**{label}:** {v}")


def _decided(m: Any, item_type: str, item_id: str, row: dict[str, Any], editable: list[str]) -> None:
    """Already decided: change it, retire it, or reopen it (D-075)."""
    status = str(row["status"])
    st.divider()
    who = row.get("reviewer") or "someone"
    when = _when(row.get("reviewed_at"))
    st.markdown(f"**{ITEM_STATUS.get(status, status)}** by {who}" + (f" on {when}" if when else ""))
    if row.get("review_note"):
        st.caption(str(row["review_note"]))
    if status in ("approved", "published"):
        change, retire = st.tabs(["Change it", "Retire it"])
        with change:
            st.caption(
                "Saving makes a new approved version and publishes it again. The old one stays in History."
            )
            edits = _field_editor(row, editable, f"chg_{item_id}", LONG_TEXT.get(item_type))
            note = st.text_input("Why the change", key=f"chg_note_{item_id}")
            if (
                st.button("Save change", type="primary", disabled=not edits)
                and _guard(m.change_item, item_type, item_id, edits, note or None) is not None
            ):
                _run().clear()
                st.rerun()
        with retire:
            st.caption(RETIRE_EFFECT.get(item_type, "It stops being used. History keeps every version."))
            reason = st.text_input("Why", key=f"ret_{item_id}")
            if (
                st.button("Retire", disabled=not reason.strip())
                and _guard(m.retire_item, item_type, item_id, reason) is not None
            ):
                _run().clear()
                st.rerun()
    elif status in ("rejected", "retired"):
        st.caption("Reopen it to put it back in the review queue for a fresh decision.")
        note = st.text_input("Why reopen", key=f"reo_{item_id}")
        if (
            st.button("Reopen", type="primary")
            and _guard(m.reopen_item, item_type, item_id, note or None) is not None
        ):
            _run().clear()
            st.rerun()
    elif status == "drifted":
        st.caption("Someone changed this outside Gaia. Its newer version is waiting in the review queue.")
    else:
        st.caption("A newer version replaced this one. Open the item again to see the current version.")


RETIRE_EFFECT = {
    "column_meaning": "Gaia clears the catalog comment it wrote. The next meaning run proposes a new meaning.",
    "table_meaning": "Gaia shows the technical table name again until a new name is approved.",
    "table_description": "If the table comment is still Gaia's text, Gaia puts back the comment that was there before.",
    "table_key": "Gaia removes the key from Unity Catalog, and columns it stopped from being blank accept blanks again.",
    "dq_rule": "The rule stops running and isn't drafted again.",
    "kpi": "The KPI leaves its metric view. If it was the last KPI on the view, the view is dropped.",
    "map_artifact": "Gaia stops managing the code. Tables it already wrote stay as they are.",
}


EXCEPTION_LABEL = {
    "admin_override": "Admin decided for the owner",
    "on_behalf": "Recorded for someone else",
    "self_certified": "Defined and certified by one person",
    "self_promotion": "Reviewed and promoted by one person",
    "self_grant": "Gave themselves a role",
    "demo_prep_stand_in": "Approved by a demo-prep stand-in",
    "blocked_same_person": "Refused: same person for both approvals",
}


def _approval_exceptions(m: AppModel) -> None:
    """Flagged approvals and refused second halves (D-134), newest first."""
    st.markdown("**Approval exceptions**")
    try:
        rows = m.approval_exceptions()
    except PermissionError:
        return
    if not rows:
        st.caption("None yet.")
        return
    view = [
        {
            "When (UTC)": _when(r.get("event_at"), suffix=False),
            "Who": r.get("actor"),
            "What": ", ".join(
                EXCEPTION_LABEL.get(x, x) for x in str(r.get("sod_exception") or "").split(",") if x
            ),
            "Item": f"{r.get('entity_type')} {r.get('entity_id')}",
            "For": r.get("acting_for") or r.get("override_of") or "",
            "Evidence": r.get("evidence_ref") or "",
        }
        for r in rows
    ]
    _table(_df(view), hide_index=True)


ON_BEHALF_METHODS = ["email", "meeting", "chat", "phone", "document", "other"]


def _on_behalf_form(item_id: str, owner: str | None) -> dict[str, str] | bool | None:
    """Someone agreed outside Gaia (D-134): who, how, and where the evidence is. None when unchecked; False while
    a required field is missing (the approve buttons stay disabled)."""
    if not st.checkbox(
        f"{owner} agreed outside Gaia" if owner else "I'm recording someone else's decision",
        key=f"ob_{item_id}",
        help="Record a decision made by email, chat or in a meeting. It's listed with the approval exceptions.",
    ):
        return None
    c = st.columns(2)
    who = c[0].text_input("Who agreed", value=owner or "", key=f"ob_who_{item_id}")
    how = c[1].selectbox("How", ON_BEHALF_METHODS, key=f"ob_how_{item_id}")
    ref = st.text_input(
        "Evidence", key=f"ob_ref_{item_id}", placeholder="Email subject and date, meeting date, document link"
    )
    why = st.text_input("Why they couldn't approve here (optional)", key=f"ob_why_{item_id}")
    if not who.strip() or not ref.strip():
        st.caption("Say who agreed and where the evidence is.")
        return False
    return {"acting_for": who.strip(), "method": how, "evidence_ref": ref.strip(), "reason": why.strip()}


def _provenance(p: dict[str, Any]) -> None:
    """Which AI call drafted this, and what it was sent, as names and counts (D-132)."""
    if p.get("call_id"):
        bits = [f"Drafted by AI call {str(p['call_id'])[:8]}"]
        if p.get("prompt_template"):
            bits.append(f"template {p['prompt_template']}")
        if p.get("model"):
            bits.append(str(p["model"]))
        st.caption(" · ".join(bits))
        with st.expander("What the AI was sent"):
            st.caption("The prompt and answer text are never stored, only their fingerprints.")
            rows = [
                ("Tables", ", ".join(p.get("tables") or []) or "-"),
                ("Columns", str(len(p.get("columns") or []))),
                ("Sample values sent", str(p.get("sample_values_sent") or 0)),
                ("Masked columns", ", ".join(p.get("masked_columns") or []) or "none"),
                ("Statistics withheld", ", ".join(p.get("withheld_columns") or []) or "none"),
                ("Privacy settings", str(p.get("privacy_version") or "-")),
                ("Run", str(p.get("run_id") or "-")),
                ("When", _when(p.get("called_at")) or "-"),
            ]
            for name, snap in (p.get("evidence") or {}).get("profiles", {}).items():
                rows.append(
                    (f"Profile of {_short(name)}", f"{snap.get('snapshot_id')} ({snap.get('taken_at')})")
                )
            st.html(
                "<div class='gaia-facts'>"
                + "".join(f"<div><span>{html.escape(k)}</span><b>{html.escape(v)}</b></div>" for k, v in rows)
                + "</div>"
            )
    if p.get("derived_from"):
        st.caption(f"Derived from {p['derived_from']}")


def review_item() -> None:
    m = _model()
    ro = m.read_only()
    if not ro and "Review queue" in _pages():
        st.page_link(_pages()["Review queue"], label="Back to the list", icon=":material/arrow_back:")
    _header(
        "Review item",
        "An item's proposal, evidence and history. Read only."
        if ro
        else "Check the proposal and its evidence, then decide.",
    )
    current = st.session_state.get("item")
    if ro:
        st.caption("Read only: auditors can't change items.")
    if not current and not ro:
        nxt = m.queue(mine=True) or m.queue()
        with st.container(border=True):
            if nxt:
                st.markdown(
                    f"**{len(nxt)} items are waiting.** Start with the most confident one, or pick one in the queue."
                )
                if st.button("Review the next item", type="primary", icon=":material/arrow_forward:"):
                    st.session_state["item"] = (nxt[0]["item_type"], nxt[0]["item_id"])
                    st.rerun()
            else:
                st.markdown(
                    "**Nothing is waiting for review.** New drafts appear here after Gaia's next run."
                )
    if not current:
        _open_by_id(None)
        return
    _review_item(m, ro, current)
    _open_by_id(current)


def _open_by_id(current: tuple[str, str] | None) -> None:
    """For someone holding an id from the audit log or an export; last on the page, folded away."""
    with st.expander("Open an item by its id"):
        t = st.selectbox(
            "Kind",
            list(ITEM_TYPES),
            index=list(ITEM_TYPES).index(current[0]) if current else 0,
            format_func=lambda k: KIND_LABEL.get(k, k.replace("_", " ").capitalize()),
        )
        i = st.text_input("Item id", current[1] if current else "")
        if st.button("Open") and i:
            st.session_state["item"] = (t, i.strip())
            st.rerun()


def _review_item(m: AppModel, ro: bool, current: tuple[str, str]) -> None:
    item_type, item_id = current
    try:
        d = m.item(item_type, item_id)
    except KeyError as e:
        st.error(_err(e))
        return
    row = d["row"]
    st.subheader(_item_heading(item_type, row, d["asset"]))
    own = m.owner_of(str(d["asset"]))
    thr = m.g.cfg.review.bulk_approve_min_confidence
    owner_call = row["status"] == "needs_owner" or row.get("assigned_role") == "owner"
    who = row.get("assigned_to") or ("Engineers" if not owner_call else own.reviewer)
    if item_type == "gov_control":
        who = WAITING_FOR["security"]
    facts = [
        (
            "Gaia is",
            _conf_word(row.get("confidence"), thr)[0],
            f"{float(row.get('confidence') or 0):.0%} confident",
        ),
        (
            "Status",
            ITEM_STATUS.get(str(row["status"]), str(row["status"]).replace("_", " ").capitalize()),
            "",
        ),
        ("Waiting for", str(who).split("@")[0].replace(".", " ").replace("-", " ").title(), str(who))
        if "@" in str(who)
        else ("Waiting for", str(who), ""),
    ]
    if item_type == "gov_control" and row["status"] not in WAITING:
        facts.pop()  # nobody has to decide on it any more
    if owner_call and own.owner:
        extra = f"{own.domain}" + (f" · {own.owner_email}" if own.owner_email else "")
        facts.append(("Business owner", own.owner, extra))
    esc = html.escape
    st.html(
        "<div class='gaia-facts'>"
        + "".join(
            f"<div><span>{esc(k)}</span><b>{esc(v)}</b>"
            + (f"<small>{esc(x)}</small>" if x else "")
            + "</div>"
            for k, v, x in facts
        )
        + "</div>"
    )
    if owner_call and not own.owner:
        st.caption(
            "No business domain covers this table yet, so it goes to the table's catalog owner. "
            + (
                "Set domains, owners and stewards in Settings → People."
                if m.is_admin()
                else "Ask a Gaia admin to add a business domain for it."
            )
        )
    if item_type == "gov_control":
        _control_page(m, item_id, row, d)
        return
    st.markdown("**Proposal**")
    _show_fields({k: row.get(k) for k in d["editable"]})
    if row.get("question_for_owner"):
        st.warning(f"Question for the owner: {row['question_for_owner']}")
    if row.get("rationale"):
        st.markdown(f"**Why:** {row['rationale']}")
    if d.get("values_withheld"):
        st.info(d["values_withheld"], icon=":material/visibility_off:")
    if d.get("code_withheld"):
        st.info(d["code_withheld"], icon=":material/visibility_off:")
    if d.get("locked_fields"):
        st.caption(
            "Masked fields can't be edited here: "
            + ", ".join(FIELD_LABELS.get(f, f) for f in d["locked_fields"])
            + "."
        )
    if d.get("dry_run"):
        dr = d["dry_run"]
        rate = dr["fail_rate"]
        st.markdown(
            f"**Dry run:** would fail {rate:.1%} of rows today ({dr['rows_failed']} of {dr['rows_checked']})"
            if rate is not None
            else "**Dry run:** not run"
        )
        if dr["samples"]:
            _table(_df(dr["samples"]), hide_index=True)
    if d.get("variants"):
        st.markdown("**Variants side by side**")
        _table(_df(d["variants"]), hide_index=True)
    if d.get("validation"):
        st.markdown("**Validation**")
        _validation(d["validation"])
    if d.get("join") and not ro:
        _join_panel(m, item_id, row, d["join"])
    if d.get("ref") and not ro:
        _ref_panel(m, item_id, row, d["ref"])
    if d.get("rules"):
        st.markdown("**Business rules used:** " + ", ".join(d["rules"]))
    if d.get("rule"):
        st.markdown(_rule_halves(row))
        if d["rule"]["inputs"]:
            _table(_df(d["rule"]["inputs"], ["name", "term", "column"]), hide_index=True)
    if d.get("uses"):
        st.markdown("**Everything that uses this rule**")
        _table(_df(d["uses"], ["what", "name", "status", "rule_version"]), hide_index=True)
    if d.get("code"):
        c = d["code"]
        _code_tabs(m, c["pipeline_id"], c["files"], c["diff"], key=item_id)
    if d.get("key"):
        k = d["key"]
        if k["problem"]:
            st.warning(k["problem"])
        elif k["kind"] == "primary":
            st.info(KEY_EFFECT)
        else:
            st.markdown(
                f"`{', '.join(k['columns'])}` points to `{', '.join(k['ref_columns'])}` in `{k['ref_asset']}`. "
                + orphan_note(k["checks"])
            )
        if k["publish_error"]:
            st.warning(f"Not in Unity Catalog yet: {k['publish_error']}")
    if d.get("described"):
        ds = d["described"]
        bits = [
            ("Grain", ds.get("grain")),
            ("Key columns", ", ".join(ds.get("keys") or [])),
            ("Source system", ds.get("source_system")),
        ]
        st.markdown("  \n".join(f"**{k}:** {html.escape(str(v))}" for k, v in bits if v))
    if d.get("table_comment"):
        _comment_compare(d["table_comment"], f"rv_{item_id}")
    if d.get("drift") and ro:
        st.markdown("**Changed outside Gaia**")
        st.caption(
            f"Changed by {d['drift'].get('changed_by') or 'unknown'}. The texts are in the evidence pack."
        )
    elif d.get("drift"):
        dr = d["drift"]
        st.markdown("**Changed outside Gaia**")
        a, b = st.columns(2)
        a.text_area("Now on the platform", dr.get("platform_value") or "", disabled=True)
        b.text_area("Approved in Gaia", dr.get("gaia_value") or "", disabled=True)
        st.caption(
            f"Changed by {dr.get('changed_by') or 'unknown'}. Approve keeps the platform text; reject restores Gaia's."
        )
    if ro:
        _evidence(m, item_type, item_id, d)
        _read_only_item(row, d)
        return
    if row["status"] not in ("proposed", "needs_owner"):
        _decided(m, item_type, item_id, row, _editable(d))
        _evidence(m, item_type, item_id, d)
        return
    _decide(m, item_type, item_id, row, d, own, owner_call)
    _evidence(m, item_type, item_id, d)
    with st.expander("History"):
        _table(
            _df(
                d["history"],
                ["version", "status", "proposed_by", "proposed_at", "reviewer", "reviewed_at", "review_note"],
            ),
            hide_index=True,
        )


def _evidence(m: AppModel, item_type: str, item_id: str, d: dict[str, Any]) -> None:
    """Why Gaia proposed it: evidence, other answers it weighed, samples and the AI call. Folded: the reason
    is already stated above the decision."""
    with st.expander("Evidence", icon=":material/search:"):
        for ev in d["evidence"]:
            st.markdown(f"- {ev}")
        if d.get("alternatives"):
            st.markdown("**Other answers Gaia weighed**")
            _table(_df(d["alternatives"]), hide_index=True)
        if d.get("samples"):
            st.markdown("**Sample values (masked)**")
            _table(_df(d["samples"]), hide_index=True)
        if d.get("provenance"):
            _provenance(d["provenance"])
        if m.can_audit():
            _pack_button(m, item_type, item_id)


def _after_decision(m: AppModel, item_type: str, item_id: str, msg: str) -> None:
    """On to the next one: the next waiting item of this kind, or back to the list."""
    _recheck_due(item_type)
    nxt = m.next_waiting(item_type, item_id)
    _run().clear()
    st.toast(msg, icon=":material/check_circle:")
    if nxt:
        st.session_state["item"] = nxt
        st.rerun()
    st.session_state.pop("item", None)
    if "Review queue" in _pages():
        st.switch_page(_pages()["Review queue"])
    st.rerun()


def _decide(
    m: AppModel,
    item_type: str,
    item_id: str,
    row: dict[str, Any],
    d: dict[str, Any],
    own: Any,
    owner_call: bool,
) -> None:
    st.divider()
    note = st.text_input("Note (optional)")
    on_behalf = _on_behalf_form(item_id, own.owner if owner_call else None)
    a, d2 = button_row(f"decide_{item_id}", right=True)
    if (
        a.button("Approve", type="primary", disabled=on_behalf is False)
        and _guard(m.approve, item_type, item_id, note=note or None, on_behalf=on_behalf or None) is not None
    ):
        _after_decision(m, item_type, item_id, "Approved.")
    with a.popover("Edit and approve"):
        edits = _field_editor(row, _editable(d), f"edit_{item_id}", LONG_TEXT.get(item_type))
        if (
            st.button("Save and approve", type="primary", disabled=edits is None or on_behalf is False)
            and _guard(
                m.approve, item_type, item_id, note=note or None, edits=edits, on_behalf=on_behalf or None
            )
            is not None
        ):
            _after_decision(m, item_type, item_id, "Approved with your changes.")
    with a.popover("Reject"):
        reason = st.text_input("Reason (required)", key="reason")
        if st.button("Reject item") and _guard(m.reject, item_type, item_id, reason) is not None:
            _after_decision(m, item_type, item_id, "Rejected.")
    with d2.popover("Ask someone else"):
        options = list(dict.fromkeys([own.reviewer, *m.reviewers()]))
        pick = st.selectbox(
            "Who decides",
            [*options, "Someone else…"],
            index=options.index(str(row["assigned_to"])) if row.get("assigned_to") in options else 0,
            help="Domain stewards and people with the owner role. They need access to this app.",
        )
        if pick == "Someone else…":
            pick = st.text_input("Databricks user or group", key="owner_other")
        if row["status"] == "needs_owner":
            if st.button("Reassign", type="primary") and pick:
                _guard(m.reassign, item_type, item_id, pick)
                _run().clear()
                st.rerun()
        elif st.button("Send to the owner", type="primary") and pick:
            _guard(m.send_to_owner, item_type, item_id, pick, note or None)
            _run().clear()
            st.rerun()
        q = st.text_input("Question for the owner", key="question")
        if st.button("Add question") and q:
            _guard(m.ask, item_type, item_id, q)


def _pack_button(m: Any, item_type: str, item_id: str) -> None:
    """Auditors and admins: everything recorded about this item, as a zip (D-147). Logged when downloaded."""
    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    row = button_row(f"pack_{item_id}")
    _download(
        row,
        "Evidence pack (zip)",
        lambda: m.evidence_pack(item_type, item_id),
        f"gaia_evidence_{item_type}_{item_id}_{stamp}.zip".replace(":", "_").replace("/", "_"),
        "application/zip",
        key=f"pack_{item_type}_{item_id}",
        icon=":material/folder_zip:",
        help="Every version, audit event, AI call, platform write, drift and access row for this item, with "
        "a manifest of sha256 hashes. No data values.",
    )


def _read_only_item(row: dict[str, Any], d: dict[str, Any]) -> None:
    """The decision so far and the history; no actions (auditors)."""
    st.divider()
    status = str(row["status"])
    if row.get("reviewer"):
        st.markdown(
            f"**{ITEM_STATUS.get(status, status)}** by {row['reviewer']}"
            + (f" on {_when(row.get('reviewed_at'))}" if row.get("reviewed_at") else "")
        )
    else:
        st.markdown(f"**{ITEM_STATUS.get(status, status)}**")
    with st.expander("History", expanded=True):
        _table(
            _df(
                d["history"],
                ["version", "status", "proposed_by", "proposed_at", "reviewer", "reviewed_at", "review_note"],
            ),
            hide_index=True,
        )


def _diff_view(diff: str) -> None:
    if diff:
        with st.container(height=440, border=False):
            st.code(diff, language="diff")
    else:
        st.caption("First version: everything is new. See the Code tab.")


def _files_view(m: Any, pid: str, files: dict[str, str], *, key: str) -> None:
    """Read-only code browser; downloading the bundle deploys nothing."""
    if not files:
        st.caption("No code yet.")
        return
    f = st.selectbox(f"File ({len(files)})", sorted(files), key=f"pfile_{key}")
    with st.container(height=440, border=False):
        st.code(files[f], language="yaml" if f.endswith((".yml", ".yaml")) else "sql")
    if pid:
        _download(
            st,
            "Download the bundle (.zip)",
            lambda: m.download_pipeline_bundle(pid),
            f"{pid.split(':')[-1]}.zip",
            "application/zip",
            icon=":material/download:",
            key=f"pzip_{key}",
            disabled_reason=None
            if m.can_download_values()
            else "The bundle can hold code values: it needs the data_viewer, engineer, owner or admin role.",
        )


def _code_tabs(m: Any, pid: str, files: dict[str, str], diff: str, *, key: str) -> None:
    st.markdown("**Code**")
    code_tab, diff_tab = st.tabs([f"Files ({len(files)})", "What changed"])
    with code_tab:
        _files_view(m, pid, files, key=f"rv_{key}")
    with diff_tab:
        _diff_view(diff)


def _ref_panel(m: Any, ref_id: str, row: dict[str, Any], ref: dict[str, Any]) -> None:
    """Translations of a reference table; an edit becomes a new version for review."""
    vals = ref["values"]
    if ref.get("withheld"):
        w = ref["withheld"]
        st.markdown("**Translations**")
        st.caption(
            f"{w['codes']} codes, {w['untranslated']} with no translation. The codes themselves are hidden."
        )
        return
    missing = [v["source_code"] for v in vals if not v.get("target_value")]
    st.markdown("**Translations**")
    if ref["used_by"]:
        st.caption("Used by " + ", ".join(ref["used_by"]))
    if missing:
        st.warning(
            f"{len(missing)} code{'s' if len(missing) != 1 else ''} with no translation "
            f"({', '.join(missing[:8])}): rows with them get “{row.get('default_value')}”."
        )
    if not m.can_edit_rules():
        _table(_df(vals), hide_index=True)
        return
    with st.form(f"ref_{ref_id}"):
        edited = st.data_editor(
            _df([{k: v[k] for k in ("source_code", "target_value", "source_system", "rows")} for v in vals]),
            column_config={
                "source_code": st.column_config.TextColumn("Code", required=True),
                "target_value": st.column_config.TextColumn("Translates to"),
                "source_system": st.column_config.TextColumn("Only for system"),
                "rows": st.column_config.NumberColumn("Rows seen", disabled=True),
            },
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key=f"ref_ed_{ref_id}",
        )
        default = st.text_input("Any other code becomes", value=str(row.get("default_value") or ""))
        if st.form_submit_button("Save as a new version", icon=":material/save:"):
            try:
                with st.spinner("Saving…"):
                    m.save_ref_values(ref_id, edited.to_dict("records"), default or None)
                st.toast("Saved. The new version is waiting for review.")
                st.rerun()
            except (ValueError, PermissionError) as ex:
                st.error(_err(ex))


def _join_panel(m: Any, join_id: str, row: dict[str, Any], j: dict[str, Any]) -> None:
    """Row impact of a join, its fan-out fixes, and its type and filter."""
    imp = j["impact"]
    st.markdown("**Row impact**")
    if imp:
        left = _short(row.get("left_asset"))
        st.html(
            "<div class='gaia-facts'>"
            + "".join(
                f"<div><span>{html.escape(k)}</span><b>{v}</b></div>"
                for k, v in (
                    (f"{left} rows", f"{int(imp.get('left_rows', 0)):,}"),
                    ("After a left join", f"{int(imp.get('left_join_rows', 0)):,}"),
                    ("After an inner join", f"{int(imp.get('inner_join_rows', 0)):,}"),
                    ("Rows with no match", f"{int(imp.get('dropped_by_inner', 0)):,}"),
                )
            )
            + "</div>"
        )
    if len(j["keys"]) > 1:
        st.caption("Joined on " + " + ".join(str(k[0]) for k in j["keys"]) + " (a composite key).")
    if j["filter"]:
        st.caption(f"Only right-side rows where `{j['filter']}`.")
    if j["applied"] == "dedupe":
        st.caption(
            f"Keeps the right-side row with the newest `{j['order_by']}` per key."
            if j["order_by"]
            else "Keeps one right-side row per key."
        )
    if j["summary"] and not j["fan_out"]:
        st.info(
            f"Gaia fixed this join. It turned {int(imp.get('left_rows', 0)):,} rows into "
            f"{int(j['rows_before'] or 0):,}; now they stay {int(imp.get('left_join_rows', 0)):,}. "
            "Check the choice, then approve.",
            icon=":material/auto_fix_high:",
        )
    if j["fan_out"]:
        st.error(
            f"This join multiplies rows: {int(imp.get('left_rows', 0)):,} become "
            f"{int(imp.get('left_join_rows', 0)):,}."
            + (f" Gaia couldn't fix it: {_err(j['unfixed'])}" if j["unfixed"] else "")
        )
        for t in j["tried"]:
            st.caption(f"Tried: {_err(t['fix'])} ({_err(t['result'])})")
    if row["status"] not in ("proposed", "needs_owner") or not m.can_run_jobs():
        return
    if (
        j["fan_out"]
        and st.button(
            "Fix it for me", type="primary", key=f"fixai_{join_id}", icon=":material/auto_fix_high:"
        )
        and _guard(m.fix_join, join_id)
    ):
        st.rerun()
    others = [f for f in j["fixes"] if f["summary"] != j["summary"]]
    for f in others if j["fan_out"] or j["summary"] else []:
        if f["kind"] == "aggregate":
            st.caption(f"Or: {f['summary']}.")
            continue
        rate = (
            f" · {float(f['match_rate']):.1%} of rows still match" if f.get("match_rate") is not None else ""
        )
        if st.button(
            f"{f['summary']}{rate}", key=f"fix_{f.get('id', f['kind'])}_{join_id}", icon=":material/build:"
        ):
            _guard(m.revise_join, join_id, fix=f.get("id", f["kind"]))
    with st.popover("Join type and filter"):
        jt = st.radio(
            "Join type",
            ["left", "inner"],
            index=0 if row.get("join_type") != "inner" else 1,
            format_func=lambda t: (
                f"Left: keep all {int(imp.get('left_rows', 0)):,} rows"
                if t == "left"
                else f"Inner: keep the {int(imp.get('inner_join_rows', 0)):,} matched rows"
            ),
            key=f"jt_{join_id}",
        )
        flt = st.text_input(
            "Join filter (right-side rows to join)",
            j["filter"] or "",
            placeholder=f"{str(row.get('right_asset')).split('.')[-1]}.ADDR_TYPE = 'PRI'",
            key=f"jf_{join_id}",
        )
        if st.button("Measure again", type="primary", key=f"jm_{join_id}"):
            _guard(m.revise_join, join_id, join_type=jt, join_filter_sql=flt)


PRECEDENCE = {
    "system_of_record": "System of record first, others fill gaps",
    "most_recent": "Most recently changed value",
    "most_complete": "First system that has a value",
}

GLOSSARY_KIND = {"column": "Column meaning", "kpi": "KPI", "glossary": "Business term"}


def _definitions_switch(m: AppModel, current: str) -> None:
    """Business rules and Glossary are one menu entry, Definitions, with a switch between the two (D-175)."""
    if not {"Business rules", "Glossary"} <= set(_pages()) or m.read_only():
        return
    names = ["Business rules", "Glossary"]
    pick = st.segmented_control(
        "Definitions", names, default=current, key=f"def_switch_{current}", label_visibility="collapsed"
    )
    if pick and pick != current:
        st.session_state.pop(f"def_switch_{current}", None)
        st.switch_page(_pages()[pick])


def glossary() -> None:
    m = _model()
    _header(
        "Glossary",
        "Every business term in one place: approved column meanings, KPIs and imported terms.",
    )
    _definitions_switch(m, "Glossary")
    rows = m.glossary()
    c = st.columns([3, 2], vertical_alignment="bottom")
    if found := st.session_state.pop("glossary_find", None):  # from the search in the top bar
        st.session_state["gl_q"] = found
    q = c[0].text_input("Search", placeholder="Term, definition or table", key="gl_q")
    kinds = c[1].multiselect(
        "Show", list(GLOSSARY_KIND), list(GLOSSARY_KIND), format_func=lambda k: GLOSSARY_KIND.get(k, k)
    )
    ql = q.strip().lower()
    shown = [
        {**r, "kind": GLOSSARY_KIND.get(str(r["kind"]), r["kind"])}
        for r in rows
        if r["kind"] in kinds
        and (not ql or ql in " ".join(str(r.get(k) or "") for k in ("term", "definition", "used_in")).lower())
    ]
    st.caption(f"{len(shown)} of {len(rows)} terms")
    _table(
        _df(shown, ["term", "definition", "kind", "used_in", "owner"]),
        hide_index=True,
        width="stretch",
        empty="No terms yet. Approve column meanings, certify KPIs, or import a glossary below.",
    )
    if not m.can_edit_glossary():
        return
    add, imp, remove = st.tabs(["Add or change a term", "Import a CSV", "Remove a term"])
    with add, st.form("term", border=False):
        a = st.columns(2)
        term = a[0].text_input("Term")
        owner = a[1].text_input("Owner (optional)")
        definition = st.text_area("Definition", height=80)
        syn = st.text_input("Synonyms (optional)", placeholder="Separate with ;")
        if st.form_submit_button("Save term", type="primary"):
            _guard(m.save_term, term, definition, syn, owner)
    with imp:
        st.caption(
            "Columns: term, definition, and optionally synonyms (separated by ;) and owner. A term already there is replaced."
        )
        up = st.file_uploader("Glossary CSV", type=["csv"])
        if up is not None and st.button("Import", type="primary"):
            n = _guard(m.import_glossary, up.getvalue().decode("utf-8-sig"))
            if n is not None:
                st.success(f"Imported {n} terms.")
    with remove:
        own_terms = [str(r["term"]) for r in rows if r["kind"] == "glossary"]
        if not own_terms:
            st.caption(
                "Only imported or added terms can be removed here. Column meanings and KPIs are retired from their own pages."
            )
        else:
            pick = st.selectbox("Term", own_terms)
            if st.button("Remove term") and _guard(m.delete_term, pick) is not None:
                _run().clear()
                st.rerun()


RULE_TYPE = {
    "classification": "Classification (puts rows in a group)",
    "filter": "Filter (which rows are in scope)",
    "derivation": "Derivation (computes a value)",
    "validation": "Validation (what the data must satisfy)",
    "code_map": "Code map",
    "precedence": "Precedence (which system wins)",
}
RULE_ORIGIN = {
    "existing_code": "existing code",
    "query_history": "query history",
    "workshop_notes": "workshop notes",
    "ai_proposed": "AI proposal",
    "typed": "typed by a person",
}


def _rule_halves(r: dict[str, Any]) -> str:
    def half(label: str, who: Any, when: Any, waiting: str) -> str:
        if who:
            return f"✅ {label} approved by {who} ({_day(when)})"
        return f"⏳ {label}: waiting for {waiting}"

    return "  \n".join(
        [
            half(
                "Statement",
                r.get("statement_approved_by"),
                r.get("statement_approved_at"),
                "the business owner",
            ),
            half("SQL", r.get("sql_approved_by"), r.get("sql_approved_at"), "an engineer"),
        ]
    )


def _rule_card(m: AppModel, r: dict[str, Any]) -> None:
    rid = str(r["rule_id"])
    status = ITEM_STATUS.get(str(r["status"]), str(r["status"]))
    with st.expander(
        f"**{r['name']}** · {status} · used in {r['uses']} place{'s' if r['uses'] != 1 else ''}"
    ):
        st.markdown(f"> {r['statement']}")
        if r.get("expression_sql"):
            st.code(str(r["expression_sql"]), language="sql")
        inputs = json.loads(r.get("inputs_json") or "[]")
        if inputs:
            _table(
                _df(inputs, ["name", "term", "column"]).rename(
                    columns={"name": "Input", "term": "Business term", "column": "Column"}
                ),
                hide_index=True,
            )
        st.caption(
            f"{RULE_TYPE.get(str(r['rule_type']), r['rule_type'])} · from {RULE_ORIGIN.get(str(r.get('origin')), r.get('origin'))}"
            + (f" · owner {r['owner']}" if r.get("owner") else "")
            + f" · version {r['version']}"
        )
        st.markdown(_rule_halves(r))
        uses = m.rule_uses(rid)
        if uses:
            st.markdown("**Used by**")
            _table(
                _df(
                    [{**u, "status": ITEM_STATUS.get(str(u["status"]), u["status"])} for u in uses],
                    ["what", "name", "status", "rule_version"],
                ).rename(
                    columns={
                        "what": "What",
                        "name": "Name",
                        "status": "Status",
                        "rule_version": "Rule version",
                    }
                ),
                hide_index=True,
            )
        if r["status"] in ("proposed", "needs_owner"):
            ap = m.rule_approvals(r)
            if ap["can_approve"]:
                label = "Approve the statement" if ap["pending"] == "statement" else "Approve the SQL"
                if (
                    st.button(label, key=f"br_ok_{rid}", type="primary")
                    and _guard(m.approve, "business_rule", rid) is not None
                ):
                    st.rerun()
            elif ap["pending"]:
                st.caption(
                    "Waiting for the business owner or a steward."
                    if ap["pending"] == "statement"
                    else "Waiting for an engineer."
                )
            if st.button("Open for review", key=f"br_open_{rid}"):
                _open_item("business_rule", rid)
        elif r["status"] in ("approved", "published") and m.can_edit_rules():
            with st.popover("Change this rule"):
                st.caption(
                    "A change is a new version. It needs both approvals again; then everything that uses the "
                    "rule goes back to review, and code changes only after each is approved."
                )
                with st.form(f"br_change_{rid}", border=False):
                    stmt = st.text_area("Statement", value=str(r["statement"]), height=80)
                    sql = st.text_area("SQL", value=str(r.get("expression_sql") or ""), height=80)
                    note = st.text_input("Why")
                    if st.form_submit_button("Save as a new version", type="primary"):
                        edits = {"statement": stmt, "expression_sql": sql}
                        if _guard(m.change_item, "business_rule", rid, edits, note) is not None:
                            st.rerun()


def business_rules_screen() -> None:
    m = _model()
    _header(
        "Business rules",
        "One definition of each business rule, used everywhere: mappings, row filters, KPIs and quality checks.",
    )
    _definitions_switch(m, "Business rules")
    goal = _from_goal("Business rules")
    if goal["_fresh"] and goal.get("text"):
        st.session_state["br_text"] = str(goal["text"])[:2000]
        st.info("Your goal is pasted below under Draft rules. Pick where it came from, then draft.")
    rules = m.business_rules()
    c = st.columns([3, 2], vertical_alignment="bottom")
    q = c[0].text_input("Search", placeholder="Rule, statement or column", key="br_q")
    show = (
        c[1].segmented_control("Show", ["All", "Waiting", "Approved"], default="All", key="br_show") or "All"
    )
    ql = q.strip().lower()
    shown = [
        r
        for r in rules
        if (
            not ql
            or ql
            in " ".join(
                str(r.get(k) or "") for k in ("name", "statement", "expression_sql", "inputs_json")
            ).lower()
        )
        and (
            show == "All"
            or (show == "Waiting" and r["status"] in ("proposed", "needs_owner"))
            or (show == "Approved" and r["status"] in ("approved", "published"))
        )
    ]
    if not rules:
        st.info(
            "No business rules yet. Add one below, or let Gaia draft them from code, notes or query history.",
            icon=":material/gavel:",
        )
    else:
        st.caption(f"{len(shown)} of {len(rules)} rules")
    for r in shown:
        _rule_card(m, r)
    if not m.can_edit_rules():
        return
    st.markdown("<div style='height:8px'></div>", unsafe_allow_html=True)
    draft, hist, add = st.tabs(["Draft from code or notes", "Find in query history", "Write one yourself"])
    with add, st.form("br_add", border=False):
        a = st.columns([2, 2, 1])
        name = a[0].text_input("Name", placeholder="Active member")
        rtype = a[1].selectbox("Kind", list(RULE_TYPE), format_func=lambda k: RULE_TYPE[k])
        owner = a[2].text_input("Business owner (optional)")
        stmt = st.text_area(
            "Statement, in the business owner's words",
            placeholder="Members with status A or F count as active.",
            height=70,
        )
        sql = st.text_area(
            "SQL, with named inputs in braces", placeholder="{status} IN ('A', 'F')", height=70
        )
        st.caption("Inputs: each name in braces, the business term, and the column that carries it.")
        inputs = st.data_editor(
            pd.DataFrame([{"name": "", "term": "", "column": ""}]),
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            column_config={
                "name": st.column_config.TextColumn("Input", help="The name in braces, e.g. status"),
                "term": st.column_config.TextColumn("Business term", help="e.g. Member status"),
                "column": st.column_config.TextColumn("Column", help="catalog.schema.table.column"),
            },
            key="br_inputs",
        )
        st.caption("The business owner approves the statement first, then an engineer approves the SQL.")
        if st.form_submit_button("Propose the rule", type="primary"):
            rows = inputs.fillna("").to_dict("records")
            if _guard(m.propose_business_rule, name, stmt, rtype, sql, rows, owner) is not None:
                st.rerun()
    with draft:
        st.caption(
            "Paste legacy SQL, a stored procedure, an ETL job or workshop notes. Gaia drafts the rules it states; "
            "people approve every one."
        )
        kind = st.radio(
            "What is it?",
            ["existing_code", "workshop_notes"],
            format_func=lambda k: {"existing_code": "Code", "workshop_notes": "Notes or a transcript"}[k],
            horizontal=True,
        )
        text = st.text_area("Paste it here", height=160, key="br_text")
        if st.button("Draft rules", type="primary", key="br_draft"):
            ref = (
                goal.get("origin_ref") if text.strip() == str(goal.get("text") or "")[:2000].strip() else None
            )
            res = _guard(m.draft_business_rules, kind, text, ref)
            if res is not None:
                _draft_result(res)
    with hist:
        st.caption(
            "Gaia looks for conditions analysts write again and again in their queries (the same CASE or "
            "filter) and drafts a rule for each."
        )
        if st.button("Find repeated logic", type="primary", key="br_hist"):
            res = _guard(m.draft_business_rules, "query_history")
            if res is not None:
                _draft_result(res)


def _draft_result(res: Any) -> None:
    if res.proposed:
        st.success(
            f"Drafted {len(res.proposed)} rule{'s' if len(res.proposed) != 1 else ''}. Review them above."
        )
    elif res.errors:
        st.error("The model couldn't draft rules: " + "; ".join(res.errors))
    else:
        st.info("No new rules found.")
    if res.skipped:
        with st.expander(f"Skipped ({len(res.skipped)})"):
            for s in res.skipped:
                st.write(s)


COMMENT_ACTION = {
    "write": "Publishing writes Gaia's description as the table comment.",
    "same": "The table comment already says this.",
    "keep": "The table has a comment Gaia didn't write, so Gaia keeps it. "
    "An admin can allow replacing it in Settings → Advanced → Review & publishing.",
    "off": "Writing descriptions to Unity Catalog is turned off, so the description stays in Gaia.",
}


def _comment_compare(plan: dict[str, Any], key: str) -> None:
    """The table comment now, and what it becomes once the description is published (D-140)."""
    with st.expander("Compare with the comment in Unity Catalog"):
        a, b = st.columns(2)
        a.text_area("Now", plan.get("current") or "(no comment)", disabled=True, key=f"cmt_now_{key}")
        after = plan.get("proposed") if plan.get("action") in ("write", "same") else plan.get("current")
        b.text_area("After publishing", after or "(no comment)", disabled=True, key=f"cmt_after_{key}")
        st.caption(COMMENT_ACTION.get(str(plan.get("action")), ""))


DESC_STATUS = {
    "proposed": "Draft · waiting for review",
    "needs_owner": "Draft · waiting for the owner",
    "approved": "Approved · publishing",
    "published": "Approved · in Unity Catalog",
    "rejected": "Rejected",
    "retired": "Retired",
}


def _description_panel(m: AppModel, aid: str) -> None:
    """The table's description on the Tables screen (D-140): an AI suggestion to accept, edit, dismiss or
    regenerate, or one written by hand. Accepting is an approval through the review contract."""
    d = m.table_description(aid)
    if not d["installed"]:
        return
    row, plan = d["row"], d["plan"]
    status = str(row["status"]) if row else ""
    waiting = status in ("proposed", "needs_owner")
    ai = waiting and str(row.get("proposed_by") or "").startswith("ai:")
    with st.container(border=True, key=f"desc_{aid}"):
        st.markdown('<div class="gaia-cardtitle">Description</div>', unsafe_allow_html=True)
        if row is None or not row.get("description") or status in ("rejected", "retired"):
            st.caption(
                ("The last draft was dismissed. " if status == "rejected" else "No description yet. ")
                + (
                    "Regenerate for a new AI suggestion, or write one."
                    if d["drafting"]
                    else "AI drafting is turned off in Settings, so write one."
                )
            )
        else:
            label = DESC_STATUS.get(status, status.replace("_", " ").capitalize())
            if status == "approved" and plan and plan["action"] in ("keep", "off"):
                label = "Approved · kept in Gaia"
            who = str(row.get("proposed_by") or "")
            meta = [f"<span class='gaia-chip'>{html.escape(label)}</span>"]
            if waiting:
                meta.insert(0, _conf_chip(row.get("confidence")))
            if who.startswith("user:"):
                meta.append(f"<span>Written by {html.escape(who[5:])}</span>")
            keys = json.loads(row.get("key_columns_json") or "[]")
            if keys:
                meta.append(f"<span>Keys: {html.escape(', '.join(keys))}</span>")
            if row.get("source_system"):
                meta.append(f"<span>Source: {html.escape(str(row['source_system']))}</span>")
            with st.container(key=f"g-inset-desc_{aid}"):
                if ai:
                    st.markdown(":material/auto_awesome: **AI suggested description**")
                st.markdown(
                    "<div class='gaia-card'>"
                    f"<div class='gaia-card-main'>{html.escape(str(row['description']))}</div>"
                    f"<div class='gaia-card-meta'>{''.join(meta)}</div></div>",
                    unsafe_allow_html=True,
                )
        if plan:
            _comment_compare(plan, aid)
        elif d.get("current_comment"):
            st.markdown(
                "<div class='gaia-card-sub'>In Unity Catalog now: "
                f"{html.escape(str(d['current_comment']))}</div>",
                unsafe_allow_html=True,
            )
        if not d["can_edit"]:
            return
        bar = st.container(horizontal=True, gap="small", vertical_alignment="center", key=f"descact_{aid}")
        accept = waiting and bar.button(
            "Accept", type="primary", icon=":material/check:", key=f"desc_ok_{aid}"
        )
        if accept and _guard(m.approve, "table_description", aid) is not None:
            st.toast("Description approved.")
            st.rerun()
        has_text = row is not None and row.get("description") and status not in ("rejected", "retired")
        with bar.popover("Edit" if has_text else "Write one", icon=":material/edit:"):
            text = st.text_area(
                "Description",
                str(row.get("description") or "") if has_text and row else "",
                key=f"desc_text_{aid}",
                height=120,
                max_chars=1000,
                help="One to three sentences: what one row is, its keys, the source system and any caveat.",
            )
            save = st.button("Save and approve", type="primary", key=f"desc_save_{aid}")
            if save and _guard(m.write_description, aid, text) is not None:
                st.toast("Description saved.")
                st.rerun()
        if waiting:
            with bar.popover("Dismiss", icon=":material/close:"):
                reason = st.text_input("Why (required)", key=f"desc_why_{aid}")
                if (
                    st.button("Dismiss the draft", key=f"desc_no_{aid}")
                    and _guard(m.reject, "table_description", aid, reason) is not None
                ):
                    st.rerun()
        if d["drafting"] and bar.button("Regenerate", icon=":material/auto_awesome:", key=f"desc_ai_{aid}"):
            done = _guard(m.regenerate_description, aid)
            if done is not None:
                st.toast("New suggestion ready to review.")
                st.rerun()


def asset_view() -> None:
    m = _model()
    _header("Tables", "What Gaia knows about each table.")
    assets = m.assets()
    if not assets:
        st.info("No tables yet. Start **Find and describe tables** on the Meanings page.")
        return
    goal = _from_goal("Asset")
    from gaia.ui.intent import lens, lens_banner

    focus = lens(m)
    if goal["_fresh"]:
        st.session_state.pop("asset_open", None)
    want = goal.get("asset") if goal["_fresh"] and goal.get("asset") in assets else None
    found = st.session_state.get("asset_open")  # picked in the search: listed even outside the focused goal
    if focus is not None:
        shown = [a for a in assets if a in focus[1] or a in (want, found)]
        lens_banner(m, len(shown), len(assets), "tables", "asset")
        if not shown:
            st.info("None of the goal's tables are here yet. Show everything to pick another table.")
            return
        assets = shown
    else:
        lens_banner(m, 0, 0, "", "asset")
    if want:
        st.session_state["asset_pick"] = goal["asset"]
    aid = st.selectbox("Table", assets, key="asset_pick", width=480)
    own = m.owner_of(aid)
    a = m.asset(aid)
    info = a["asset"]
    rows = info.get("row_count_est")
    facts = [
        ("Business owner", own.owner or "Not set", own.domain or ""),
        ("Catalog owner", str(info.get("owner") or "Unknown"), ""),
        ("Rows", f"About {int(rows):,}" if rows not in (None, "") else "Not counted yet", ""),
        (
            "Profiled",
            _when(info.get("last_profiled_at")) if info.get("last_profiled_at") else "Not yet",
            "UTC" if info.get("last_profiled_at") else "",
        ),
    ]
    st.markdown(
        '<div class="gaia-facts">'
        + "".join(
            f'<div><span>{html.escape(k)}</span><b title="{html.escape(v)}">{html.escape(v)}</b>'
            + (f"<small>{html.escape(sm)}</small>" if sm else "")
            + "</div>"
            for k, v, sm in facts
        )
        + "</div>",
        unsafe_allow_html=True,
    )
    _description_panel(m, aid)
    names = ["Columns", *(["Quality"] if "rules" in a else []), "Where it comes from"]
    tab = dict(zip(names, st.tabs(names), strict=True))
    with tab["Columns"]:
        _asset_columns(m, aid, a)
    if "rules" in a:
        with tab["Quality"]:
            _asset_quality(m, aid, a)
    with tab["Where it comes from"]:
        _asset_lineage(a)


def _asset_columns(m: AppModel, aid: str, a: dict[str, Any]) -> None:
    _table(
        _df(
            a["columns"],
            ["column_name", "business_name", "description", "semantic_type", "status", "confidence"],
        ),
        hide_index=True,
    )
    _open_picker(
        m, "column_meaning", a["columns"], "meaning_id", lambda r: str(r["column_name"]), f"col_{aid}"
    )
    if m.can_run_jobs():
        row = st.container(horizontal=True, gap="medium", vertical_alignment="center")
        go = row.button("Re-run meanings for this table", key=f"rerun_{aid}", icon=":material/refresh:")
        again = row.checkbox("Redo approved meanings too", key=f"redo_{aid}")
        if go and _guard(m.run_for_table, "gaia-core-infer-meanings", aid, force=again) is not None:
            st.caption("Started. It takes a few minutes.")


def _asset_lineage(a: dict[str, Any]) -> None:
    lin = a["lineage"] or {}
    lc = st.columns(2)
    for col, key, title in (
        (lc[0], "upstream", "Feeds this table"),
        (lc[1], "downstream", "Fed by this table"),
    ):
        with col, st.container(key=f"g-inset-lin_{key}"):
            st.markdown(f'<div class="gaia-cardtitle">{title}</div>', unsafe_allow_html=True)
            names = [x if isinstance(x, str) else str(x.get("asset_id") or x) for x in lin.get(key) or []]
            if names:
                st.markdown("\n".join(f"- `{n}`" for n in names))
            else:
                st.caption("None found.")


def _asset_quality(m: AppModel, aid: str, a: dict[str, Any]) -> None:
    st.subheader("Rules")
    _table(
        _df(
            a["rules"],
            ["rule_type", "column_name", "severity", "status", "dryrun_fail_rate", "description"],
        ),
        hide_index=True,
    )
    _open_picker(
        m,
        "dq_rule",
        a["rules"],
        "rule_id",
        lambda r: f"{str(r['rule_type']).replace('_', ' ')} {r.get('column_name') or ''}".strip(),
        f"rule_{aid}",
    )
    st.subheader("Latest scores")
    _table(
        _df(
            a["scores"],
            [
                "scored_at",
                "overall",
                "completeness",
                "validity",
                "uniqueness",
                "consistency",
                "timeliness",
            ],
        ),
        hide_index=True,
    )
    st.subheader("Incidents")
    _table(
        _df(a["incidents"], ["opened_at", "status", "summary", "likely_cause", "suggested_action"]),
        hide_index=True,
    )


def run_screen() -> None:
    m = _model()
    _header("Jobs", "Gaia runs these on its own schedule. Start one here if you can't wait.")
    goal = _from_goal("Run")
    if goal.get("job"):
        st.info(
            f"Next for your goal: **{JOB_TITLES.get(str(goal['job']), str(goal['job']))}**. Press Run now on it below."
        )
    _running(m)
    if not m.can_run_jobs():
        st.info("Engineers and admins start Gaia's jobs. They also run on their own schedule.")
    else:
        names = {"core": "Core", **{k: v for k, v in MODULE_LABEL.items() if k != "core"}}
        jobs = [j for j in m.runnable_jobs() if not j.per_pipeline]
        for mod in dict.fromkeys(j.module for j in jobs):
            st.markdown(
                f'<div class="gaia-section">{html.escape(names.get(mod, mod))}</div>', unsafe_allow_html=True
            )
            group = [j for j in jobs if j.module == mod]
            for at in range(0, len(group), 3):
                cols = st.columns(3)
                for i, j in enumerate(group[at : at + 3]):
                    with cols[i], st.container(border=True, key=f"rc_job_{j.job}", height="stretch"):
                        st.markdown(
                            f'<div class="gaia-card-title">{html.escape(j.label)}</div>',
                            unsafe_allow_html=True,
                        )
                        st.caption(j.what)
                        if st.button("Run now", key=f"run_{j.job}", icon=":material/play_arrow:"):
                            _start(m, j.job, j.label)
    with st.container(border=True):
        st.markdown("**Recent runs**")
        _runs_table(m.recent_runs())


def _running(m: AppModel) -> None:
    """Runs going now, each with its own Cancel (engineers and admins)."""
    from datetime import UTC, datetime

    from gaia.domain.evidence import canonical_time

    rows = m.running_runs()
    if not rows:
        return
    stale = canonical_time(datetime.now(UTC) - m.run_timeout()) or ""
    with st.container(border=True):
        st.markdown("**Running now**")
        for r in rows:
            job, rid = str(r["job"]), str(r["run_id"])
            old = (canonical_time(r.get("started_at")) or "") < stale
            c = st.columns([4, 1], vertical_alignment="center")
            c[0].markdown(
                f"{html.escape(JOB_TITLES.get(job, job))} <span class='gaia-meta'>· since "
                f"{html.escape(_when(r.get('started_at')))}"
                + (
                    # a job's requested_by is a job parameter: a claim until the nightly check confirms it
                    f" · {'asked for by' if r.get('channel') == 'job' else 'started by'} "
                    f"{html.escape(str(r['requested_by']))}"
                    if r.get("requested_by")
                    else ""
                )
                + (" · probably stopped; Cancel clears it" if old else "")
                + "</span>",
                unsafe_allow_html=True,
            )
            if m.can_run_jobs():
                with (
                    c[1]
                    .container(horizontal=True, horizontal_alignment="right")
                    .popover("Cancel", icon=":material/stop_circle:")
                ):
                    st.caption("Stops this run. Work it already saved stays; run it again later to finish.")
                    if st.button("Cancel the run", key=f"cancel_{rid}", type="primary"):
                        n = _guard(m.cancel_job, job, rid)
                        if n is not None:
                            _done(
                                "Cancelled."
                                if n
                                else "Marked cancelled. If it still runs in Databricks, stop it under Jobs & "
                                "Pipelines."
                                if m.g.cfg.adapter == "databricks"
                                else "Cleared: it had already stopped."
                            )


def _start(m: Any, job: str, label: str) -> None:
    try:
        with st.spinner(f"Starting {label}…"):
            run_id = m.start_job(job)
    except (PermissionDenied, PermissionError, ValueError) as e:
        st.error(_err(e))
        return
    if run_id:
        st.success(f"Started: {label}. It runs in the background; see Recent runs on the Jobs screen.")
    else:
        st.warning(f"Couldn't start {label}: the job isn't deployed, or the app isn't allowed to run it.")


def _run_button(m: Any, job: str, label: str) -> None:
    if m.can_run_jobs() and st.button(label, key=f"btn_{job}"):
        _start(m, job, label)


def _source_label(o: dict[str, Any]) -> str:
    parts = [_short(o["asset_id"])]
    if o.get("business_name"):
        parts[0] += f" — {o['business_name']}"
    extra = []
    if o.get("quality") is not None:
        extra.append(f"quality {float(o['quality']):.0%}")
    if o.get("meanings_ready"):
        extra.append(f"meanings {o['meanings_ready']}")
    if o.get("rows"):
        extra.append(f"{int(o['rows']):,} rows")
    return parts[0] + (f"  ·  {' · '.join(extra)}" if extra else "")


def _issues(messages: list[str]) -> None:
    for msg in messages:
        st.markdown(f'<div class="gaia-err">{html.escape(msg)}</div>', unsafe_allow_html=True)


NP_KEYS = (
    "np_name",
    "np_sources",
    "np_rows",
    "np_target",
    "np_desc",
    "np_paste",
    "np_editing",
    "np_goal",
    "np_drafted",
    "np_ai_call",
)


def _clear_project_form() -> None:
    for k in NP_KEYS:
        st.session_state.pop(k, None)
    st.session_state["np_grid"] = st.session_state.get("np_grid", 0) + 1


def _load_project_form(m: AppModel, project_id: str) -> None:
    """Fill the project form with a saved project, to change its target or sources."""
    from gaia.domain.mapping import load_target_model
    from gaia.ui.target_form import rows_from_model

    p = m.project(project_id)
    model = load_target_model(p["target_model_yaml"])
    ss = st.session_state
    _clear_project_form()
    ss["np_name"] = p["name"]
    ss["np_sources"] = json.loads(p["sources_json"] or "[]")
    ss["np_rows"] = rows_from_model(model)
    ss["np_target"] = model.target
    ss["np_desc"] = model.description or ""
    ss["np_editing"] = p["name"]


def _archived_projects(m: AppModel) -> None:
    gone = [p for p in m.mapping_projects() if p.get("status") == "archived"]
    if not gone:
        return
    with st.expander(f"Archived projects ({len(gone)})"):
        for p in gone:
            c = st.columns([4, 1], vertical_alignment="center")
            c[0].markdown(f"**{p['name']}**")
            if (
                c[1].button("Restore", key=f"np_restore_{p['project_id']}")
                and _guard(m.set_project_archived, p["project_id"], False) is not None
            ):
                _run().clear()
                st.rerun()


def _new_mapping_project(m: AppModel) -> None:
    """D-063: the project form. The builder and the YAML are one target model: the YAML view always shows
    what the builder holds, and pasted or uploaded YAML loads into the builder."""
    from gaia.ui.target_form import COLUMNS, TARGET_TYPES, check_target, rows_from_model, yaml_from_rows

    ss = st.session_state
    ss.setdefault(
        "np_rows",
        [{"name": "", "type": "string", "required": False, "business_key": False, "description": ""}],
    )
    ss.setdefault("np_grid", 0)
    st.markdown("Describe the table you want and pick its sources. Gaia proposes how to fill every column.")
    if ss.get("np_goal"):
        st.info(
            "Pre-filled from your goal: the name and source tables. The target's columns are still up to you."
        )
    name = st.text_input("Project name", key="np_name", placeholder="e.g. Customer 360")
    opts = {o["asset_id"]: o for o in m.mapping_source_options()}
    sources = st.multiselect(
        "Source tables",
        list(opts),
        format_func=lambda a: _source_label(opts[a]),
        key="np_sources",
        placeholder="Search tables by name…",
        help="Tables Gaia has found in scope. Quality is the latest data quality score; meanings shows how many "
        "columns already have an approved meaning, which makes proposals better.",
    )
    if not opts:
        st.caption("Gaia hasn't found any tables yet. Run Column meanings → Find and describe first.")
    st.markdown("**Target table**")
    if sources and m.can_create_mapping_project():
        c = st.columns([2, 3], vertical_alignment="center")
        if c[0].button("Draft the columns with AI", key="np_ai", icon=":material/auto_awesome:"):
            model = _guard(m.draft_target, list(sources), str(ss.get("np_goal") or name or ""))
            if model is not None:
                ss["np_rows"] = rows_from_model(model)
                ss["np_target"] = model.target
                ss["np_desc"] = model.description or ""
                ss["np_drafted"] = len(model.columns)
                ss["np_ai_call"] = getattr(m, "last_draft_call_id", None)
                ss["np_grid"] += 1
                st.rerun()
        c[1].caption(
            f"Gaia drafted {ss['np_drafted']} columns. Check each one before you create the project."
            if ss.get("np_drafted")
            else "Gaia proposes columns from the sources' approved meanings. You edit them below."
        )
    build, existing, paste = st.tabs(["Build it", "Load an existing table", "Paste or upload YAML"])
    with existing:
        st.caption(
            "Load an existing Unity Catalog table: Gaia imports its columns, types, comments and primary key, "
            "and the approved code merges into it (or appends, when it has no key)."
        )
        tbl = st.text_input("Table", key="np_existing_in", placeholder="catalog.schema.table")
        if st.button("Import its columns", key="np_import", disabled=not tbl.strip()):
            res = _guard(m.import_target_yaml, tbl)
            if res:
                chk0 = check_target(res)
                if chk0.model is not None:
                    ss["np_rows"] = rows_from_model(chk0.model)
                    ss["np_target"] = chk0.model.target
                    ss["np_desc"] = chk0.model.description or ""
                    ss["np_existing"] = chk0.model.existing_table
                    ss["np_audit"] = chk0.model.audit_columns
                    ss["np_grid"] += 1
                    st.rerun()
        if ss.get("np_existing"):
            st.success(f"Loads into `{ss['np_existing']}`. Edit the columns in **Build it**.")
            if st.button("Create a new table instead", key="np_existing_clear"):
                ss.pop("np_existing", None)
                ss.pop("np_audit", None)
                st.rerun()
    with paste:
        up = st.file_uploader("Upload a target model (.yaml)", type=["yaml", "yml"], key="np_upload")
        pasted = st.text_area(
            "Or paste it here",
            key="np_paste",
            height=220,
            placeholder="target: customer\ndescription: One row per customer\ncolumns:\n"
            "  - { name: customer_id, type: string, required: true, business_key: true }",
        )
        source_text = up.getvalue().decode("utf-8", "replace") if up is not None else pasted
        if st.button("Load into the builder", key="np_load", disabled=not source_text.strip()):
            chk = check_target(source_text)
            if chk.model is not None and chk.ok:
                ss["np_rows"] = rows_from_model(chk.model)
                ss["np_target"] = chk.model.target
                ss["np_desc"] = chk.model.description or ""
                ss["np_existing"] = chk.model.existing_table
                ss["np_audit"] = chk.model.audit_columns
                ss["np_grid"] += 1
                st.rerun()
            ss["np_paste_errors"] = [i.message for i in chk.errors]
        _issues(ss.pop("np_paste_errors", []))
        st.caption("Same YAML format as the mapping export (see demo/targets/customer.yaml).")
    with build:
        target = st.text_input("Target table name", key="np_target", placeholder="e.g. customer")
        slot_target = st.container()
        desc = st.text_input("What one row means", key="np_desc", placeholder="e.g. One row per customer")
        grid = st.data_editor(
            pd.DataFrame(ss["np_rows"], columns=COLUMNS),
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key=f"np_cols_{ss['np_grid']}",
            column_config={
                "name": st.column_config.TextColumn("Column", required=True),
                "type": st.column_config.SelectboxColumn(
                    "Type",
                    options=TARGET_TYPES
                    + sorted({str(r["type"]) for r in ss["np_rows"] if r.get("type")} - set(TARGET_TYPES)),
                    required=True,
                ),
                "required": st.column_config.CheckboxColumn("Required"),
                "business_key": st.column_config.CheckboxColumn("Business key"),
                "description": st.column_config.TextColumn("Description", width="large"),
            },
        )
        slot_cols = st.container()
    rows = grid.to_dict("records")
    text = yaml_from_rows(
        target, desc, rows, {"existing_table": ss.get("np_existing"), "audit_columns": ss.get("np_audit")}
    )
    touched = bool(target.strip()) or any(str(r.get("name") or "").strip() for r in rows)
    chk = check_target(text)
    if touched:
        with slot_target:
            _issues(chk.at("target"))
        with slot_cols:
            _issues(chk.at("columns") + chk.at("column"))
            for w in chk.warnings:
                st.warning(w.message, icon=":material/key:")
    with paste, st.expander("The target as YAML (what the builder holds now)"):
        st.code(text, language="yaml")
        _download(
            st,
            "Download",
            lambda: m.download_text("target_yaml", "yaml", f"{target or 'target'}.yaml", text),
            f"{target or 'target'}.yaml",
            "text/yaml",
            key="np_dl",
        )
    st.markdown("**Where it will be created**")
    location_ok = True
    try:
        if ss.get("np_existing"):
            st.markdown(
                f"`{ss['np_existing']}` <span class='gaia-meta'>· an existing table: loaded with merge or append "
                "only when you approve the generated code</span>",
                unsafe_allow_html=True,
            )
            raise LookupError
        loc = m.target_location(target.strip() if chk.ok else "")
        st.markdown(
            f"`{loc}` <span class='gaia-meta'>· created only when you approve the generated code</span>",
            unsafe_allow_html=True,
        )
    except LookupError:
        pass
    except ValueError as e:
        location_ok = False
        st.error(_err(e), icon=":material/block:")
    missing = []
    if not name.strip():
        missing.append("a project name")
    if not sources:
        missing.append("at least one source table")
    if not chk.ok:
        missing.append("a valid target table")
    if missing and location_ok:
        st.caption("To create the project, add " + ", ".join(missing) + ".")
    if st.button(
        "Create project and propose mappings",
        type="primary",
        key="np_create",
        disabled=bool(missing) or not location_ok,
        icon=":material/add:",
    ):
        res = _guard(m.create_mapping_project, name, text, sources, ai_call_id=ss.get("np_ai_call"))
        if res:
            ss["map_project"] = res["project_id"]
            ss["np_open"] = False
            ss["wizard_mapping"] = 1  # on to "Propose mappings", where its progress shows
            for k in (
                "np_name",
                "np_sources",
                "np_target",
                "np_desc",
                "np_rows",
                "np_paste",
                "np_existing",
                "np_audit",
            ):
                ss.pop(k, None)
            ss["np_grid"] = ss.get("np_grid", 0) + 1
            if res["run_id"]:
                st.toast(
                    f"Created {res['name']}. Gaia is proposing mappings.", icon=":material/check_circle:"
                )
            else:
                ss["np_not_deployed"] = True
            st.rerun()


STATE_TEXT = {
    "not_started": ("Not proposed yet.", "info"),
    "not_deployed": ("", "warning"),
    "queued": ("⏳ Waiting to start. Jobs usually start within a minute.", "info"),
    "running": ("⏳ Proposing: Gaia is reading the sources and matching columns.", "info"),
    "done": ("✅ Done. The proposals are below and in Review mappings and joins.", "success"),
    "failed": ("❌ Proposing failed.", "error"),
}


def _propose_progress(m: AppModel, pid: str) -> None:
    """The project's propose run, refreshed every few seconds while it's queued or running."""

    def body() -> None:
        stt = m.propose_status(pid)
        text, kind = STATE_TEXT.get(stt["state"], (stt["state"], "info"))
        if stt["state"] == "not_deployed":
            text = "Project saved, but Gaia couldn't start proposing. " + str(stt.get("detail") or "")
        getattr(st, kind)(text)
        if stt["state"] == "failed" and stt.get("detail"):
            with st.expander("What went wrong"):
                st.code(str(stt["detail"]))
        rows = m.project_proposals(pid)
        if rows:
            df = pd.DataFrame(
                [
                    {
                        "What": f"{r['target_entity']}.{r['target_column']}"
                        if r.get("target_column")
                        else f"Join {_short(r.get('left_asset'))} → {_short(r.get('right_asset'))}",
                        "Proposal": r.get("transform_expr")
                        or r.get("transform_type")
                        or r.get("condition_sql"),
                        "Confidence": r.get("confidence"),
                        "Status": ITEM_STATUS.get(str(r.get("status")), r.get("status")),
                    }
                    for r in rows
                ]
            )
            _table(df, hide_index=True)
        if stt["state"] in ("done", "failed", "not_started") and m.can_run_jobs():
            label = "Propose for this project" if stt["state"] == "not_started" else "Propose again"
            if st.button(label, key=f"repropose_{pid}", icon=":material/play_arrow:") and _guard(
                m.propose_project, pid
            ):
                st.rerun()

    live = m.propose_status(pid)["state"] in ("queued", "running")
    st.fragment(body, run_every=5 if live else None)()


# --- guided flows (D-062) -----------------------------------------------------------------------------
PLURAL = {
    "column_meaning": "column meanings",
    "table_meaning": "table names",
    "table_description": "table descriptions",
    "table_key": "keys and relationships",
    "dq_rule": "quality rules",
    "mapping": "mappings",
    "map_join": "joins",
    "map_artifact": "generated code",
    "kpi": "KPIs",
    "kpi_candidate": "KPI versions",
    "map_branch": "source rows",
    "map_filter": "row filters",
    "map_precedence": "source orders",
    "map_aggregation": "roll-ups",
    "ref_table": "code lists",
    "business_rule": "business rules",
    "pipeline": "pipeline settings",
    "pipeline_source": "pipeline sources",
    "pipeline_expectation": "pipeline checks",
    "pipeline_artifact": "pipeline code",
    "gov_control": "access changes",
}
SINGULAR = {
    "column_meaning": "column meaning",
    "table_meaning": "table name",
    "table_description": "table description",
    "table_key": "key or relationship",
    "dq_rule": "quality rule",
    "mapping": "mapping",
    "map_join": "join",
    "kpi": "KPI",
    "map_branch": "source",
    "map_filter": "row filter",
    "map_precedence": "source order",
    "map_aggregation": "roll-up",
    "ref_table": "code list",
    "business_rule": "business rule",
    "pipeline": "pipeline's settings",
    "pipeline_source": "pipeline source",
    "pipeline_expectation": "pipeline check",
    "pipeline_artifact": "pipeline code",
    "gov_control": "access change",
}


def _short(asset: Any) -> str:
    a = str(asset or "")
    return a.split(".", 1)[-1] if a.count(".") == 2 else a


def _conf_word(conf: Any, sure: float = 0.9) -> tuple[str, str]:
    """(words, color class) for a confidence: "sure" is what approve-all takes (D-175)."""
    c = float(conf or 0)
    return ("Sure", "hi") if c >= sure else ("Fairly sure", "mid") if c >= 0.6 else ("Not sure", "lo")


def _conf_chip(conf: Any, sure: float = 0.9) -> str:
    word, cls = _conf_word(conf, sure)
    return f'<span class="gaia-chip {cls}" title="{float(conf or 0):.0%} confident">{word}</span>'


SEVERITY = {"error": "Counts as an error", "warn": "Warning only", "info": "For information"}
RULE_KIND = {
    "not_null": "Required",
    "unique": "Unique",
    "accepted_values": "Allowed values",
    "range": "Range",
    "pattern": "Pattern",
    "freshness": "Freshness",
    "referential": "Must exist in",
    "unique_combination": "Unique together",
    "max_length": "Length",
    "not_future": "Not in the future",
    "column_comparison": "Compare columns",
    "row_count_change": "Row count",
    "custom_sql": "Business rule",
}


KEY_EFFECT = (
    "Unity Catalog will show this as the table's key. From then on, a load that leaves the key blank fails. "
    "Repeated values aren't blocked."
)


def orphan_note(checks: dict[str, Any]) -> str:
    n, total = int(checks.get("orphan_rows") or 0), int(checks.get("rows") or 0)
    if not n:
        return f"Every one of the {total:,} rows with a value finds its match."
    return f"{n:,} of {total:,} rows point to something that isn't in the other table."


def _raw(text: Any) -> str:
    return f"<span class='gaia-raw'>{html.escape(str(text))}</span>"


def _card(r: dict[str, Any], sure: float = 0.9) -> str:
    """Review card: business title, technical names, proposal, facts (D-068)."""
    e = html.escape
    t = r["item_type"]
    meta: list[str] = []
    sub: list[str] = []
    body = ""
    table = _short(r.get("asset_id"))
    tlabel = r.get("table_label")
    if t == "column_meaning":
        title = e(str(r.get("business_name") or r.get("column_name") or ""))
        sub = [_raw(r.get("column_name")), (f"{e(tlabel)} {_raw(table)}" if tlabel else e(table))]
        body = e(str(r.get("description") or ""))
        if r.get("pii") not in (None, "", "none"):
            meta.append(f"Personal data: {e(PII_LABEL.get(str(r['pii']), str(r['pii'])))}")
    elif t == "table_meaning":
        title = e(str(r.get("business_name") or table))
        sub = [_raw(table)]
        body = e(str(r.get("description") or ""))
    elif t == "table_description":
        title = f"Description of {e(str(tlabel or table))}"
        sub = [_raw(table)]
        body = e(str(r.get("description") or ""))
        if r.get("grain"):
            meta.append(e(str(r["grain"]).capitalize()))
    elif t == "table_key":
        cols = ", ".join(columns_of(r))
        name = e(str(tlabel or table))
        checks = checks_of(r)
        if r.get("kind") == "primary":
            title = f"{e(cols)} identifies each row of {name}"
            sub = ["Primary key", _raw(table)]
            body = e(key_problem(r) or KEY_EFFECT)
            meta.append(f"{int(checks.get('rows') or 0):,} rows checked")
        else:
            ref = _short(r.get("ref_asset"))
            title = f"{name} points to {e(ref)}"
            sub = ["Relationship", _raw(f"{table}.{cols}"), _raw(ref)]
            body = e(orphan_note(checks))
    elif t == "dq_rule":
        title = e(str(r.get("description") or r.get("rule_type") or ""))
        kind = RULE_KIND.get(
            str(r.get("rule_type")), str(r.get("rule_type") or "").replace("_", " ").capitalize()
        )
        sub = [e(kind)]
        label, col = r.get("column_label"), r.get("column_name")
        if col and (label or tlabel):
            # "Member ID in Members" first, the technical names after
            sub.append(e(f"{label or col} in {tlabel or table}"))
            sub.append(_raw(f"{col} · {table}"))
        elif col:
            sub.append(_raw(col))
            sub.append(e(table))
        else:
            sub.append(f"{e(tlabel)} {_raw(table)}" if tlabel else e(table))
        meta.append(SEVERITY.get(str(r.get("severity")), e(str(r.get("severity") or ""))))
        rate = r.get("dryrun_fail_rate")
        if rate is not None and not r.get("dryrun_rows_failed"):
            meta.append(f"Passes on today's data ({int(r.get('dryrun_rows_checked') or 0):,} rows checked)")
        elif rate is not None:
            meta.append(
                f"Would fail {float(rate):.1%} of rows today "
                f"({int(r.get('dryrun_rows_failed') or 0):,} of {int(r.get('dryrun_rows_checked') or 0):,})"
                + (" · likely a data issue or a wrong rule" if float(rate) > 0.2 else "")
            )
    elif t == "mapping":
        title = e(f"{r.get('target_entity')}.{r.get('target_column')}")
        if r.get("branch_id"):
            title += f" <span class='gaia-chip'>from {e(str(r['branch_id']).rsplit(':', 1)[-1])}</span>"
        srcs = json.loads(r.get("source_refs_json") or "[]")
        expr = str(r.get("transform_expr") or r.get("transform_type") or "")
        if [expr.split(".")[-1].lower()] != [str(x).split(".")[-1].lower() for x in srcs]:
            body = f"<code>{e(expr)}</code>"  # a plain copy needs no code: "From" says it
        if srcs:
            sub = ["From " + ", ".join(_raw(x) for x in srcs)]
        if ":code_fix." in str(r.get("proposed_by") or ""):  # why an approved mapping is back (D-165)
            meta += [e(str(x)) for x in json.loads(r.get("evidence_json") or "[]")[:2]]
            if r.get("rationale"):
                meta.append(e(str(r["rationale"])))
    elif t == "map_join":
        title = f"{e(_short(r.get('left_asset')))} → {e(_short(r.get('right_asset')))}"
        on = str(r.get("condition_sql") or "")
        if r.get("join_filter_sql"):
            on += f" AND {r['join_filter_sql']}"
        body = f"<code>{e(on)}</code>"
        fix = json.loads(r.get("fix_json") or "{}")
        sub = [f"{e(str(r.get('join_type') or '').capitalize())} join"]
        if r.get("expected_match_rate") is not None:
            meta.append(f"{float(r['expected_match_rate']):.1%} of rows match")
        if r.get("fan_out"):
            meta.append("Multiplies rows")
        elif fix.get("summary"):
            meta.append(f"Gaia fixed repeated rows: {e(str(fix['summary']))}")
            if r.get("rationale"):
                meta.append(e(str(r["rationale"])))
    elif t == "map_branch":
        title = f"What one row means in {e(_short(r.get('driving_asset')))}"
        body = e(str(r.get("grain") or ""))
        sub = [e(str(r.get("target_entity") or ""))]
        meta.append(e(str(r.get("rationale") or "")))
    elif t == "map_precedence":
        title = f"Which system wins for {e(str(r.get('target_column') or ''))}"
        order = json.loads(r.get("system_order_json") or "[]")
        body = e(PRECEDENCE.get(str(r.get("strategy")), str(r.get("strategy")))) + (
            ": " + " → ".join(e(str(x)) for x in order) if order else ""
        )
        sub = [e(str(r.get("target_entity") or ""))]
        if r.get("keys_compared"):
            meta.append(
                f"{int(r.get('conflicts') or 0):,} of {int(r['keys_compared']):,} shared keys disagree"
            )
    elif t == "ref_table":
        title = e(str(r.get("name") or ""))
        body = e(str(r.get("description") or ""))
        sub = ["Codes in " + _raw(f"{_short(r.get('source_asset'))}.{r.get('source_column')}")]
        meta.append(f"Anything else becomes “{e(str(r.get('default_value') or ''))}”")
    elif t == "map_filter":
        title = e(str(r.get("description") or "Row filter"))
        body = f"<code>{e(str(r.get('filter_sql') or ''))}</code>"
        sub = [e(_short(r.get("asset_id")))]
        if r.get("rows_total"):
            meta.append(f"Leaves out {int(r.get('rows_removed') or 0):,} of {int(r['rows_total']):,} rows")
    elif t == "map_aggregation":
        title = f"Aggregate into {e(str(r.get('target_grain') or r.get('target_entity') or ''))}"
        aggs = json.loads(r.get("aggregates_json") or "[]")
        body = "<br>".join(f"{e(a['target_column'])} = <code>{e(a['expr'])}</code>" for a in aggs)
        sub = [
            "Group by "
            + ", ".join(e(str(x).split(".")[-1]) for x in json.loads(r.get("group_by_json") or "[]"))
        ]
        meta.append(f"From {e(str(r.get('source_grain') or ''))}")
    elif t == "map_artifact":
        title = f"Code for {e(str(r.get('target_entity') or ''))}"
        sub = ["Writes " + _raw(r.get("target_object") or "")]
        meta.append(f"Checks: {e(CHECK_LABEL.get(str(r.get('validation_status')), 'Not run yet'))}")
    elif t == "kpi_candidate":
        title = e(str(r.get("kpi_name") or ""))
        sub = [e(table)]
        body = e(str(r.get("diff_summary") or ""))
    elif t == "pipeline_expectation":
        title = e(str(r.get("description") or r.get("expectation_name") or ""))
        sub = [_raw(r.get("expectation_name")), e(str(r.get("dataset") or ""))]
        body = f"<code>{e(str(r.get('expectation_sql') or ''))}</code>"
        meta.append(
            f"When a row fails: {e(PIPE_ACTION.get(str(r.get('action')), str(r.get('action') or '')))}"
        )
    elif t == "pipeline_source":
        title = e(_short(r.get("asset_id")))
        sub = [e(INGEST_LABEL.get(str(r.get("ingestion_path")), str(r.get("ingestion_path") or "")))]
        if r.get("landing_table"):
            sub.append("Lands in " + _raw(r["landing_table"]))
        body = e("; ".join(json.loads(r.get("gaps_json") or "[]")))
    elif t == "pipeline":
        title = e(str(r.get("name") or ""))
        sub = [e(str(r.get("subject_area") or "")), e(str(r.get("style") or ""))]
        meta.append(f"Schedule: {e(str(r.get('schedule') or '-'))} {e(str(r.get('timezone') or ''))}")
        if r.get("monthly_cost_alert"):
            meta.append(f"Cost alert at ${float(r['monthly_cost_alert']):,.0f} a month")
    elif t == "pipeline_artifact":
        title = f"Code v{e(str(r.get('pipeline_version') or ''))} for {e(str(r.get('pipeline_id') or ''))}"
        sub = [e(CHANGE_LABEL.get(str(r.get("change_class") or "new"), str(r.get("change_class") or "")))]
        body = e("; ".join(json.loads(r.get("change_reasons_json") or "[]")))
        if "owner" in json.loads(r.get("approvals_needed_json") or "[]"):
            meta.append("Breaking change: the business owner approves first, then an engineer")
    elif t == "gov_control":
        title = e(str(r.get("title") or ""))
        sub = [
            e(CONTROL_KIND.get(str(r.get("kind")), "")),
            f"{e(tlabel)} {_raw(table)}" if tlabel else e(table),
        ]
        body = e(str(r.get("summary") or ""))
        if not json.loads(r.get("statements_json") or "[]"):
            meta.append("Gaia is checking it against the table")
        meta.append(e(str(r.get("rationale") or "")))
    elif t == "business_rule":
        title = e(str(r.get("name") or ""))
        sub = [e(RULE_TYPE.get(str(r.get("rule_type")), str(r.get("rule_type") or "")).split(" (")[0])]
        if r.get("expression_sql"):
            sub.append(_raw(r["expression_sql"]))
        body = e(str(r.get("statement") or ""))
        meta.append(
            "Needs the statement approved" if not r.get("statement_approved_by") else "Needs the SQL approved"
        )
    else:
        title = e(str(r.get("name") or r.get("title") or ""))
        body = e(str(r.get("business_definition") or r.get("summary") or ""))
    who = r.get("assigned_to") or ("the table owner" if r.get("assigned_role") == "owner" else "")
    if who:
        meta.append(f"For {e(str(who))}")
    if r.get("question_for_owner"):
        meta.append("Question: " + e(str(r["question_for_owner"])))
    dot = " &nbsp;·&nbsp; "
    return (
        "<div class='gaia-card'>"
        f"<div class='gaia-card-title'>{title}</div>"
        + (f"<div class='gaia-card-sub'>{dot.join(x for x in sub if x)}</div>" if sub else "")
        + (f"<div class='gaia-card-main'>{body}</div>" if body else "")
        + f"<div class='gaia-card-meta'>{_conf_chip(r.get('confidence'), sure)}"
        + "".join(f"<span>{x}</span>" for x in meta)
        + "</div></div>"
    )


def _recheck_due(item_type: str) -> None:
    """A mapping decision can make the next draft possible: look for it on the next page draw (D-175)."""
    if item_type in {*CODEGEN_INPUTS, "map_artifact"}:
        st.session_state.pop("_due_at", None)


def _done(msg: str) -> None:
    st.toast(msg, icon=":material/check_circle:")
    st.rerun()


def _bulk_progress_text(approved: int, skipped: int, total: int, kind: str) -> str:
    """'Approved 12 of 66 column meanings · 54 still to go', so a long approve-all never looks frozen."""
    left = total - approved - skipped
    parts = [f"Approved {approved} of {total} {kind}"]
    if skipped:
        parts.append(f"{skipped} skipped")
    parts.append(f"{left} still to go" if left else "finishing up…")
    return " · ".join(parts)


def _bulk_with_progress(m: AppModel, item_type: str, asset_like: str | None, assets: set[str] | None) -> Any:
    """Approve-all with a live bar and count of approved vs still to go (one store write per item)."""
    kind = PLURAL[item_type]
    bar = st.progress(0.0, text=f"Approving the confident {kind}…")

    def tick(res: Any, total: int) -> None:
        done = len(res.approved) + len(res.skipped)
        bar.progress(
            done / total if total else 1.0,
            text=_bulk_progress_text(len(res.approved), len(res.skipped), total, kind),
        )

    try:
        out = m.approve_confident(item_type, asset_like, assets, progress=tick)
    except (PermissionDenied, PermissionError) as e:
        bar.empty()
        st.error(f"Not allowed: {_err(e)}")
        return None
    except (ValueError, KeyError) as e:
        bar.empty()
        st.error(_err(e))
        return None
    return out


def _remember(key: str, text: str, decided: list[tuple[str, str, int]]) -> None:
    """The decision just made on a list, said on the next draw with an Undo (D-177)."""
    st.session_state[f"{key}_undo"] = {"text": text, "decided": decided}


def _remember_rejected(key: str, r: dict[str, Any]) -> None:
    _remember(key, "Rejected.", [(str(r["item_type"]), str(r["item_id"]), int(r["version"]))])
    st.session_state[f"{key}_undo"]["rejected"] = True


def _undo_strip(m: AppModel, key: str) -> None:
    """What was just decided here, with Undo. It stays until the next decision, or until it's undone."""
    from gaia.services.review import UNDOABLE

    last = st.session_state.get(f"{key}_undo")
    if not last:
        return
    decided = [d for d in last["decided"] if last.get("rejected") or d[0] in UNDOABLE]
    with st.container(
        key=f"okstrip_{key}", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;{html.escape(last["text"])}',
            unsafe_allow_html=True,
            width="stretch",
        )
        if decided and st.button("Undo", key=f"{key}_undo_go", type="tertiary"):
            res = _guard(m.undo_decisions, decided)
            if res is not None:
                st.session_state.pop(f"{key}_undo", None)
                for t in {d[0] for d in decided}:
                    _recheck_due(t)
                n, kept = res["undone"], res["kept"]
                _run().clear()
                if kept:
                    st.session_state[f"{key}_undo"] = {
                        "text": (f"{n:,} undone. " if n else "")
                        + (f"{len(kept):,} stayed as they are. " if len(kept) > 1 else "")
                        + kept[0],
                        "decided": [],
                    }
                _done("Undone. It's back in the list." if n == 1 else f"{n:,} undone.")


def _waiting_rows(
    m: AppModel,
    item_types: list[str],
    key: str,
    *,
    asset_like: str | None = None,
    mine: bool = False,
    role: str | None = None,
    min_confidence: float | None = None,
    only: set[str] | None = None,
) -> tuple[list[dict[str, Any]], set[str] | None]:
    """What waits here, within the focus and the goal's tables, and those tables (None: everything)."""
    from gaia.ui.intent import lens, lens_banner

    rows = m.waiting(item_types, asset_like, mine, role=role, min_confidence=min_confidence)
    focus = lens(m)
    in_focus = focus[1] if focus else None
    if in_focus is not None:
        total = len(rows)
        rows = [r for r in rows if str(r.get("asset") or "") in in_focus]
        lens_banner(m, len(rows), total, "waiting items", key)
    else:
        lens_banner(m, 0, 0, "", key)
    if only:
        rows = [r for r in rows if str(r.get("asset") or "") in only]
        in_focus = (in_focus & only) if in_focus is not None else set(only)
    return rows, in_focus


def _nothing_waiting(in_focus: set[str] | None) -> None:
    st.success(
        "Nothing in focus is waiting. Show everything to see the rest."
        if in_focus is not None
        else "Nothing is waiting for you here.",
        icon=":material/task_alt:",
    )


def _sure_banner(
    m: AppModel, rows: list[dict[str, Any]], key: str, asset_like: str | None, in_focus: set[str] | None
) -> tuple[list[dict[str, Any]], bool]:
    """The drafts Gaia is sure about, approved together in one click. Returns the rows to list below, and
    whether those are only the ones that need a person's eye (D-175)."""
    from gaia.ui.model import NO_BULK

    thr = m.g.cfg.review.bulk_approve_min_confidence
    if not m.can_bulk():
        return rows, False
    sure = [r for r in rows if r["item_type"] not in NO_BULK and float(r.get("confidence") or 0) >= thr]
    if not sure:
        return rows, False
    types = list(dict.fromkeys(str(r["item_type"]) for r in sure))
    n, left = len(sure), len(rows) - len(sure)
    what = (PLURAL[types[0]] if n > 1 else SINGULAR[types[0]]) if len(types) == 1 else "drafts"
    show = bool(st.session_state.get(f"{key}_showsure")) or not left

    def look() -> None:
        st.session_state[f"{key}_showsure"] = not show
        st.session_state[f"{key}_page"] = 0

    with st.container(
        key=f"panel_{key}_sure",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            '<div class="gaia-lead"><span class="gaia-tile ok"><span class="gmi" aria-hidden="true">'
            'check_circle</span></span><div><div class="need-title">'
            f"Gaia is sure about {f'{n:,} {what}' if n > 1 else f'one {what}'}</div>"
            f'<div class="gaia-meta">{thr:.0%} confident or more. You can change any of them later.</div>'
            "</div></div>",
            unsafe_allow_html=True,
            width="content",
        )
        act = st.container(horizontal=True, width="content", vertical_alignment="center")
        if left:
            act.button("Hide them" if show else "Look at them first", key=f"{key}_look", on_click=look)
        if act.button(
            (f"Approve all {n:,}" if n > 1 else "Approve it") + (" in focus" if in_focus is not None else ""),
            key=f"{key}_bulk",
            type="primary",
        ):
            ok, skipped = [], 0
            for t in types:
                _recheck_due(t)
                res = _bulk_with_progress(m, t, asset_like, in_focus)
                if res:
                    ok += [(t, str(i)) for i in res.approved]
                    skipped += len(res.skipped)
            if ok or skipped:
                version = {(str(r["item_type"]), str(r["item_id"])): int(r["version"]) for r in rows}
                word = (
                    (PLURAL[types[0]] if len(ok) != 1 else SINGULAR[types[0]])
                    if len(types) == 1
                    else "drafts"
                )
                text = f"{len(ok):,} {word} approved." + (f" {skipped} skipped." if skipped else "")
                _remember(key, text, [(t, i, version[t, i]) for t, i in ok if (t, i) in version])
                st.session_state.pop(f"{key}_showsure", None)
                _run().clear()
                st.rerun()
    if show:
        return rows, False
    ids = {(r["item_type"], r["item_id"]) for r in sure}
    return [r for r in rows if (r["item_type"], r["item_id"]) not in ids], True


def _review_list(
    m: AppModel,
    item_types: list[str],
    key: str,
    *,
    asset_like: str | None = None,
    mine: bool = False,
    role: str | None = None,
    min_confidence: float | None = None,
    page_size: int = 6,
    only: set[str] | None = None,
) -> None:
    """Waiting items as cards, each with Approve, Reject and Details; plus approve-all for confident ones.
    ``only``: the tables a goal handed this screen (spec 7.3)."""
    from gaia.ui.model import INLINE_APPROVE

    rows, in_focus = _waiting_rows(
        m,
        item_types,
        key,
        asset_like=asset_like,
        mine=mine,
        role=role,
        min_confidence=min_confidence,
        only=only,
    )
    if not rows:
        _undo_strip(m, key)
        _nothing_waiting(in_focus)
        return
    thr = m.g.cfg.review.bulk_approve_min_confidence
    rows, closer = _sure_banner(m, rows, key, asset_like, in_focus)
    _undo_strip(m, key)
    if closer:
        st.markdown(
            f'<div class="gaia-section">{len(rows):,} need{"s" if len(rows) == 1 else ""} a closer look</div>',
            unsafe_allow_html=True,
        )
    pages = max(1, -(-len(rows) // page_size))
    page = min(int(st.session_state.get(f"{key}_page", 0)), pages - 1)
    start = page * page_size
    for r in rows[start : start + page_size]:
        t, iid = r["item_type"], r["item_id"]
        with st.container(border=True, key=f"rc_{key}_{iid}"):
            c = st.columns([3, 1.4], vertical_alignment="center")
            c[0].markdown(_card(r, thr), unsafe_allow_html=True)
            act = c[1].container(
                horizontal=True, gap="small", horizontal_alignment="right", key=f"rcact_{key}_{iid}"
            )
            if t in INLINE_APPROVE:
                if t == "map_join" and r.get("fan_out"):  # can't be approved: Gaia tries first (D-160)
                    if m.can_run_jobs() and (
                        act.button("Fix it for me", key=f"{key}_fix_{iid}", type="primary")
                        and _guard(m.fix_join, iid)
                    ):
                        _done("Fixed. Check the join, then approve it.")
                elif act.button("Approve", key=f"{key}_ok_{iid}", type="primary") and _guard(
                    m.approve, t, iid
                ):
                    _recheck_due(t)
                    _remember(key, "Approved.", [(t, str(iid), int(r["version"]))])
                    st.rerun()
                with act.popover("Reject"):
                    reason = st.text_input("Why is it wrong?", key=f"{key}_why_{iid}")
                    if st.button("Reject", key=f"{key}_no_{iid}") and _guard(m.reject, t, iid, reason):
                        _remember_rejected(key, r)
                        st.rerun()
                if act.button("Details", key=f"{key}_open_{iid}", type="tertiary"):
                    _open_item(t, iid)
            elif act.button("Review", key=f"{key}_open_{iid}", icon=":material/open_in_new:"):
                _open_item(t, iid)
    if pages > 1:
        a, b, c2 = st.columns([1, 2, 1], vertical_alignment="center")
        if a.button("← Previous", key=f"{key}_prev", disabled=page == 0):
            st.session_state[f"{key}_page"] = page - 1
            st.rerun()
        b.markdown(
            f"<div style='text-align:center' class='gaia-meta'>{start + 1}–{min(start + page_size, len(rows))} of {len(rows)}</div>",
            unsafe_allow_html=True,
        )
        if c2.button("Next →", key=f"{key}_next", disabled=page >= pages - 1):
            st.session_state[f"{key}_page"] = page + 1
            st.rerun()


GOAL_STEPS = {  # the Home plan's step names -> each wizard's step keys
    "core": {"find": "find", "publish": "publish"},
    "quality": {"draft": "draft", "run": "run"},
    "mapping": {"propose": "propose", "review": "review", "code": "code"},
    "pipelines": {"draft": "build", "review": "review", "test": "dev", "release": "release"},
    "semantics": {"find": "find", "certify": "choose", "publish": "publish"},
    "governance": {"find": "find", "review": "review"},
}


def _from_goal(screen: str, module: str | None = None) -> dict[str, Any]:
    """What the Home plan handed this screen (spec 7.3). Opens the wizard step; the screen validates the rest."""
    from gaia.ui import handoff

    ss = st.session_state
    kw = handoff.take(screen)
    if kw is not None:
        sid = GOAL_STEPS.get(module or "", {}).get(str(kw.get("step") or ""))
        keys = [s.key for s in _model().steps(module)] if module and sid else []
        if sid in keys:
            ss[f"wizard_{module}"] = keys.index(sid)
        known = set(_model().assets())
        kw["assets"] = [a for a in kw.get("assets") or [] if a in known]
        ss[f"_goal_ctx_{screen}"] = kw
    ctx: dict[str, Any] = ss.get(f"_goal_ctx_{screen}") or {}
    tables = ctx.get("assets") or []
    if ctx:
        c = st.columns([6, 1], vertical_alignment="center")
        c[0].caption(
            f"From your goal: {len(tables)} table{'s' if len(tables) != 1 else ''} · "
            + ", ".join(_short(a) for a in tables[:6])
            + (" …" if len(tables) > 6 else "")
            if tables
            else "Opened from your goal's plan."
        )
        if c[1].button("Clear", key=f"goal_clear_{screen}", type="tertiary"):
            ss.pop(f"_goal_ctx_{screen}", None)
            st.rerun()
    return {**ctx, "_fresh": kw is not None}  # _fresh: set one-off widget values only now


def _goal_tables_job(m: AppModel, ctx: dict[str, Any], job: str, label: str) -> None:
    """Run a per-table job for just the goal's tables."""
    tables = ctx.get("assets") or []
    if not tables or not m.can_run_jobs():
        return
    if (
        st.button(
            f"{label} for these {len(tables)} table{'s' if len(tables) != 1 else ''}",
            key=f"goal_job_{job}",
            icon=":material/filter_center_focus:",
        )
        and _guard(m.run_for_tables, job, tables) is not None
    ):
        st.caption("Started. It takes a few minutes; Refresh shows the result.")


def _wizard(
    module: str,
    steps: list[Any],
    panels: dict[str, Any],
    *,
    right: Any = None,
    open_: frozenset[str] = frozenset(),
) -> None:
    """The steps in one slim bar, each a button, and the open one below it. ``right``: where "Next" goes, the
    end of the page's title. ``open_``: steps that draw their own panels; the others get one (D-176)."""
    with contextlib.suppress(Exception):  # never breaks a module page
        _start_due(_model())
    key = f"wizard_{module}"
    first_open = next((i for i, s in enumerate(steps) if not s.done), len(steps) - 1)
    idx = min(int(st.session_state.get(key, first_open)), len(steps) - 1)

    def go(to: int) -> None:
        st.session_state[key] = to

    # each step but the open one carries a real button, stretched over it by theme.css; Next never blocks,
    # so every step can be opened (D-159)
    with st.container(key=f"wizbar_{module}"):
        for i, (col, s) in enumerate(zip(st.columns(len(steps), gap=None), steps, strict=True)):
            cls = "current" if i == idx else "done" if s.done else "todo"
            mark = "&#10003;" if s.done and i != idx else str(i + 1)
            aria = ' aria-current="step"' if i == idx else ""
            with col.container(key=f"wizgo_{module}_{s.key}"):
                st.markdown(
                    f'<div class="gaia-ws {cls}"{aria}><div class="gaia-wn">{mark}</div><div>'
                    f'<div class="gaia-wt" title="{html.escape(s.title)}">{html.escape(s.title)}</div>'
                    f'<div class="gaia-wd" title="{html.escape(s.status)}">{html.escape(s.status)}</div></div></div>',
                    unsafe_allow_html=True,
                )
                if i != idx:
                    st.button(
                        f"Go to step {i + 1}: {s.title}", key=f"{key}_go_{s.key}", on_click=go, args=(i,)
                    )
    step = steps[idx]
    if right is not None and idx < len(steps) - 1:
        right.button(f"Next: {steps[idx + 1].title}", key=f"{key}_fwd", on_click=go, args=(idx + 1,))
    if step.key in open_:
        panels[step.key]()
        return
    with st.container(border=True, key=f"wizstep_{module}"):
        st.markdown(f'<div class="gaia-steptitle">{html.escape(step.title)}</div>', unsafe_allow_html=True)
        panels[step.key]()


def _more() -> Any:
    """The one place on a step for everything that isn't its main action (D-175)."""
    return st.expander("More options", icon=":material/more_horiz:")


def _why(text: str) -> None:
    st.markdown(f'<div class="gaia-why">{text}</div>', unsafe_allow_html=True)


def _last_run_line(m: AppModel, job: str) -> None:
    r = m.last_run(job)
    if not r:
        st.caption("Not run yet.")
        return
    label, cls = {
        "succeeded": ("Finished", "hi"),
        "failed": ("Failed", "lo"),
        "running": ("Running", "mid"),
        "cancelled": ("Cancelled", ""),
    }.get(str(r["status"]), (str(r["status"]).title(), ""))
    st.markdown(
        f'<div class="gaia-meta">Last run <span class="gaia-chip {cls}">{label}</span>'
        f" started {html.escape(_when(r['started_at']))}</div>",
        unsafe_allow_html=True,
    )
    if r["status"] == "failed" and r.get("error"):
        with st.expander("What went wrong"):
            st.code(_err(str(r["error"]))[-1500:])


def _job_step(m: AppModel, job: str, label: str, note: str = "", *, allowed: bool = False) -> None:
    """A step whose action is a job: the button, then what to expect. ``allowed``: a role other than engineer
    or admin may start this one."""
    _last_run_line(m, job)
    if not (allowed or m.can_run_jobs()):
        st.info("An engineer or admin starts this. It also runs on its own schedule.")
        return
    row = st.container(horizontal=True, gap="small", vertical_alignment="center")
    if row.button(label, key=f"wiz_{job}", type="primary", icon=":material/play_arrow:"):
        _start(m, job, label)
    if row.button("Refresh", key=f"wiz_refresh_{job}", icon=":material/refresh:", type="tertiary"):
        st.rerun()
    st.caption(note or "Jobs run in the background and take a few minutes. Press Refresh to see the result.")


# Column meanings (Core) -------------------------------------------------------------------------------
def column_meanings() -> None:
    from gaia.ui.workbench import meanings_review

    m = _model()
    head = _header("Meanings", "Give every column a plain business meaning, approved by people.")
    goal = _from_goal("Column meanings", "core")

    def scope() -> None:
        _why("Gaia only looks at the tables you choose. Save, and Gaia finds and describes them.")
        if m.is_admin():
            _scope_tab(m, m.settings())
            return
        st.markdown("**Included:** " + ", ".join(f"`{p}`" for p in m.g.cfg.scope.include))
        st.caption("An admin changes this here or in Settings.")
        names = m.assets()
        if names:
            st.caption(
                f"{len(names)} tables found so far: "
                + ", ".join(_short(a) for a in names[:12])
                + (" …" if len(names) > 12 else "")
            )

    def find() -> None:
        _why(
            "Gaia reads the tables and how they're used, then drafts a meaning for every column and the keys that "
            "identify rows and link tables. "
            "Nothing changes in your catalog yet."
        )
        _job_step(m, "gaia-core-discover", "Find and describe tables")
        _goal_tables_job(m, goal, "gaia-core-infer-meanings", "Describe")

    def review() -> None:
        meanings_review(m, "wiz_core", only=set(goal.get("assets") or []) or None)

    def publish() -> None:
        _why(
            "Approved meanings become comments in Unity Catalog, where everyone sees them, and approved keys are "
            "declared on the tables. Gaia publishes on its own within minutes of an approval."
        )
        c = m.item_counts("column_meaning")
        a, b = st.columns(2)
        a.metric("Ready to publish", c["approved"])
        b.metric("Published", c["published"])
        _job_step(m, "gaia-core-publish", "Publish now")

    def sync() -> None:
        _why(
            "If someone edits a comment outside Gaia, the table's owner decides: keep the new text or restore the "
            "approved one. Gaia checks every day."
        )
        _job_step(m, "gaia-core-drift", "Check for outside changes now")

    _wizard(
        "core",
        m.steps("core"),
        {"scope": scope, "find": find, "review": review, "publish": publish, "sync": sync},
        right=head,
        open_=frozenset({"review"}),
    )


# Data quality ---------------------------------------------------------------------------------------------
def quality() -> None:
    m = _model()
    _header("Data quality", "Agree on how good data looks, then check it every day.")
    goal = _from_goal("Quality", "quality")

    def draft() -> None:
        _why("Gaia drafts checks for each table and test-runs every one on today's data.")
        _job_step(m, "gaia-dq-draft", "Draft quality rules")
        _goal_tables_job(m, goal, "gaia-dq-draft", "Draft rules")
        with _more():
            _one_table(m, "gaia-dq-draft", "Draft rules for one table", "dq_draft1", force=False)
            _write_rule(m)

    def review() -> None:
        _why("Approve the rules that describe how your data should be. Only approved rules run.")
        _review_list(m, ["dq_rule"], "wiz_dq")
        with _more():
            _rule_files(m)

    def run() -> None:
        _why("Approved rules run every day without AI. Run them now to see today's results.")
        c = m.item_counts("dq_rule")
        st.metric("Approved rules", c["approved"] + c["published"])
        _job_step(m, "gaia-dq-run", "Run approved rules")
        _goal_tables_job(m, goal, "gaia-dq-run", "Check")
        with _more():
            _one_table(m, "gaia-dq-run", "Check one table now", "dq_run1", force=False)

    def fix() -> None:
        _why(
            "What failed in the latest run, and incidents Gaia opened for sudden changes. Acknowledge, then resolve."
        )
        _quality_results(m)

    _wizard("quality", m.steps("quality"), {"draft": draft, "review": review, "run": run, "fix": fix})


def _quality_results(m: AppModel) -> None:
    q = m.quality()
    if q["trend"]:
        st.markdown("**Quality score trend**")
        _trend(q["trend"])
    st.markdown("**Latest rule results**")
    rules = [r for r in q["results"] if not str(r.get("rule_id") or "").startswith("stat:")]
    df = _df(rules, ["asset_id", "rule_id", "passed", "rows_checked", "rows_failed", "fail_rate"])
    if not df.empty:
        df["passed"] = df["passed"].map(
            lambda v: "✅ Passed" if v in (1, True) else "❌ Failed" if v in (0, False) else ""
        )
        df["asset_id"] = df["asset_id"].map(_short)
        df["rule_id"] = df["rule_id"].map(lambda r: str(r).split(":", 1)[-1].replace("_", " "))
    _table(
        df,
        empty="No approved rules have run yet.",
        column_config={"fail_rate": st.column_config.NumberColumn("Fail rate", format="percent")},
    )
    st.markdown("**Incidents**")
    if not q["incidents"]:
        st.caption("No incidents.")
    for inc in q["incidents"]:
        label = INCIDENT_STATUS.get(str(inc["status"]), str(inc["status"]).capitalize())
        what = inc.get("summary") or str(inc["kind"]).replace("_", " ")
        with st.expander(f"{label} · {_short(inc['asset_id'])}: {what}"):
            st.write(f"Likely cause: {inc.get('likely_cause') or '-'}")
            st.write(f"Suggested action: {inc.get('suggested_action') or '-'}")
            st.caption(
                f"Handled by {inc.get('assignee') or 'nobody yet'} · opened {_when(inc.get('opened_at'))}"
            )
            nxt = INCIDENT_NEXT.get(str(inc["status"]), [])
            row = button_row(f"inc_{inc['incident_id']}")
            for status in nxt:
                if _incident_action(m, row, inc, status, f"{inc['incident_id']}_{status}"):
                    st.rerun()
            with row.popover("Assign"):
                who = st.text_input("Databricks user or group", key=f"inc_who_{inc['incident_id']}")
                if (
                    st.button("Assign", key=f"inc_as_{inc['incident_id']}", disabled=not who.strip())
                    and _guard(m.assign_incident, inc["incident_id"], who) is not None
                ):
                    st.rerun()


def _incident_action(m: AppModel, row: Any, inc: dict[str, Any], status: str, key: str) -> bool:
    """One incident status button; resolving or dismissing asks why first (D-136)."""
    if status not in ("resolved", "dismissed"):
        return bool(
            row.button(INCIDENT_ACTION[status], key=key)
            and _guard(m.set_incident, inc["incident_id"], status) is not None
        )
    with row.popover(INCIDENT_ACTION[status]):
        why = st.text_input("Why?", key=f"{key}_why", placeholder="What fixed it, or why it isn't a problem")
        return bool(
            st.button(INCIDENT_ACTION[status], key=key, disabled=not why.strip())
            and _guard(m.set_incident, inc["incident_id"], status, why) is not None
        )


INCIDENT_STATUS = {
    "open": "Open",
    "acknowledged": "Being looked at",
    "resolved": "Resolved",
    "dismissed": "Dismissed",
}
INCIDENT_NEXT = {
    "open": ["acknowledged", "resolved", "dismissed"],
    "acknowledged": ["resolved", "dismissed"],
    "resolved": ["open"],
    "dismissed": ["open"],
}
INCIDENT_ACTION = {
    "acknowledged": "Acknowledge",
    "resolved": "Resolve",
    "dismissed": "Dismiss",
    "open": "Reopen",
}

RULE_PARAMS: dict[str, dict[str, Any]] = {
    "not_null": {},
    "unique": {},
    "unique_combination": {"columns": []},
    "accepted_values": {"values": []},
    "range": {"min": None, "max": None},
    "pattern": {"regex": ""},
    "max_length": {"max": 50},
    "not_future": {},
    "column_comparison": {"left": "", "op": ">=", "right": ""},
    "referential": {"ref_asset": "", "ref_column": ""},
    "freshness": {"timestamp_column": "", "max_age_hours": 24},
    "row_count_change": {"max_change_pct": 50},
    "custom_sql": {"row_condition": ""},
}
TABLE_RULES = {"unique_combination", "freshness", "row_count_change", "custom_sql"}


def _one_table(m: AppModel, job: str, label: str, key: str, *, force: bool) -> None:
    """Run a job for one table instead of all of them."""
    if not m.can_run_jobs() or not m.assets():
        return
    with st.expander(label):
        row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
        asset = row.selectbox("Table", m.assets(), format_func=_short, key=f"{key}_t", width=420)
        go = row.button("Start", key=f"{key}_go", type="primary")
        again = st.checkbox("Redo decisions already made for this table", key=f"{key}_f") if force else False
        if go and _guard(m.run_for_table, job, asset, force=again) is not None:
            st.caption("Started. It takes a few minutes; Refresh shows the result.")


def _write_rule(m: AppModel) -> None:
    if not m.assets():
        return
    with st.expander("Write a rule yourself"):
        st.caption("Gaia test-runs it on today's data, then it goes to review like any drafted rule.")
        c = st.columns(3)
        asset = c[0].selectbox("Table", m.assets(), format_func=_short, key="wr_t")
        rtype = c[1].selectbox(
            "Kind of rule",
            list(RULE_PARAMS),
            format_func=lambda v: v.replace("_", " ").capitalize(),
            key="wr_k",
        )
        sev = c[2].selectbox("Severity", FIELD_CHOICES["severity"], format_func=str.capitalize, key="wr_s")
        cols = m.table_columns(asset) if rtype not in TABLE_RULES else []
        column = st.selectbox("Column", cols, key="wr_c") if cols else ""
        params = st.text_area(
            "Rule settings (JSON)",
            json.dumps(RULE_PARAMS[rtype]),
            key=f"wr_p_{rtype}",
            height=80,
            help="What the rule checks, like the allowed values or the range.",
        )
        desc = st.text_input("What it checks, in words", key="wr_d")
        try:
            parsed = json.loads(params or "{}")
        except ValueError:
            st.error("Rule settings aren't valid JSON.")
            parsed = None
        if st.button("Test and propose", type="primary", disabled=parsed is None, key="wr_go"):
            out = _guard(m.write_rule, asset, rtype, column or "", parsed or {}, sev, desc)
            if out:
                if out["errors"]:
                    st.error("; ".join(out["errors"]))
                else:
                    st.success("Proposed. It's in the review list above.")


def _rule_files(m: AppModel) -> None:
    with st.expander("Rule files: export, import, DQX"):
        tables = m.rule_tables()
        if tables:
            c = st.columns([3, 2], vertical_alignment="bottom")
            asset = c[0].selectbox("Table", tables, format_func=_short, key="rf_t")
            proposed = c[1].checkbox("Include rules still in review", key="rf_p")
            d = st.container(horizontal=True, gap="small")
            name = asset.split(".")[-1]
            reason = (
                None
                if m.can_download_values([asset])
                else "Rule files can hold values from the table: they need the data_viewer, engineer, owner or admin role."
            )
            _download(
                d,
                "Download rules (YAML)",
                lambda: m.download_rules(asset, proposed),
                f"{name}.rules.yaml",
                "text/yaml",
                key=f"rf_dl_{asset}_{proposed}",
                disabled_reason=reason,
            )
            _download(
                d,
                "Download as DQX checks",
                lambda: m.download_dqx(asset),
                f"{name}.dqx.yaml",
                "text/yaml",
                key=f"rf_dqx_{asset}",
                disabled_reason=reason,
                help="Databricks Labs DQX format, approved rules only.",
            )
        else:
            st.caption("No rules yet.")
        up = st.file_uploader("Import rules (YAML)", type=["yaml", "yml"], key="rf_up")
        if up is not None and st.button("Import and test", key="rf_go", type="primary"):
            out = _guard(m.import_rules, up.getvalue().decode("utf-8"))
            if out:
                st.success(f"{out['proposed']} rules proposed for review.")
                if out["errors"]:
                    st.error("Skipped: " + "; ".join(out["errors"]))


# Mapping ----------------------------------------------------------------------------------------------------
def mapping_workbench() -> None:
    m = _model()
    _header("Mapping", "Describe the table you need; Gaia works out how to fill it from your sources.")
    every = m.mapping_projects()
    projects = [p for p in every if p.get("status") != "archived"]
    names_by_id = {p["project_id"]: p["name"] for p in projects}
    ss = st.session_state
    goal = _from_goal("Mapping workbench", "mapping")
    if goal["_fresh"]:
        if goal.get("project") in names_by_id:
            ss["map_project"] = goal["project"]
        elif goal.get("new_project") and m.can_create_mapping_project():
            _clear_project_form()
            known = set(m.assets())
            ss["np_sources"] = [a for a in goal.get("sources") or [] if a in known]
            ss["np_name"] = str(goal.get("name") or "")[:80]
            ss["np_goal"] = str(goal.get("goal") or "")
            ss["np_open"] = True
            ss["wizard_mapping"] = 0
    pid: str | None = None
    if projects:
        names = {p["project_id"]: p["name"] for p in projects}
        if ss.get("map_project") not in names:
            ss["map_project"] = projects[0]["project_id"]
        pid = st.selectbox(
            "Project", list(names), format_func=lambda i: names[i], key="map_project", width=420
        )
    if ss.pop("np_not_deployed", False):
        st.warning(
            "Project saved, but Gaia couldn't start proposing: the Mapping jobs aren't deployed, or the app "
            "isn't allowed to run them. Deploy the Mapping bundle with app_principal set, then press "
            "Propose for this project.",
            icon=":material/warning:",
        )

    def project() -> None:
        _why(
            "Name the target table, say what one row means, list its columns, and pick the source tables. "
            "Gaia uses this to propose where each column comes from. Nothing is created in your schemas yet."
        )
        if not m.can_create_mapping_project():
            st.info("Engineers and admins create mapping projects." if not projects else "")
            if projects:
                st.markdown("**Projects:** " + ", ".join(p["name"] for p in projects))
            return
        if not projects:
            _new_mapping_project(m)
            return
        st.markdown("**Projects:** " + ", ".join(p["name"] for p in projects))
        if not ss.get("np_open"):
            row = st.container(horizontal=True, gap="small", horizontal_alignment="distribute")
            left = row.container(horizontal=True, gap="small")
            if left.button("New mapping project", icon=":material/add:"):
                _clear_project_form()
                ss["np_open"] = True
                st.rerun()
            if pid and left.button("Edit this project", icon=":material/edit:"):
                _load_project_form(m, pid)
                ss["np_open"] = True
                st.rerun()
            if pid:
                with row.popover("Archive this project", icon=":material/archive:"):
                    st.caption(
                        "Its waiting proposals are rejected (you can reopen them) and jobs skip it. "
                        "Tables Gaia already created stay as they are."
                    )
                    if (
                        st.button("Archive", key="np_archive", type="primary")
                        and _guard(m.set_project_archived, pid, True) is not None
                    ):
                        _run().clear()
                        st.rerun()
            _archived_projects(m)
            return
        with st.container(border=True):
            if ss.get("np_editing"):
                st.info(f"Editing **{ss['np_editing']}**. Saving updates the project and proposes again.")
            _new_mapping_project(m)
            if st.button("Cancel", key="np_cancel"):
                ss["np_open"] = False
                _clear_project_form()
                st.rerun()

    def propose() -> None:
        _why(
            "Gaia proposes a source and transform for every target column, and how to join the source tables."
        )
        if pid:
            _impact(m, pid)
            _propose_progress(m, pid)
        else:
            st.info("Create a project first.")

    def review() -> None:
        _why(
            "Approve where each column comes from and how the tables join. Open <b>Details</b> to change one."
        )
        _review_list(
            m,
            [
                "mapping",
                "map_join",
                "map_branch",
                "map_filter",
                "map_aggregation",
                "map_precedence",
                "ref_table",
            ],
            "wiz_map",
        )
        with _more():
            if pid and m.can_run_jobs():
                with st.popover("Add a row filter", icon=":material/filter_alt:"):
                    srcs = json.loads(m.project(pid).get("sources_json") or "[]")
                    a = st.selectbox("Source table", srcs, format_func=_short, key="rf_asset")
                    dsc = st.text_input(
                        "Which rows should be left out?",
                        placeholder="Leave out test customers",
                        key="rf_desc",
                    )
                    if not st.toggle("Write the SQL myself", key="rf_own"):
                        st.caption(
                            "Gaia writes the condition, measures it, and adds it to this list to approve."
                        )
                        if st.button("Write the filter", type="primary", key="rf_ai") and _guard(
                            m.draft_row_filter, pid, a, dsc
                        ):
                            _done("Filter added. Check it in the list, then approve it.")
                    else:
                        f = st.text_input(
                            "Rows to keep (Spark SQL condition)",
                            placeholder="COALESCE(IS_TEST, 'N') <> 'Y'   or   RULE('active-member')",
                            key="rf_sql",
                        )
                        if st.button(
                            "Measure and propose", type="primary", key="rf_go", disabled=not f
                        ) and _guard(m.add_row_filter, pid, a, f, dsc):
                            _done("Filter added. Check it in the list, then approve it.")
            if projects:
                with st.expander("See the whole target table"):
                    names = {p["name"]: p["project_id"] for p in projects}
                    w = m.mapping_workbench(
                        names[st.selectbox("Project", list(names), key="wiz_map_proj", width=420)]
                    )
                    by_col = {(r["target_entity"], r["target_column"]): r for r in w["mappings"]}
                    rows = []
                    for t in w["targets"]:
                        mp = by_col.get((t["target_entity"], t["target_column"]), {})
                        rows.append(
                            {
                                **{k: t[k] for k in ("target_entity", "target_column", "required")},
                                "transform": mp.get("transform_expr") or mp.get("transform_type"),
                                "status": mp.get("status"),
                                "confidence": mp.get("confidence"),
                            }
                        )
                    _table(_df(rows), hide_index=True)

    def code() -> None:
        _why(
            "Once mappings and joins are approved, Gaia writes the transform code and checks it: row counts, "
            "required columns, types and unique keys. If a check fails, Gaia tries to fix the mapping behind it and "
            "sends you the changed mapping to approve."
        )
        fixes = [r for p in projects for r in m.code_fixes(p["project_id"])]
        if fixes:
            st.info(
                "Gaia changed "
                + ", ".join(f"**{r['target_entity']}.{r['target_column']}**" for r in fixes)
                + " so the code passes its checks. Approve the change below; the code is then written again.",
                icon=":material/auto_fix_high:",
            )
            _review_list(m, ["mapping"], "wiz_codefix")
        _job_step(m, "gaia-map-codegen", "Generate code")
        if pid and m.can_run_jobs():
            with _more():
                if st.button(f"Generate code for {names_by_id.get(pid, 'this project')} only"):
                    _guard(m.generate_code, pid)

    def build() -> None:
        _why(
            "Read the generated code and approve it. Only then does Gaia create the table. Code is approved one table "
            "at a time, never in bulk."
        )
        _review_list(m, ["map_artifact"], "wiz_build")
        for p in projects:
            for art in m.mapping_workbench(p["project_id"])["artifacts"]:
                with st.expander(
                    f"{art['target_entity']} → {art['target_object']} · {ITEM_STATUS.get(str(art['status']), art['status'])}"
                ):
                    rep = json.loads(art.get("validation_report_json") or "{}")
                    if ask := (rep.get("repair") or {}).get("question"):
                        st.info(
                            f"Gaia couldn't fix the failed check on its own. {ask}", icon=":material/help:"
                        )
                    _reconciliation(rep)
                    st.code(art.get("code") or "", language="python")
        if pid:
            _mapping_document(m, pid, names_by_id.get(pid, "mapping"))

    _wizard(
        "mapping",
        m.steps("mapping"),
        {"project": project, "propose": propose, "review": review, "code": code, "build": build},
    )


# KPIs -------------------------------------------------------------------------------------------------------
def kpi_library() -> None:
    m = _model()
    _header("KPIs", "One agreed definition for every KPI.")
    _from_goal("KPI library", "semantics")
    lib = m.kpi_library()

    def find() -> None:
        _why(
            "Gaia finds KPIs in query history, dashboards and reports, and groups the different ways people "
            "calculate the same one, like revenue by order date versus invoice date."
        )
        _job_step(m, "gaia-kpi-discover", "Find KPIs")

    def choose() -> None:
        _why(
            "For each KPI, compare the versions side by side and certify the official one. Pick several to keep "
            "them as separate, clearly named KPIs."
        )
        if not lib["candidates"]:
            st.success("Nothing is waiting for you here.", icon=":material/task_alt:")
        for cand in lib["candidates"]:
            _certify(m, cand)
        if lib["turned_down"]:
            with st.expander(f"Turned down ({len(lib['turned_down'])})"):
                for cand in lib["turned_down"]:
                    c = st.columns([4, 1], vertical_alignment="center")
                    c[0].markdown(
                        f"**{html.escape(str(cand['kpi_name']))}** · {html.escape(str(cand.get('review_note') or ''))}"
                    )
                    if (
                        c[1].button("Reopen", key=f"kcreo_{cand['candidate_id']}")
                        and _guard(m.reopen_item, "kpi_candidate", str(cand["candidate_id"]), "reopened")
                        is not None
                    ):
                        _run().clear()
                        st.rerun()

    def library() -> None:
        _why("Certified KPIs, published to the catalog as metric views so every tool uses the same numbers.")
        _review_list(m, ["kpi"], "wiz_kpi")
        _new_kpi(m)
        live = [k for k in lib["kpis"] if k["status"] in ("approved", "published", "drifted")]
        if not live:
            st.caption("No certified KPIs yet.")
        for k in live:
            _library_kpi(m, k, lib["publishing"]["views"].get(str(k["source_asset"]), ""))
        gone = [k for k in lib["kpis"] if k["status"] in ("retired", "rejected")]
        if gone:
            with st.expander(f"Retired or removed ({len(gone)})"):
                for k in gone:
                    c = st.columns([4, 1], vertical_alignment="center")
                    c[0].markdown(f"**{k['name']}** · {k.get('review_note') or ''}")
                    if (
                        c[1].button("Reopen", key=f"kreo_{k['kpi_id']}")
                        and _guard(m.reopen_item, "kpi", str(k["kpi_id"]), "reopened from the KPI library")
                        is not None
                    ):
                        _run().clear()
                        st.rerun()

    def publish() -> None:
        pub = lib["publishing"]
        _why(
            "A certified KPI becomes a measure in a metric view in the catalog, so Databricks SQL, dashboards "
            "and Genie all use the same calculation."
            + (
                " Gaia publishes on its own a few minutes after you certify."
                if pub["mode"] == "auto_on_approve"
                else " Publishing is manual here: press Publish now when you're ready."
            )
        )
        if pub["blocked"]:
            st.error(pub["blocked"], icon=":material/block:")
        a, b, c = st.columns(3)
        a.metric("Waiting to publish", len(pub["waiting"]))
        b.metric("Published", len(pub["published"]))
        c.metric("Couldn't publish", len(pub["failed"]))

        def rows(ks: list[dict[str, Any]], extra: str | None = None) -> pd.DataFrame:
            return pd.DataFrame(
                [
                    {
                        "Name": k["name"],
                        "Metric view": pub["views"].get(str(k["source_asset"]), ""),
                        "Certified (UTC)": _when(k.get("certified_at"), suffix=False),
                        **(
                            {
                                extra: k.get("publish_error")
                                if extra == "Why"
                                else _when(k.get("published_at"))
                            }
                            if extra
                            else {}
                        ),
                    }
                    for k in ks
                ]
            )

        if pub["failed"]:
            st.markdown("**Couldn't publish**")
            for k in pub["failed"]:
                _failed_kpi(m, k, pub["views"].get(str(k["source_asset"]), ""))
        if pub["waiting"]:
            st.markdown("**Waiting to publish**")
            _table(rows(pub["waiting"]), hide_index=True)
        if not pub["blocked"]:
            _job_step(
                m,
                PUBLISH_JOB,
                "Publish now",
                "Publishes everything approved: KPIs, column meanings and built tables. It takes a few minutes; "
                "press Refresh to see the result.",
            )
        if pub["published"]:
            st.markdown("**Published**")
            _table(rows(pub["published"], "Published"), hide_index=True)

    _wizard(
        "semantics",
        m.steps("semantics"),
        {"find": find, "choose": choose, "library": library, "publish": publish},
    )


# Governance ---------------------------------------------------------------------------------------------
CONTROL_KIND = {
    "mask": "Column mask",
    "row_filter": "Row filter",
    "grant": "Group access",
    "owner": "Table owner",
    "policy_tag": "Policy tag",
}
STRATEGY_LABEL = {
    "redact": "Hide it",
    "last4": "Show the last 4 characters",
    "email_domain": "Show only the part after the @",
    "hash": "Replace it with a code (same value, same code)",
    "year": "Keep only the year",
    "null": "Leave it empty",
}
PRIVILEGE_LABEL = {"SELECT": "Read the table", "MODIFY": "Change the table's data"}


def _control_page(m: Any, item_id: str, row: dict[str, Any], d: dict[str, Any]) -> None:
    """One access change (D-171): what changes for people, the exact statements, then the decision."""
    c = d["control"]
    st.markdown(f"**What changes:** {row.get('summary')}")
    st.markdown(f"**Why:** {row.get('rationale') or '-'}")
    if d["evidence"]:
        st.markdown("**Evidence**")
        for ev in d["evidence"]:
            st.markdown(f"- {ev}")
    impact = c["impact"]
    if impact.get("days") is not None:
        readers, days = impact.get("readers"), impact["days"]
        if readers is None:
            st.caption("Gaia couldn't read who uses this table.")
        elif not readers:
            st.caption(f"Nobody queried this table in the last {days} days.")
        else:
            more = int(impact.get("readers_total") or 0) - len(readers)
            st.markdown(
                f"**Who read it in the last {days} days:** {', '.join(readers)}"
                + (f" and {more} more" if more > 0 else "")
            )
    if impact.get("warnings"):
        st.warning("\n".join(f"- {w}" for w in impact["warnings"]))
    if c["statements"]:
        st.markdown("**What Gaia runs**")
        st.code(";\n\n".join(c["statements"]) + ";", language="sql", wrap_lines=True)
    waiting = row["status"] in WAITING
    if c["unchecked"]:
        if row.get("publish_error"):
            st.error(f"Gaia couldn't check this against the table: {_err(str(row['publish_error']))}")
        else:
            st.info("Gaia is checking this against the table. It can be approved in a few minutes.")
    elif row.get("publish_error"):
        st.error(_err(str(row["publish_error"])))
    if m.can_audit():
        _pack_button(m, "gov_control", item_id)
    if m.read_only():
        _read_only_item(row, d)
        return
    st.divider()
    if waiting:
        _decide_control(m, item_id, row, c)
    else:
        _decided_control(m, item_id, row, c)
    with st.expander("History"):
        _table(
            _df(
                d["history"],
                ["version", "status", "proposed_by", "proposed_at", "reviewer", "reviewed_at", "review_note"],
            ),
            hide_index=True,
        )


def _decide_control(m: Any, item_id: str, row: dict[str, Any], c: dict[str, Any]) -> None:
    mine = c["proposer"] == m.actor.name
    if not c["can_approve"]:
        who = ", ".join(c["approvers"]) or "nobody yet (an admin adds them in Settings → People → Roles)"
        st.info(
            f"You proposed this, so someone else has to approve it. Who can: {who}."
            if mine
            else f"Only people with the security role decide this: {who}."
        )
        if mine:
            why = st.text_input("Why withdraw it", key="reason")
            if st.button("Withdraw", disabled=not why.strip()) and _guard(
                m.reject, "gov_control", item_id, why
            ):
                _run().clear()
                st.rerun()
        return
    note = st.text_input("Note (optional)", key=f"gv_note_{item_id}")
    a, _ = button_row(f"decide_{item_id}", right=True)
    if (
        a.button("Approve and apply", type="primary", disabled=c["unchecked"])
        and _guard(m.approve, "gov_control", item_id, note=note or None) is not None
    ):
        _run().clear()
        st.rerun()
    with a.popover("Reject"):
        reason = st.text_input("Reason (required)", key="reason")
        if st.button("Reject it", disabled=not reason.strip()) and _guard(
            m.reject, "gov_control", item_id, reason
        ):
            _run().clear()
            st.rerun()
    st.caption("Gaia reads the table again first. If it changed since, this comes back to you instead.")


def _decided_control(m: Any, item_id: str, row: dict[str, Any], c: dict[str, Any]) -> None:
    status = str(row["status"])
    label = {"approved": "Approved, being applied", "published": "In place"}.get(
        status, ITEM_STATUS.get(status, status)
    )
    if status == "published" and row["operation"] == "remove":
        label = "Done"
    by = f" · approved by {row['reviewer']} on {_when(row.get('reviewed_at'))}" if row.get("reviewer") else ""
    if status == "rejected" and row.get("reviewer"):
        by = f" by {row['reviewer']} on {_when(row.get('reviewed_at'))}"
    st.markdown(f"**{label}**{by}")
    if row.get("review_note"):
        st.caption(str(row["review_note"]))
    if status == "approved":
        _job_step(
            m,
            "gaia-gov-apply",
            "Apply now",
            "An approval starts this by itself. Use it if that didn't work.",
            allowed=m.can_approve_access(),
        )
        return
    removable = c["in_place"] and row["kind"] != "owner"
    if not m.can_propose_access() or not (removable or status in ("rejected", "drifted")):
        return
    verb = "Propose removing it" if removable else "Propose it again"
    st.caption("Someone with the security role approves this too.")
    why = st.text_input("Why", key=f"gv_why_{item_id}")
    fn = m.propose_control_removal if removable else m.propose_control_again
    if st.button(verb, disabled=not why.strip()) and _guard(fn, item_id, why) is not None:
        _run().clear()
        st.rerun()


def _groups(text: str) -> list[str]:
    return [x.strip() for x in text.replace("\n", ",").split(",") if x.strip()]


def _propose_control(m: Any, gov: dict[str, Any]) -> None:
    """A person's own proposal: pick the table and what should change."""
    from gaia.domain.governance import filterable, strategies_for

    if not m.can_propose_access():
        return
    cfg = gov["cfg"]
    with st.expander("More options"):
        st.markdown("**Propose a change yourself**")
        c = st.columns(2)
        kinds = [k for k in CONTROL_KIND if k != "policy_tag" or cfg.policy_tag_key]
        kind = c[0].selectbox("What", kinds, format_func=lambda k: CONTROL_KIND[k], key="gv_kind")
        asset = c[1].selectbox("Table", m.assets(), format_func=_short, key="gv_asset")
        if not asset:
            st.caption("Gaia hasn't found any tables yet.")
            return
        types = m.column_types(asset)
        values: dict[str, Any] = {}
        c = st.columns(2)
        if kind == "mask":
            col = c[0].selectbox("Column", list(types), key="gv_col")
            values = {
                "column": col,
                "strategy": c[1].selectbox(
                    "What others see",
                    strategies_for(types.get(col, "string")),
                    format_func=lambda x: STRATEGY_LABEL[x],
                    key="gv_strategy",
                ),
            }
            who = st.text_input(
                "Groups that see real values",
                key="gv_clear",
                placeholder=", ".join(gov["sees_values"]) or "e.g. hr-analysts",
                help="Separate groups with commas. Empty uses the groups in Settings → Modules → Governance.",
            )
            if _groups(who):
                values["groups"] = _groups(who)
        elif kind == "row_filter":
            codes = [n for n, t in types.items() if filterable(t)]
            values["column"] = c[0].selectbox(
                "Limit rows by",
                codes,
                key="gv_fcol",
                help="A code, like a region or site. Not personal data.",
            )
            values["full_access"] = _groups(
                c[1].text_input("Groups that see every row", key="gv_full", help="Separate with commas.")
            )
            st.caption("Which values each other group may see. Groups not listed see no rows.")
            rules = st.data_editor(
                pd.DataFrame([{"group": "", "values": ""}]),
                num_rows="dynamic",
                hide_index=True,
                width="stretch",
                key="gv_rules",
                column_config={
                    "group": st.column_config.TextColumn("Group"),
                    "values": st.column_config.TextColumn("Values", help="Separate with commas."),
                },
            )
            values["rules"] = [
                {"group": str(x["group"]).strip(), "values": _groups(str(x["values"]))}
                for x in rules.fillna("").to_dict("records")
                if str(x["group"]).strip()
            ]
        elif kind == "grant":
            act = c[0].selectbox("Do", ["Give access", "Take access away"], key="gv_act")
            values = {
                "remove": act != "Give access",
                "privilege": c[1].selectbox(
                    "Access", list(PRIVILEGE_LABEL), format_func=lambda x: PRIVILEGE_LABEL[x], key="gv_priv"
                ),
                "group": st.text_input("Group", key="gv_group", help="A group, never one person."),
            }
        elif kind == "owner":
            values["group"] = c[0].text_input("New owner (a group)", key="gv_owner")
        else:
            values["column"] = c[0].selectbox("Column", list(types), key="gv_tcol")
            if cfg.policy_tag_value:
                c[1].text_input("Tag", f"{cfg.policy_tag_key} = {cfg.policy_tag_value}", disabled=True)
            else:
                values["value"] = c[1].text_input(f"Value of {cfg.policy_tag_key}", key="gv_tval")
        why = st.text_input("Why", key="gv_reason", help="The approver reads this.")
        if st.button("Send for approval", type="primary", key="gv_send", disabled=not why.strip()):
            out = _guard(m.propose_control, kind, asset, values, why)
            if out is not None:
                _run().clear()
                _open_item("gov_control", str(out["control_id"]))


def _control_rows(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Table": _short(r["asset_id"]),
                "What": r["title"],
                "Who sees what": r["summary"],
                "Approved by": r.get("reviewer") or "",
                "Since (UTC)": _when(r.get("published_at"), suffix=False),
            }
            for r in rows
        ]
    )


def governance_screen() -> None:
    m = _model()
    _header("Governance", "Who can see which data. Gaia proposes, your security people decide.")
    _from_goal("Governance", "governance")
    gov = m.governance()
    cfg = gov["cfg"]
    tags = cfg.protect_with == "policy_tags"

    def who() -> None:
        _why(
            "Changes here decide who can see data, so only people with the <b>security</b> role approve them, one "
            "at a time, and never their own. Gaia admins can't approve them unless they have that role too."
        )
        rows = [
            ("Who approves", ", ".join(gov["approvers"]), "Settings → People → Roles, role security"),
            ("Who sees real values", ", ".join(gov["sees_values"]), "Settings → Modules → Governance"),
            (
                "How columns are protected",
                f"The tag {cfg.policy_tag_key}, for your own access policies"
                if tags
                else "A mask on each column",
                "",
            ),
        ]
        if not tags:
            rows.append(("Mask functions are kept in", cfg.policy_schema, "Settings → Modules → Governance"))
        for label, value, where in rows:
            st.markdown(f"**{label}:** {value or f'not set yet ({where})'}")
        if not gov["approvers"]:
            st.warning("Nobody can approve access changes yet. An admin gives the security role to a group.")
        st.caption(
            "Gaia's jobs also need MANAGE on your tables. An admin downloads the script in Settings → Advanced → Grants."
        )

    def find() -> None:
        _why(
            "Gaia looks for sensitive columns that everyone with access can read, groups that are too broad, and "
            "tables with the wrong owner. It proposes a change for each and changes nothing itself."
        )
        _job_step(m, "gaia-gov-scan", "Check who can see data", allowed=m.can_approve_access())
        scan = gov["scan"]
        if not scan:
            return
        a, b, c = st.columns(3)
        a.metric("Tables checked", scan.get("tables", 0))
        b.metric("Sensitive columns", scan.get("sensitive_columns", 0))
        c.metric("Already protected", scan.get("protected_columns", 0))
        inherited = scan.get("inherited_access") or []
        if inherited:
            with st.expander(f"Broad access Gaia can't change ({len(inherited)})"):
                st.caption(
                    "These groups get access from the schema or catalog, so taking it away on one table does "
                    "nothing. Your Databricks admin changes it there."
                )
                _table(_df(inherited, ["asset", "group", "privilege", "from"]), hide_index=True)
        if scan.get("skipped"):
            with st.expander(f"Left as they are ({sum(scan['skipped'].values())})"):
                for why, n in scan["skipped"].items():
                    st.markdown(f"- {why} ({n})")
        if scan.get("errors"):
            with st.expander(f"Couldn't check ({len(scan['errors'])})"):
                st.code("\n".join(scan["errors"]), language=None)

    def review() -> None:
        _why(
            "Open each change to see who reads the table and the exact statements Gaia runs. It's applied right "
            "after approval."
        )
        _review_list(m, ["gov_control"], "wiz_gov")
        if gov["rejected"]:
            with st.expander(f"Turned down ({len(gov['rejected'])})"):
                for r in gov["rejected"]:
                    c = st.columns([4, 1], vertical_alignment="center")
                    c[0].markdown(
                        f"**{html.escape(str(r['title']))}** · {html.escape(_short(r['asset_id']))} · "
                        f"{html.escape(str(r.get('review_note') or ''))}"
                    )
                    if c[1].button("Open", key=f"gvrej_{r['control_id']}"):
                        _open_item("gov_control", str(r["control_id"]))
        _propose_control(m, gov)

    def watch() -> None:
        _why(
            "Every day Gaia checks that these are still in place. If someone changes one in Databricks, it asks "
            "the approver whether to put it back."
        )
        a, b, c = st.columns(3)
        a.metric("In place", len(gov["in_place"]))
        b.metric("Being applied", len(gov["applying"]))
        c.metric("Changed outside Gaia", len(gov["drifted"]))
        for r in [*gov["applying"], *gov["drifted"]]:
            if r.get("publish_error"):
                st.error(f"{r['title']} in {_short(r['asset_id'])}: {_err(str(r['publish_error']))}")
        if gov["applying"]:
            _job_step(m, "gaia-gov-apply", "Apply approved changes", allowed=m.can_approve_access())
        if gov["in_place"]:
            _table(_control_rows(gov["in_place"]), hide_index=True)
            _open_picker(
                m,
                "gov_control",
                gov["in_place"],
                "control_id",
                lambda r: f"{r['title']} in {_short(r['asset_id'])}",
                "gv_open",
            )
        else:
            st.caption("Nothing is in place yet.")
        st.caption(
            "Turning this module off leaves masks, filters and access as they are. Never delete the schema that "
            "holds the mask functions: tables that use them can't be read without it."
        )

    _wizard(
        "governance",
        m.steps("governance"),
        {"who": who, "find": find, "review": review, "watch": watch},
    )


def _governance_settings(m: Any, cfg: Any, saved: dict[str, Any]) -> None:
    g = cfg.governance

    def body() -> dict[str, Any]:
        modes = ["masks", "policy_tags"]
        mode = st.radio(
            "Protect sensitive columns with",
            modes,
            modes.index(g.protect_with),
            format_func={
                "masks": "A mask on each column",
                "policy_tags": "A tag that our own access policies look for",
            }.get,
            key="gs_mode",
            horizontal=True,
        )
        out: dict[str, Any] = {
            "protect_with": mode,
            "policy_schema": _pick(
                "Keep mask functions in",
                "schemas",
                g.policy_schema,
                "gs_schema",
                blank="Not set",
                help="A schema only for these functions, not Gaia's own. Never delete it: tables that use the "
                "functions can't be read without them.",
            ),
            "policy_tag_key": g.policy_tag_key,
            "policy_tag_value": g.policy_tag_value,
        }
        if mode == "policy_tags":
            c = st.columns(2)
            out["policy_tag_key"] = c[0].text_input(
                "Tag your policies look for", g.policy_tag_key, key="gs_tag"
            )
            out["policy_tag_value"] = c[1].text_input(
                "Its value",
                g.policy_tag_value,
                key="gs_val",
                help="Empty: the kind of data, like email or ssn.",
            )
        c = st.columns(2)
        out["clear_groups"] = _groups(
            c[0].text_input(
                "Groups that see real values",
                ", ".join(g.clear_groups),
                key="gs_clear",
                placeholder=cfg.privacy.data_viewer_group,
                help="Separate with commas. Empty: the data viewer group.",
            )
        )
        out["broad_groups"] = _groups(
            c[1].text_input(
                "Groups that are too broad for sensitive tables",
                ", ".join(g.broad_groups),
                key="gs_broad",
                help="Gaia proposes taking their access away when a table has sensitive columns without a mask.",
            )
        )
        st.markdown("<div class='gaia-tag'>Which group should own which tables</div>", unsafe_allow_html=True)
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
        out["owner_groups"] = [
            {"tables": str(x["tables"]).strip(), "group": str(x["group"]).strip()}
            for x in rules.fillna("").to_dict("records")
            if str(x["tables"]).strip() or str(x["group"]).strip()
        ]
        out["exempt_gaia_jobs"] = st.toggle(
            "Gaia's jobs see real values",
            g.exempt_gaia_jobs,
            key="gs_exempt",
            help="Off: profiles, quality rules and loads read masked data, which can break them.",
        )
        return out

    st.caption(
        "Nothing here changes a table. Each change is a proposal that someone with the security role approves."
    )
    _settings_form(m, "governance", "Governance", saved, body)


def _kpi_form(m: AppModel, k: dict[str, Any], key: str, button: str) -> None:
    """Change a KPI's calculation, breakdown or definition. Saved as a new version, then published again."""
    kid = str(k["kpi_id"])
    cols = m.kpi_columns(str(k["source_asset"]))
    dims: list[str] = list(k["dims"]) if k.get("dims") is not None else m.kpi_dims(k)
    with st.form(f"{key}_{kid}", border=False):
        sql = st.text_input(
            "Calculation", str(k["expression_sql"]), help="An aggregate over the table, like SUM(AMT)."
        )
        picked = st.multiselect(
            "Break it down by",
            list(cols),
            [d for d in dims if d in cols],
            format_func=lambda c: cols.get(c, c),
            help="Only columns of the table. Gaia leaves out anything Databricks can't build.",
        )
        definition = st.text_area("Business definition", str(k.get("business_definition") or ""), height=80)
        note = st.text_input("Note (optional)", key=f"{key}_note_{kid}", placeholder="Why this change")
        saved = st.form_submit_button(button, type="primary")
    if saved and _guard(m.fix_kpi, kid, sql, picked, definition, note) is not None:
        if m.g.cfg.publish.mode != "auto_on_approve" and m.can_run_jobs():
            m.start_job(PUBLISH_JOB)
        _run().clear()
        st.rerun()


def _kpi_repair(m: AppModel, k: dict[str, Any]) -> None:
    """What Gaia found for a KPI that failed to publish: a fix to approve, or what it needs to know."""
    kid, fix = str(k["kpi_id"]), k.get("fix") or {}
    if fix.get("expression_sql"):
        st.markdown("**Gaia's fix**")
        st.markdown(html.escape(str(fix.get("rationale") or "")))
        st.code(str(fix["expression_sql"]), language="sql")
        cols = m.kpi_columns(str(k["source_asset"]))
        dims = ", ".join(cols.get(d, d) for d in fix.get("dimensions") or [])
        st.caption(f"Broken down by {dims}." if dims else "No breakdown columns.")
        if fix.get("same_number"):
            st.caption("Tested: it publishes and gives the same number as the certified calculation.")
        else:
            st.warning(
                "It publishes, but the certified calculation no longer runs, so Gaia couldn't compare the "
                "numbers. Check that it means the same.",
                icon=":material/warning:",
            )
        if (
            st.button("Approve and publish again", type="primary", key=f"kfix_{kid}")
            and _guard(m.accept_kpi_fix, kid) is not None
        ):
            if m.g.cfg.publish.mode != "auto_on_approve" and m.can_run_jobs():
                m.start_job(PUBLISH_JOB)
            _run().clear()
            st.rerun()
        return
    if fix.get("question"):
        tried = max(len(fix.get("tried") or []) - 1, 0)
        st.info(
            (f"Gaia tried {tried} fix{'es' if tried != 1 else ''}. " if tried else "") + str(fix["question"]),
            icon=":material/help:",
        )
    if k.get("repairable") and st.button(
        "Try again" if fix else "Fix it for me", type="secondary" if fix else "primary", key=f"kfind_{kid}"
    ):
        with st.spinner("Gaia is testing fixes on your data…"):
            done = _guard(m.find_kpi_fix, kid)
        if done is not None:
            _run().clear()
            st.rerun()


def _failed_kpi(m: AppModel, k: dict[str, Any], view: str) -> None:
    """A KPI that didn't publish: why, and what to do about it (fix and publish again, or remove it)."""
    kid = str(k["kpi_id"])
    with st.container(border=True):
        st.markdown(
            f"<div class='gaia-card-title'>{k['name']}</div><div class='gaia-card-sub'>{view or _short(k['source_asset'])}</div>",
            unsafe_allow_html=True,
        )
        st.error(k["reason"], icon=":material/error:")
        with st.expander("Technical details"):
            st.code(_err(str(k["publish_error"]))[:4000], language=None)
        _kpi_repair(m, k)
        fix, remove = st.tabs(["Change it yourself", "Remove from the library"])
        with fix:
            _kpi_form(m, k, "fix", "Save and publish again")
        with remove:
            st.caption("It leaves the KPI library and stops blocking anything. Its candidate history stays.")
            reason = st.text_input("Why", key=f"wd_{kid}")
            if (
                st.button("Remove KPI", key=f"wdb_{kid}", disabled=not reason.strip())
                and _guard(m.withdraw_kpi, kid, reason) is not None
            ):
                _run().clear()
                st.rerun()


KPI_STATUS = {
    "approved": "Certified · publishing",
    "published": "Published",
    "drifted": "Changed outside Gaia",
}


def _library_kpi(m: AppModel, k: dict[str, Any], view: str) -> None:
    dims = m.kpi_dims(k)
    cols = m.kpi_columns(str(k["source_asset"])) if dims else {}
    status = KPI_STATUS.get(str(k["status"]), str(k["status"]).capitalize())
    if k.get("publish_error"):
        status = "Couldn't publish (see Publish)"
    with st.container(border=True):
        st.markdown(
            f"<div class='gaia-card-title'>{k['name']}</div>"
            f"<div class='gaia-card-sub'>{status} &nbsp;·&nbsp; {view or _short(k['source_asset'])}"
            f" &nbsp;·&nbsp; v{k['version']} &nbsp;·&nbsp; owner {k.get('owner') or '—'}</div>"
            f"<div class='gaia-card-main'>{k.get('business_definition') or ''}</div>"
            f"<div class='gaia-card-meta'><span class='gaia-raw'>{k['expression_sql']}</span>"
            + (f"<span>by {', '.join(cols.get(d, d) for d in dims)}</span>" if dims else "")
            + "</div>",
            unsafe_allow_html=True,
        )
        with st.expander("Edit or retire"):
            edit, retire = st.tabs(["Edit", "Retire"])
            with edit:
                st.caption("Saving makes a new version and publishes it again. The metric view follows.")
                _kpi_form(m, k, "edit", "Save changes")
            with retire:
                st.caption(RETIRE_EFFECT["kpi"])
                why = st.text_input("Why", key=f"kret_{k['kpi_id']}")
                if (
                    st.button("Retire KPI", key=f"kretb_{k['kpi_id']}", disabled=not why.strip())
                    and _guard(m.retire_item, "kpi", str(k["kpi_id"]), why) is not None
                ):
                    _run().clear()
                    st.rerun()


def _certify(m: AppModel, cand: dict[str, Any]) -> None:
    from gaia.services.semantics.decide import KPIChoice

    with st.container(border=True):
        st.markdown(
            f"**{cand['kpi_name']}** <span class='gaia-meta'>· {_short(cand.get('source_asset'))}</span>",
            unsafe_allow_html=True,
        )
        if cand.get("unfinished"):
            st.warning(
                "This was approved, but no version was certified, so there is no KPI to publish yet. "
                "Pick the version below and press Certify.",
                icon=":material/info:",
            )
        st.write(cand.get("diff_summary") or "")
        variants = json.loads(cand.get("variants_json") or "[]")
        _table(
            pd.DataFrame(
                [
                    {
                        "Version": v.get("variant_id"),
                        "Calculation": v.get("expression"),
                        "Dated by": v.get("time_column"),
                        "Filters": ", ".join(v.get("filters") or []),
                        "Used in queries": v.get("usage_count"),
                        "People using it": v.get("users"),
                    }
                    for v in variants
                ]
            ),
            hide_index=True,
        )
        ids = [str(v["variant_id"]) for v in variants if v.get("variant_id")]
        chosen = st.multiselect(
            "Certify which versions (pick several to keep them apart)",
            ids,
            default=[cand.get("recommended_variant")] if cand.get("recommended_variant") in ids else [],
            key=f"v_{cand['candidate_id']}",
        )
        st.caption(
            f"Gaia recommends {cand.get('recommended_variant')}: {cand.get('proposed_definition') or ''}"
        )
        choices = []
        for v in chosen:
            name = st.text_input(
                f"Name for {v}",
                cand["kpi_name"] if len(chosen) == 1 else "",
                key=f"n_{cand['candidate_id']}_{v}",
            )
            definition = st.text_area(f"Definition for {v}", "", key=f"d_{cand['candidate_id']}_{v}")
            if name:
                choices.append(KPIChoice(name=name, variant=v, definition=definition or None))
        c = button_row(f"certify_{cand['candidate_id']}")
        if c.button(
            "Certify", key=f"c_{cand['candidate_id']}", type="primary", disabled=not choices
        ) and _guard(m.certify, cand["candidate_id"], choices):
            _done("Certified.")
        if not cand.get("unfinished"):
            with c.popover("Not a KPI"):
                reason = st.text_input(
                    "Why not?", key=f"nk_{cand['candidate_id']}", placeholder="e.g. a one-off analysis query"
                )
                if st.button("Remove it", key=f"nkb_{cand['candidate_id']}"):
                    if not reason.strip():
                        st.error("Say why, so others know.")
                    elif _guard(m.reject, "kpi_candidate", cand["candidate_id"], reason):
                        _done("Removed. Reopen it under Choose if you change your mind.")


def _new_kpi(m: AppModel) -> None:
    """A KPI Gaia didn't find: written by hand, checked against the table, then certified by its owner."""
    tables = m.kpi_tables()
    if not tables:
        return
    with st.expander("Add a KPI by hand", icon=":material/add_chart:"):
        st.caption(
            "For a KPI Gaia didn't find in query history. Gaia checks the calculation runs on the table. "
            "It waits for the table's business owner; someone other than you certifies it."
        )
        asset = st.selectbox("Table", tables, format_func=_short, key="nkpi_asset")
        c = st.columns(2)
        name = c[0].text_input("Name", key="nkpi_name", placeholder="e.g. Net revenue")
        sql = c[1].text_input("Calculation", key="nkpi_sql", placeholder="e.g. SUM(net_amount)")
        cols = m.kpi_columns(asset)
        dims = st.multiselect(
            "Slice it by (optional)", list(cols), format_func=lambda x: cols[x], key="nkpi_dims"
        )
        definition = st.text_area(
            "What it means", key="nkpi_def", placeholder="Revenue after returns and discounts, by order date."
        )
        if st.button("Add KPI", type="primary", key="nkpi_go"):
            missing = [
                w
                for w, v in (("a name", name), ("the calculation", sql), ("what it means", definition))
                if not v.strip()
            ]
            if missing:
                st.error("Add " + ", ".join(missing) + ".")
                return
            row = _guard(m.define_kpi, name, asset, sql, definition, dims)
            if row is not None:
                for k in ("nkpi_name", "nkpi_sql", "nkpi_dims", "nkpi_def"):
                    st.session_state.pop(k, None)
                _run().clear()
                _done("Added. It waits for the business owner.")


def _lines(text: str) -> list[str]:
    return [x.strip() for x in text.splitlines() if x.strip()]


def _settings_form(
    m: Any, section: str, title: str, saved: dict[str, Any], body: Any, key: str = "", extra: Any = None
) -> None:
    """One settings section: fields, a note, Save, inline errors, and a reset to the install defaults.

    Not an st.form, so a toggle shows or hides the fields that depend on it straight away.
    ``extra(values)`` runs for a second button (e.g. Test connection) without saving."""
    key = key or section
    errs: dict[str, str] = st.session_state.get(f"errs_{key}", {})
    with st.container(border=True, key=f"setcard_{key}"):
        st.markdown(f'<div class="gaia-cardtitle">{html.escape(title)}</div>', unsafe_allow_html=True)
        values = body()
        for msg in errs.values():
            st.error(msg)
        row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
        note = row.text_input(
            "Note (required)" if section in settings_svc.NOTE_REQUIRED else "Note (optional)",
            key=f"note_{key}",
            placeholder="Why this change",
            width=420,
        )
        test = row.button(extra[0], key=f"test_{key}") if extra else False
        ok = row.button("Save", type="primary", key=f"save_{key}")
    if test and extra:
        extra[1](values)
    if ok:
        try:
            with st.spinner("Saving…"):
                m.save_settings(section, values, note)
        except settings_svc.SettingsError as e:
            st.session_state[f"errs_{key}"] = e.fields or {"_": str(e)}
            st.rerun()
        except (PermissionError, ValueError) as e:
            st.error(_err(e))
        else:
            st.session_state.pop(f"errs_{key}", None)
            st.toast(f"{title} saved. Jobs use it from their next run.")
            _reload()
    mine = sorted(k for k in saved.get(section, {}) if k in values)
    if mine:
        c = st.columns([4, 1])
        c[0].caption(f"Changed in the app: {', '.join(x.replace('_', ' ') for x in mine)}.")
        if c[1].button("Reset to defaults", key=f"reset_{key}") and _guard(
            m.reset_settings, section, mine, note
        ):
            _reload()


def _reload() -> None:
    """Settings changed: rebuild Gaia with them on the next run of the script."""
    _gaia.clear()
    for k in _SCOPE_KEYS:  # re-read the scope from the saved settings
        st.session_state.pop(k, None)
    _run().clear()
    st.rerun()


def _weights(label: str, current: dict[str, float], key: str) -> dict[str, float]:
    st.markdown(f"<div class='gaia-tag'>{label}</div>", unsafe_allow_html=True)
    cols = st.columns(len(current))
    return {
        k: float(
            cols[i].number_input(k.replace("_", " ").capitalize(), 0.0, 1.0, float(v), 0.05, key=f"{key}_{k}")
        )
        for i, (k, v) in enumerate(current.items())
    }


@st.cache_data(ttl=300, show_spinner=False)
def _option_list(kind: str, arg: str = "") -> list[str]:
    return _model().options(kind, arg)


def _pick(
    label: str,
    kind: str,
    current: str,
    key: str,
    *,
    arg: str = "",
    blank: str | None = None,
    help: str | None = None,
    where: Any = None,
) -> str:
    """A dropdown of names read from the workspace. You can still type a name it doesn't list, and it
    falls back to a text box when nothing can be listed. ``blank`` labels an empty choice."""
    where = where or st
    try:
        opts = _option_list(kind, arg)
    except Exception:
        opts = []
    if not opts:
        return str(where.text_input(label, current, key=key, help=help)).strip()
    choices = list(dict.fromkeys(([""] if blank is not None else []) + ([current] if current else []) + opts))
    picked = where.selectbox(
        label,
        choices,
        index=choices.index(current) if current in choices else 0,
        key=key,
        help=help,
        accept_new_options=True,
        format_func=lambda x: x or (blank or ""),
    )
    return str(picked or "").strip()


SECRET_RE = re.compile(r"^\{\{secrets/([^/{}]+)/([^/{}]+)\}\}$")


# Default key names for "Set value…", by field.
SECRET_KEY_NAMES = {
    "nt_review": "teams_webhook",
    "q_hook": "incident_webhook",
    "pb_secret": "powerbi_client_secret",
    "tb_secret": "tableau_pat",
    "pl_tok": "git_token",
}


def _secret_ref(label: str, current: str, key: str, *, where: Any = None) -> str:
    """Pick a secret scope and key; saves only the reference {{secrets/scope/key}}, never the value.

    "Set value…" sends a value straight to Databricks secrets (D-155); the app keeps only the reference."""
    where = where or st
    saved = current  # the setting as stored
    pending = st.session_state.pop(f"{key}_pending", None)
    if pending:  # a value was just saved: point the picker at it before the widgets are drawn
        current = pending
        for k in ("scope", "key", "newval"):  # newval: the typed value is gone from the session
            st.session_state.pop(f"{key}_{k}", None)
    m = SECRET_RE.match(current or "")
    scope0, key0 = (m.group(1), m.group(2)) if m else ("", "")
    _set_secret_popover(label, key, where)
    just_set = st.session_state.get(f"{key}_saved")
    if just_set and just_set == saved:  # the card was saved with it
        st.session_state.pop(f"{key}_saved", None)
    elif just_set:
        where.caption("Saved in the secret scope. Press Save on this card to use it.")
    c = where.columns(2)
    scope = _pick(f"{label}: secret scope", "secret_scopes", scope0, f"{key}_scope", blank="None", where=c[0])
    if not scope:
        return ""
    name = _pick(
        "Secret key", "secret_keys", key0 if scope == scope0 else "", f"{key}_key", arg=scope, where=c[1]
    )
    return f"{{{{secrets/{scope}/{name}}}}}" if name else ""


def _set_secret_popover(label: str, key: str, where: Any) -> None:
    m = _model()
    with where.popover("Set value…", icon=":material/key:"), st.form(f"{key}_setform", clear_on_submit=True):
        st.caption(
            f"{label}. The value goes to Databricks secrets ({m.secret_scope()}) and is never shown again."
        )
        name = st.text_input("Key name", SECRET_KEY_NAMES.get(key, key), key=f"{key}_newkey")
        value = st.text_input("Value", type="password", key=f"{key}_newval")
        if st.form_submit_button("Save to Databricks", type="primary"):
            ref = _guard(m.set_secret, name, value)
            if ref:
                _option_list.clear()
                st.session_state[f"{key}_pending"] = ref
                st.session_state[f"{key}_saved"] = ref
                st.rerun()


SECRET_HELP = (
    "A Databricks secret reference, like {{secrets/gaia/teams_webhook}}. Never paste the webhook itself."
)


_SCOPE_KEYS = ("scope_sel", "scope_adv", "scope_exc", "scope_text", "scope_tree", "scope_inc")


def _in_tree(tree: dict[str, dict[str, list[str]]], pick: str) -> bool:
    c, *rest = pick.split(".")
    if c not in tree:
        return False
    if rest == ["*"]:
        return True
    sch, t = rest
    return sch in tree[c] and (t == "*" or t in tree[c][sch])


def _sc_toggle(pattern: str, key: str) -> None:
    sel: set[str] = st.session_state["scope_sel"]
    if st.session_state.get(key):
        prefix = pattern[:-1]  # "cat." or "cat.schema.": a whole catalog or schema replaces its own picks
        sel -= {p for p in sel if p.startswith(prefix)}
        sel.add(pattern)
    else:
        sel.discard(pattern)


def _sc_tables(cat: str, sch: str, key: str) -> None:
    sel: set[str] = st.session_state["scope_sel"]
    sel -= {p for p in sel if p.startswith(f"{cat}.{sch}.")}
    sel |= {f"{cat}.{sch}.{t}" for t in st.session_state.get(key) or []}


def _scope_picker(m: Any, cfg: Any) -> tuple[list[str], list[str]]:
    """Settings, Scope: tick catalogs, schemas or tables; typed patterns live under Advanced."""
    from gaia.ui.model import scope_picks, tables_in

    ss = st.session_state
    if "scope_tree" not in ss:
        try:
            with st.spinner("Listing your tables…"):
                ss["scope_tree"] = m.scope_catalog()
        except (PermissionDenied, PermissionError, ValueError, KeyError) as e:
            st.error(_err(e))
            ss["scope_tree"] = {"tree": {}, "readable": False}
    tree: dict[str, dict[str, list[str]]] = ss["scope_tree"]["tree"]
    if "scope_sel" not in ss:
        picks, other = scope_picks(list(ss.pop("scope_seed", None) or cfg.scope.include))
        ss["scope_sel"] = {p for p in picks if _in_tree(tree, p)}
        ss["scope_adv"] = "\n".join([*other, *(p for p in dict.fromkeys(picks) if not _in_tree(tree, p))])
        ss["scope_exc"] = "\n".join(cfg.scope.exclude)
    elif "scope_adv" not in ss or "scope_exc" not in ss:
        # Streamlit drops a text box's value when its page is left; the picks stay, so put the text back too
        ss["scope_adv"], ss["scope_exc"] = ss.get("scope_text") or ("", "\n".join(cfg.scope.exclude))
    sel: set[str] = ss["scope_sel"]

    st.caption(
        "Which tables Gaia looks at. Tick a whole catalog or schema to include every table in it, "
        "including tables added later, or pick single tables."
    )
    top = st.columns([3, 2, 1], vertical_alignment="bottom")
    q = (
        top[0]
        .text_input("Search", key="scope_q", placeholder="Find a catalog, schema or table")
        .strip()
        .lower()
    )
    count = top[1].empty()
    if top[2].button("Refresh list", key="scope_refresh"):
        ss.pop("scope_tree", None)
        st.rerun()
    if not tree:
        st.info(
            "Gaia can't list any tables yet. Give Gaia's app USE CATALOG, USE SCHEMA and SELECT on a catalog, "
            "then press Refresh list. Or type patterns under Advanced."
        )
    for cat, schemas in tree.items():
        shown = {
            sch: ts for sch, ts in schemas.items() if not q or q in cat or q in sch or any(q in t for t in ts)
        }
        if not shown:
            continue
        whole = f"{cat}.*" in sel
        picked = tables_in({cat: schemas}, sorted(sel), [])
        label = f"{cat} · {len(schemas)} schemas" + (f" · {picked} tables picked" if picked else "")
        with st.expander(label, expanded=bool(q) or len(tree) == 1 or bool(picked)):
            key = f"sc_cat_{cat}"
            ss[key] = whole
            st.checkbox(
                "Whole catalog, including schemas added later",
                key=key,
                on_change=_sc_toggle,
                args=(f"{cat}.*", key),
            )
            if whole:
                continue
            for sch, ts in shown.items():
                row = st.columns([2, 3], vertical_alignment="center")
                k = f"sc_sch_{cat}.{sch}"
                ss[k] = f"{cat}.{sch}.*" in sel
                row[0].checkbox(
                    f"**{sch}** · all {len(ts)} tables",
                    key=k,
                    on_change=_sc_toggle,
                    args=(f"{cat}.{sch}.*", k),
                    help="Includes tables added to this schema later.",
                )
                if ss[k]:
                    row[1].caption("Every table, including new ones.")
                    continue
                kt = f"sc_tbl_{cat}.{sch}"
                ss[kt] = [t for t in ts if f"{cat}.{sch}.{t}" in sel]
                row[1].multiselect(
                    f"Tables in {sch}",
                    ts,
                    key=kt,
                    on_change=_sc_tables,
                    args=(cat, sch, kt),
                    placeholder="Or pick single tables",
                    label_visibility="collapsed",
                )
    with st.expander("Advanced: typed patterns", expanded=not tree or bool(ss["scope_adv"].strip())):
        st.caption(
            "One pattern per line, like `sales.*.*` or `crm.customers.*`. "
            "Use these for wildcards the picker can't express, or for tables Gaia can't list yet."
        )
        c = st.columns(2)
        adv = _lines(c[0].text_area("Also include", height=120, key="scope_adv"))
        exc = _lines(c[1].text_area("Exclude", height=120, key="scope_exc"))
    ss["scope_text"] = (ss["scope_adv"], ss["scope_exc"])
    inc = list(dict.fromkeys([*sorted(sel), *adv]))
    ss["scope_inc"] = "\n".join(inc)
    total = sum(len(ts) for schemas in tree.values() for ts in schemas.values())
    count.metric("Tables in scope", f"{tables_in(tree, inc, exc)} of {total}")
    return inc, exc


def _scope_tab(m: Any, s: dict[str, Any]) -> None:
    cfg = s["cfg"]
    waiting = s["waiting_grants"]
    if waiting:
        st.warning(
            f"Waiting for grants: {', '.join(waiting)}. Run the grants below, then a discovery run "
            "(Jobs screen). This clears once Gaia's jobs can see a table there."
        )
        if st.button("Check now"):
            still = _guard(m.check_scope_grants)
            if still is not None and not still:
                st.toast("Grants are in place.")
            _reload()
    inc, exc = _scope_picker(m, cfg)
    changed = sorted(set(inc)) != sorted(set(cfg.scope.include)) or exc != list(cfg.scope.exclude)
    if not changed:
        st.caption("Tick tables, schemas or catalogs above to see what comes into or drops out of scope.")
        return
    try:
        p = m.scope_preview(inc, exc)
    except Exception as e:
        st.error(f"Those patterns aren't valid: {e}")
        return
    a, d = st.columns(2)
    with a:
        st.metric("Tables coming in", len(p["added"]))
        if p["added"]:
            with st.expander("Show"):
                st.write("\n".join(f"- {x}" for x in p["added"][:200]))
        if not p["readable"]:
            st.caption("Gaia can't list the new tables yet, so this count may be short.")
    with d:
        st.metric("Tables dropping out", len(p["dropped"]))
        if p["dropped"]:
            with st.expander("Show"):
                st.write("\n".join(f"- {x}" for x in p["dropped"][:200]))
    if p["needs_grants"]:
        st.info(
            f"Gaia has no access to {', '.join(p['needs_grants'])} yet. Run these grants as a catalog admin. "
            'Gaia runs nothing itself; the scope shows "waiting for grants" until a discovery run can see it.'
        )
        script = m.grant_script(p["new_patterns"])
        st.code(script, language="sql")
        pats = list(p["new_patterns"])
        _download(
            st,
            "Download grants",
            lambda: m.download_grant_script(pats),
            "gaia_scope_grants.sql",
            "text/plain",
            key="scope_grants_dl",
        )
    note = st.text_input("Note (optional)", key="note_scope", placeholder="Why this change")
    if (
        st.button("Save scope", type="primary", key="scope_save")
        and _guard(m.save_scope, inc, exc, note) is not None
    ):
        if p["added"] and not p["needs_grants"]:  # look at the new tables now, not tonight
            with contextlib.suppress(Exception):  # the scope is saved either way; the nightly run picks it up
                if m.start_job("gaia-core-discover"):
                    st.toast("Gaia is finding and describing the new tables.", icon=":material/auto_awesome:")
        _reload()


def _modules_tab(m: Any, s: dict[str, Any]) -> None:
    installed = {r["module"]: r for r in s["installed"]}
    names = {
        "mapping": "Mapping",
        "quality": "Data quality",
        "pipelines": "Pipelines",
        "semantics": "KPIs",
        "governance": "Governance",
    }
    st.caption("Core is installed with Gaia. Turn the other modules on or off here.")
    try:
        pending = {r["module"] for r in m.updates(schedules=False)["modules"] if r["needs_update"]}
    except Exception:
        pending = set()
    for mod, label in names.items():
        row = installed.get(mod)
        on = row is not None and row.get("status") == "installed"
        with st.container(border=True):
            c = st.columns([3, 2], vertical_alignment="center")
            c[0].markdown(f"**{label}**")
            if mod == "governance":
                c[0].caption(
                    "Lets Gaia change who can see your tables, after someone with the security role approves. "
                    "It needs MANAGE on them, so turn it on only if you want that."
                )
            c[0].caption(
                f"Installed · version {row.get('version')} · since {_when(row.get('installed_at'))}"
                if on and row
                else "Not installed"
            )
            if not on:
                if c[1].button(f"Install {label}", key=f"inst_{mod}", type="primary"):
                    _guard(m.module_action, mod, "install")
                continue
            if mod in pending and c[1].button("Apply update", key=f"upd_{mod}"):
                _guard(m.apply_update, mod)
            with c[1].popover(f"Remove {label}"):
                hold = m.legal_hold()
                purge = st.checkbox("Also delete its tables and history", key=f"purge_{mod}", disabled=hold)
                if hold:
                    st.caption("A legal hold is on, so tables can't be deleted.")
                purge = purge and not hold
                expected = f"purge {mod}" if purge else mod
                st.caption(
                    f"Its jobs are paused and its screens go away. {'Its tables are copied to an archive, then dropped.' if purge else 'Its tables are kept, so installing again picks up where you left off.'}"
                )
                if mod == "governance":
                    st.caption("Masks, row filters and access already in place stay as they are.")
                why = st.text_input("Why (goes in the audit log)", key=f"why_{mod}") if purge else ""
                confirm = st.text_input(f'Type "{expected}" to confirm', key=f"conf_{mod}")
                ready = confirm.strip().lower() == expected and (not purge or bool(why.strip()))
                if st.button("Remove", key=f"rm_{mod}", type="primary", disabled=not ready):
                    _guard(m.module_action, mod, "uninstall", purge, confirm, why)


def _deploy_only(s: dict[str, Any]) -> None:
    st.caption(
        "Gaia needs these to find its own tables before it can read any setting, so they can't change in the app. "
        "Set when Gaia was installed. Changing them means a new install."
    )
    _table(
        pd.DataFrame([{"Setting": k, "Value": v} for k, v in s["deploy_only"].items()]),
        hide_index=True,
        width="stretch",
    )


SECTION_LABEL = {
    "scope": "Scope",
    "context": "Query history and lineage",
    "llm": "AI models",
    "privacy": "Privacy",
    "audit": "Audit and legal hold",
    "review": "Review thresholds",
    "publish": "Publishing",
    "quality": "Quality",
    "mapping": "Mapping",
    "semantics": "KPIs and BI tools",
    "databricks": "Review notifications",
    "ownership": "Business owners",
    "governance": "Governance",
}


def _history_tab(m: Any) -> None:
    sections = ["All", *settings_svc.EDITABLE]
    pick = st.selectbox(
        "Section", sections, key="hist_section", format_func=lambda x: SECTION_LABEL.get(x, x)
    )
    rows = m.settings_history(None if pick == "All" else pick)
    if not rows:
        st.caption("No changes yet. Everything is at its install default.")
        return
    _table(
        pd.DataFrame(
            [
                {
                    "Section": SECTION_LABEL.get(r["section"], r["section"]),
                    "Version": r["version"],
                    "Changed by": r.get("updated_by"),
                    "When": _when(r.get("updated_at")),
                    "What changed": ", ".join(c["field"].replace("_", " ") for c in r["changes"])
                    or "nothing",
                    "Note": r.get("note") or "",
                }
                for r in rows
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    choice = st.selectbox(
        "Look at a version",
        rows,
        format_func=lambda r: (
            f"{SECTION_LABEL.get(r['section'], r['section'])} v{r['version']} · {r.get('updated_by')} · {_when(r.get('updated_at'))}"
        ),
        key="hist_pick",
    )
    current = m.settings()["saved"].get(choice["section"], {})
    changes = settings_svc.diff(current, choice["values"])
    if not changes:
        st.caption("This is the current version.")
    else:
        n = len(changes)
        st.markdown(f"**Reverting to this version changes {n} setting{'s' if n > 1 else ''}**")
        _table(
            pd.DataFrame(
                [
                    {
                        "Setting": c["field"].replace("_", " "),
                        "Now": "install default" if c["before"] is None else json.dumps(c["before"]),
                        "After revert": "install default" if c["after"] is None else json.dumps(c["after"]),
                    }
                    for c in changes
                ]
            ),
            hide_index=True,
            width="stretch",
        )
        note = st.text_input("Note (optional)", key="note_revert")
        label = (
            f"Revert {SECTION_LABEL.get(choice['section'], choice['section'])} to version {choice['version']}"
        )
        if st.button(label, type="primary") and _guard(
            m.revert_settings, choice["section"], choice["version"], note
        ):
            _reload()


def _bi_map(current: dict[str, str]) -> dict[str, str]:
    rows = [{"bi": k, "table": v} for k, v in current.items()] or [{"bi": "", "table": ""}]
    df = st.data_editor(
        pd.DataFrame(rows, columns=["bi", "table"]),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key="sem_bimap",
        column_config={
            "bi": st.column_config.TextColumn("Name in BI tool"),
            "table": st.column_config.TextColumn("catalog.schema.table"),
        },
    )
    return {
        str(r["bi"]).strip(): str(r["table"]).strip()
        for r in df.fillna("").to_dict("records")
        if str(r["bi"]).strip() and str(r["table"]).strip()
    }


def _rows_editor(
    label: str, rows: list[dict[str, Any]], cols: dict[str, Any], key: str
) -> list[dict[str, Any]]:
    """A small table editor; ``feeds`` is typed as a comma list."""
    st.markdown(f"<div class='gaia-tag'>{html.escape(label)}</div>", unsafe_allow_html=True)
    shown = [{**r, "feeds": ", ".join(r.get("feeds") or [])} for r in rows]
    df = st.data_editor(
        pd.DataFrame(shown, columns=list(cols)),
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=key,
        column_config=cols,
    )
    out = []
    for r in df.fillna("").to_dict("records"):
        if not str(r.get("name") or "").strip():
            continue
        r = {k: str(v).strip() for k, v in r.items()}
        r["feeds"] = [x.strip() for x in r.get("feeds", "").split(",") if x.strip()]
        if "format" in r and not r["format"]:
            r["format"] = "csv"
        out.append(r)
    return out


def _delta_retention(m: Any) -> None:
    with st.expander("Keep Delta history longer than 6 years"):
        st.caption(
            "Copy these into the SQL editor and run them as the tables' owner. Gaia runs nothing itself."
        )
        days = int(st.number_input("Days", 2190, 36500, 2190, 365, key="ret_days"))
        st.code(m.retention_sql(days), language="sql")


DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def _schedule_card(r: dict[str, Any], tz_default: str) -> dict[str, Any] | None:
    """One job's schedule fields; None when the job's module is off."""
    from gaia.services import schedules as sched

    saved = r["saved"] or {}
    dep = r["deployed"] or {}
    job = r["job"]
    with st.container(border=True, key=f"sch_{job}"):
        c = st.columns([3, 2], vertical_alignment="center")
        c[0].markdown(f"**{html.escape(r['label'])}**")
        c[0].caption(f"Now: {sched.plain(dep) if dep else 'not deployed'}")
        if not r["module_on"]:
            c[1].caption(f"Paused while {r['module']} is off")
            return None
        active = c[1].toggle("Active", not saved.get("paused", bool(dep.get("paused"))), key=f"sch_on_{job}")
        out: dict[str, Any] = {"paused": not active, "cron": None, "timezone": "UTC", "every_minutes": None}
        if r["kind"] == "periodic":
            out["every_minutes"] = int(
                st.number_input(
                    "Every N minutes",
                    5,
                    1440,
                    int(saved.get("every_minutes") or dep.get("every_minutes") or 15),
                    5,
                    key=f"sch_min_{job}",
                )
            )
            return out
        cron = str(saved.get("cron") or dep.get("cron") or sched.daily(5, 0))
        d = sched.describe(cron)
        kinds: list[str] = ["daily", "weekly", "custom"]
        names = {"daily": "Daily", "weekly": "Weekly", "custom": "Custom (Quartz)"}
        cc = st.columns(4)
        how = cc[0].selectbox(
            "Runs",
            kinds,
            kinds.index(d["kind"]),
            key=f"sch_kind_{job}",
            format_func=lambda x: names[x],
        )
        if how == "custom":
            out["cron"] = cc[1].text_input("Quartz cron", cron, key=f"sch_cron_{job}").strip()
        else:
            at = cc[2].time_input("At", value=dt.time(int(d["hh"]), int(d["mm"])), key=f"sch_at_{job}")
            if how == "weekly":
                day = cc[1].selectbox(
                    "On", DAYS, DAYS.index(d["day"]) if d["day"] in DAYS else 0, key=f"sch_day_{job}"
                )
                out["cron"] = sched.weekly(day, at.hour, at.minute)
            else:
                out["cron"] = sched.daily(at.hour, at.minute)
        zones = list(dict.fromkeys([saved.get("timezone") or dep.get("timezone") or tz_default, *TIMEZONES]))
        out["timezone"] = cc[3].selectbox("Time zone", zones, 0, key=f"sch_tz_{job}", accept_new_options=True)
        return out


def _schedules_tab(m: Any) -> None:
    st.caption(
        "When Gaia's jobs run. Saving starts a small job that applies the change as Gaia's job principal; jobs of a "
        "module that's off stay paused."
    )
    try:
        d = m.schedules()
    except Exception as e:
        st.error(_err(e))
        return
    values: dict[str, Any] = {}
    for r in d["jobs"]:
        v = _schedule_card(r, "UTC")
        if v is not None:
            values[r["job"]] = v
    errs = st.session_state.get("errs_schedules", {})
    for msg in errs.values():
        st.error(msg)
    row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
    note = row.text_input("Note", key="note_schedules", placeholder="Why this change", width=420)
    if row.button("Save schedules", type="primary", key="save_schedules"):
        try:
            with st.spinner("Applying…"):
                run = m.save_schedules(values, note)
        except settings_svc.SettingsError as e:
            st.session_state["errs_schedules"] = e.fields or {"_": str(e)}
            st.rerun()
        except (PermissionError, ValueError) as e:
            st.error(_err(e))
        else:
            st.session_state.pop("errs_schedules", None)
            st.toast("Schedules saved. Gaia applies them in a minute." if run else "Schedules saved.")
            if not run:
                st.warning("The job that applies schedules isn't deployed; they apply on the next update.")
    last = d["last_applied"]
    if last:
        failed = [x for x in last if x.get("outcome") == "failed"]
        st.caption(
            f"Last applied {_when(last[0].get('event_at'))}."
            + (
                f" Couldn't change: {', '.join(sorted({str(x.get('entity_id')) for x in failed}))}."
                if failed
                else ""
            )
        )


def _updates_tab(m: Any) -> None:
    st.caption(
        "New code is deployed with `make upgrade` by whoever installed Gaia; then apply it here. Everything else "
        "is in the app."
    )
    try:
        u = m.updates()
    except Exception as e:
        st.error(_err(e))
        return
    _table(
        pd.DataFrame(
            [
                {
                    "Module": r["module"],
                    "Installed": r["installed_version"] or "-",
                    "This code": r["code_version"],
                    "Pending changes": ", ".join(r["pending"])
                    or ("new version" if r["code_newer"] else "none"),
                }
                for r in u["modules"]
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    if u["schedules_drift"]:
        st.info("Schedules differ from saved: Apply update re-applies them.")
    core = next(r for r in u["modules"] if r["module"] == "core")
    if core.get("audit_admin"):
        st.warning(
            "This update changes the audit tables, which only the audit admin group can change. Ask an audit "
            "admin to open the gaia-core-setup job in Databricks (Jobs) and press Run now, then come back here."
        )
    last = m.last_setup_run("core")
    if last:
        state = {"queued": "waiting", "running": "running", "done": "finished", "failed": "failed"}
        st.caption(
            f"Last Core setup run {last['run_id']} ({_when(last.get('at'))}): "
            f"{state.get(last['state'], 'started')}" + (f". {last['detail']}" if last.get("detail") else "")
        )
    todo = [r["module"] for r in u["modules"] if r["needs_update"]]
    row, end = button_row("updates", right=True)
    if core["needs_update"] or u["schedules_drift"]:
        if row.button("Apply update", type="primary", key="apply_core") and _guard(
            m.apply_update, "core", force=not core["needs_update"]
        ):
            st.info("Core is updating. When it's done, Apply update again to update the modules.")
    elif todo:
        st.caption("Core is up to date. Apply update again to update the modules.")
        if row.button("Apply update", type="primary", key="apply_mods"):
            for mod in todo:
                _guard(m.apply_update, mod)
    else:
        st.success("Everything is up to date.")
    with end.popover("Run setup again"):
        st.caption("For repair: runs a module's setup job even when nothing is pending.")
        mod = st.selectbox("Module", [r["module"] for r in u["modules"]], key="repair_mod")
        if st.button("Run setup", key="repair_go"):
            _guard(m.apply_update, mod, force=True)


def _finish_setup(m: Any) -> None:
    st.markdown(f'<div class="gaia-brand">{brand.mark(40)}</div>', unsafe_allow_html=True)
    st.markdown("### Finish setting up Gaia")
    st.write(
        "Gaia's own tables aren't there yet, so there's nothing to show. Core setup creates them. The installer "
        "normally runs it; if it didn't finish, an admin can run it here."
    )
    if not m.can_finish_setup():
        st.info("Ask your Gaia admin to finish setup.")
        return
    if button_row("finish-setup").button("Finish setup", type="primary", key="finish_setup"):
        run = _guard(m.finish_setup)
        if run:
            st.session_state["setup_run"] = run
    if st.session_state.get("setup_run"):
        st.info("Setup is running. This takes a few minutes; reload when it's done.")


def _owners_tab(m: Any) -> None:
    o = m.ownership()
    st.markdown(
        "Group tables into **business domains**. Each domain names the **accountable owner** (the business "
        "leader answerable for the data, who doesn't need Databricks) and its **stewards** (the people or "
        "Databricks groups who decide in Gaia for that owner). Owner decisions go to the stewards."
    )
    covered = o["tables"] - len(o["uncovered"])
    st.caption(
        f"{covered} of {o['tables']} tables have a domain. Tables without one go to their catalog owner, "
        "then to the Gaia admin. Put more specific patterns first: the first match wins."
    )
    rows = [
        {**d, "tables": ", ".join(d["tables"]), "stewards": list(d["stewards"])} for d in o["domains"]
    ] or [{"name": "", "tables": "", "owner": "", "owner_email": "", "stewards": []}]
    try:
        people = _option_list("principals")
    except Exception:
        people = []
    people = sorted({*people, *(s for d in o["domains"] for s in d["stewards"])}, key=str.lower)
    with st.form("owners", border=False):
        edited = st.data_editor(
            pd.DataFrame(rows, columns=["name", "tables", "owner", "owner_email", "stewards"]),
            num_rows="dynamic",
            width="stretch",
            hide_index=True,
            column_config={
                "name": st.column_config.TextColumn(
                    "Domain", help="Business unit or data domain, like Finance."
                ),
                "tables": st.column_config.TextColumn(
                    "Tables", help="Comma-separated patterns, like gaia_demo.pos.*", width="medium"
                ),
                "owner": st.column_config.TextColumn(
                    "Accountable owner", help="Name and title, like Dana Lee, VP Finance."
                ),
                "owner_email": st.column_config.TextColumn("Owner email"),
                "stewards": st.column_config.MultiselectColumn(
                    "Stewards",
                    help="Databricks users or groups who decide in Gaia.",
                    options=people,
                    accept_new_options=True,
                    width="medium",
                ),
            },
        )
        note = st.text_input("Note (optional)", key="owners_note", placeholder="Why this change")
        saved = st.form_submit_button("Save domains", type="primary")
    if saved:
        try:
            with st.spinner("Saving domains…"):
                moved = m.save_ownership(edited.fillna("").to_dict("records"), note)
        except settings_svc.SettingsError as e:
            st.error("Check the domains: " + "; ".join(e.fields.values() or [str(e)]))
        except (PermissionError, ValueError) as e:
            st.error(_err(e))
        else:
            st.success(f"Saved. {moved} waiting decision(s) moved to their stewards." if moved else "Saved.")
    if o["uncovered"]:
        with st.expander(f"Tables without a domain ({len(o['uncovered'])})"):
            st.code("\n".join(o["uncovered"]), language=None)


SCHEDULES = {
    "0 0 5 * * ?": "Every day at 05:00",
    "0 0 * * * ?": "Every hour",
    "0 0 */6 * * ?": "Every 6 hours",
    "0 0 5 ? * MON-FRI": "Weekdays at 05:00",
    "0 0 5 ? * MON": "Mondays at 05:00",
}
PROD_MODE = {
    "auto": "Automatic: Git if a repository is set, else Gaia",
    "git": "Pull request; your CI/CD releases",
    "git_then_gaia": "Pull request; Gaia deploys the merged code",
    "gaia": "No Git: Gaia deploys after approval",
}
TIMEZONES = [
    "UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Toronto", "America/Sao_Paulo", "Europe/London", "Europe/Paris", "Europe/Berlin",
    "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney",
]  # fmt: skip


def _pipelines_settings(m: Any, cfg: Any, saved: dict[str, Any]) -> None:
    def body() -> dict[str, Any]:
        p = cfg.pipelines
        modes: list[str] = list(PROD_MODE)
        mode = st.selectbox(
            "How code reaches production",
            modes,
            modes.index(p.prod_deploy or "auto"),
            key="pl_mode",
            format_func=lambda x: PROD_MODE[x],
        )
        out: dict[str, Any] = {
            "prod_deploy": None if mode == "auto" else mode,
            "git_remote": p.git_remote,
            "release_branch": p.release_branch,
            "git_token_secret": p.git_token_secret,
        }
        if mode != "gaia":
            c = st.columns([3, 1])
            out["git_remote"] = c[0].text_input(
                "Git repository",
                p.git_remote,
                key="pl_git",
                placeholder="https://github.com/acme/data-pipelines",
            )
            out["release_branch"] = c[1].text_input("Release branch", p.release_branch, key="pl_branch")
            if out["git_remote"]:  # a token only matters once there is a repository
                out["git_token_secret"] = _secret_ref(
                    "Token that opens pull requests", p.git_token_secret, "pl_tok"
                )
        g2 = st.columns(2)
        out["dev_schema"] = _pick(
            "Dev tables go to",
            "schemas",
            p.dev_schema,
            "pl_dev",
            blank="Same as Mapping's schema",
            where=g2[0],
        )
        out["prod_schema"] = _pick(
            "Production tables go to", "schemas", p.prod_schema, "pl_prod", blank="Not set", where=g2[1]
        )
        out["run_as_dev"] = _pick(
            "Dev runs as (service principal)",
            "service_principals",
            p.run_as_dev,
            "pl_rdev",
            blank="The deployer",
            where=g2[0],
        )
        out["run_as_prod"] = _pick(
            "Production runs as (service principal)",
            "service_principals",
            p.run_as_prod,
            "pl_rprod",
            blank="The deployer",
            where=g2[1],
        )
        scheds = list(dict.fromkeys([p.schedule, *SCHEDULES]))
        out["schedule"] = g2[0].selectbox(
            "Schedule",
            scheds,
            scheds.index(p.schedule),
            key="pl_sched",
            accept_new_options=True,
            format_func=lambda x: SCHEDULES.get(x, f"Custom (Quartz): {x}"),
            help="Pick one, or type a Quartz cron expression.",
        )
        zones = list(dict.fromkeys([p.timezone, *TIMEZONES]))
        out["timezone"] = g2[1].selectbox(
            "Time zone", zones, zones.index(p.timezone), key="pl_tz", accept_new_options=True
        )
        actions: list[str] = list(PIPE_ACTION)
        out["error_action"] = g2[0].selectbox(
            "When a row breaks an error rule",
            actions,
            actions.index(p.error_action),
            key="pl_err",
            format_func=lambda x: PIPE_ACTION[x],
        )
        styles: list[str] = ["sdp", "sql_job"]
        out["style"] = g2[1].selectbox(
            "Build as",
            styles,
            styles.index(p.style),
            key="pl_style",
            format_func=lambda x: {"sdp": "Declarative pipelines", "sql_job": "SQL job tasks"}[x],
        )
        out["monthly_cost_alert"] = float(
            g2[0].number_input(
                "Alert at monthly cost (USD)", 0.0, None, float(p.monthly_cost_alert), 50.0, key="pl_cost"
            )
        )
        out["dbu_price"] = float(
            g2[1].number_input(
                "Price per DBU (USD, estimate)", 0.0, None, float(p.dbu_price), 0.05, key="pl_dbu"
            )
        )
        out["workspace_path"] = st.text_input("Bundle files live in", p.workspace_path, key="pl_path")
        out["quarantine_retention_days"] = int(
            st.number_input(
                "Keep quarantined rows (days)", 1, 2190, int(p.quarantine_retention_days), key="pl_qdays"
            )
        )
        out["file_drops"] = _rows_editor(
            "Files landing in a volume",
            [d.model_dump() for d in p.file_drops],
            {
                "name": st.column_config.TextColumn("Bronze table", required=True),
                "path": st.column_config.TextColumn(
                    "Volume path", help="/Volumes/<catalog>/<schema>/<volume>/<folder>"
                ),
                "format": st.column_config.SelectboxColumn("Format", options=["csv", "json", "parquet"]),
                "feeds": st.column_config.TextColumn("Feeds (targets, comma-separated)"),
            },
            "pl_drops",
        )
        out["external_sources"] = _rows_editor(
            "Sources not in Unity Catalog yet",
            [x.model_dump() for x in p.external_sources],
            {
                "name": st.column_config.TextColumn("Name", required=True),
                "system": st.column_config.TextColumn("System"),
                "landing_table": st.column_config.TextColumn("Lands in (catalog.schema.table)"),
                "feeds": st.column_config.TextColumn("Feeds (targets, comma-separated)"),
                "note": st.column_config.TextColumn("Note"),
            },
            "pl_ext",
        )
        out["promotion_second_person"] = st.toggle(
            "A second engineer promotes to production",
            bool(p.promotion_second_person),
            key="pl_2p",
            help="On (recommended): the engineer who approved the code can't promote it. Off is for a one-engineer "
            "team; each self-promotion is then listed under Approval exceptions.",
        )
        return out

    _settings_form(m, "pipelines", "Pipelines", saved, body)


SETTINGS_TABS = ["Tables", "People", "AI & privacy", "Modules", "Schedules & alerts", "Advanced"]


def _settings_layout(section: str | None, m: AppModel, s: dict[str, Any]) -> dict[str, Any]:
    """Six tabs (D-175). Returns the place each group of settings is drawn, by its own name."""
    top = dict(zip(SETTINGS_TABS, st.tabs(SETTINGS_TABS, default=section), strict=True))
    where: dict[str, Any] = {"Scope": top["Tables"]}
    people = ["Roles", "Business owners"]
    where |= zip(
        ["People & roles", "Business owners"],
        top["People"].tabs(people, default="Business owners" if section == "People" else None),
        strict=True,
    )
    where |= zip(
        ["AI models", "Privacy"], top["AI & privacy"].tabs(["Models and budget", "Privacy"]), strict=True
    )
    with top["Modules"]:
        where["Modules"] = st.container()
        st.markdown('<div class="gaia-section">Module settings</div>', unsafe_allow_html=True)
        for name, label in (
            ("Quality", "Data quality"),
            ("Mapping & KPIs", "Mapping and KPIs"),
            ("Pipelines", "Pipelines"),
            ("Governance", "Governance"),
        ):
            where[name] = st.expander(label)
        where["Deploy"] = st.expander("Set when Gaia was installed")
    where |= zip(
        ["Schedules", "Notifications"], top["Schedules & alerts"].tabs(["Schedules", "Alerts"]), strict=True
    )
    advanced = ["Updates", "Grants", "Review & publishing", "Reading data", "Audit & logs", "History"]
    where |= zip(advanced, top["Advanced"].tabs(advanced), strict=True)
    return where


def settings() -> None:
    m = _model()
    _header(
        "Settings",
        "Gaia works with the defaults. Change only what you need; jobs use it from their next run.",
    )
    try:
        s = m.settings()
    except PermissionError:
        st.info("Only Gaia admins see settings.")
        return
    cfg = s["cfg"]
    saved = s["saved"]
    goal = _from_goal("Settings")
    section = {"scope": "Tables", "modules": "Modules", "owners": "People"}.get(str(goal.get("section")))
    if goal["_fresh"] and goal.get("include"):
        st.session_state["scope_seed"] = [*cfg.scope.include, *[str(p) for p in goal["include"]]]
        st.session_state.pop("scope_sel", None)
        st.info("Your goal's tables are ticked below, not saved yet. Check the preview, then save.")
    tab = _settings_layout(section, m, s)
    with tab["Scope"]:
        _scope_tab(m, s)
    with tab["Reading data"]:

        def context() -> dict[str, Any]:
            c = st.columns(2)
            return {
                "query_history_days": int(
                    c[0].number_input("Days of query history to read", 1, 365, cfg.context.query_history_days)
                ),
                "lineage_hops": int(c[1].number_input("Lineage hops", 0, 3, cfg.context.lineage_hops)),
                "query_history_table": _pick(
                    "Query history table",
                    "tables",
                    cfg.context.query_history_table,
                    "ctx_qh",
                    blank="system.query.history (default)",
                    help="Leave on the default unless your query history is copied to another table.",
                ),
            }

        _settings_form(m, "context", "Query history and lineage", saved, context)
    with tab["Review & publishing"]:

        def review() -> dict[str, Any]:
            c = st.columns(2)
            return {
                "high_confidence": c[0].slider(
                    "Confident enough for bulk review", 0.5, 1.0, cfg.review.high_confidence, 0.01
                ),
                "bulk_approve_min_confidence": c[1].slider(
                    "Lowest confidence for bulk approve",
                    0.5,
                    1.0,
                    cfg.review.bulk_approve_min_confidence,
                    0.01,
                ),
                "owner_threshold": c[0].slider(
                    "Below this, send to the business owner", 0.0, 1.0, cfg.review.owner_threshold, 0.01
                ),
                "close_alternative_gap": c[1].slider(
                    "Two answers this close count as ambiguous",
                    0.0,
                    0.5,
                    cfg.review.close_alternative_gap,
                    0.01,
                ),
            }

        _settings_form(m, "review", "Review thresholds", saved, review)

        def publish() -> dict[str, Any]:
            modes = ["auto_on_approve", "manual"]
            return {
                "mode": st.radio(
                    "Publish approved items",
                    modes,
                    modes.index(cfg.publish.mode),
                    format_func={
                        "auto_on_approve": "Right after approval",
                        "manual": "Only when I run Publish",
                    }.get,
                    horizontal=True,
                ),
                "comment_template": st.text_input("Catalog comment format", cfg.publish.comment_template),
                "write_tags": st.toggle("Also write tags", cfg.publish.write_tags),
                "governed_mode": st.toggle(
                    "Governed mode: only Gaia changes comments", cfg.publish.governed_mode
                ),
                "overwrite_existing_column_comments": st.toggle(
                    "Replace column comments someone else wrote",
                    cfg.publish.overwrite_existing_column_comments,
                    help="Off: the first publish keeps a column comment that is already there.",
                ),
                "batch_size": int(
                    st.number_input(
                        "Items written per batch", 1, 1000, int(cfg.publish.batch_size), key="pub_batch"
                    )
                ),
            }

        _settings_form(m, "publish", "Publishing", saved, publish)

        def descriptions() -> dict[str, Any]:
            d = cfg.descriptions
            out = {
                "draft": st.toggle(
                    "AI drafts a description for each table",
                    d.draft,
                    help="Drafted with the column meanings. People approve, edit or reject each one.",
                ),
                "write_to_catalog": st.toggle(
                    "Write approved descriptions to Unity Catalog as the table comment", d.write_to_catalog
                ),
            }
            out["overwrite_existing"] = (
                st.toggle(
                    "Replace table comments Gaia didn't write",
                    d.overwrite_existing,
                    help="Off: a table that already has a comment keeps it, and the description stays in Gaia.",
                )
                if out["write_to_catalog"]
                else d.overwrite_existing
            )
            return out

        _settings_form(m, "descriptions", "Table descriptions", saved, descriptions)

        def keys() -> dict[str, Any]:
            return {
                "propose": st.toggle(
                    "Work out primary keys and relationships",
                    cfg.keys.propose,
                    help="From column meanings, past joins and row counts. People approve or reject each one.",
                ),
                "write_to_catalog": st.toggle(
                    "Declare approved ones in Unity Catalog",
                    cfg.keys.write_to_catalog,
                    help="Key columns become NOT NULL, so a load that leaves the key blank fails. Gaia's jobs "
                    "need to own the table or have MANAGE on it.",
                ),
            }

        _settings_form(m, "keys", "Keys and relationships", saved, keys)
    with tab["AI models"]:

        def llm() -> dict[str, Any]:
            c = st.columns(2)
            fmts = ["none", "json_object", "json_schema"]
            return {
                "chat_endpoint": _pick(
                    "Chat model endpoint", "chat_endpoints", cfg.llm.chat_endpoint, "llm_chat", where=c[0]
                ),
                "embed_endpoint": _pick(
                    "Embedding model endpoint",
                    "embed_endpoints",
                    cfg.llm.embed_endpoint,
                    "llm_embed",
                    blank="None",
                    where=c[1],
                ),
                "max_tokens_per_run": int(
                    c[0].number_input(
                        "AI budget per run (tokens)", 1000, None, cfg.llm.max_tokens_per_run, 100000
                    )
                ),
                "max_tokens_per_month": int(
                    c[1].number_input(
                        "AI budget per month (tokens)", 1000, None, cfg.llm.max_tokens_per_month, 1000000
                    )
                ),
                "concurrency": int(c[0].number_input("Model calls at once", 1, 16, cfg.llm.concurrency)),
                "response_format": c[1].selectbox(
                    "Structured output",
                    fmts,
                    fmts.index(cfg.llm.response_format),
                    help="Keep 'none' for Claude endpoints. Gaia checks the JSON itself.",
                ),
                "max_columns_per_call": int(
                    c[0].number_input("Columns per model call", 1, 500, int(cfg.llm.max_columns_per_call))
                ),
                "cost_per_1k_input": float(
                    c[1].number_input(
                        "Cost per 1,000 input tokens (USD)",
                        0.0,
                        None,
                        float(cfg.llm.cost_per_1k_input),
                        0.001,
                        format="%.4f",
                    )
                ),
                "cost_per_1k_output": float(
                    c[0].number_input(
                        "Cost per 1,000 output tokens (USD)",
                        0.0,
                        None,
                        float(cfg.llm.cost_per_1k_output),
                        0.001,
                        format="%.4f",
                    )
                ),
            }

        def test(values: dict[str, Any]) -> None:
            res = _guard(m.test_endpoints, values["chat_endpoint"], values["embed_endpoint"])
            for name, outcome in (res or {}).items():
                (st.success if outcome.startswith("ok") else st.error)(f"{name}: {outcome}")

        _settings_form(m, "llm", "Models and AI budget", saved, llm, extra=("Test connection", test))
        st.caption("The lists come from the workspace's Serving page. Test before saving.")

    with tab["Reading data"]:

        def profile_s() -> dict[str, Any]:
            pr = cfg.profile
            c = st.columns(3)
            return {
                "max_rows": int(
                    c[0].number_input("Profile at most (rows)", 1000, None, int(pr.max_rows), 100000)
                ),
                "top_k_values": int(
                    c[1].number_input("Top values kept per column", 0, 20, int(pr.top_k_values))
                ),
                "exact_distinct_max_rows": int(
                    c[2].number_input(
                        "Exact distinct counts up to (rows)",
                        1000,
                        None,
                        int(pr.exact_distinct_max_rows),
                        100000,
                    )
                ),
            }

        _settings_form(m, "profile", "Profiling", saved, profile_s)
    with tab["Privacy"]:

        def privacy() -> dict[str, Any]:
            pv = cfg.privacy
            send = st.toggle("Send sample values to the model", pv.send_samples, key="pv_send")
            tags = list(pv.honor_platform_pii_tags)
            out: dict[str, Any] = {
                "send_samples": send,
                "max_sample_values": pv.max_sample_values,
                "masking_off_max_hours": int(
                    st.number_input(
                        "Masking can be off for at most (hours)",
                        1,
                        168,
                        int(pv.masking_off_max_hours),
                        key="pv_maxoff",
                        help="An admin who turns masking off picks a time limit up to this.",
                    )
                ),
                "honor_platform_pii_tags": st.multiselect(
                    "Tags that mark a column as personal",
                    list(dict.fromkeys([*tags, "pii", "sensitive", "confidential", "personal_data"])),
                    tags,
                    accept_new_options=True,
                    key="pv_tags",
                    help="Columns with these Unity Catalog tags are treated as personal data.",
                ),
            }
            out["data_viewer_group"] = _pick(
                "Group that may read Gaia's copies of personal data",
                "principals",
                pv.data_viewer_group,
                "pv_viewers",
                blank="None",
                help="Only changes the grant script; run it in Settings → Advanced → Grants.",
            )
            if send:
                out["max_sample_values"] = int(
                    st.number_input("Sample values per column", 0, 20, pv.max_sample_values, key="pv_n")
                )
            else:
                st.caption("Only column names and statistics go to the model.")
            return out

        _settings_form(m, "privacy", "Privacy", saved, privacy)
        _masking_card(m)
    with tab["Audit & logs"]:

        def audit_s() -> dict[str, Any]:
            base = m.base_cfg.audit
            if base.legal_hold:
                st.info("The legal hold was turned on when Gaia was installed and can't be lifted here.")
            return {
                "legal_hold": st.toggle(
                    "Legal hold: keep all history",
                    bool(base.legal_hold or cfg.audit.legal_hold),
                    key="au_hold",
                    disabled=bool(base.legal_hold),
                    help="While on, Gaia won't delete module tables, reset a demo, or delete archives.",
                ),
                "history_retention_days": int(
                    st.number_input(
                        "Keep profile and KPI-observation history (days)",
                        30,
                        3650,
                        int(cfg.audit.history_retention_days),
                        key="au_hist",
                        help="What Gaia saw when it drafted something. The latest snapshot is always kept.",
                    )
                ),
                "run_timeout_hours": int(
                    st.number_input(
                        "Report a job still running after (hours)",
                        1,
                        168,
                        int(cfg.audit.run_timeout_hours),
                        key="au_timeout",
                    )
                ),
                "auditor_group": _pick(
                    "Auditor group (read only)",
                    "principals",
                    cfg.audit.auditor_group,
                    "au_auditors",
                    blank="None",
                    help="Only changes the grant script; run it in Settings → Advanced → Grants.",
                ),
                "known_principals": _lines(
                    st.text_area(
                        "Principals allowed to write audit tables directly (one per line)",
                        "\n".join(cfg.audit.known_principals),
                        height=80,
                        key="au_known",
                        help="Writes by anyone else are findings. A change is announced on the review webhook "
                        "and listed in the next audit check.",
                    )
                ),
                "reconcile_since": st.text_input(
                    "Check items against the audit log from (UTC time, blank for everything)",
                    cfg.audit.reconcile_since,
                    key="au_since",
                    help="A change is announced on the review webhook and listed in the next audit check.",
                ),
            }

        st.caption(
            "Audit, AI-call, job-run and settings history is kept for 6 years. A change here needs a note. "
            + m.audit_status()
        )
        _settings_form(m, "audit", "Audit and legal hold", saved, audit_s)

        def logs_s() -> dict[str, Any]:
            levels = ["DEBUG", "INFO", "WARNING", "ERROR"]
            c = st.columns(2)
            return {
                "level": c[0].selectbox(
                    "Kept in Gaia's app log", levels, levels.index(cfg.logs.level), key="lg_level"
                ),
                "console_level": c[1].selectbox(
                    "Shown in the job output", levels, levels.index(cfg.logs.console_level), key="lg_console"
                ),
            }

        _settings_form(m, "logs", "App logs", saved, logs_s)
        _approval_exceptions(m)
        _delta_retention(m)
    with tab["Quality"]:

        def quality_s() -> dict[str, Any]:
            c = st.columns(2)
            q = cfg.quality
            return {
                "max_dryrun_fail_rate": c[0].slider(
                    "Flag a draft rule that fails more than", 0.0, 1.0, q.max_dryrun_fail_rate, 0.01
                ),
                "anomaly_z": c[1].number_input("Anomaly sensitivity (z-score)", 1.0, 10.0, q.anomaly_z, 0.5),
                "anomaly_window_runs": int(
                    c[0].number_input("Runs of history to compare", 3, 60, q.anomaly_window_runs)
                ),
                "monitor_min_history": int(
                    c[1].number_input("Runs needed before anomaly checks start", 1, 30, q.monitor_min_history)
                ),
                "default_freshness_hours": c[0].number_input(
                    "Data is stale after (hours)", 1.0, 720.0, q.default_freshness_hours
                ),
                "score_weights": _weights("Health score weights", dict(q.score_weights), "qw"),
            }

        _settings_form(m, "quality", "Quality thresholds", saved, quality_s)
    with tab["Mapping & KPIs"]:

        def mapping_s() -> dict[str, Any]:
            modes = ["table", "view", "merge"]
            return {
                "target_schema": _pick(
                    "Write mapped tables to",
                    "schemas",
                    cfg.mapping.target_schema,
                    "map_schema",
                    blank="Not set",
                ),
                "write_mode": st.radio(
                    "Write as", modes, modes.index(cfg.mapping.write_mode), horizontal=True
                ),
                "row_count_tolerance": st.slider(
                    "Allowed row count difference in checks", 0.0, 0.5, cfg.mapping.row_count_tolerance, 0.01
                ),
                "sample_rows": int(
                    st.number_input(
                        "Sample rows in checks", 1, 100000, int(cfg.mapping.sample_rows), key="mp_sample"
                    )
                ),
                "reconcile_tolerance": float(
                    st.number_input(
                        "Allowed difference in reconciled amounts (share)",
                        0.0,
                        0.5,
                        float(cfg.mapping.reconcile_tolerance),
                        0.001,
                        format="%.4f",
                        key="mp_rtol",
                    )
                ),
                "reconcile_sample": int(
                    st.number_input(
                        "Rows compared by key in reconciliation",
                        1,
                        1000,
                        int(cfg.mapping.reconcile_sample),
                        key="mp_rs",
                    )
                ),
                "candidate_weights": _weights(
                    "How mapping candidates are scored", dict(cfg.mapping.candidate_weights), "mw"
                ),
            }

        _settings_form(m, "mapping", "Mapping", saved, mapping_s)

        def semantics_s() -> dict[str, Any]:
            sem = cfg.semantics
            pb, tb = sem.powerbi, sem.tableau
            out: dict[str, Any] = {
                "metric_view_schema": _pick(
                    "Publish metric views to",
                    "schemas",
                    sem.metric_view_schema,
                    "sem_schema",
                    blank="Not set",
                ),
                "min_usage": int(
                    st.number_input(
                        "Uses before a query pattern counts as a KPI", 1, 100, sem.min_usage, key="sem_use"
                    )
                ),
                "group_by": st.radio(
                    "One metric view per",
                    ["fact_table", "subject_area"],
                    ["fact_table", "subject_area"].index(sem.group_by),
                    format_func={"fact_table": "Fact table", "subject_area": "Subject area"}.get,
                    horizontal=True,
                    key="sem_group",
                ),
                "view_name_template": st.text_input(
                    "Metric view name", sem.view_name_template, key="sem_tpl", help="Must contain {table}."
                ),
                "bi_table_map": _bi_map(sem.bi_table_map),
                "aibi_dashboards": False,
                "powerbi": {**pb.model_dump(), "enabled": False},
                "tableau": {**tb.model_dump(), "enabled": False},
            }
            bi = st.toggle(
                "Read KPI definitions from BI tools",
                sem.aibi_dashboards or pb.enabled or tb.enabled,
                key="sem_bi",
                help="Gaia compares the KPIs in your reports with the ones it finds in query history.",
            )
            if not bi:
                return out
            c = st.columns(3)
            out["aibi_dashboards"] = c[0].toggle("AI/BI dashboards", sem.aibi_dashboards, key="sem_aibi")
            pb_on = c[1].toggle("Power BI", pb.enabled, key="pb_on")
            tb_on = c[2].toggle("Tableau", tb.enabled, key="tb_on")
            if pb_on:
                st.markdown("<div class='gaia-tag'>Power BI</div>", unsafe_allow_html=True)
                pc = st.columns(2)
                ref = _secret_ref(
                    "Client secret",
                    f"{{{{secrets/{pb.secret_scope}/{pb.secret_key}}}}}" if pb.secret_scope else "",
                    "pb_secret",
                )
                m_ = SECRET_RE.match(ref)
                out["powerbi"] = {
                    **pb.model_dump(),
                    "enabled": True,
                    "tenant_id": pc[0].text_input("Tenant id", pb.tenant_id, key="pb_tenant"),
                    "client_id": pc[1].text_input("Client id", pb.client_id, key="pb_client"),
                    "workspace_ids": _lines(
                        st.text_area(
                            "Workspace ids (one per line)",
                            "\n".join(pb.workspace_ids),
                            height=80,
                            key="pb_ws",
                        )
                    ),
                    "secret_scope": m_.group(1) if m_ else "",
                    "secret_key": m_.group(2) if m_ else "",
                }
            if tb_on:
                st.markdown("<div class='gaia-tag'>Tableau</div>", unsafe_allow_html=True)
                c = st.columns(3)
                server = c[0].text_input(
                    "Server", tb.server, key="tb_server", placeholder="https://tableau.acme.com"
                )
                site = c[1].text_input("Site", tb.site, key="tb_site")
                pat = c[2].text_input("Access token name", tb.pat_name, key="tb_pat")
                ref = _secret_ref(
                    "Token",
                    f"{{{{secrets/{tb.secret_scope}/{tb.secret_key}}}}}" if tb.secret_scope else "",
                    "tb_secret",
                )
                m_ = SECRET_RE.match(ref)
                out["tableau"] = {
                    **tb.model_dump(),
                    "enabled": True,
                    "server": server,
                    "site": site,
                    "pat_name": pat,
                    "secret_scope": m_.group(1) if m_ else "",
                    "secret_key": m_.group(2) if m_ else "",
                }
            return out

        _settings_form(m, "semantics", "KPIs and BI tools", saved, semantics_s)
    with tab["Pipelines"]:
        _pipelines_settings(m, cfg, saved)
    with tab["Governance"]:
        _governance_settings(m, cfg, saved)
    with tab["Schedules"]:
        _schedules_tab(m)
    with tab["Notifications"]:
        st.caption(
            "Webhooks are secrets: set the value here and Gaia stores it in Databricks secrets, never in its tables."
        )

        def notify() -> dict[str, Any]:
            hook = _secret_ref("Review digest webhook", cfg.databricks.notify_webhook, "nt_review")
            out = {"notify_webhook": hook, "app_url": cfg.databricks.app_url}
            if hook:
                out["app_url"] = st.text_input(
                    "Link to this app (used in messages)", cfg.databricks.app_url, key="nt_url"
                )
            else:
                st.caption(
                    "No digest is sent. Pick the secret that holds a Teams or Slack webhook to turn it on."
                )
            return out

        _settings_form(m, "databricks", "Review notifications", saved, notify)

        def incidents() -> dict[str, Any]:
            return {"notify_webhook": _secret_ref("Incident webhook", cfg.quality.notify_webhook, "q_hook")}

        _settings_form(m, "quality", "Quality incidents", saved, incidents, key="quality_notify")

        def failures() -> dict[str, Any]:
            emails = st.text_area(
                "Email these people when a Gaia job fails (one per line)",
                "\n".join(cfg.notifications.failure_emails),
                height=80,
                key="nt_fail",
                help="Set on every scheduled Gaia job the next time schedules are applied.",
            )
            return {"failure_emails": _lines(emails)}

        _settings_form(m, "notifications", "Job failure emails", saved, failures)
    with tab["Business owners"]:
        _owners_tab(m)
    with tab["People & roles"]:
        _table(
            _df(s["roles"], ["principal", "role", "scope_pattern", "created_by"]),
            hide_index=True,
            width="stretch",
        )
        with st.form("add_role", border=True):
            st.markdown("**Grant a role**")
            c = st.columns(3)
            who = _pick("User or group", "principals", "", "role_who", where=c[0])
            role = c[1].selectbox("Role", [r.value for r in Role])
            scope_p = c[2].text_input("Tables (pattern)", "*", help="Like sales.*.* or * for everything.")
            why = st.text_input("Why", key="role_why", help="Required. It goes in the audit log.")
            if st.form_submit_button("Grant", type="primary") and who:
                _guard(m.add_role, who, role, scope_p, why)
                _run().clear()
                st.rerun()
        app_roles = [r for r in s["roles"] if r.get("created_by") != "config"]
        if app_roles:
            pick = st.selectbox(
                "Remove a role granted in the app",
                app_roles,
                format_func=lambda r: f"{r['principal']} - {r['role']} on {r['scope_pattern']}",
            )
            why_rm = st.text_input(
                "Why remove it", key="role_rm_why", help="Required. It goes in the audit log."
            )
            if st.button("Remove role"):
                _guard(m.remove_role, pick["principal"], pick["role"], pick["scope_pattern"], why_rm)
                _run().clear()
                st.rerun()
        st.caption("Roles from the install file come back on each setup; roles granted here stay.")
    with tab["Modules"]:
        _modules_tab(m, s)
    with tab["Deploy"]:
        _deploy_only(s)
    with tab["Updates"]:
        _updates_tab(m)
    with tab["Grants"]:
        st.caption(
            f"Grants for Gaia's jobs ({m.job_principal()}) and the review app, for the current scope. "
            "Review them, then run them as a metastore or catalog admin. Gaia runs nothing itself."
        )
        inspect = st.toggle(
            "Include REVOKEs (reads current grants)",
            False,
            key="grants_inspect",
            help="Reads SHOW GRANTS as the app. Governed mode and section 1c use it to list grants to take back.",
        )
        script = m.grant_script(inspect=inspect)
        if inspect and script.startswith("-- " + AppModel.INSPECT_WARNING):
            st.warning(AppModel.INSPECT_WARNING)
        st.code(script, language="sql")
        row = button_row("grants-actions")
        _download(
            row,
            "Download grant script",
            lambda: m.download_grant_script(inspect=inspect),
            "gaia_grants.sql",
            "text/plain",
            key="grants_dl",
        )
        links = m.grant_links()
        for label, url in links.items():
            if label == "Open SQL editor":
                row.link_button(label, url)
        others = {k: v for k, v in links.items() if k != "Open SQL editor"}
        if others:
            st.markdown("**Also check (not SQL)**")
            st.markdown("\n".join(f"- [{k}]({v})" for k, v in others.items()))
        st.caption("Test connection in AI models tests the app's access. Jobs use the grants above.")
    with tab["History"]:
        _history_tab(m)


def _guide() -> str:
    """The user guide: packaged in the wheel, or docs/USER_GUIDE.md in a source checkout."""
    from importlib.resources import files

    packaged = files("gaia.ui").joinpath("USER_GUIDE.md")
    if packaged.is_file():
        return packaged.read_text()
    src = Path(__file__).resolve().parents[3] / "docs" / "USER_GUIDE.md"
    return src.read_text() if src.exists() else "The user guide isn't included in this build."


HOW_IT_WORKS = (
    ("Gaia drafts", "It reads the tables you chose and writes meanings, quality rules, mappings and KPIs."),
    ("You decide", "Approve what's right, fix what's close, reject what's wrong. Home shows what's waiting."),
    ("Gaia publishes and watches", "Approved work goes to Unity Catalog, and Gaia checks it every day."),
)


def help_screen() -> None:
    _header("Help", "How Gaia works in three lines, and the guide for the rest.")
    for col, (i, (title, text)) in zip(st.columns(3), enumerate(HOW_IT_WORKS, start=1), strict=True):
        with col, st.container(border=True, height="stretch"):
            st.markdown(
                f'<div class="gaia-stepno">Step {i}</div><div class="need-title">{title}</div>'
                f'<div class="gaia-meta">{text}</div>',
                unsafe_allow_html=True,
            )
    st.markdown('<div class="gaia-section">Guide</div>', unsafe_allow_html=True)
    text = _guide()
    body = text.split("\n", 1)[1] if text.startswith("# ") else text  # the page header replaces the H1
    intro, *parts = re.split(r"^## ", body, flags=re.M)
    if not parts:
        st.markdown(intro)
        return
    q = st.text_input("Search the guide", placeholder="e.g. row filter").strip().lower()
    shown = [p for p in parts if not q or q in p.lower()]
    if not shown:
        st.caption("Nothing in the guide mentions that.")
    for part in shown:
        head, _, rest = part.partition("\n")
        with st.expander(head.strip()):
            st.markdown(rest)


# Pipelines (spec 12) ---------------------------------------------------------------------------------
PIPE_ACTION = {
    "quarantine": "Keep it aside in a quarantine table",
    "drop": "Drop it",
    "fail": "Stop the load",
    "warn": "Load it and count it",
}
INGEST_LABEL = {
    "unity_catalog": "Already in Unity Catalog",
    "auto_loader": "File drop (Auto Loader)",
    "lakeflow_connect": "Managed connector (later release)",
    "flag": "Not landed yet",
}
CHANGE_LABEL = {
    "new": "First version",
    "compatible": "Compatible change",
    "unchanged": "Same tables, new code",
    "breaking": "Breaking change",
    "drift": "Edit kept from the workspace",
}
DEPLOY_MODE = {
    "git": "Your CI/CD releases to production. Approving a promotion opens a pull request; Gaia never deploys to prod.",
    "git_then_gaia": "Approving a promotion opens a pull request. Once it merges, Gaia deploys exactly the approved code.",
    "gaia": "There's no Git here: Gaia deploys to production once an engineer approves the promotion.",
}
REQUEST_STATE = {"pending": "⏳ Waiting to run", "done": "✅ Done", "failed": "❌ Failed"}


def _pipe_job(
    m: AppModel,
    job: str,
    label: str,
    pid: str,
    *,
    disabled: bool = False,
    help: str = "",
    primary: bool = True,
    where: Any = None,
) -> None:
    if not m.can_run_jobs():
        return
    if (where or st).button(
        label,
        key=f"pj_{job}_{pid}",
        type="primary" if primary else "secondary",
        disabled=disabled,
        help=help or None,
    ):
        try:
            with st.spinner(f"Starting {label.lower()}…"):
                run_id = m.start_pipeline_job(job, pid)
        except (PermissionDenied, PermissionError, ValueError) as e:
            st.error(_err(e))
            return
        if run_id:
            st.success(f"Started: {label}. It runs in the background; press Refresh in a minute.")
        else:
            st.warning(
                "Couldn't start it: the Pipelines jobs aren't deployed, or the app isn't allowed to run them."
            )


def _pipe_request(m: AppModel, pid: str, kind: str, params: dict[str, Any], done: str) -> None:
    try:
        with st.spinner("Recording your approval…"):
            run_id = m.request_pipeline_action(pid, kind, params)
    except Exception as e:  # role and state checks explain themselves
        st.error(_err(e))
        return
    if run_id:
        _done(done)
    st.warning(
        "Approved and recorded, but the gaia-pipe-act job couldn't start. It runs the next time it's started."
    )


def _pipe_report(art: dict[str, Any] | None) -> None:
    rep = json.loads((art or {}).get("validation_report_json") or "{}")
    est = json.loads((art or {}).get("cost_estimate_json") or "{}")
    if not rep and not est:
        st.caption("Not tested yet.")
        return
    a, b, c = st.columns(3)
    a.metric("Dev check", "Passed" if rep.get("ok") else "Not passed" if rep else "-")
    if rep.get("first_run"):
        b.metric("First run", str(rep["first_run"].get("state", "-")).capitalize())
    if est:
        c.metric(
            "Estimated cost",
            f"${float(est.get('monthly_estimate') or 0):,.0f}/mo",
            help=f"Cap ${float(est.get('monthly_cap') or 0):,.0f}/mo. {est.get('basis') or ''}",
        )
    _issues([str(x) for x in rep.get("errors", [])])
    for line in rep.get("reconciliation", []):
        st.caption(f"Reconciliation: {line}")


def pipelines_screen() -> None:
    m = _model()
    _header(
        "Pipelines",
        "Turn approved mappings into production pipelines, with your quality rules checked on every load.",
    )
    goal = _from_goal("Pipelines", "pipelines")
    pls = m.pipelines()
    pid: str | None = None
    if pls:
        names = {p["pipeline_id"]: f"{p.get('subject_area') or p['name']}  ({p['name']})" for p in pls}
        if goal["_fresh"] and goal.get("pipeline") in names:
            st.session_state["pipe_pick"] = goal["pipeline"]
        if st.session_state.get("pipe_pick") not in names:
            st.session_state["pipe_pick"] = pls[0]["pipeline_id"]
        pid = st.selectbox(
            "Pipeline", list(names), format_func=lambda i: names[i], key="pipe_pick", width=420
        )
    d = m.pipeline(pid) if pid else None
    art = d["artifact"] if d else None
    approved = bool(art and art.get("status") in DONE)

    def need_pipeline() -> bool:
        if not d:
            st.info("Draft pipelines first (step 1).", icon=":material/info:")
        return d is not None

    def build() -> None:
        _why(
            "Gaia turns approved mappings into pipeline code: one pipeline per subject area, from the targets' "
            "business domain. Approved quality rules become checks on every load. Nothing is deployed yet."
        )
        _job_step(m, "gaia-pipe-draft", "Draft pipelines")
        if not d:
            return
        st.markdown("**Where the data comes from**")
        st.caption(
            "Sources already in Unity Catalog are read directly; file drops load through Auto Loader. "
            "Anything else needs a landing table first."
        )
        df = _df(d["sources"], ["asset_id", "ingestion_path", "landing_table", "status"])
        if not df.empty:
            df["asset_id"] = df["asset_id"].map(_short)
            df["ingestion_path"] = df["ingestion_path"].map(lambda v: INGEST_LABEL.get(str(v), v))
        _table(df, empty="No sources recorded for this pipeline.")
        _review_list(m, ["pipeline_source"], "wiz_psrc")

    def review() -> None:
        if not need_pipeline():
            return
        assert d is not None and pid is not None
        _why(
            "Read what changed, check the rules applied on every load and the schedule, then approve the code. "
            "Breaking changes (a removed column, a new key, history rules) need the business owner first."
        )
        if art:
            st.markdown(
                f"**Code v{art.get('pipeline_version')}** · "
                f"{CHANGE_LABEL.get(str(art.get('change_class') or 'new'), art.get('change_class'))} · "
                f"{ITEM_STATUS.get(str(art.get('status')), str(art.get('status')))}"
            )
            for r in json.loads(art.get("change_reasons_json") or "[]"):
                st.caption(f"• {r}")
        diff_tab, code_tab, checks_tab, sched_tab = st.tabs(
            ["What changed", "Code", "Checks", "Schedule and cost"]
        )
        code = m.pipeline_code(pid)
        if code["withheld"]:
            st.info(code["withheld"], icon=":material/visibility_off:")
        with diff_tab:
            _diff_view(code["diff"])
        with code_tab:
            _files_view(m, pid, code["files"], key=pid)
        with checks_tab:
            st.caption(
                "Rows that break an error-level rule are kept aside in a quarantine table by default, so data "
                "keeps flowing and nothing slips through quietly. Change the action on any check before approving."
            )
            _review_list(m, ["pipeline_expectation"], "wiz_pexp")
            df = _df(
                d["expectations"], ["dataset", "expectation_name", "expectation_sql", "action", "status"]
            )
            if not df.empty:
                df["action"] = df["action"].map(lambda v: PIPE_ACTION.get(str(v), v))
            _table(df, empty="No checks on this pipeline.")
        with sched_tab:
            row = d["row"]
            a, b = st.columns(2)
            a.metric("Schedule", str(row.get("schedule") or "-"), help=str(row.get("timezone") or ""))
            b.metric("Cost alert", f"${float(row.get('monthly_cost_alert') or 0):,.0f}/mo")
            st.caption("Alerts at 80% and 100% of the monthly cap. Gaia never stops a pipeline over cost.")
            _review_list(m, ["pipeline"], "wiz_pset")
            _pipe_report(art)
        if art and art.get("status") in WAITING:
            with st.container(key=f"g-inset-approve_{pid}"):
                st.markdown('<div class="gaia-cardtitle">Approve this code</div>', unsafe_allow_html=True)
                note = st.text_input("Note (optional)", key=f"pnote_{pid}", width=560)
                reason = st.text_input("Reason to reject", key=f"preason_{pid}", width=560)
                row = st.container(horizontal=True, gap="small")
                if row.button(
                    "Approve code", key=f"papprove_{pid}", type="primary", icon=":material/check:"
                ) and _guard(m.approve, "pipeline_artifact", art["artifact_id"], note=note or None):
                    _done("Approved. Test it in dev next.")
                if row.button("Reject", key=f"preject_{pid}", disabled=not reason.strip()) and _guard(
                    m.reject, "pipeline_artifact", art["artifact_id"], reason
                ):
                    _done("Rejected.")

    def dev() -> None:
        if not need_pipeline():
            return
        assert d is not None and pid is not None
        _why(
            "First a check that writes nothing: Gaia deploys the definition to dev, validates it and estimates "
            "the cost. Once the code is approved, deploy it to dev and run it once; Gaia reconciles row counts."
        )
        row = st.container(horizontal=True, gap="small", vertical_alignment="center")
        _pipe_job(m, "gaia-pipe-validate", "Test without writing data", pid, primary=not approved, where=row)
        _pipe_job(
            m,
            "gaia-pipe-deploy",
            "Deploy to dev and run",
            pid,
            disabled=not approved,
            help="Approve the code first.",
            primary=approved,
            where=row,
        )
        if row.button("Refresh", key=f"pref_dev_{pid}", icon=":material/refresh:", type="tertiary"):
            st.rerun()
        if not m.can_run_jobs():
            st.info("An engineer or admin tests and deploys pipelines.")
        _pipe_report(art)
        ref = d["deployed"].get("dev")
        if ref:
            same = art is not None and ref.code_hash == art.get("code_hash")
            st.caption(
                f"In dev: {'this version' if same else 'an older version'} (workspace pipeline {ref.platform_id})."
            )

    def release() -> None:
        if not need_pipeline():
            return
        assert d is not None and pid is not None
        _why(DEPLOY_MODE.get(d["mode"], ""))
        ref = d["deployed"].get("dev")
        ready = approved and ref is not None and art is not None and ref.code_hash == art.get("code_hash")
        if m.can_run_jobs():
            with st.container(key=f"g-inset-promote_{pid}"):
                st.markdown('<div class="gaia-cardtitle">Promote to production</div>', unsafe_allow_html=True)
                if not ready:
                    st.caption("Approve the code and run this version in dev first.")
                note = st.text_input("Note for the release (optional)", key=f"prnote_{pid}", width=560)
                label = (
                    "Approve and deploy to prod"
                    if d["mode"] == "gaia"
                    else "Approve and open the pull request"
                )
                if st.button(label, key=f"promote_{pid}", type="primary", disabled=not ready):
                    _pipe_request(
                        m, pid, "promote", {"note": note}, "Promotion approved. Gaia is carrying it out."
                    )
        rows = d["deployments"]
        df = _df(rows, ["env", "result", "release_state", "pr_url", "deployed_by", "deployed_at"])
        _table(
            df,
            empty="Not deployed anywhere yet.",
            column_config={"pr_url": st.column_config.LinkColumn("Pull request")},
        )
        if any(r.get("pr_url") and r.get("release_state") in ("pending", "merged") for r in rows):
            _pipe_job(m, "gaia-pipe-release", "Check the pull request now", pid)
            st.caption("Gaia also checks it on a schedule.")

    def watch() -> None:
        if not need_pipeline():
            return
        assert d is not None and pid is not None
        _why(
            "Every run comes back into Gaia: rows loaded, rows kept aside, check results, cost and failures."
        )
        if d["paused"]:
            st.warning(
                "Paused: a source column this pipeline reads is gone. Approve the remap in Mapping, approve the "
                "regenerated code, then resume.",
                icon=":material/pause_circle:",
            )
            if m.can_run_jobs() and st.button("Resume the schedule", key=f"unpause_{pid}", type="primary"):
                _pipe_request(m, pid, "unpause", {}, "Resuming once the source check passes.")
        if button_row(f"pref_{pid}").button("Refresh", key=f"pref_w_{pid}", icon=":material/refresh:"):
            st.rerun()
        st.markdown("**Runs**")
        runs = d["runs"]
        df = _df(
            runs,
            [
                "env",
                "state",
                "started_at",
                "duration_s",
                "rows_upserted",
                "rows_quarantined",
                "rows_dropped",
                "cost_estimate",
                "error",
            ],
        )
        if not df.empty:
            df["state"] = df["state"].map(lambda v: str(v).capitalize())
            df["duration_s"] = pd.to_numeric(df["duration_s"], errors="coerce").map(
                lambda v: "" if pd.isna(v) else f"{v / 60:.1f} min" if v >= 60 else f"{v:.0f} s"
            )
            df["cost_estimate"] = pd.to_numeric(df["cost_estimate"], errors="coerce").map(
                lambda v: "" if pd.isna(v) else f"${v:,.2f}"
            )
            df = df.rename(
                columns={
                    "duration_s": "duration",
                    "rows_upserted": "rows_loaded",
                    "rows_quarantined": "rows_kept_aside",
                }
            )
        _table(df, empty="No runs collected yet. Runs are collected every 6 hours, or from the Jobs screen.")
        st.markdown("**Incidents**")
        if not d["incidents"]:
            st.caption("No incidents.")
        for inc in d["incidents"]:
            label = INCIDENT_STATUS.get(str(inc["status"]), str(inc["status"]).capitalize())
            with st.expander(f"{label} · {inc.get('summary') or inc['kind']}"):
                st.write(f"Likely cause: {inc.get('likely_cause') or '-'}")
                st.write(f"What to do: {inc.get('suggested_action') or '-'}")
                row = button_row(f"pinc_{inc['incident_id']}")
                for nxt in INCIDENT_NEXT.get(str(inc["status"]), []):
                    if _incident_action(m, row, inc, nxt, f"pinc_{inc['incident_id']}_{nxt}"):
                        st.rerun()
        if d["drift"]:
            st.markdown("**Changed outside Gaia**")
            for ev in d["drift"]:
                env = str(ev["entity_id"]).rsplit("@", 1)[-1]
                with st.container(border=True):
                    st.markdown(f"Someone edited the code running in **{env}**.")
                    if m.can_run_jobs():
                        row = button_row(f"drift_{ev['drift_id']}")
                        git_prod = env == "prod" and d["mode"] == "git"
                        if row.button(
                            "Restore the approved code",
                            key=f"restore_{ev['drift_id']}",
                            disabled=git_prod,
                            help="In git mode, revert the change in your repository." if git_prod else None,
                        ):
                            _pipe_request(m, pid, "restore", {"drift_id": ev["drift_id"]}, "Restoring.")
                        if row.button("Keep the edit", key=f"keep_{ev['drift_id']}"):
                            _pipe_request(m, pid, "keep", {"drift_id": ev["drift_id"]}, "Keeping the edit.")
        _full_refresh(m, pid, d)
        if d["requests"]:
            st.markdown("**Approved actions**")
            df = _df(d["requests"], ["kind", "requested_by", "requested_at", "status", "result"])
            if not df.empty:
                df["kind"] = df["kind"].map(lambda v: str(v).replace("_", " ").capitalize())
                df["status"] = df["status"].map(lambda v: REQUEST_STATE.get(str(v), v))
            _table(df)

    _wizard(
        "pipelines",
        m.steps("pipelines"),
        {"build": build, "review": review, "dev": dev, "release": release, "watch": watch},
    )


def _full_refresh(m: AppModel, pid: str, d: dict[str, Any]) -> None:
    tables = [
        r for r in d["datasets"] if r.get("kind") not in ("temp_view",) and r.get("layer") != "validation"
    ]
    if not tables or not (m.can_run_jobs() or m.can_approve_history_loss()):
        return
    with st.expander("Full refresh (rebuild tables from scratch)"):
        st.caption(
            "Gaia never does this on its own. Tables that keep history lose anything the sources no longer hold, "
            "so they also need the business owner's approval, from a second person."
        )
        locked = {str(r["dataset"]) for r in tables if not r.get("resettable")}
        pick = st.multiselect(
            "Tables",
            [str(r["dataset"]) for r in tables],
            format_func=lambda n: n + ("  (keeps history)" if n in locked else ""),
            key=f"fr_pick_{pid}",
        )
        env = st.radio("Where", ["dev", "prod"], horizontal=True, key=f"fr_env_{pid}")
        note = st.text_input("Why", key=f"fr_note_{pid}")
        row = button_row(f"fr_{pid}")
        losing = sorted(set(pick) & locked)
        if (
            losing
            and m.can_approve_history_loss()
            and row.button(f"Accept losing history in {len(losing)} table(s)", key=f"fr_owner_{pid}")
            and _guard(m.approve_refresh_history, pid, losing, note)
        ):
            _done("Recorded. An engineer can run the refresh now.")
        if m.can_run_jobs() and row.button(
            "Run the full refresh", key=f"fr_run_{pid}", type="primary", disabled=not pick or not note.strip()
        ):
            _pipe_request(
                m,
                pid,
                "full_refresh",
                {"datasets": pick, "env": env, "note": note},
                "Full refresh requested.",
            )


def _masking_card(m: AppModel) -> None:
    """Masking off only with a reason and a time limit, and back on by hand or at expiry (D-150)."""
    ms = m.masking_state()
    with st.container(border=True):
        st.markdown("**Masking**")
        if ms.get("on", True):
            st.caption(
                "Personal data is masked before it is shown, stored or sent to the model. Turning masking off "
                "needs a reason and a time limit; it turns back on by itself and every page shows a banner."
            )
            reason = st.text_area("Why masking needs to be off (required)", key="mk_reason")
            top = int(ms.get("max_hours") or 24)
            hours = st.number_input("Turn back on after (hours)", 1, top, min(24, top), key="mk_hours")
            ok = st.checkbox("I have approval to show personal data unmasked", key="mk_ok")
            if (
                button_row("mk-off").button(
                    "Turn masking off", type="primary", disabled=not (ok and reason.strip())
                )
                and _guard(m.turn_masking_off, reason, float(hours)) is not None
            ):
                _run().clear()
                st.rerun()
        else:
            st.warning(
                f"Masking is off until {_when(ms.get('expires_at'))}: {ms.get('reason')} "
                f"(turned off by {ms.get('actor')})."
            )
            note = st.text_input("Note (optional)", key="mk_on_note")
            if (
                button_row("mk-on").button("Turn masking back on", type="primary")
                and _guard(m.turn_masking_on, note) is not None
            ):
                _run().clear()
                st.rerun()
        with st.expander("Recent masking windows"):
            _table(
                _df(
                    m.masking_windows(),
                    ["recorded_at", "state", "actor", "reason", "expires_at", "ended_reason"],
                ),
                empty="Masking hasn't been turned off.",
            )


# --- Audit (auditors and admins, D-144..D-147) --------------------------------------------------------
AUDIT_ENTITY_TYPES = [
    "job",
    "module",
    "settings",
    "role",
    "audit_chain",
    "archive",
    "audit",
    "audit_finding",
    "secret",
    "cli",
    "app",
]
AUDIT_CHANNELS = ["app", "cli", "job", "system"]
AUDIT_OUTCOMES = ["done", "failed", "attempt", "succeeded", "error", "running"]


def _audit_filters(m: AppModel) -> dict[str, Any]:
    """The filter card; values kept in session state so each source shows the same filter."""
    import datetime as dt

    today = pd.Timestamp.now(tz="UTC").date()
    f = st.session_state.setdefault("audit_f", {})
    any_ = "Any"
    with st.container(border=True):
        a, b, c = st.columns(3)
        since = a.date_input("From (UTC)", f.get("since") or today - dt.timedelta(days=30), key="audit_since")
        until = b.date_input("To (UTC)", f.get("until") or today, key="audit_until")
        actor = c.text_input("Person", f.get("actor", ""), key="audit_actor", placeholder="name or email")
        a, b, c = st.columns(3)
        action = a.text_input(
            "Action", f.get("action", ""), key="audit_action", placeholder="approve or platform:*"
        )
        kinds = [any_, *ITEM_TYPES, *AUDIT_ENTITY_TYPES]
        item_type = b.selectbox(
            "Item type",
            kinds,
            index=kinds.index(f["item_type"]) if f.get("item_type") in kinds else 0,
            key="audit_type",
            format_func=lambda k: k if k == any_ else KIND_LABEL.get(k, k.replace("_", " ").capitalize()),
        )
        item_id = c.text_input("Item id", f.get("item_id", ""), key="audit_item")
        a, b, c = st.columns(3)
        chans = [any_, *AUDIT_CHANNELS]
        channel = a.selectbox("Channel", chans, key="audit_channel")
        mods = [any_, "core", *[x for x in m.installed() if x != "core"]]
        module = b.selectbox("Module", mods, key="audit_module")
        outs = [any_, *AUDIT_OUTCOMES]
        outcome = c.selectbox("Outcome", outs, key="audit_outcome")
        left = button_row("audit-filters")
        if left.button("Clear filters", icon=":material/filter_alt_off:"):
            for k in [k for k in st.session_state if str(k).startswith("audit_") and k != "audit_src"]:
                del st.session_state[k]
            st.session_state["audit_f"] = {}
            st.rerun()
    out = {
        "since": since if isinstance(since, dt.date) else None,
        "until": until if isinstance(until, dt.date) else None,
        "actor": actor.strip(),
        "action": action.strip(),
        "item_type": "" if item_type == any_ else item_type,
        "item_id": item_id.strip(),
        "channel": "" if channel == any_ else channel,
        "module": "" if module == any_ else module,
        "outcome": "" if outcome == any_ else outcome,
    }
    st.session_state["audit_f"] = out
    return out


def _audit_source(m: AppModel, src: str, label: str, f: dict[str, Any]) -> None:
    """One audit source: facts, the page of rows, the pager and the downloads."""
    st_key = f"audit_pg_{src}"
    state = st.session_state.setdefault(st_key, {"page": 1, "size": 50, "sort": None, "desc": True})
    try:
        res = m.audit_view(src, f, state["page"], state["size"], state["sort"], state["desc"])
    except ValueError as e:
        st.error(_err(e))
        return
    except Exception as e:  # the view couldn't be logged: nothing is shown (fails closed)
        st.error(
            f"Couldn't record this view, so nothing is shown. An admin may need to finish setup. ({_err(e)})"
        )
        return
    esc = html.escape
    facts = [
        ("Rows", f"{res['total']:,}"),
        ("From", f"{f['since']} (UTC)" if f.get("since") else "Any time"),
        ("To", f"{f['until']} (UTC)" if f.get("until") else "Now"),
        ("Latest", _when(res["last_at"]) if res.get("last_at") else "-"),
    ]
    st.html(
        "<div class='gaia-facts'>"
        + "".join(f"<div><span>{esc(k)}</span><b>{esc(v)}</b></div>" for k, v in facts)
        + "</div>"
    )
    rows = [
        {k: (json.dumps(v, default=str) if isinstance(v, dict | list) else v) for k, v in r.items()}
        for r in res["rows"]
    ]
    _table(pd.DataFrame(rows), empty=f"No {label.lower()} match these filters.", hide_index=True)
    left, right = button_row(f"audit-pager-{src}", right=True)
    if left.button(
        "Previous", key=f"{st_key}_prev", icon=":material/chevron_left:", disabled=res["page"] <= 1
    ):
        state["page"] = max(1, res["page"] - 1)
        st.rerun()
    left.markdown(f"Page {res['page']} of {res['pages']}")
    if left.button(
        "Next", key=f"{st_key}_next", icon=":material/chevron_right:", disabled=res["page"] >= res["pages"]
    ):
        state["page"] = res["page"] + 1
        st.rerun()
    with left.popover("Sort", icon=":material/sort:"):
        cols = [
            c
            for c in res["columns"]
            if c.endswith("_at")
            or c in ("actor", "action", "outcome", "status", "level", "job", "purpose", "what")
        ]
        sort = st.selectbox("Sort by", ["(time)", *cols], key=f"{st_key}_sort")
        desc = st.toggle("Newest first", value=state["desc"], key=f"{st_key}_desc")
        size = st.segmented_control(
            "Rows per page", [25, 50, 100], default=state["size"], key=f"{st_key}_size"
        )
        new = {"sort": None if sort == "(time)" else sort, "desc": desc, "size": int(size or 50)}
        if any(state[k] != v for k, v in new.items()):
            state.update(new, page=1)
            st.rerun()
    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    for fmt, mime in (("csv", "text/csv"), ("json", "application/json")):
        _download(
            right,
            f"Download {fmt.upper()}",
            lambda fmt=fmt: m.audit_download(src, f, fmt),
            f"gaia_audit_{src}_{stamp}.{fmt}",
            mime,
            key=f"{st_key}_dl_{fmt}",
            icon=":material/download:",
            help="Every matching row (no data values). The download is logged with its sha256.",
        )
    openable = [
        r for r in res["rows"] if r.get("entity_type") in ITEM_TYPES and r.get("entity_id") not in (None, "")
    ]
    if openable:
        pick_row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
        choices = list(dict.fromkeys((str(r["entity_type"]), str(r["entity_id"])) for r in openable))
        pick = pick_row.selectbox(
            "Open an item",
            choices,
            format_func=lambda x: f"{KIND_LABEL.get(x[0], x[0])} · {x[1]}",
            key=f"{st_key}_open",
            width=420,
        )
        if pick_row.button("Open", key=f"{st_key}_open_btn"):
            _open_item(pick[0], pick[1])


def _audit_integrity(m: AppModel) -> None:
    try:
        d = m.audit_integrity()
    except Exception as e:
        st.error(f"Couldn't record this view, so nothing is shown. ({_err(e)})")
        return
    esc = html.escape
    lv = d.get("last_verify") or {}
    seals = d.get("seals") or {}
    ms = d.get("masking") or {}
    seal_hash = str(lv.get("last_seal_hash") or seals.get("seal_hash") or "")
    facts = [
        (
            "Last check",
            ("Passed" if lv.get("passed") else f"Failed: {lv.get('problems', '?')} problem(s)")
            if lv
            else "Not run yet",
            _when(lv.get("at")) if lv else "",
        ),
        (
            "Seals",
            f"{seals.get('count', 0)}",
            f"to {_when(seals.get('to_at'))}" if seals.get("to_at") else "",
        ),
        ("Last seal hash", seal_hash[:12] + "…" if seal_hash else "-", seal_hash),
        ("Legal hold", "On" if d.get("legal_hold") else "Off", ""),
        (
            "Masking",
            "On" if ms.get("on", True) else "Off",
            "" if ms.get("on", True) else f"until {_when(ms.get('expires_at'))}",
        ),
        ("Unconfirmed changes", str(len(d.get("unconfirmed") or [])), ""),
    ]
    st.html(
        "<div class='gaia-facts'>"
        + "".join(
            f"<div><span>{esc(k)}</span><b>{esc(v)}</b>"
            + (f"<small>{esc(x)}</small>" if x else "")
            + "</div>"
            for k, v, x in facts
        )
        + "</div>"
    )
    admin = m.is_admin() and not m.read_only()
    if admin:
        row = button_row("audit-run")
        for job, label in (
            ("gaia-core-audit-verify", "Check audit log now"),
            ("gaia-core-audit-archive", "Archive now"),
        ):
            if row.button(label, key=f"btn_{job}"):
                _start(m, job, label)
    st.markdown("**Open findings**")
    found = d.get("open_findings") or []
    _table(_df(found, ["kind", "table", "subject", "detail"]), empty="None.")
    if admin and found:
        _accept_finding(m, found)
    st.markdown("**Accepted findings**")
    _table(_df(d.get("accepted") or [], ["kind", "table", "detail", "acked_by", "acked_at"]), empty="None.")
    st.markdown("**Unconfirmed changes and platform writes**")
    _table(_df(d.get("unconfirmed") or [], ["kind", "detail"]), empty="None.")
    st.markdown("**Daily archive**")
    _table(
        _df(
            d.get("archive") or [],
            ["table", "archived_to", "rows", "last_status", "last_at", "manifest_sha256"],
        ),
        empty="Not archived yet.",
    )
    _check_archive(m)
    st.markdown("**Masking windows**")
    _table(
        _df(
            ms.get("windows") or [], ["recorded_at", "state", "actor", "reason", "expires_at", "ended_reason"]
        ),
        empty="Masking hasn't been turned off.",
    )
    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    _download(
        button_row("audit-integrity-dl"),
        "Download JSON",
        lambda: m.audit_download("integrity", {}, "json"),
        f"gaia_audit_integrity_{stamp}.json",
        "application/json",
        key="audit_integrity_dl",
        icon=":material/download:",
    )


def _accept_finding(m: AppModel, found: list[dict[str, Any]]) -> None:
    with button_row("audit-accept").popover("Accept…", icon=":material/task_alt:"):
        pick = st.selectbox(
            "Finding",
            found,
            format_func=lambda f: f"{f.get('kind')} · {f.get('subject') or f.get('table')}",
            key="ack_pick",
        )
        reason = st.text_area("Why is it accepted? (goes in the audit log)", key="ack_reason", height=80)
        if st.button("Accept finding", type="primary", key="ack_go", disabled=not reason.strip()):
            try:
                with st.spinner("Checking the audit log again…"):
                    m.acknowledge_finding(str(pick.get("finding_id") or ""), reason)
            except (PermissionDenied, PermissionError, ValueError) as e:
                st.error(_err(e))
            else:
                st.toast("Finding accepted.", icon=":material/check_circle:")
                _run().clear()
                st.rerun()


def _check_archive(m: AppModel) -> None:
    try:
        a = m.archive_manifests()
    except Exception as e:
        st.caption(_err(e))
        return
    if a["note"]:
        st.caption(a["note"])
        return
    if not a["manifests"]:
        return
    row = st.container(
        horizontal=True, gap="small", vertical_alignment="bottom", key="g-btnrow-archive-check"
    )
    pick = row.selectbox("Archive day", a["manifests"], key="arch_pick", width=320)
    if row.button("Check files", key="arch_check"):
        try:
            with st.spinner("Checking the archive files…"):
                res = m.verify_archive(pick)
        except (PermissionDenied, PermissionError, ValueError) as e:
            st.error(_err(e))
            return
        if res["ok"]:
            st.success(f"{pick}: every file matches its manifest and seal.")
        else:
            st.error(f"{pick}: {len(res['problems'])} problem(s).")
            st.markdown("\n".join(f"- {html.escape(p)}" for p in res["problems"][:20]))


def audit_screen() -> None:
    m = _model()
    _header(
        "Audit",
        "Who did what, when, and through which channel. Times are UTC. The audit log never shows data values.",
    )
    if not m.can_audit():
        with contextlib.suppress(PermissionError):
            m.audit_view("changes", {})  # writes the denied:audit_view row
        st.info("Only auditors and admins see the audit log.")
        return
    if m.read_only():
        st.html('<span class="gaia-ro">Read only</span>')
    f = _audit_filters(m)
    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    _, end = button_row("audit-all", right=True)
    _download(
        end,
        "Download everything (zip)",
        lambda: m.audit_download_all(f, "csv"),
        f"gaia_audit_export_{stamp}.zip",
        "application/zip",
        key="audit_all_dl",
        icon=":material/folder_zip:",
        help="Every source and the integrity report for the dates above, with a manifest of sha256 hashes.",
    )
    sources = m.audit_sources()
    labels = [*sources.values(), "Integrity"]
    pick = st.segmented_control("Show", labels, default=labels[0], key="audit_src") or labels[0]
    if pick == "Integrity":
        _audit_integrity(m)
        return
    src = next(k for k, v in sources.items() if v == pick)
    _audit_source(m, src, pick, f)


SCREEN_FNS = {
    "Home": home,
    "Run": run_screen,
    "Review queue": review_queue,
    "Review item": review_item,
    "Asset": asset_view,
    "Glossary": glossary,
    "Business rules": business_rules_screen,
    "Column meanings": column_meanings,
    "Quality": quality,
    "Mapping workbench": mapping_workbench,
    "Pipelines": pipelines_screen,
    "KPI library": kpi_library,
    "Governance": governance_screen,
    "Audit": audit_screen,
    "Settings": settings,
    "Help": help_screen,
}


def render(name: str) -> None:
    """One screen on its own (tests use this through AppTest)."""
    _run().clear()
    SCREEN_FNS[name]()


# D-175: what everyone uses first, then one entry per module in the order the work happens, then upkeep.
NAV = {
    "": [
        ("Home", ":material/home:"),
        ("Review queue", ":material/inbox:"),
        ("Asset", ":material/table:"),
        ("Business rules", ":material/menu_book:"),  # shown as Definitions, with the Glossary beside it
        ("Glossary", ":material/menu_book:"),
        ("Review item", ":material/fact_check:"),
    ],
    "Build": [
        ("Column meanings", ":material/description:"),
        ("Mapping workbench", ":material/account_tree:"),
        ("Quality", ":material/check_circle:"),
        ("Pipelines", ":material/route:"),
        ("KPI library", ":material/bar_chart:"),
        ("Governance", ":material/shield:"),
    ],
    "Manage": [
        ("Run", ":material/play_circle:"),
        ("Audit", ":material/article:"),
        ("Settings", ":material/tune:"),
        ("Help", ":material/help:"),
    ],
}
TITLES = {
    "Review queue": "To review",
    "Asset": "Tables",
    "Business rules": "Definitions",
    "Column meanings": "Meanings",
    "Quality": "Data quality",
    "Mapping workbench": "Mapping",
    "KPI library": "KPIs",
    "Run": "Jobs",
}
# Reached from another screen, never from the menu
OFF_MENU = {"Review item", "Glossary"}
# Only engineers and admins act on these; for everyone else they stay reachable by link, off the menu
BUILDER_SCREENS = {"Column meanings", "Mapping workbench", "Pipelines", "Run"}


def _menu(m: AppModel) -> set[str]:
    """The screens in this person's menu. Every other screen they may see still opens from a link."""
    out = set(m.screens()) - (set() if m.read_only() else OFF_MENU)
    return out if m.read_only() or m.can_run_jobs() else out - BUILDER_SCREENS


def _sidebar(m: AppModel) -> None:
    """The account card, and how much waits beside each menu entry (D-176)."""
    roles = sorted(r.value for r in m.roles()) or ["viewer"]
    card = _run().get("account") or shell.account(m.actor.name)
    with card:
        st.markdown(
            f'<div class="gaia-user"><b>{html.escape(m.actor.name)}</b><br>'
            + "".join(f'<span class="gaia-pill">{r}</span>' for r in roles)
            + "</div>",
            unsafe_allow_html=True,
        )
        if m.read_only():
            st.caption("Auditor: read only. Nothing can be changed from this account.")
        else:
            from gaia.ui.intent import focus_switcher

            focus_switcher(m)
    counts: dict[str, int] = {}
    if not m.read_only():
        with contextlib.suppress(Exception):  # a count never breaks a page
            counts = m.waiting_counts()
    st.markdown(
        shell.sidebar_css(", ".join(ROLE_WORD.get(r, r.capitalize()) for r in roles), counts, _URLS),
        unsafe_allow_html=True,
    )


ROLE_WORD = {"data_viewer": "Data viewer"}
_URLS = {name: name.lower().replace(" ", "-") for pages in NAV.values() for name, _ in pages}
# In the top bar on every page instead of in the menu
TOP_BAR = {"Help"}


def page_config() -> dict[str, Any]:
    """Browser tab title and icon (D-067)."""
    return {"page_title": brand.PAGE_TITLE, "page_icon": brand.page_icon(), "layout": "wide"}


def main() -> None:
    from gaia.ui.theme import CSS, brand_css, busy_css, command_css, review_css

    st.set_page_config(**page_config())
    st.markdown(CSS + brand_css() + busy_css() + command_css() + review_css(), unsafe_allow_html=True)
    _run().clear()
    try:
        m = _model()
    except PermissionError as e:  # no signed-in user
        st.markdown(f'<div class="gaia-brand">{brand.mark(40)}</div>', unsafe_allow_html=True)
        st.error(_err(e))
        with contextlib.suppress(Exception):  # logging must not hide the message
            _signin_denied(_gaia(), _session_id(), str(e))
        return
    with audit_context.bind(m.audit_context(audit_context.new_id())):  # one request per rerun (D-111)
        _page(m)


def _page(m: AppModel) -> None:
    try:
        if not m.setup_done():
            _finish_setup(m)
            return
        visible = set(m.screens())
    except PermissionError as e:
        st.markdown(f'<div class="gaia-brand">{brand.mark(40)}</div>', unsafe_allow_html=True)
        st.error(_err(e))
        return
    _sidebar(m)
    # The default page is served at "/" only, so a read-only user's Audit page gets a landing that
    # forwards to it and keeps /audit routable.
    home = "" if m.read_only() else "Home"
    menu = _menu(m)
    nav: dict[str, list[Any]] = {}
    known = _pages()
    known.clear()
    for group, pages in NAV.items():
        for name, icon in pages:
            # Audit stays reachable by URL for everyone, hidden from the menu, so a refusal is logged (D-144)
            if name not in visible and name != "Audit":
                continue
            hidden = name not in menu or name in TOP_BAR
            known[name] = st.Page(
                SCREEN_FNS[name],
                title=TITLES.get(name, name),
                icon=icon,
                url_path=_URLS[name],
                default=name == home,
                visibility="hidden" if hidden else "visible",
            )
            nav.setdefault(group, []).append(known[name])
    if not home and "Audit" in known:
        nav.setdefault("Manage", []).insert(
            0,
            st.Page(
                lambda: st.switch_page(known["Audit"]),
                title="Start",
                url_path="start",
                default=True,
                visibility="hidden",
            ),
        )
    page = st.navigation(nav, expanded=True)  # show every page; the default hides past 10
    shell.top_bar(m, _path(m, page.title), known, _run())
    page.run()


def _path(m: AppModel, title: str) -> list[str]:
    """The path in the top bar: the menu group and the page, or the catalog on Home."""
    title = {"Review item": "To review", "Glossary": "Definitions"}.get(title, title)
    if title == "Home":
        catalogs = {a.split(".")[0] for a in m.assets()}
        return [*(catalogs if len(catalogs) == 1 else []), title]
    group = next(
        (
            g
            for g, pages in NAV.items()
            for name, _ in pages
            if TITLES.get(name, name) == title and name not in TOP_BAR
        ),
        "",
    )
    return [*([group] if group else []), title]
