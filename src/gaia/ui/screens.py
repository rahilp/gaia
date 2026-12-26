"""Gaia review app screens (spec 12.1), Streamlit. ``gaia/ui/app.py`` is the entry point.

Layout only: what to show and every action live in ``gaia.ui.model.AppModel``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import html
import json
import math
import re
import time
import zlib
from collections import Counter
from collections.abc import Callable, Mapping, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NoReturn, cast, get_args

import altair as alt
import pandas as pd
import streamlit as st

from gaia.domain import audit_context, own_words, rule_words
from gaia.domain.business_rules import readable
from gaia.domain.contracts import RuleType, Severity, TransformType
from gaia.domain.enums import PII, Role, SemanticType
from gaia.domain.evidence import canonical_time
from gaia.domain.keys import UNTIL_FIXED, checks_of, columns_of, data_problem
from gaia.domain.keys import approval_problem as key_problem
from gaia.domain.pipelines import Action
from gaia.domain.review import Actor
from gaia.domain.rule_words import share
from gaia.domain.scrub import no_access, plain_error
from gaia.services import access, snapshot
from gaia.services.items import ITEM_TYPES
from gaia.services.job_state import unfinished
from gaia.services.leftout import LookFirst, takes_out
from gaia.services.mapping.affected import CHANGES
from gaia.services.mapping.copies import is_copies
from gaia.services.mapping.filters import leaves_rows, no_match
from gaia.services.mapping.regroup import NotGrouped
from gaia.services.review import (
    AlreadyDecided,
    PermissionDenied,
    approvable_together,
    asks_if_personal,
    could_not_run,
    rows_break_it,
)
from gaia.services.semantics.brief import version_name, without_ids
from gaia.services.semantics.today import outside_words
from gaia.ui import (
    address,
    asks,
    brand,
    check_words,
    desk,
    evidence_words,
    first_reads,
    leaving,
    need,
    redraw,
    shell,
)
from gaia.ui.layout import ROW_PREFIX, bring_into_view, button_row
from gaia.ui.model import (
    CODEGEN_INPUTS,
    PUBLISH_JOB,
    RUNNABLE_JOBS,
    WAITING,
    AppModel,
    needs_answer,
    question,
)
from gaia.ui.session import (
    SignInExpired,
    behind_apps_proxy,
    build_app_gaia,
    config_from_env,
    databricks_actor,
    user_groups,
)
from gaia.ui.theme import CHART_COLORS


@st.cache_resource(show_spinner=False)
def _desk() -> desk.Desk:
    """What the app is working on for people. It outlives ``_gaia``: when an admin saves a setting Gaia is built
    again, and what somebody else was waiting for went with the old one, without a result or an error."""
    return desk.Desk()


@st.cache_resource(show_spinner="Connecting to Gaia...")
def _gaia() -> Any:
    from gaia.services import app_logs

    g = build_app_gaia(config_from_env())
    g.extras["desk"] = _desk()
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

        if st.session_state.pop("_groups_again", False):
            groups.clear()
        return databricks_actor(headers, groups, cast("MutableMapping[str, Any]", st.session_state))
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
    _said_up_here()
    return right


def _said_up_here() -> None:
    """What was decided on an item's own page, said on the page it was opened from, with its Undo there too. And
    that someone else decided something first."""
    ss = st.session_state
    if said := ss.pop("_elsewhere", None):
        st.info(said, icon=":material/info:")
    last = ss.get("item_undo") or {}
    if last.get("on") and last["on"] == ss.get("_at"):
        _undo_strip(_model(), "item")
    leaving.waiting()


def _keep(*keys: str) -> None:
    """Call before drawing these fields: Streamlit forgets a field while another page is open, so what was typed
    or picked is put back when someone returns to the list (D-260)."""
    ss = st.session_state
    kept: dict[str, Any] = ss.setdefault("_kept_fields", {})
    ss.setdefault("_kept_names", set()).update(keys)
    for k in keys:
        if k in ss:
            kept[k] = ss[k]
        elif k in kept:
            ss[k] = kept[k]


def _keep_no_more(*keys: str) -> None:
    """What was typed is saved, so the fields start empty next time."""
    kept = st.session_state.get("_kept_fields") or {}
    for k in keys:
        kept.pop(k, None)


def _typed_in(field: Any, label: str, start: Any = "", *, key: str, **kw: Any) -> str:
    """A text box whose words are still there when someone comes back, also when they went straight to another page
    without leaving the box first. ``key`` names the item the words are about, and its version: with one key for all,
    the next item opened with the words meant for this one. ``start``: what the box says before anyone types."""
    _keep(key)
    st.session_state.setdefault(key, "" if start is None else str(start))
    return str(field(label, key=key, **kw) or "")


def _start_again(*keys: str) -> None:
    """Forget what was typed: the boxes are gone from the page, and start from their first words next time."""
    _keep_no_more(*keys)
    for k in keys:
        st.session_state.pop(k, None)


def _yours(item_type: str, item_id: Any, version: Any) -> dict[str, Any]:
    """What a person had written in place of Gaia's draft before they pressed Undo: its boxes start from that."""
    every: dict[tuple[str, str, int], dict[str, Any]] = st.session_state.get("_yours") or {}
    return every.get((item_type, str(item_id), int(version)), {})


def _hold_typed() -> None:
    """At the start of every run, whatever page it draws: the click that leaves a page also brings what was typed
    last, and that page isn't drawn any more to keep it."""
    ss = st.session_state
    going = redraw.waiting()
    for k in ss.get("_kept_names") or ():
        if k in ss and k not in going:
            ss.setdefault("_kept_fields", {})[k] = ss[k]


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
        f"Masking is off until {_near(ms.get('expires_at'))}: {ms.get('reason') or 'no reason given'} "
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
    "business_name": "Name",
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


def _own_rows(rows: list[dict[str, Any]]) -> None:
    """Rows of the company's own table, under its own column names. ``_table`` is for Gaia's rows: it would hide,
    rename or reword a column of theirs that has the name of one of Gaia's, such as ``status``."""
    df = pd.DataFrame(rows).astype(object)
    df = df.where(df.notna(), "")
    st.dataframe(df, column_config={str(c): str(c) for c in df.columns}, hide_index=True, width="stretch")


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


def _many(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


def _near(v: Any) -> str:
    """A time as people say it, in their own time zone: "today, 10:26 EST", "Dec 20, 10:26 EST". It was in UTC,
    next to job times that were not (D-227). The audit log keeps the full date in UTC."""
    from gaia.ui.job_status import clock

    t = _utc(v)
    return clock(pd.Timestamp(t).to_pydatetime()) if t else ""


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
    "try_rule_again": "Trying the rule on the table as it is now…",
    "mapping_on_corrected": "Getting the rows that change…",
    "approve_code_and": "Looking for rows the checks leave out…",
    "draft_target": "Gaia is drafting the target from your sources…",
    "regenerate_description": "Gaia is drafting a description of the table…",
    "fix_join": "Gaia is trying fixes and measuring each one…",
    "revise_join": "Measuring the join again…",
    "draft_row_filter": "Gaia is writing the filter and measuring it…",
    "add_row_filter": "Measuring the filter…",
    "set_no_match": "Counting the rows again…",
    "fix_kpi": "Checking the calculation and saving…",
    "withdraw_kpi": "Removing…",
    "define_kpi": "Checking the calculation on the table…",
    "cancel_job": "Cancelling…",
    "approve": "Approving…",
    "approve_checks": "Gaia is trying the checks on today’s rows, then approving them. This can take a minute or two…",
    "approve_confident": "Approving the confident items…",
    "bulk_approve": "Approving the confident items…",
    "reject": "Rejecting…",
    "send_to_owner": "Sending to the owner…",
    "reassign": "Reassigning…",
    "reply": "Sending your answer…",
    "change_item": "Saving the change…",
    "retire_item": "Retiring…",
    "reopen_item": "Reopening…",
    "save_term": "Saving the term…",
    "import_glossary": "Importing…",
    "delete_term": "Removing…",
    "import_rules": "Testing the rules on today's data…",
    "write_rule": "Testing the rule on today's data…",
    "propose_correction": "Trying your correction on the table, with every other rule of it…",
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
    "reset_demo": "Checking the demo and starting the reset…",
    "continue_demo_reset": "Starting…",
    "propose_business_rule": "Saving the rule…",
    "draft_business_rules": "Reading it and drafting rules…",
}


def _err(e: BaseException | str) -> str:
    """Error text as shown: data values stripped (D-121), validation errors in plain words. Who may
    do something is Gaia's own sentence, and the person it names is the point of it (D-227)."""
    if isinstance(e, KeyError) and e.args:
        e = str(e.args[0])  # Python shows the text of a KeyError in quotes, which reads as a data value
    own = isinstance(e, PermissionDenied) or getattr(e, "as_written", False)  # names what this person typed
    return str(e) if own else plain_error(e)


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


def _guard(fn: Any, *args: Any, _said: Callable[[Any], str] | None = None, **kwargs: Any) -> Any:
    """Run an action under a spinner and report the outcome. ``_said``: the outcome in words, from the result.
    None only when it failed: an action that gives nothing back returns True, or the page would stay as it was
    after "Done." (D-262)."""
    try:
        with st.spinner(BUSY.get(getattr(fn, "__name__", ""), "Working…")):
            out = fn(*args, **kwargs)
    except LookFirst as e:
        leaving.look(e, fn, args, kwargs)
        return None
    except NotGrouped as e:
        leaving.regroup(e, fn, args, kwargs)
        return None
    except (PermissionDenied, PermissionError) as e:
        st.error(f"Not allowed: {_err(e)}")
        return None
    except AlreadyDecided as e:
        _decided_elsewhere(e)
    except (ValueError, KeyError) as e:
        st.error(_err(e))
        return None
    except Exception as e:  # the app may read less than Gaia's jobs do
        if not (why := no_access(e)):
            raise
        st.error(why)
        return None
    if note := getattr(getattr(fn, "__self__", None), "after_note", ""):
        st.toast(note, icon=":material/info:", duration="long")
        fn.__self__.after_note = ""
    if told := _said(out) if _said else "Done.":  # "" when the page says itself how it went
        st.success(told)
    return True if out is None else out


def _decided_elsewhere(e: AlreadyDecided) -> NoReturn:
    """Someone else was first, or the same person in another tab: say who and when, and draw the page again, so
    that the item is off the list."""
    if e.decided and e.by:
        who = "You" if _model().is_me(e.by) else _who_words(e.by)
        said = f"{who} already {e.did} this, {_near(e.at)}. Nothing was saved now."
    else:
        said = _err(e)
    st.session_state["_elsewhere"] = said
    _shut()
    _run().clear()
    st.rerun()


def _try(fn: Any, *args: Any) -> bool:
    """Run an action whose success the page shows by itself."""
    try:
        with st.spinner(BUSY.get(getattr(fn, "__name__", ""), "Working…")):
            fn(*args)
    except LookFirst as e:
        leaving.look(e, fn, args, {})
        return False
    except NotGrouped as e:
        leaving.regroup(e, fn, args, {})
        return False
    except (PermissionDenied, PermissionError, ValueError, KeyError) as e:
        st.error(_err(e))
        return False
    return True


def _choose_versions(m: AppModel, item_id: str) -> bool:
    """Whether the KPI page can decide this one; if so, that page is set to it. It compares the versions and
    their results, which the general item page doesn't (D-227)."""
    if "KPI library" not in _pages() or m.read_only():
        return False
    if item_id not in {str(c["candidate_id"]) for c in m.kpi_library()["candidates"]}:
        return False
    keys = [s.key for s in m.steps("semantics")]
    if "choose" not in keys:
        return False
    st.session_state["wizard_semantics"] = keys.index("choose")
    st.session_state["kpi_at"] = item_id
    return True


def _open_item(item_type: str, item_id: str, back: tuple[str, str] | None = None) -> None:
    """``back``: (page, its button's words) for a decision another page needs. That page opens again after it."""
    ss = st.session_state
    ss["item"] = (item_type, item_id)
    ss.pop("item_undo", None)  # said about another item
    ss["item_back"] = (item_id, *back) if back else None
    # the page it was opened from, to come back to after the decision (D-222)
    ss["item_from"] = next((n for n, p in _pages().items() if p.title == ss.get("_at")), None)
    # the filters of To review hold for the items that come after this one too
    ss["item_list"] = ss.get("_queue_fits") if ss["item_from"] == "Review queue" else None
    st.switch_page(_pages()["Review item"])


def _next_item(m: AppModel, item_type: str, item_id: str) -> tuple[str, str] | None:
    """The next one to decide: among the items that fit the filters of the list this one was opened from."""
    fits = st.session_state.get("item_list")
    if fits is None or (item_type, item_id) not in fits:
        return m.next_waiting(item_type, item_id)
    left = {(str(r["item_type"]), str(r["item_id"])) for r in m.queue()}
    at = fits.index((item_type, item_id))
    after = [x for x in [*fits[at + 1 :], *fits[:at]] if x in left]
    return next((x for x in after if x[0] == item_type), None)


def _item_back(item_id: str) -> tuple[str, str] | None:
    """Where this item was opened from, when its decision is one step of something else."""
    back = st.session_state.get("item_back")
    return (back[1], back[2]) if back and back[0] == item_id and back[1] in _pages() else None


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


def home() -> None:
    from gaia.ui import journey
    from gaia.ui.intent import goal_page, said_strip

    m = _model()
    said_strip(m)
    if goal_page(m):
        st.session_state["_help_step"] = "goal"
        return
    with contextlib.suppress(Exception):  # never breaks Home
        if m.is_admin() and m.updates(schedules=False)["pending"]:
            st.info(
                "A new Gaia version is deployed. Apply it in Settings → Updates.",
                icon=":material/upgrade:",
            )
    started = _just_started()
    if steps := m.get_started():
        st.session_state["_help_step"] = "setup"
        journey.setup(m, steps)
        with contextlib.suppress(Exception):  # reading starts by itself once the first steps are done
            st.session_state["_due_started"] = _start_due(m)
        if st.session_state.get("_due_started"):
            st.rerun()
        return
    _home(m, started)
    # Looking for the next job to start asks as much as the page itself, so the page is drawn first (D-204)
    with contextlib.suppress(Exception):  # never breaks Home
        st.session_state["_due_started"] = _start_due(m)
    if st.session_state.get("_due_started"):
        st.rerun()


def _home(m: AppModel, started: list[str]) -> None:
    from gaia.ui import journey
    from gaia.ui.intent import intent_panel

    c = m.command()
    todo = [t for t in m.needs_you(c) if not _pages() or t["screen"] in _pages()]
    if not todo and c["columns_approved"] and not started and not c["running"]:
        _caught_up(m, c)
        if not m.can_run_jobs() and Role.OWNER in m.roles() and (own := m.my_tables()):
            _your_tables(own)
        return
    if not c["assets_in_scope"]:  # an admin is still setting up: no zeros and no empty lists meanwhile
        _home_head(todo, c, started)
        journey.path(m, c)
        return
    owns = m.my_tables() if not m.can_run_jobs() and Role.OWNER in m.roles() else []
    _home_head(todo, c, started, owner=bool(owns))
    if not owns:
        with st.container(
            key="home_ask"
        ):  # on a phone this comes after what waits for the person (theme.css)
            intent_panel(m)
            _home_totals(c)
    left, right = st.columns([7, 4.8], gap="medium")
    with left:
        _needs_you(todo, m.waiting_counts().get("Review queue", 0), read=bool(c["assets_in_scope"]))
    with right:
        if owns:
            _your_tables(owns)
        else:
            journey.path(m, c)
        if url := _genie_url(m):
            st.link_button("Ask in Genie", url, icon=":material/forum:", width="stretch")
    if owns:
        _off_menu_note(m)
        intent_panel(m)
    with (
        st.container(key="home_numbers"),
        st.expander("Numbers and activity", icon=":material/monitoring:"),
    ):
        _home_numbers(c)


def _genie_url(m: AppModel) -> str:
    """Where people ask the approved data questions, once Gaia has written the Genie space (D-188)."""
    with contextlib.suppress(Exception):  # never breaks Home
        sp = m.genie_space()
        if sp and not sp["pending"] and not sp["removed"] and sp["url"]:
            return str(sp["url"])
    return ""


def _caught_up(m: AppModel, c: dict[str, Any]) -> None:
    """Nothing waits for this person: say so, and offer the two things people do next (D-176)."""
    from gaia.ui import handoff
    from gaia.ui.intent import intent_panel

    # someone who only looks: no drafts will ever wait for them, and they can't start work
    looks = not m.roles() & {Role.OWNER, Role.ENGINEER, Role.ADMIN, Role.SECURITY}
    with st.container(key="panel_caught_up", horizontal_alignment="center"):
        st.markdown(
            '<div class="caught"><span class="gmi" aria-hidden="true">check</span><h1>'
            + ("Look things up" if looks else "You're all caught up")
            + "</h1><p>"
            + (
                "See what each table and column means, how good the data is, and how each KPI is calculated."
                if looks
                else "Gaia keeps checking on its schedule and puts anything new here."
            )
            + "</p></div>",
            unsafe_allow_html=True,
        )
        row = st.container(horizontal=True, horizontal_alignment="center", key="caught_go")
        if looks:
            if row.button("Look at the tables", key="home_tables", type="primary"):
                st.switch_page(_pages()["Asset"])
            if "KPI library" in _pages() and row.button("See the KPIs", key="home_kpis"):
                st.switch_page(_pages()["KPI library"])
        elif not st.session_state.get("home_new"):
            row.button(
                "Start something new",
                key="home_start",
                type="primary",
                on_click=lambda: st.session_state.update(home_new=True),
            )
        # everything is described and nothing else is on: what Gaia can do next would never be said
        if (
            m.is_admin()
            and set(m.installed()) <= {"core"}
            and row.button("Pick what you want help with", key="home_modules")
        ):
            handoff.go("Settings", {"section": "modules", "quiet": True}, _pages())
        if not looks and "Run" in _pages() and row.button("See what ran", key="home_ran"):
            st.switch_page(_pages()["Run"])
        if url := _genie_url(m):
            row.link_button("Ask in Genie", url, icon=":material/forum:")
    if st.session_state.get("home_new"):
        intent_panel(m)
    cells = [("Meanings approved", f"{c['columns_approved']:,}", f"of {c['columns']:,} columns")]
    if c.get("health") is not None:
        cells.append(("Data quality", _score(c["health"]), "last run"))
    if "semantics" in m.installed():
        cells.append(("KPIs published", f"{m.item_counts('kpi')['published']:,}", "in the catalog"))
    with contextlib.suppress(Exception):  # when a job runs is never worth breaking Home
        said = m.job_times().get("gaia-dq-run", "")
        if at := re.fullmatch(r"(.+), (\d\d:\d\d) (.+)", said):
            cells.append(("Next check", at[2], f"{at[3]}, {at[1][:1].lower()}{at[1][1:]}"))
    st.html(_strip(cells))
    with st.expander("Numbers and activity", icon=":material/monitoring:"):
        _home_numbers(c)


def _strip(cells: list[tuple[str, str, str]]) -> str:
    """Big numbers side by side: (what, the number, what it is out of)."""
    return (
        f'<div class="home-totals" style="grid-template-columns:repeat({len(cells)},minmax(0,1fr))">'
        + "".join(
            f"<div><span>{html.escape(k)}</span><div><b>{html.escape(v)}</b><span>{html.escape(sub)}</span></div></div>"
            for k, v, sub in cells
        )
        + "</div>"
    )


OWNER_TABLES = 6


def _score(x: float) -> str:
    """A share of rows as a percentage. Cut, not rounded: 100% means that nothing failed (D-227)."""
    return f"{math.floor(1000 * float(x) + 1e-9) / 10:.1f}%"


def _your_tables(tables: list[dict[str, Any]]) -> None:
    """A business owner's own tables: how good the data is, and how much of the table is described."""

    def one(t: dict[str, Any]) -> str:
        n = t["problems"]
        side = (
            f'<span class="bad">{n} problem{"" if n == 1 else "s"}</span>'
            if n
            else f"<span>{_score(t['score'])} quality</span>"
            if t["score"] is not None
            else "<span></span>"
        )
        done = 100 * t["approved"] / t["columns"] if t["columns"] else 0
        return (
            f'<div><div class="stand-top"><b title="{html.escape(t["asset_id"], quote=True)}">{html.escape(t["name"])}</b>{side}</div>'
            f'<div class="home-bar" role="img" aria-label="{t["approved"]} of {t["columns"]} columns approved">'
            f'<i style="width:{done:.0f}%"></i></div></div>'
        )

    more = len(tables) - OWNER_TABLES
    total = sum(t["columns"] for t in tables)
    left = total - sum(
        t["approved"] for t in tables
    )  # or "all caught up" would sound like all is done (D-227)
    st.html(
        '<div class="stand own"><div class="panel-title">Your tables</div>'
        + "".join(one(t) for t in tables[:OWNER_TABLES])
        + (f'<div class="gaia-meta">and {more} more in Tables</div>' if more > 0 else "")
        + (
            f'<div class="gaia-meta">{left:,} of {total:,} columns still wait for approval. Engineers approve them, and ask you about the ones they or Gaia can\'t settle.</div>'
            if left
            else ""
        )
        + "</div>"
    )


def _off_menu_note(m: AppModel) -> None:
    hidden = [TITLES.get(s, s) for s in SCREEN_FNS if s in BUILDER_SCREENS and s in m.screens()]
    order = ["Meanings", "Mapping", "Match records", "Pipelines", "Jobs"]
    hidden.sort(key=order.index)
    if len(hidden) < 2:
        return
    with st.container(key="notestrip_offmenu"):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">help</span> {", ".join(hidden[:-1])} and {hidden[-1]} stay off '
            "your menu because engineers handle them. Links to them still work.",
            unsafe_allow_html=True,
        )


def _start_due(m: AppModel) -> list[str]:
    """Gaia starts its next drafting job itself (D-175): at most one check per minute in a session."""
    now = time.monotonic()
    if now - float(st.session_state.get("_due_at", -1e9)) < 60:
        return []
    st.session_state["_due_at"] = now
    return m.start_due_drafts()


def _just_started() -> list[str]:
    """The jobs Gaia started when Home was last drawn, said once."""
    started: list[str] = st.session_state.pop("_due_started", None) or []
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


NOTHING_READ = "Gaia hasn't read any tables yet"


def _home_head(
    todo: list[dict[str, Any]], c: dict[str, Any], started: list[str], *, owner: bool = False
) -> None:
    """The first line on Home: how much needs this person, and what Gaia is doing meanwhile."""
    head = (
        NOTHING_READ
        if not todo and not c["assets_in_scope"]
        else "You're all caught up"
        if not todo
        else "One thing needs you"
        if len(todo) == 1
        else f"{len(todo)} things need you"
    )
    # "Re-run column meanings" is the button's name: on a first run nothing is run again
    titles = {**JOB_TITLES, "gaia-core-infer-meanings": "Describe columns"}
    busy = [titles.get(str(r["job"]), "") for r in c["recent_runs"] if r["status"] == "running"]
    with contextlib.suppress(Exception):  # queued ones too; never breaks Home
        busy += [titles.get(str(r["job"]), "") for r in _model().active_jobs() or []]
    busy += [titles.get(j, "") for j in started]
    names = list(dict.fromkeys(x for x in busy if x))
    sub = (
        f'<span class="cc-spin"></span> Running now: {html.escape(", ".join(x[0].lower() + x[1:] for x in names[:3]))}.'
        if names
        else "Your questions show up here once an admin has chosen tables and Gaia has read them."
        if not todo and not c["assets_in_scope"]
        else "Gaia only asks about your own tables."
        if owner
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
            "Drafts waiting",
            f"{c['pending']:,}",
            f"Gaia is sure about {c['one_click']:,}" if c["one_click"] else "to read one by one",
            "",
        ),
        (
            "Meanings approved",
            f"{c['columns_approved']:,}",
            f"of {c['columns']:,} columns",
            f'<div class="home-bar"><i style="width:{100 * c["coverage"]:.1f}%"></i></div>',
        ),
        (
            "Tables Gaia reads",
            f"{c['assets_in_scope']:,}",
            f"in {html.escape(c['catalogs'][0])}"
            if len(c["catalogs"]) == 1
            else f"in {len(c['catalogs'])} catalogs",
            "",
        ),
    ]
    if "open_incidents" in c:
        failing = int(c.get("failing_rules") or 0)
        n, word = (failing, "rule") if failing and not problems else (problems, "problem")
        what = "failing" if word == "rule" else "to look at"
        # the page counts the failing rules, so both are said where they differ
        more = (
            f", {failing:,} rule{'' if failing == 1 else 's'} failing"
            if word == "problem" and failing
            else ""
        )
        cells.insert(2, ("Data quality", f"{n:,}", f"{word}{'' if n == 1 else 's'} {what}{more}", ""))
    st.html(
        f'<div class="home-totals" style="grid-template-columns:repeat({len(cells)},minmax(0,1fr))">'
        + "".join(
            f"<div><span>{k}</span><div><b>{v}</b><span>{sub}</span></div>{more}</div>"
            for k, v, sub, more in cells
        )
        + "</div>"
    )


def _needs_you(todo: list[dict[str, Any]], waiting: int, *, read: bool = True) -> None:
    """What needs this person, one line and one button each."""
    with st.container(key="panel_rows_needs"):
        head = st.container(
            horizontal=True,
            horizontal_alignment="distribute",
            vertical_alignment="center",
            key="panelhead_needs",
        )
        head.markdown('<div class="panel-title">Waiting for you</div>', unsafe_allow_html=True)
        if (
            waiting > 1
            and "Review queue" in _pages()
            and head.button(f"See all {waiting:,}", key="needs_all", type="tertiary")
        ):
            _all_waiting(_model().decides())
            st.switch_page(_pages()["Review queue"])
        if not todo:
            with st.container(key="prow_none"):
                none = (
                    "Nothing is waiting for you."
                    if read
                    else "Nothing to decide until Gaia has read a table."
                )
                st.markdown(f'<div class="gaia-meta">{none}</div>', unsafe_allow_html=True)
        for i, t in enumerate(todo[:HOME_LIMIT]):
            _need_row(t, i)
        if len(todo) > HOME_LIMIT:
            with st.expander(f"{len(todo) - HOME_LIMIT} more"):
                for i, t in enumerate(todo[HOME_LIMIT:], start=HOME_LIMIT):
                    _need_row(t, i)


def _free_name(name: str, taken: list[str]) -> str:
    """``name``, or the next free "name 2": saving under a name in use writes over that mapping (D-136)."""
    used, n, out = {x.strip().lower() for x in taken}, 1, name.strip()[:80]
    while out and out.lower() in used:
        n += 1
        out = f"{name.strip()[:76]} {n}"
    return out


def _need_row(t: dict[str, Any], i: int) -> None:
    from gaia.ui import handoff

    with st.container(
        horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", key=f"prow_need_{i}"
    ):
        st.markdown(
            f'<div class="gaia-lead"><div class="gaia-tile {"bad" if t["icon"] == "bad" else ""}">'
            f'<span class="gmi" aria-hidden="true">{NEED_ICON[t["icon"]]}</span></div>'
            f'<div><div class="need-title">{html.escape(t["title"])}</div>'
            f'<div class="gaia-meta">{html.escape(t["detail"])}</div></div></div>',
            unsafe_allow_html=True,
            width="stretch",
        )
        if (
            st.button(t["button"], key=f"need_go_{i}", type="primary" if i == 0 else "secondary", width=112)
            and t["screen"] in _pages()
        ):
            if yes := t["ctx"].get("approve"):
                m = _model()
                if _try(m.approve_models if yes == "models" else m.acknowledge_sensitive_copies):
                    _reload()
                return
            if pipe := t["ctx"].get("pipeline"):
                st.session_state["pipe_next"] = str(pipe)
            if one := t["ctx"].get("item"):
                _open_item(*one)
            if t["ctx"].get("mine"):  # opens on just the items the line counted
                st.session_state["queue_mine"] = True
                kind = t["ctx"].get("kind")  # and on their own kind, not on the first one there is
                if at := next((k for k, (_, types) in QUEUE_GROUPS.items() if kind in types), None):
                    st.session_state["queue_type"] = at
            if t["screen"] == "Run":
                handoff.go("Run", {"job": t["ctx"].get("job"), "failed": True, "quiet": True}, _pages())
            if t["screen"] == "Match records":
                from gaia.ui import matches

                matches.show(t["ctx"].get("match_set"), t["ctx"].get("match_step"))
            if section := t["ctx"].get("section"):
                handoff.go(
                    "Settings",
                    {"section": section, "include": t["ctx"].get("include"), "quiet": True},
                    _pages(),
                )
            _open_step(t["screen"], t["ctx"].get("module"), t["ctx"].get("step"))


def _all_waiting(mine: bool) -> None:
    """ "See all" counts everything waiting for this person, so the list opens without what an earlier click set."""
    ss = st.session_state
    ss["queue_mine"] = mine
    for k in ("queue_role", "queue_conf"):
        ss.pop(k, None)
        ss.get("_kept_fields", {}).pop(k, None)


def _open_step(screen: str, module: str | None = None, step: str | None = None) -> None:
    """Open a screen, at one step of its flow."""
    if module:
        keys = [s.key for s in _model().steps(module)]
        if step in keys:
            st.session_state[f"wizard_{module}"] = keys.index(step)
    st.switch_page(_pages()[screen])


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
    n = c["assigned_to_me"]["total"]  # sent to this person by name; an admin decides the others as well
    mine = f" · <b>{n:,} sent to you</b>" if n else ""
    st.html(
        f"""
  <div class="cc-subhead">{c["assets_in_scope"]} tables read · {c["columns"]:,} columns described</div>
  <div class="cc-grid">
    {_gauge(health, "Data health", f"{health * 100:.0f}" if health is not None else "–", trend or "quality score", _tone(health, 0.9, 0.75))}
    {_gauge(c["coverage"], "Meanings approved", f"{c['coverage'] * 100:.0f}%", f"{c['columns_approved']} of {c['columns']} columns", _tone(c["coverage"], 0.8, 0.4))}
    <div class="cc-inst cc-queue">
      <div class="cc-big">{c["pending"]:,}</div>
      <div class="cc-unit2">waiting for review{mine}</div>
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
            f'<span class="cc-fwhen">{"Not all done" if unfinished(r)[0] else STATUS_WORD.get(str(r["status"]).lower(), str(r["status"]))} · {_ago(r.get("started_at"))}</span></div>'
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
    "gaia-core-schedules": "Apply the schedules",
    "gaia-core-profile": "Profile tables",
    "gaia-quality-setup": "Set up Data quality",
    "gaia-mapping-setup": "Set up Mapping",
    "gaia-semantics-setup": "Set up KPIs",
    "gaia-pipelines-setup": "Set up Pipelines",
    "gaia-governance-setup": "Set up Governance",
    "gaia-quality-teardown": "Turn off Data quality",
    "gaia-mapping-teardown": "Turn off Mapping",
    "gaia-semantics-teardown": "Turn off KPIs",
    "gaia-pipelines-teardown": "Turn off Pipelines",
    "gaia-governance-teardown": "Turn off Governance",
    "gaia-pipe-checks": "Pipeline checks",
    "gaia-pipe-precheck": "Pipeline source check",
    "gaia-dq-monitor": "Watch for sudden changes",
    "gaia-demo-prep": "Prepare the demo",
    "gaia-demo-reset": "Reset the demo",
}


def md_plain(text: str) -> str:
    """Text for ``st.markdown`` that shows as written: a model's sentence can't add a link, an image or
    formatting."""
    return re.sub(r"([\\`*_{}\[\]()#+!|<>~$])", r"\\\1", str(text))


def why_failed(run: dict[str, Any], m: AppModel | None = None) -> str:
    """A failed run in plain words: the cause, what Gaia did about it and what a person does next (D-182)."""
    from gaia.services import autopilot

    note = m.job_notes().get(str(run.get("job"))) if m is not None else None
    if note is not None and str(note.run_id) == str(run.get("run_id")):
        return str(note.says)
    d = autopilot.diagnose(str(run.get("error") or ""))
    return f"{d.cause} {d.next_step}"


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
    "dq_correction": "Correction",
    "map_join": "Join",
    "mapping": "Column mapping",
    "map_artifact": "Generated code",
    "match_set": "Matching rules",
    "kpi_candidate": "KPI found",
    "kpi": "KPI",
    "map_branch": "Source rows",
    "map_filter": "Row filter",
    "map_precedence": "Which system wins",
    "map_aggregation": "Roll-up",
    "ref_table": "Code list",
    "business_rule": "Business rule",
    "pipeline": "Pipeline settings",
    "pipeline_source": "Pipeline source",
    "pipeline_expectation": "Pipeline check",
    "pipeline_artifact": "Pipeline code",
    "source_system": "System to connect",
    "gov_control": "Access change",
}

ITEM_STATUS = {
    "proposed": "Waiting for review",
    "needs_owner": "Waiting for the business owner",
    "approved": "Approved",
    "published": "Published",
    "rejected": "Rejected",
    "drifted": "Changed outside Gaia",
    "paused": "On hold: Gaia doesn't read this table now",
    "paused_owner": "On hold: Gaia doesn't read this table now",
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


CHECKED = {  # what a mapping's try-out found
    "compiled": "The formula runs on your data",
    "sample_rows": "Rows tried",
    "null_rate": "Empty in",
    "result_type": "Type it gives",
    "type_ok": "It fits the new column's type",
    "error": "Why it doesn't run",
    "tried": "What Gaia tried",
    "blank_amounts": "Blank amounts",
}
SAID_ELSEWHERE = {
    "expr",
    "reads",
    "repaired_from",
    "one_of_many",
    "add_up_first",
}  # the page says these already


def _converted(v: dict[str, Any]) -> str:
    """The formula gives another type than the new column has. The code converts it, which only fails when a value
    can't be converted."""
    lost, got = v.get("cast_fails"), str(v.get("result_type") or "another type")
    if lost:
        return f"❌ {int(lost):,} of the values tried can't be turned into the new column's type"
    sure = " Every value tried fits." if lost == 0 else ""
    return f"✅ It gives {got}, and Gaia converts it to the new column's type.{sure}"


def _says_something(v: Any) -> bool:
    """Whether ``_validation`` has a line to show, so its heading never stands alone."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return True
    if not isinstance(v, dict):
        return v is not None
    return any(k not in SAID_ELSEWHERE and (x or k not in ("joins_used", "blocker")) for k, x in v.items())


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
        if k in SAID_ELSEWHERE:
            continue
        if k == "type_ok" and val is False:
            st.markdown(_converted(v))
            continue
        if k == "joins_used":
            if val:
                st.markdown(f"**Joined tables it reads:** {', '.join(_short(x) for x in val)}")
            continue
        label = CHECKED.get(str(k), str(k).replace("_", " ").capitalize())
        if k == "null_rate" and isinstance(val, int | float):
            st.markdown(f"**{label}:** {val:.1%}")
        elif k == "blocker":  # true means a problem, unlike every other check
            if val:
                st.markdown("❌ A required column has no source")
        elif isinstance(val, bool):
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
        + f". Gaia sent {_many(len(imp['mappings']), 'mapping')} and {_many(len(imp['joins']), 'join')} back for review. "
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
        else f"The document holds values from the source tables: only {access.WHO_SEES} can download it."
    )
    c = button_row(f"mdoc_{pid}")
    _download(
        c,
        "Excel document",
        lambda: m.download_mapping_document(pid, "xlsx"),
        f"{safe}_mapping.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"mdoc_x_{pid}",
        disabled_reason=reason,
    )
    _download(
        c,
        "Markdown document",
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


# To review's kinds, in the order of the work: what each tab holds
QUEUE_GROUPS: dict[str, tuple[str, list[str]]] = {
    "columns": ("Column meanings", ["column_meaning"]),
    "tables": ("Table names and keys", ["table_meaning", "table_description", "table_key"]),
    "business_rules": ("Business rules", ["business_rule"]),
    "quality": ("Quality rules", ["dq_rule"]),
    "corrections": ("Corrections", ["dq_correction"]),
    "mapping": (
        "Mappings and joins",
        [
            "mapping",
            "map_join",
            "map_branch",
            "map_filter",
            "map_aggregation",
            "map_precedence",
            "ref_table",
            "map_artifact",
        ],
    ),
    "pipelines": (
        "Pipelines",
        ["pipeline", "pipeline_source", "pipeline_expectation", "pipeline_artifact", "source_system"],
    ),
    "kpis": ("KPIs", ["kpi", "kpi_candidate"]),
    "matches": ("Matching rules", ["match_set"]),
    "access": ("Access changes", ["gov_control"]),
}


def review_queue() -> None:
    from gaia.ui.workbench import access_review, review

    m = _model()
    head = _header(
        "To review", "Review the drafts Gaia wrote, and answer its questions about the ones it can't settle."
    )
    goal = _from_goal("Review queue")
    if (said := address.opened(_URLS["Review queue"], lambda: _queue_address(m))) is not None:
        _queue_from_address(m, said)
    if again := st.session_state.pop("_queue_again", None):  # its last draft waits again: open its list
        st.session_state["queue_type"] = again
    _keep("queue_role", "queue_conf", "queue_mine", "queue_type")
    who = head.selectbox(
        "Waiting for",
        ["", "engineer", "owner", *(["security"] if "governance" in m.installed() else [])],
        format_func=lambda v: WAITING_FOR.get(v, v),
        key="queue_role",
        width=170,
    )
    conf = head.selectbox(
        "Gaia's confidence",
        HOW_SURE,
        format_func=_how_sure,
        key="queue_conf",
        width=150,
    )
    st.session_state.setdefault("queue_mine", m.decides())
    mine = head.toggle("Assigned to me", key="queue_mine")
    role = who or None
    min_conf, below = (conf / 100 if conf > 0 else None), (-conf / 100 if conf < 0 else None)
    only = set(goal.get("assets") or []) or None
    fits = m.queue(mine=mine, role=role, min_confidence=min_conf, below=below, assets=only)
    counts = Counter(r["item_type"] for r in fits)
    _undo_strip(m, "item")  # what was just decided on an item's own page
    st.session_state["_queue_fits"] = (
        [(str(r["item_type"]), str(r["item_id"])) for r in fits] if who or conf or only else None
    )
    if who or conf or mine != m.decides():
        _filters_on(m, len(fits), len(m.queue(assets=only)))
    size = {k: sum(counts.get(t, 0) for t in types) for k, (_, types) in QUEUE_GROUPS.items()}
    order = [k for k in QUEUE_GROUPS if size[k]]
    for k in QUEUE_GROUPS:  # the last one of its kind was just decided, so its own list isn't drawn any more
        if not size[k]:
            _undo_strip(m, f"queue_{k}")
    if not order:
        from gaia.ui import questions

        questions.panel(m, [], "queue_done", None)  # how far the questions are, and the answers given (D-217)
        if not (who or conf):
            _nothing_waiting(m, None, mine)
        address.update()
        return
    want = (goal.get("types") or [None])[0] if goal["_fresh"] else None
    ss = st.session_state
    if want:
        ss["queue_type"] = next((k for k, (_, types) in QUEUE_GROUPS.items() if want in types), None)
    ss["_queue_first"] = order[0]
    if ss.get("queue_type") not in order:
        ss["queue_type"] = order[0]
    with st.container(key="typerow"):
        pick = st.segmented_control(
            "What to review",
            order,
            format_func=lambda k: f"{QUEUE_GROUPS[k][0]} :gray[{size[k]:,}]",
            key="queue_type",
            label_visibility="collapsed",
            required=True,
        )
    pick = pick or order[0]
    if pick == "access":
        address.update()
        access_review(m, "queue_access", mine=mine, role=role, min_confidence=min_conf, below=below)
        return
    if pick == "matches":  # decided on their own page, which shows what the rules would match
        from gaia.ui import matches

        address.update()
        matches.waiting(
            m,
            [
                r
                for r in m.queue(mine=mine, role=role, min_confidence=min_conf, below=below)
                if r["item_type"] == "match_set"
            ],
        )
        return
    review(
        m,
        QUEUE_GROUPS[pick][1],
        f"queue_{pick}",
        mine=mine,
        role=role,
        min_confidence=min_conf,
        below=below,
        only=only,
    )
    address.update()


HOW_SURE = [0, 50, 70, 80, 90, -90, -70]  # below zero: less than that


def _how_sure(v: int) -> str:
    return "Any" if not v else f"{v}% or more" if v > 0 else f"Less than {-v}%"


def _queue_lists() -> tuple[str, str, str]:
    """The filter, the table and the page of the list that is open."""
    key = f"queue_{st.session_state.get('queue_type') or ''}"
    return f"{key}_find", f"{key}_table", f"{key}_page"


def _queue_address(m: AppModel) -> dict[str, str]:
    """What the address of To review says: only what differs from how the page opens by itself."""
    ss = st.session_state
    find, table, page = _queue_lists()
    mine = ss.get("queue_mine")
    out = {
        "show": str(ss.get("queue_type") or ""),
        "for": str(ss.get("queue_role") or ""),
        "sure": str(ss.get("queue_conf") or ""),
        "mine": "" if mine is None or mine == m.decides() else "yes" if mine else "no",
        "table": str(ss.get(table) or ""),
        "find": str(ss.get(find) or "").strip(),
        "page": str(int(ss.get(page) or 0) + 1),
    }
    if out["show"] == ss.get("_queue_first"):
        out["show"] = ""
    if out["page"] == "1":
        out["page"] = ""
    return {k: v for k, v in out.items() if v}


def _queue_from_address(m: AppModel, said: dict[str, str]) -> None:
    ss = st.session_state
    if said.get("show") in QUEUE_GROUPS:
        ss["queue_type"] = said["show"]
    elif ss.get("_queue_first"):
        ss["queue_type"] = ss["_queue_first"]
    ss["queue_role"] = said.get("for") if said.get("for") in WAITING_FOR else ""
    if ss["queue_role"] == "security" and "governance" not in m.installed():
        ss["queue_role"] = ""
    ss["queue_conf"] = next((v for v in HOW_SURE if str(v) == said.get("sure")), 0)
    ss["queue_mine"] = {"yes": True, "no": False}.get(said.get("mine", ""), m.decides())
    find, table, page = _queue_lists()
    ss[find], ss[table] = said.get("find", ""), said.get("table", "")
    ss[page] = max(0, int(said["page"]) - 1) if said.get("page", "").isdigit() else 0


def _filters_on(m: AppModel, fits: int, all_: int) -> None:
    """Filters hide whole kinds of drafts, so say so, with one way to turn them all off."""

    def clear() -> None:
        ss = st.session_state
        ss["queue_role"], ss["queue_conf"], ss["queue_mine"] = "", 0, m.decides()
        for k in QUEUE_GROUPS:
            for x in ("find", "table"):
                if f"queue_{k}_{x}" in ss:
                    ss[f"queue_{k}_{x}"] = ""

    with st.container(
        key="notestrip_filters",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            f"{fits:,} of {all_:,} waiting drafts fit your filters. Kinds with none aren’t listed below."
            if fits
            else f"None of the {all_:,} waiting drafts fit your filters."
        )
        st.button("Clear all filters", key="queue_clear", type="tertiary", on_click=clear)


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
    "dq_correction": "Correction",
    "mapping": "Mapping",
    "map_join": "Join",
    "map_artifact": "Generated code",
    "kpi": "KPI",
    "kpi_candidate": "KPI versions",
    "map_branch": "Source rows",
    "map_filter": "Row filter",
    "map_precedence": "Which system wins",
    "map_aggregation": "Roll-up",
    "ref_table": "Code list",
    "business_rule": "Business rule",
    "pipeline": "Pipeline settings",
    "pipeline_source": "Pipeline source",
    "pipeline_expectation": "Pipeline check",
    "pipeline_artifact": "Pipeline code",
    "source_system": "System to connect",
    "gov_control": "Access change",
}

# Plain labels for proposal fields; anything else is shown with its name tidied up.
FIELD_LABELS = {
    "business_name": "Name",
    "semantic_type": "Kind of value",
    "pii": "Personal data",
    "expression": "Expression",
    "rule_type": "Kind of rule",
    "column_name": "Column",
    "columns_json": "Key columns",
    "params_json": "Rule settings",
    "severity": "When it fails",
    "join_type": "Join",
    "condition_sql": "Join condition (SQL)",
    "source_refs_json": "Source columns",
    "transform_type": "Transform",
    "transform_expr": "Transform expression (SQL)",
    "code": "Code",
    "write_mode": "Write as",
    "target_object": "Target table",
    "proposed_definition": "Definition",
    "proposed_sql": "Calculation (SQL)",
    "proposed_dimensions_json": "Break it down by",
    "recommended_variant": "Recommended version",
    "business_definition": "Business definition",
    "expression_sql": "Calculation (SQL)",
    "schedule": "Schedule (Quartz cron)",
    "timezone": "Time zone",
    "monthly_cost_alert": "Monthly cost alert ($)",
    "run_as_json": "Runs as",
    "ingestion_path": "How the data arrives",
    "landing_table": "Landing table",
    "action": "When a row fails",
    "dimensions_json": "Break it down by",
    "group_by_json": "One row for each",
    "aggregates_json": "How each column is worked out",
    "target_grain": "What one row means",
    "grain": "What one row means",
    "source_system": "Source system",
    "key_prefix": "Put in front of each key, so two systems never share one",
    "filter_sql": "Rows to keep (SQL condition)",
    "rule_id": "Business rule",
    "strategy": "How to choose",
    "system_order_json": "Order of systems",
    "recency_column": "Column that says which is newest",
}

FIELD_CHOICES: dict[str, list[str]] = {
    "semantic_type": [s.value for s in SemanticType],
    "pii": [p.value for p in PII],
    "rule_type": list(get_args(RuleType)),
    "severity": list(get_args(Severity)),
    "join_type": ["left", "inner"],  # what Gaia builds; "right" and "full" were written as inner until D-198
    "transform_type": list(get_args(TransformType)),
    "write_mode": ["view", "table", "merge"],
    "strategy": ["system_of_record", "most_complete", "most_recent"],
    "action": list(get_args(Action)),
}

# A choice in plain words, where its name alone doesn't say what it does.
CHOICE_WORDS: dict[str, dict[str, str]] = {
    "severity": {"warn": "Warning: people hear about it", "error": "Error: counts as a serious problem"},
    "op": {**rule_words.OPS, "!=": "is never the same as"},
    "join_type": {
        "left": "Left: keep every row of the main table",
        "inner": "Inner: only rows that have a match",
    },
    "strategy": {
        "system_of_record": "System of record first, others fill gaps",
        "most_recent": "Most recently changed value",
        "most_complete": "First system that has a value",
    },
    "action": {
        "quarantine": "Keep it aside",
        "drop": "Drop it",
        "fail": "Stop the load",
        "warn": "Load it and count it",
    },
}
FIELD_HELP: dict[str, str] = {
    "join_type": (
        "Left keeps every row of the main table. A row with no match in the joined table gets blanks in the "
        "columns from it. Inner keeps only rows that have a match, so the others are left out of the new "
        "table. Gaia drafts left, so no row is left out without anyone deciding it. The main table is always "
        "on the left because the target's key comes from it: to keep every row of the other table, make it "
        "the main table."
    ),
}


def _item_fields(
    m: AppModel,
    item_type: str,
    row: dict[str, Any],
    fields: list[str],
    key: str,
    yours: dict[str, Any] | None = None,
) -> Any:
    """``_field_editor`` for an item. A mapping's source is picked from the project's columns, and the SQL follows it."""
    if item_type != "mapping" or not {"source_refs_json", "transform_expr"} <= set(fields):
        return _field_editor(row, fields, key, LONG_TEXT.get(item_type), yours)
    from gaia.services.mapping.reads import one_source, with_source

    sql = str(row.get("transform_expr") or "")
    types, words = m.mapping_columns(row), m.mapping_column_names(row)
    was = str(one_source(sql) or "").lower()
    now = next((c for c in types if c.lower() == was), None)
    picked = st.selectbox(
        "Source column",
        list(types),
        index=list(types).index(now) if now else None,
        key=f"{key}_source",
        format_func=lambda c: (
            f"{c}: {words[c.lower()]} ({types[c]})" if c.lower() in words else f"{c} ({types[c]})"
        ),
        placeholder="Pick a column" if not sql else "The SQL below says it. Pick a column to copy it instead",
        help="The columns of this project's source tables. The SQL changes with it.",
    )
    new = with_source(sql, picked) if picked and picked != now else sql
    if yours and yours.get("transform_expr") and new == sql:
        new = str(yours["transform_expr"])
    typed = _typed_in(
        st.text_area,
        "SQL that fills the column",
        new,
        key=f"{key}_transform_expr_{picked}",
        height=80,
        help="For a plain copy this is only the column. Change it to work the value out in another way.",
    )
    # "Unmapped" ends with the SQL that is picked or typed here, and stays without any
    kind = ("transform_type",) if row.get("transform_type") == "unmapped" else ()
    rest = [f for f in fields if f not in ("source_refs_json", "transform_expr", *kind)]
    edits = _field_editor(row, rest, key, yours=yours)
    if edits is None or typed.strip() == sql.strip():
        return edits
    return {**edits, "transform_expr": typed.strip()}


# Fields edited in a text area for these item types (a paragraph, not a label).
LONG_TEXT = {"table_description": {"description"}}


def _field_editor(
    row: dict[str, Any],
    fields: list[str],
    key: str,
    long: set[str] | None = None,
    yours: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Inputs for the editable fields: choices as dropdowns, JSON checked. Returns changed fields, or
    None when something isn't valid (the error is shown next to the field). ``yours``: ``_yours``."""
    yours = yours or {}
    edits: dict[str, Any] = {}
    ok = True
    for k in fields:
        label = FIELD_LABELS.get(k, k.replace("_", " ").capitalize())
        val = row.get(k)
        cur = "" if val is None else str(val)
        start = str(yours.get(k) or "") if k in yours else cur
        if k in FIELD_CHOICES:
            opts = FIELD_CHOICES[k] if cur in FIELD_CHOICES[k] or not cur else [cur, *FIELD_CHOICES[k]]
            words = CHOICE_WORDS.get(k, {})
            _keep(f"{key}_{k}")
            st.session_state.setdefault(f"{key}_{k}", start if start in opts else opts[0])
            new = st.selectbox(
                label,
                opts,
                key=f"{key}_{k}",
                format_func=lambda v, words=words: words.get(v) or v.replace("_", " ").capitalize(),
                help=FIELD_HELP.get(k),
            )
        elif k == "code" or k.endswith(("_sql", "_expr")):
            new = _typed_in(st.text_area, label, start, key=f"{key}_{k}", height=160 if k == "code" else 80)
        elif long and k in long:
            new = _typed_in(st.text_area, label, start, key=f"{key}_{k}", height=110, max_chars=1000)
        elif k.endswith("_json") and _plain_json(k, row, key):
            parts, fine = _json_editor(label, k, json.loads(cur or "[]"), f"{key}_{k}", yours.get(k))
            ok = ok and fine
            new = cur if parts == json.loads(cur or "[]") else json.dumps(parts)
        elif k.endswith("_json"):
            label = f"{label} (JSON)"
            new = _typed_in(st.text_area, label, start, key=f"{key}_{k}", height=90)
            try:
                json.loads(new or "null")
            except ValueError:
                st.error(f"{label} isn't valid JSON.")
                ok = False
        else:
            new = _typed_in(st.text_input, label, start, key=f"{key}_{k}")
        if new != cur:
            edits[k] = new
    return edits if ok else None


PART_LABELS = {
    "target_column": "Column",
    "expr": "Worked out as",
    "note": "Note",
    "min": "Lowest allowed",
    "max": "Highest allowed",
    "left": "First column",
    "op": "How they compare",
    "right": "Second column",
    "regex": "Pattern (regular expression)",
    "values": "Allowed values",
    "ref_asset": "Table that must hold it",
    "ref_column": "Column in that table",
    "timestamp_column": "Column with the load time",
    "max_age_hours": "Hours it may be old",
    "row_condition": "Condition (SQL)",
    "treat_blank_as_null": "Treat blank as missing",
    "exclusive_min": "The lowest value itself isn't allowed",
    "exclusive_max": "The highest value itself isn't allowed",
    "allow_null": "Skip rows where one of them is blank",
    "max_change_pct": "Most it may change between runs (%)",
}


def _part_label(k: str) -> str:
    return PART_LABELS.get(k, k.replace("_", " ").capitalize())


def _part_words(k: str, v: Any) -> str:
    """A setting's value as people say it: ">=" is "is never less than", True is Yes."""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, list):
        return ", ".join(map(str, v))
    return CHOICE_WORDS["op"].get(str(v), str(v)) if k == "op" else str(v)


def _flat(v: Any) -> bool:
    return v is None or isinstance(v, str | int | float | bool)


def _plain_json(k: str, row: dict[str, Any], key: str) -> bool:
    """The stored value is a plain list, a table or a set of settings, so it is changed in fields and not as JSON
    (D-222). A rule whose kind was just changed needs other settings: those are typed."""
    if k == "params_json" and st.session_state.get(f"{key}_rule_type", row.get("rule_type")) != row.get(
        "rule_type"
    ):
        return False
    try:
        v = json.loads(row.get(k) or "[]")
    except ValueError:
        return False
    if k == "group_by_json":  # SQL, which may hold commas: one field for each
        return isinstance(v, list) and all(isinstance(x, str) for x in v)
    if isinstance(v, list):
        if all(isinstance(x, dict) for x in v) and v:
            return all(_flat(y) for x in v for y in x.values())
        return all(isinstance(x, str) and "," not in x for x in v)
    return isinstance(v, dict) and all(
        _flat(x) or (isinstance(x, list) and all(isinstance(y, str) and "," not in y for y in x))
        for x in v.values()
    )


def _names_in(text: str) -> list[str]:
    return [x.strip() for x in text.split(",") if x.strip()]


def _json_editor(label: str, k: str, v: Any, key: str, yours: Any = None) -> tuple[Any, bool]:
    """Fields for a stored list, table or set of settings. Returns the new value and whether it can be saved.
    ``yours``: the settings as a person had them before they pressed Undo."""
    if k == "group_by_json":
        st.markdown(f"**{label}**")
        st.caption("Clear a field to stop grouping by it.")
        parts = [
            _typed_in(st.text_input, f"Part {i + 1}", x, key=f"{key}_{i}", label_visibility="collapsed")
            for i, x in enumerate(v)
        ]
        parts.append(
            _typed_in(st.text_input, "Add one more", key=f"{key}_new", placeholder="A column or SQL")
        )
        return [x.strip() for x in parts if x.strip()], True
    if isinstance(v, list) and v and {"target_column", "expr"} <= set(v[0]):
        st.markdown(f"**{label}**")
        rows = []
        for i, x in enumerate(v):
            typed = _typed_in(st.text_input, str(x["target_column"]), x["expr"] or "", key=f"{key}_{i}")
            rows.append({**x, "expr": typed})
        return rows, True
    if isinstance(v, list) and v and isinstance(v[0], dict):
        st.markdown(f"**{label}**")
        cols = list(v[0])
        grid = st.data_editor(
            pd.DataFrame(v, columns=cols),
            hide_index=True,
            width="stretch",
            key=key,
            disabled=[c for c in cols if c in ("target_column", "note")],
            column_config={c: st.column_config.Column(_part_label(c)) for c in cols},
        )
        rows = [
            {c: None if x is None or x is pd.NA else x for c, x in r.items()} for r in grid.to_dict("records")
        ]
        return rows, True
    if isinstance(v, list):
        said = _typed_in(st.text_input, label, ", ".join(v), key=key, help="Separate them with commas.")
        return _names_in(said), True
    try:
        before = json.loads(yours or "{}")
    except ValueError:
        before = {}
    start = {**v, **{n: x for n, x in before.items() if n in v}} if isinstance(before, dict) else v
    out: dict[str, Any] = {}
    ok = True
    for name, x in v.items():
        at, says = f"{key}_{name}", _part_label(name)
        if isinstance(x, bool):
            out[name] = st.checkbox(says, x, key=at)
        elif name == "op" and x in CHOICE_WORDS["op"]:
            ops = list(CHOICE_WORDS["op"])
            out[name] = st.selectbox(
                says, ops, index=ops.index(x), key=at, format_func=CHOICE_WORDS["op"].__getitem__
            )
        elif isinstance(x, list):
            out[name] = _names_in(
                _typed_in(
                    st.text_input,
                    says,
                    ", ".join(map(str, start[name] or [])),
                    key=at,
                    help="Separate them with commas.",
                )
            )
        else:
            typed = _typed_in(st.text_input, says, start[name], key=at)
            out[name] = x if typed == ("" if x is None else str(x)) else typed.strip() or None
            if isinstance(x, int | float) and out[name] is not None and out[name] != x:
                try:
                    out[name] = int(typed) if typed.strip().lstrip("-").isdigit() else float(typed)
                except ValueError:
                    st.error(f"{says} has to be a number.")
                    ok = False
    return out, ok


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
    if item_type == "map_precedence":
        return f"{kind} for {row.get('target_column')} in {asset or row.get('target_entity') or ''}"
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
            v = CHOICE_WORDS.get(k, {}).get(str(v)) or str(v).replace("_", " ").capitalize()
        elif k == "ingestion_path":
            v = INGEST_LABEL.get(str(v), str(v))
        if k.endswith("_json") and isinstance(v, str):
            with contextlib.suppress(ValueError):
                v = json.loads(v)
            if v in ([], {}, None):
                continue
        if isinstance(v, dict) and all(_flat(x) or isinstance(x, list) for x in v.values()):
            says = "; ".join(f"{_part_label(n)}: {_part_words(n, x)}" for n, x in v.items() if x is not None)
            st.markdown(f"**{html.escape(label)}:** {html.escape(says)}", unsafe_allow_html=True)
            continue
        if isinstance(v, list) and all(isinstance(x, dict) for x in v):
            st.markdown(f"**{label}:**")
            cols = [c for c in v[0] if any(x.get(c) not in (None, "") for x in v)]
            _table(_df([{_part_label(c): x.get(c) for c in cols} for x in v]), hide_index=True)
            continue
        if isinstance(v, list):
            v = ", ".join(str(x) for x in v)
        if _is_code(k) and v not in (None, ""):
            st.markdown(f"**{label}:**")
            st.code(
                str(v),
                language="python" if str(v).lstrip().startswith(("import ", "from ", "#")) else "sql",
                wrap_lines=True,
            )
        elif isinstance(v, dict | list):
            st.markdown(f"**{label}:**")
            st.json(v)
        else:
            st.markdown(f"**{label}:** {v}")


def _decided(m: Any, item_type: str, item_id: str, row: dict[str, Any], editable: list[str]) -> None:
    """Already decided: change it, retire it, or reopen it (D-075)."""
    status = str(row["status"])
    if item_type == "kpi" and not m.read_only():
        _kpi_saved(m, item_id)
    who = row.get("reviewer") or "someone"
    when = _near(row.get("reviewed_at"))
    st.markdown(f"**{ITEM_STATUS.get(status, status)}** by {who}" + (f", {when}" if when else ""))
    if note := str(row.get("review_note") or ""):
        together = note.lower() in ("bulk approve", "bulk approval")
        st.caption("Approved together with others Gaia was sure about." if together else note)
    if status in ("approved", "published"):
        if takes_out(item_type, row) and st.button("See the rows it leaves out", key=f"out_{item_id}"):
            leaving.again(m.rows_left_out(item_type, item_id))
        if not m.review.may(m.actor, row, item_type, "approve"):
            st.caption("You can read this. Someone who decides it can change or retire it.")
            return
        if item_type == "source_system":  # changed in its own form, and reviewed again (D-208)
            _retire(m, item_type, item_id, row)
            return
        # what has no fields to edit here is changed in its own place, so only retiring is left
        if item_type == "ref_table":
            st.caption("Change the words in the list itself. The new version is then approved here.")
            editable = []
        change, retire = st.tabs(["Change it", "Retire it"]) if editable else (None, st.container())
        if change is not None:
            with change:
                st.caption(
                    (
                        "Saving makes a new version. Its words and then its SQL are approved again. The version "
                        "approved before stays in use until then."
                        if item_type == "business_rule"
                        else "Saving makes a new approved version. The new table follows when its code is written, "
                        "approved and built again. The old version stays in History."
                        if item_type in MAPPED
                        else "Saving makes a new approved version and publishes it again. The old one stays in History."
                    )
                    + (
                        " If you change the formula, someone else approves it first, and this one stays in use until "
                        "then."
                        if item_type == "kpi" and not m.alone()
                        else ""
                    )
                )
                form = f"chg_{item_id}_{row['version']}"  # after saving, the fields start from what was saved
                edits = _item_fields(m, item_type, row, editable, form)
                if item_type == "dq_rule" and edits and set(edits) & RULE_ITSELF:
                    edits = _sentence_for(m, row, edits, form)
                    if _tried_words(m, item_id, row, edits).get("error"):
                        edits = None
                edits = _meaning_too(m, item_type, row, edits, form)
                if item_type == "kpi" and edits and "name" in edits:
                    st.caption(
                        "The measure in the metric view gets the new name. A dashboard that uses the old name has to "
                        "use the new one."
                    )
                note = _typed_in(st.text_input, "Why the change", key=f"{form}_note")
                if (
                    need.button("Save change", needs=edits, say="Change something first.", type="primary")
                    and (saved := _guard(m.change_item, item_type, item_id, edits, note or None)) is not None
                ):
                    _formula_waits(saved)
                    if item_type == "kpi" and not _waits(saved):
                        _remember_kpi(saved, None)
                    _run().clear()
                    if _waits(saved):
                        st.rerun()
                    _done("Saved as a new approved version.")
        with retire:
            _retire(m, item_type, item_id, row)
    elif status in ("rejected", "retired") and not m.review.may(m.actor, row, item_type, "reopen"):
        st.caption("You can read this. Someone who decides it can reopen it.")
    elif status in ("rejected", "retired"):
        st.caption("Reopen it to put it back in the review queue for a fresh decision.")
        note = _typed_in(st.text_input, "Why reopen", key=f"reo_{item_id}_{row['version']}")
        if (
            st.button("Reopen", type="primary")
            and _guard(m.reopen_item, item_type, item_id, note or None) is not None
        ):
            _run().clear()
            _done("Reopened. It waits for a decision again.")
    elif status == "drifted":
        st.caption("Someone changed this outside Gaia. Its newer version is waiting in the review queue.")
    else:
        st.caption("A newer version replaced this one. Open the item again to see the current version.")


def _retire_effect(item_type: str, row: dict[str, Any]) -> str:
    """What retiring this one does, with its own number where there is one."""
    if item_type == "map_filter":
        n = int(row.get("rows_removed") or 0)
        rows = (
            "The row it leaves out comes"
            if n == 1
            else f"The {n:,} rows it leaves out come"
            if n
            else "Its rows come"
        )
        return f"{rows} back the next time Gaia builds the table. Until then the table stays as it is."
    if item_type in MAPPED:
        return "The new table does without it from the next build. Until then the table stays as it is."
    return RETIRE_EFFECT.get(item_type, "It stops being used. History keeps every version.")


def _retire(m: Any, item_type: str, item_id: str, row: dict[str, Any] | None = None) -> None:
    st.caption(_retire_effect(item_type, row or {}))
    reason = _typed_in(st.text_input, "Why", key=f"ret_{item_id}")
    if need.button("Retire", needs=reason) and _guard(m.retire_item, item_type, item_id, reason) is not None:
        _run().clear()
        _done("Retired. History keeps every version.")


# what a new table is made from: it changes the table at its next build, and nothing in the catalog
MAPPED = frozenset(
    {"mapping", "map_join", "map_filter", "map_branch", "map_aggregation", "map_precedence", "ref_table"}
)
RETIRE_EFFECT = {
    "source_system": "It leaves the list. If Gaia already created the load, it keeps running until an engineer "
    "deletes it in Databricks.",
    "column_meaning": "Gaia clears the catalog comment it wrote. The next meaning run proposes a new meaning.",
    "table_meaning": "Gaia shows the technical table name again until a new name is approved.",
    "table_description": "If the table comment is still Gaia's text, Gaia puts back the comment that was there before.",
    "table_key": "Gaia removes the key from Unity Catalog, and columns it stopped from being blank accept blanks again.",
    "dq_rule": "The rule stops running and isn't drafted again.",
    "dq_correction": "The corrected table shows these values as they were loaded again. Gaia doesn't draft this correction again.",
    "kpi": "Dashboards and Genie can't use this KPI any more. You can reopen it later.",
    "match_set": "If you retire the rules, Gaia stops updating the table. It stays as it is, and your answers are kept.",
    "map_artifact": "Gaia stops managing the code. Tables it already wrote stay as they are.",
    "pipeline": "Gaia doesn't draft or release this pipeline any more. What already runs in Databricks keeps running "
    "until someone pauses its job there. You can reopen it later.",
    "pipeline_artifact": "Gaia can't deploy this code any more. What already runs in Databricks keeps running.",
    "pipeline_expectation": "Gaia takes the check out and writes the pipeline's code again, for you to approve.",
    "pipeline_source": "The pipeline's code stays as it is. Gaia no longer shows this source as confirmed.",
}


EXCEPTION_LABEL = {
    "admin_override": "Admin decided for the owner",
    "on_behalf": "Recorded for someone else",
    "self_certified": "Defined and made official by one person",
    "self_promotion": "Reviewed and promoted by one person",
    "self_grant": "Gave themselves a role",
    "self_approval": "Approved their own work",
    "masking_off": "Showed personal data unmasked",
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
            "When": _near(r.get("event_at")),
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
    if not st.toggle(
        f"{owner} agreed outside Gaia" if owner else "Someone else agreed to this, outside Gaia",
        key=f"ob_{item_id}",
        help="Record a decision made by email, chat or in a meeting. It's listed with the approval exceptions.",
    ):
        return None
    who = _typed_in(st.text_input, "Who agreed", owner or "", key=f"ob_who_{item_id}")
    how = st.selectbox("How", ON_BEHALF_METHODS, key=f"ob_how_{item_id}")
    ref = _typed_in(
        st.text_input,
        "Evidence",
        key=f"ob_ref_{item_id}",
        placeholder="Email subject and date, meeting date, document link",
    )
    why = _typed_in(st.text_input, "Why they couldn't approve here (optional)", key=f"ob_why_{item_id}")
    if not who.strip() or not ref.strip():
        st.caption("Say who agreed and where the evidence is.")
        return False
    return {"acting_for": who.strip(), "method": how, "evidence_ref": ref.strip(), "reason": why.strip()}


def _provenance(p: dict[str, Any]) -> None:
    """Which AI call drafted this, and what it was sent, as names and counts (D-132)."""
    if p.get("call_id"):
        st.caption("Drafted by AI" + (f", with the model {p['model']}." if p.get("model") else "."))
        with st.expander("What the AI was sent"):
            st.caption("The prompt and answer text are never stored, only their fingerprints.")
            rows = [
                ("AI call", str(p["call_id"])[:8]),
                ("Prompt", str(p.get("prompt_template") or "-")),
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
        kind, _, _ = str(p["derived_from"]).partition(":")
        what = KIND_LABEL.get(kind, "item").lower()
        st.caption(
            "Gaia made this from an earlier version of it."
            if kind == (st.session_state.get("item") or ("",))[0]
            else f"Gaia made this from an approved {what}."
        )


def _item_address() -> dict[str, str]:
    at = st.session_state.get("item")
    return {"type": str(at[0]), "id": str(at[1])} if at else {}


def review_item() -> None:
    from gaia.ui import address

    m = _model()
    ro = m.read_only()
    if (said := address.opened(_URLS["Review item"], _item_address)) and said.get("type") in ITEM_TYPES:
        st.session_state["item"] = (said["type"], said.get("id", ""))  # a reload, a bookmark or Back
        if "item_from" not in st.session_state and not ro:  # after a reload the list is still where it was
            st.session_state["item_from"] = "Review queue"
    current = st.session_state.get("item")
    address.update(quiet=True)
    if not current:
        _header(
            "Review item",
            "What Gaia drafted, why, and what happened to it since. Read only."
            if ro
            else "See what Gaia drafted and why, then approve or reject it.",
        )
    if ro:
        st.caption("Read only: auditors can't change items.")
    if not current and not ro:
        nxt = m.queue(mine=True) or m.queue()
        with st.container(border=True):
            if nxt:
                st.markdown(
                    f"**{len(nxt)} items are waiting.** Start with the one Gaia is most sure about, or pick one from the list."
                )
                if st.button("Review the next item", type="primary", icon=":material/arrow_forward:"):
                    st.session_state["item"] = (nxt[0]["item_type"], nxt[0]["item_id"])
                    st.session_state.pop("item_back", None)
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
    with st.expander("Look up an item by the id from the audit log"):
        t = st.selectbox(
            "Kind",
            list(ITEM_TYPES),
            index=list(ITEM_TYPES).index(current[0]) if current else 0,
            format_func=lambda k: KIND_LABEL.get(k, k.replace("_", " ").capitalize()),
        )
        i = st.text_input("Item id", current[1] if current else "")
        if st.button("Open") and i:
            st.session_state["item"] = (t, i.strip())
            st.session_state.pop("item_back", None)
            st.rerun()


def _part(title: str) -> None:
    st.markdown(f'<div class="panel-title part">{html.escape(title)}</div>', unsafe_allow_html=True)


def _now_and_then(now: str, then: str) -> None:
    """What a changed formula does to the number, before anything is saved."""
    st.markdown(
        f"On today's data this KPI is <b>{html.escape(now)}</b><br>With your formula it is "
        f"<b>{html.escape(then)}</b><br>Nothing is saved yet.",
        unsafe_allow_html=True,
    )


def _remember_kpi(row: dict[str, Any], numbers: tuple[str, str] | None) -> None:
    said = f"{row['name']} is saved as version {row['version']}."
    if numbers:
        said += f" On today's data it was {numbers[0].rstrip('.')}, and now it is {numbers[1].rstrip('.')}."
    st.session_state["kpi_saved"] = (str(row["kpi_id"]), int(row["version"]), said, time.time())


def _kpi_saved(m: AppModel, kid: str) -> None:
    """That this person just changed this KPI, with Undo, where the KPI is shown."""
    of, version, said, at = st.session_state.get("kpi_saved") or ("", 0, "", 0.0)
    if of != kid or time.time() - at > desk.SAID:
        return
    with st.container(
        key=f"okstrip_saved_{kid}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;{html.escape(said)}',
            unsafe_allow_html=True,
            width="stretch",
        )
        if (
            st.button("Undo", key=f"kpi_undo_{kid}", type="tertiary")
            and (row := _guard(m.undo_kpi_change, kid, version)) is not None
        ):
            st.session_state.pop("kpi_saved", None)
            _publish_kpi(m, row)
            _run().clear()
            if _waits(row):
                _formula_waits(row)
                st.rerun()
            _done(f"Undone. {row['name']} is what it was before, as version {row['version']}.")


def _publish_kpi(m: AppModel, row: dict[str, Any]) -> None:
    if not _waits(row) and m.g.cfg.publish.mode != "auto_on_approve" and m.can_run_jobs():
        m.start_job(PUBLISH_JOB, again=True)


def _meaning_too(
    m: AppModel, item_type: str, row: dict[str, Any], edits: dict[str, Any] | None, key: str
) -> dict[str, Any] | None:
    """A KPI whose formula was changed and whose words weren't: offer words for the new formula, taken unless the
    person says no."""
    if item_type != "kpi" or not edits or "expression_sql" not in edits:
        return edits
    try:
        now, then = m.kpi_change(str(row["kpi_id"]), str(edits["expression_sql"]), edits.get("unit"))
    except (ValueError, KeyError) as err:
        st.error(_err(err))
        return None
    _now_and_then(now, then)
    if "business_definition" in edits:
        return edits
    said = m.kpi_words(str(row["source_asset"]), str(edits["expression_sql"]))
    st.warning(
        "You changed the formula, and its meaning still describes the one before.",
        icon=":material/edit_note:",
    )
    if said and st.checkbox(f"Change the meaning to: “{md_plain(said)}”", value=True, key=f"{key}_words"):
        return {**edits, "business_definition": said}
    return edits


INLINE_EDIT = ("column_meaning", "table_meaning", "table_description", "dq_rule")


def _item_title(item_type: str, row: dict[str, Any], asset: str | None) -> tuple[str, str]:
    """An item's page title, and the line under it (HTML): where it is and what kind of item it is."""
    kind = KIND_LABEL.get(item_type, item_type.replace("_", " ").capitalize())
    name = {
        "column_meaning": row.get("business_name") or row.get("column_name"),
        "table_meaning": row.get("business_name"),
        "dq_rule": rule_words.said(row) if item_type == "dq_rule" else None,
        "kpi": row.get("name"),
        "business_rule": row.get("name"),
        "gov_control": row.get("title"),
        "dq_correction": row.get("title"),
        "source_system": row.get("name"),
        "pipeline_artifact": f"Code of the {str(row.get('pipeline_id') or '').removeprefix('pl:')} pipeline",
        "match_set": f"Match {row.get('name')}",
        "mapping": row.get("target_column"),
    }.get(item_type)
    where = html.escape(_short(asset or str(row.get("asset_id") or "")))
    if item_type == "column_meaning":
        where = f'<span class="mono">{html.escape(str(row.get("column_name")))}</span> in {where}'
    elif where:
        where = f'<span class="mono">{where}</span>'
    if not name:
        return _item_heading(item_type, row, _short(asset) if asset else None), where
    word = "an" if kind[:1].lower() in "aeiou" else "a"
    said = f"{word} {kind if kind.isupper() else kind[:1].lower() + kind[1:]}"
    return str(name), f"{where}, {said}" if where else said[:1].upper() + said[1:]


ITEM_HEAD = {  # over what an item says, once it is decided
    "approved": "What was approved",
    "published": "What was approved",
    "drifted": "What was approved",
    "rejected": "What was rejected",
    "retired": "What was in use before",
}


def _another_opened() -> None:
    """The next item took the place of the one just decided, with its Approve button where the last click was: say
    so, and go to its top. The time makes each script new to the browser, which runs one once."""
    st.info("This is the next one that waits.", icon=":material/arrow_forward:")
    st.html(
        f"<script>/* {datetime.now(UTC).timestamp()} */ setTimeout(() => "
        "document.querySelector('.st-key-item_next_up')?.scrollIntoView({block: 'center'}), 150);</script>",
        unsafe_allow_javascript=True,
    )


def _review_item(m: AppModel, ro: bool, current: tuple[str, str]) -> None:
    item_type, item_id = current
    try:
        d = m.item(item_type, item_id)
    except KeyError as e:
        _header("Review item")
        st.error(_err(e))
        return
    row = d["row"]
    if (
        item_type == "kpi_candidate"
        and row["status"] in WAITING
        and not _item_back(item_id)
        and _choose_versions(m, item_id)
    ):
        st.session_state.pop("item", None)
        st.switch_page(_pages()["KPI library"])
    title, sub = _item_title(item_type, row, d["asset"])
    right = _header(title, sub, leaf=title)
    if (after := st.session_state.pop("item_after", None)) and tuple(after[0]) == (item_type, item_id):
        with st.container(key="item_next_up"):
            _undo_strip(m, "item")
            _another_opened()
    else:
        _undo_strip(m, "item")
    own = m.owner_of(str(d["asset"]))
    waiting = row["status"] in ("proposed", "needs_owner")
    owner_call = row["status"] == "needs_owner" or row.get("assigned_role") == "owner"
    who = str(row.get("assigned_to") or ("engineers" if not owner_call else own.reviewer))
    if item_type == "gov_control":
        who = WAITING_FOR["security"]
    word, cls = _conf_word(row.get("confidence"), m.g.cfg.review.bulk_approve_min_confidence)
    chips = (
        _sure_chip({**row, "item_type": item_type})
        if asks_if_personal(item_type, row) or by_a_person(item_type, row)
        else f'<span class="gaia-chip {cls}">{word}</span>'
        if word and row.get("confidence") is not None
        else ""
    )
    mine = waiting and (
        m.can_approve_access()
        if item_type == "gov_control"
        else m.review.may(m.actor, {**row, "item_type": item_type}, item_type, "approve")
    )
    state = (
        f"Waiting for {'you' if mine else who.split('@')[0]}"
        if waiting
        else ("Taken off" if row["operation"] == "remove" else "In place")
        if item_type == "gov_control" and row["status"] == "published"
        else ITEM_STATUS.get(str(row["status"]), str(row["status"]).replace("_", " ").capitalize())
    )
    right.markdown(
        f'{chips} <span class="gaia-chip" title="{html.escape(who if waiting else "")}">{html.escape(state)}</span>',
        unsafe_allow_html=True,
        width="content",
    )
    if back := _item_back(item_id):
        if right.button(back[1], key="item_back_go", icon=":material/arrow_back:"):
            st.switch_page(_pages()[back[0]])
    else:
        came = st.session_state.get("item_from")
        if (
            came in _pages()
            and came != "Review item"
            and right.button(
                "Back to the list" if came == "Review queue" else f"Back to {_pages()[came].title}",
                key="item_from_go",
                icon=":material/arrow_back:",
                type="tertiary",
            )
        ):
            st.switch_page(_pages()[came])
        if (
            not ro
            and (nxt := _next_item(m, item_type, item_id))
            and right.button("Next item", key="item_next")
        ):
            st.session_state["item"] = nxt
            st.rerun()
    if item_type == "gov_control":
        with st.container(key="panel_control"):
            _control_page(m, item_id, row, d)
        return
    if item_type == "match_set":
        from gaia.ui import matches

        matches.detail(m, item_id)
        return
    edits: dict[str, Any] | None = {}
    left, side = st.columns([2.35, 1], gap="medium")
    inline = item_type in INLINE_EDIT and waiting and not ro
    with left:
        with st.container(key="panel_proposal"):
            head = st.container(
                horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"
            )
            says = "Proposal" if waiting else ITEM_HEAD.get(str(row["status"]), "This version")
            head.markdown(f'<div class="panel-title">{says}</div>', unsafe_allow_html=True, width="content")
            if inline:
                head.markdown(
                    '<div class="gaia-meta">Changes are kept as a new version</div>',
                    unsafe_allow_html=True,
                    width="content",
                )
                fields = _editable(d)
                if (
                    item_type == "dq_rule"
                    and row.get("rule_type") in TABLE_RULES
                    and not row.get("column_name")
                ):
                    fields = [f for f in fields if f != "column_name"]  # it isn't about one column
                if asks_if_personal(item_type, row):  # answered beside the Approve button
                    fields = [f for f in fields if f != "pii"]
                edits = _inline_editor(
                    row,
                    fields,
                    f"edit_{item_id}_{row['version']}",
                    _yours(item_type, item_id, row["version"]),
                )
                if item_type == "dq_rule" and edits and set(edits) & RULE_ITSELF:
                    edits = _sentence_for(m, row, edits, f"edit_{item_id}_{row['version']}")
            else:
                _show_fields({k: row.get(k) for k in d["editable"]})
            _item_details(m, ro, item_type, item_id, row, d, edits if inline else None)
        _evidence(m, item_type, item_id, d)
        if not ro:
            with st.container(key="fold_history"), st.expander("History"):
                _history(d)
    with side.container(key="panel_decision"):
        st.markdown(
            f'<div class="panel-title">{"Your decision" if waiting and not ro else "Decision"}</div>',
            unsafe_allow_html=True,
        )
        if (told := st.session_state.pop("decision_said", None)) and told[0] == item_id:
            st.success(told[1])
        if ro:
            _read_only_item(row, d)
        elif waiting:
            _decide(m, item_type, item_id, row, d, own, owner_call, edits, inline)
        else:
            _decided(m, item_type, item_id, row, _editable(d))


def _change_words(change: dict[str, Any]) -> str:
    """One field that is different from the version before: "Highest allowed: 15, was 10"."""
    f = str(change["field"])
    label = FIELD_LABELS.get(f, f.replace("_", " ").capitalize())
    if "now" not in change:
        return label
    was, now = change["was"], change["now"]
    if f.endswith("_json"):
        a, b = (json.loads(x or "null") for x in (was, now))
        if not isinstance(a, dict) or not isinstance(b, dict):
            return label
        parts = [
            f"{_part_label(k)}: {_part_words(k, b.get(k))}, was {_part_words(k, a.get(k))}"
            if a.get(k) is not None and b.get(k) is not None
            else f"{_part_label(k)}: {_part_words(k, b[k])}"
            if b.get(k) is not None
            else f"{_part_label(k)}: taken out"
            for k in dict.fromkeys([*b, *a])
            if a.get(k) != b.get(k)
        ]
        return ". ".join(x if len(x) <= 160 else f"{x[:157]}…" for x in parts)
    words = CHOICE_WORDS.get(f, {})
    said = [words.get(str(x), str(x or "nothing")) for x in (now, was)]
    return f"{label}: {said[0]}, was {said[1]}" if max(map(len, said)) <= 80 else f"{label}: {said[0][:157]}"


def _changed(d: dict[str, Any], version: Any) -> str:
    got = (d.get("changes") or {}).get(int(version or 0))
    if got is None:
        return "First version"
    return ". ".join(_change_words(c) for c in got) or "Only the decision"


def _history(d: dict[str, Any]) -> None:
    _table(
        _df(
            [
                {
                    # who and when first: the table is wider than the page, and what changed is the widest
                    "Status": ITEM_STATUS.get(str(r.get("status")), str(r.get("status") or "")),
                    "Decided by": _who_words(r.get("reviewer")),
                    "Decided": _near(r.get("reviewed_at")),
                    "Suggested by": _who_words(r.get("proposed_by")),
                    "Suggested": _near(r.get("proposed_at")),
                    "What changed": _changed(d, r.get("version")),
                    "Note": evidence_words.note(r.get("review_note")),
                }
                for r in d["history"]
            ]
        ),
        hide_index=True,
    )


def _who_words(by: Any) -> str:
    """Who did it, for people: Gaia's own names for its models and jobs say nothing outside the audit log."""
    name = str(by or "")
    if name.startswith("ai:"):
        return "Gaia's AI"
    if name.startswith(("gaia:", "gaia-", "rule:")):
        return "Gaia"
    if name.startswith("drift:"):  # drafted because of a change outside Gaia; who made it isn't always known
        who = name.partition(":")[2]
        return "Gaia, after a change in Databricks" + ("" if who in ("", "unknown") else f" by {who}")
    return name.removeprefix("user:")


def _inline_editor(
    row: dict[str, Any], fields: list[str], key: str, yours: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The proposal's own fields, ready to change: short ones side by side, long ones below."""
    long = [f for f in fields if f in ("description", "expression", "condition_sql") or f.endswith("_json")]
    short = [f for f in fields if f not in long]
    edits: dict[str, Any] = {}
    ok = True
    n = 4 if len(short) == 4 else 3
    for i in range(0, len(short), n):
        for col, f in zip(st.columns(n), short[i : i + n], strict=False):
            with col:
                got = _field_editor(row, [f], key, yours=yours)
            edits.update(got or {})
            ok = ok and got is not None
    got = _field_editor(row, long, key, {"description", "expression"}, yours)
    return {**edits, **got} if ok and got is not None else None


RULE_ITSELF = {"params_json", "rule_type", "column_name"}


def _try_change(m: AppModel, item_id: str, edits: dict[str, Any]) -> dict[str, Any]:
    """The numbers for the rule as the person has just changed it, before they approve it (D-263)."""
    edits = {k: v for k, v in edits.items() if k in RULE_ITSELF}  # its words don't change what it finds
    key, told = f"tried_{item_id}", json.dumps(edits, sort_keys=True, default=str)
    if (st.session_state.get(key) or {}).get("told") != told:
        with st.spinner("Trying your change on today's data…"):
            st.session_state[key] = {"told": told, **m.try_change(item_id, edits)}
    got: dict[str, Any] = st.session_state[key]
    if got.get("error"):
        st.warning(f"The rule can't run with your change, so it can't be approved like this. {got['error']}")
    return got


def _sentence_for(m: AppModel, row: dict[str, Any], edits: dict[str, Any], key: str) -> dict[str, Any]:
    """Someone changed what a rule checks and left its sentence. They see the sentence it will be saved with, and can
    write their own: Gaia never swaps a person's words without saying so."""
    if "description" in edits:
        return edits
    new = m.review.labelled({**row, **edits})
    words = rule_words.offer(m.review.labelled(row), new)
    told = zlib.crc32(json.dumps({k: edits.get(k) for k in sorted(RULE_ITSELF)}, default=str).encode())
    same = words == row.get("description")
    said = st.text_input(
        "What the rule says now",
        words,
        key=f"{key}_said_{told}",
        max_chars=1000,
        help="People read this sentence instead of the settings.",
    )
    st.caption(
        "You changed what the rule checks. "
        + (
            "Read whether your sentence still says it, and change it here if not."
            if same
            else "It is saved with this sentence. Change it if you want to say it differently."
        )
    )
    return {**edits, "description": said.strip() or words}


def tried_when(r: Mapping[str, Any]) -> str:
    """When a rule's numbers were counted: they are about the table as it was then, not about today's."""
    return f"when Gaia tried it, {_near(r['dryrun_at'])}" if r.get("dryrun_at") else "when Gaia tried it"


def _found_words(dr: dict[str, Any], would: bool = True) -> str:
    """ "0.2% of rows would break it (3 of 1,200)"."""
    bad, seen = int(dr.get("rows_failed") or 0), int(dr.get("rows_checked") or 0)
    if not seen:
        return "the table has no rows yet"
    if not bad:
        return f"no row {'would break' if would else 'breaks'} it ({_many(seen, 'row')} checked)"
    verb = "would break" if would else "breaks" if bad == 1 else "break"
    return f"{share(bad, seen)} of rows {verb} it ({bad:,} of {seen:,})"


def _tried_words(m: AppModel, item_id: str, row: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    """What the rule would find with a person's change, with the rows, before anything is saved."""
    from gaia.ui import rule_rows

    dr = _try_change(m, item_id, edits)
    if not dr.get("error"):
        st.markdown(f"**Your change, tried on today's data:** {_found_words(dr)}")
        rule_rows.draw(dr, {**row, **edits})
    return dr


def _rule_found(m: AppModel, item_id: str, row: dict[str, Any], d: dict[str, Any]) -> None:
    """What a rule finds: its last check once it is in use, and what Gaia found when it tried it before that."""
    from gaia.ui import rule_rows

    dr, last = d["dry_run"], d.get("latest") or {}
    used = row["status"] in ("approved", "published")
    if error := last.get("error") if used and last and not last.get("earlier") else dr.get("error"):
        st.warning(
            f"This rule can't run, so it checks nothing. {_err(str(error))} "
            + ("Change it, or retire it." if used else "Change it first.")
        )
        return
    if (used or row["status"] not in WAITING) and last and not last.get("error"):
        old = " That was before the rule was changed." if last.get("earlier") else ""
        whole = row.get("rule_type") in ("freshness", "row_count_change")
        said = ("passed" if last["passed"] else "failed") if whole else _found_words(last, would=False)
        st.markdown(f"**Last check, {_near(last['when'])}:** {said}.{old}")
        rule_rows.draw(last, row)
        return
    if used:
        st.markdown("**Last check:** none yet. The next check, normally once a day, includes this rule.")
    if dr["fail_rate"] is None:
        if not used:
            st.markdown("**When Gaia tried it:** not yet")
        return
    at = f", {_near(dr['when'])}" if dr.get("when") else ""
    st.markdown(f"**When Gaia tried it{at}:** {_found_words(dr)}")
    if dr.get("stale"):
        with st.container(key="notestrip_tried", horizontal=True, vertical_alignment="center"):
            st.markdown(
                "The table was loaded again since then, so this may have changed. Gaia tries it again with the next "
                "daily check.",
                width="stretch",
            )
            if st.button("Try it again now", key=f"try_again_{item_id}") and _guard(
                m.try_rule_again, item_id
            ):
                _run().clear()
                st.rerun()
    rule_rows.draw(dr, row)


def _item_details(
    m: AppModel,
    ro: bool,
    item_type: str,
    item_id: str,
    row: dict[str, Any],
    d: dict[str, Any],
    edits: dict[str, Any] | None = None,
) -> None:
    """What else the proposal carries: its test run, side effects, code, and changes made outside Gaia."""
    told = (
        row.get("statement"),
        key_problem(row) if item_type == "table_key" else None,
    )  # said on the page already
    if row.get("rationale") and row["rationale"] not in told:
        by = by_a_person(item_type, row) and not evidence_words.by_gaia(row)
        why = " ".join(evidence_words.lines([row["rationale"]]))
        advice = m.rule_advice(item_id) if item_type == "dq_rule" and not by else None
        first = "Gaia's first idea, before it counted your rows"  # it argues against rejecting the rule
        head = first if (advice or {}).get("verdict") == "reject" else "Why"
        st.markdown(f"**{'Who wrote it and why' if by else head}:** {why}")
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
        if edits and set(edits) & RULE_ITSELF:
            _tried_words(m, item_id, row, edits)
        else:
            _rule_found(m, item_id, row, d)
    if d.get("today"):
        st.markdown(f"**On today's data this gives:** {html.escape(d['today'])}")
        if item_type == "kpi" and not ro:
            from gaia.ui import build

            got = build.kpi_day(m, [row], "item").get(item_id)
            build.kpi_numbers_said(m, got, str(row["source_asset"]), "item")
    if item_type == "kpi" and row["status"] in WAITING and not ro:
        from gaia.ui import build

        kpi = (str(row["name"]), str(row["source_asset"]), str(row["expression_sql"] or ""))
        build.kpi_rows_said(m, *kpi[1:])
        build.kpi_beside_said(m, *kpi, kpi_id=item_id)
    if item_type == "kpi" and not ro and (used := m.kpi_uses([row]).get(item_id)):
        st.markdown(f"**Used:** {html.escape(used)}")
    if item_type == "dq_correction":
        from gaia.services.quality.correct import swapped
        from gaia.ui.steps import corrected_home, correction_values

        _part("What changes")
        params = json.loads(row.get("params_json") or "{}")
        correction_values(d["preview"], swapped(row), d.get("names"), params)
        if d.get("rows"):
            from gaia.ui import rule_rows

            rule_rows.changed_rows(d["rows"], d.get("rows_hidden") or {}, d["rows_total"], d.get("names"))
        corrected_home(m, str(row["asset_id"]), "item")
        if row.get("publish_error"):
            st.warning(f"Not in the corrected table yet: {row['publish_error']}")
    if d.get("variants"):
        _part("Variants side by side")
        shown = [
            {**{k: x for k, x in v.items() if not k.startswith("used_by")}, "variant_id": version_name(str(v.get("variant_id") or ""))}
            for v in d["variants"]
        ]  # fmt: skip
        _table(_df(shown), hide_index=True)
    if d.get("validation") and item_type == "map_artifact":
        from gaia.ui import build

        build.code_report(d["validation"], str(row.get("target_entity") or ""))
    elif d.get("validation") and _says_something(d["validation"]):
        _part("Validation")
        _validation(d["validation"])
        if item_type == "mapping" and row["status"] in WAITING:
            from gaia.ui.workbench import add_up

            add_up(m, row, "item")
    if d.get("join") and not ro:
        _join_panel(m, item_id, row, d["join"])
    if d.get("ref") and not ro:
        _ref_panel(m, item_id, row, d["ref"])
    if d.get("rules"):
        st.markdown("**Business rules used:** " + ", ".join(d["rules"]))
    if d.get("rule"):
        ap = m.rule_approvals(row)
        st.markdown(_rule_halves(row, ap["pending"] if ap["can_approve"] else None, m.alone()))
        if row["status"] in WAITING:
            _rule_today(m, row)
        if d["rule"]["inputs"]:
            _table(_df(d["rule"]["inputs"], ["name", "term", "column"]), hide_index=True)
    if d.get("uses"):
        _part("Everything that uses this rule")
        _table(_df(d["uses"], ["what", "name", "status", "rule_version"]), hide_index=True)
    if d.get("code"):
        c = d["code"]
        _code_tabs(m, c["pipeline_id"], c["files"], c["diff"], key=item_id)
    if d.get("system"):
        from gaia.ui import connect

        connect.details(m, ro, item_id, d)
    if d.get("key"):
        k = d["key"]
        if k["problem"]:
            st.warning(k["problem"])
            key_rows(m, row, "item")
        elif k["kind"] == "primary":
            if said := key_effect(str(row["status"])):
                st.info(said)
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
        _part("Changed outside Gaia")
        st.caption(
            f"Changed by {d['drift'].get('changed_by') or 'unknown'}. The texts are in the evidence pack."
        )
    elif d.get("drift"):
        dr = d["drift"]
        _part("Changed outside Gaia")
        a, b = st.columns(2)
        gone = not dr.get("platform_value")
        a.text_area(
            "In Databricks now",
            "It isn't there any more." if gone else outside_words(dr["platform_value"]),
            disabled=True,
        )
        b.text_area("Approved in Gaia", outside_words(dr.get("gaia_value")), disabled=True)
        by = dr.get("changed_by")
        st.caption(
            (f"Changed by {by}. " if by else "Databricks doesn't say who changed it. ")
            + (
                "Approve puts back what was approved in Gaia. If it should stay away, approve it, then retire it."
                if gone and item_type != "column_meaning"
                else "The two buttons under Your decision say what happens to each."
            )
        )


def _evidence(m: AppModel, item_type: str, item_id: str, d: dict[str, Any]) -> None:
    """Why Gaia proposed it: evidence, samples, other answers it weighed and the AI call."""
    rows = []
    # the proposal above says what the try found, and "Why" says the reason already
    shown_above = [ev for ev in d["evidence"] if not (d.get("dry_run") and str(ev).startswith("dry run:"))]
    if item_type == "table_description":
        shown_above = evidence_words.table_lines(shown_above)
    if item_type == "business_rule" and d["row"].get("sql_approved_by"):  # they were compared
        from gaia.services.business_rules import SQL_BEHIND

        shown_above = [ev for ev in shown_above if ev != SQL_BEHIND]
    for ev in evidence_words.lines(shown_above, d["row"].get("rationale")):
        name, sep, rest = ev.partition(": ")
        if name.lower() == "asked for" and any(
            c["field"] in RULE_ITSELF for some in (d.get("changes") or {}).values() for c in some
        ):
            name = "Asked for at first"  # someone changed the rule since
        rows.append((name, rest) if sep and len(name) <= 24 else ("", str(ev)))
    if d.get("samples"):
        shown = " · ".join(str(x.get("value") or "") for x in d["samples"][:8])
        rows.append(("Examples", f"\0{shown}"))
    if (op := d.get("second_opinion")) and str(op.get("verdict")) in SECOND_OPINION:
        words = SECOND_OPINION[str(op["verdict"])][0].removeprefix("A second model ").capitalize()
        rows.append(("Second model", f"{words}. {op.get('reason') or ''}".strip()))
    if rows:
        with st.container(key="panel_evidence"):
            st.markdown(
                '<div class="panel-title">Evidence</div><div class="evrows">'
                + "".join(
                    (f"<div><span>{html.escape(k[:1].upper() + k[1:])}</span>" if k else '<div class="one">')
                    + (
                        f'<b class="mono">{html.escape(v[1:])}</b></div>'
                        if v.startswith("\0")
                        else f"<b>{html.escape(v[:1].upper() + v[1:] if not k else v)}</b></div>"
                    )
                    for k, v in rows
                )
                + "</div>",
                unsafe_allow_html=True,
            )
    if d.get("alternatives"):
        with st.container(key="fold_alternatives"), st.expander("Other answers Gaia weighed"):
            _table(_df(d["alternatives"]), hide_index=True)
    if d.get("provenance") or m.can_audit():
        with st.container(key="fold_provenance"), st.expander("How it was drafted"):
            if d.get("provenance"):
                _provenance(d["provenance"])
            if m.can_audit():
                _pack_button(m, item_type, item_id)


def _waits(row: Any) -> bool:
    """A save that wasn't an approval: the person changed a KPI's formula, so it waits for someone else."""
    return isinstance(row, dict) and "kpi_id" in row and row.get("status") in WAITING


def _formula_said() -> str:
    from gaia.services.review import FORMULA_WAITS

    return FORMULA_WAITS


def _formula_waits(row: Any) -> None:
    """Say so after such a save, on the page that is drawn next (D-198)."""
    if _waits(row):
        st.toast(_formula_said(), icon=":material/hourglass_top:")


def _undoable(res: Any, row: dict[str, Any]) -> int | None:
    """The version an Undo takes back, or None after a save that wasn't an approval."""
    return None if _waits(res) else int(row["version"])


def _approved_words(row: Any, changed: bool, name: str = "") -> str:
    """``name``: what the page called the item, for one without a name of its own."""
    if _waits(row):
        return _formula_said()
    if isinstance(row, dict):
        name = str(row.get("name") or row.get("business_name") or name)
        if changed and row.get("rule_type") and row.get("params_json"):  # the sentence it was saved with
            name = rule_words.said(row).rstrip(".")
    said = "Approved with your changes" if changed else "Approved"
    if isinstance(row, dict) and row.get("kpi_id") and name:  # one word for it, here and in the library
        return f"{said}: {name} is official now."
    return f"{said}: {name}." if name else f"{said}."


def _after_decision(
    m: AppModel, item_type: str, item_id: str, msg: str, decided: int | None = None, *, rejected: bool = False
) -> None:
    """Back to the page it was opened from. From the review page, on to the next waiting one of this kind, or back
    to the list. ``decided``: the version decided on, for the Undo that goes with the message."""
    _recheck_due(item_type)
    _shut()  # a form left open would cover what comes next
    _remember("item", msg, [(item_type, item_id, decided)] if decided is not None else [])
    last = st.session_state["item_undo"]
    last["rejected"], msg = rejected, last["text"]
    if item_type == "dq_correction":  # its rule comes first in Fix what fails, so what came of it is in sight
        st.session_state["fix_first"] = item_id
    if item_type == "business_rule" and (said := _rule_next(m, item_id)):
        # two approvals on one page: another rule in its place would take the click meant for the SQL
        st.session_state["decision_said"] = (item_id, said)
        st.session_state.pop("item_undo", None)
        _run().clear()
        st.rerun()
    home = st.session_state.get("item_from")
    if home in _pages() and home not in ("Review queue", "Review item", "Home"):
        _run().clear()
        last["on"] = _pages()[home].title  # said there, with its Undo
        for k in ("item", "item_from", "item_back"):
            st.session_state.pop(k, None)
        st.switch_page(_pages()[home])
    nxt = _next_item(m, item_type, item_id)
    _run().clear()
    if back := _item_back(item_id):
        st.session_state.pop("item", None)
        st.session_state.pop("item_back", None)
        last["on"] = _pages()[back[0]].title
        st.switch_page(_pages()[back[0]])
    if nxt:
        st.session_state["item"] = nxt
        st.session_state["item_after"] = (nxt, msg)
        st.rerun()
    st.session_state.pop("item", None)
    if "Review queue" in _pages():
        st.switch_page(_pages()["Review queue"])
    st.rerun()


def _rule_next(m: AppModel, rule_id: str) -> str:
    """What to say on a business rule's own page after a decision, or nothing when it goes back to another page."""
    row = m.review.get("business_rule", rule_id)
    ap = m.rule_approvals(row)
    if ap["pending"] and row["status"] in ("proposed", "needs_owner"):
        if ap["pending"] == "sql":
            return "The words are approved. " + (
                "Next, check the formula and approve it here."
                if ap["can_approve"]
                else "Someone else approves the formula next."
            )
        return "Your changes are saved. The words changed, so the business owner approves them first."
    if _item_back(rule_id) or st.session_state.get("item_from") not in (None, "Review queue", "Review item"):
        return ""
    go_on = " Next item opens the next one." if _next_item(m, "business_rule", rule_id) else ""
    if row["status"] == "rejected":
        return f"Rejected. Your reason is kept. To change the rule instead, reopen it here.{go_on}"
    return f"Approved. KPIs, mappings and quality rules can use this rule now.{go_on}"


def _decide(
    m: AppModel,
    item_type: str,
    item_id: str,
    row: dict[str, Any],
    d: dict[str, Any],
    own: Any,
    owner_call: bool,
    inline: dict[str, Any] | None,
    in_place: bool,
) -> None:
    """``inline``: what was changed in the proposal's own fields, None when a change isn't valid.
    ``in_place``: the fields are open on the page, so there is no separate edit form."""
    from gaia.ui.workbench import PERSONAL, _note, personal_answer

    # what the rule finds as it was just changed, not as it was drafted
    shown = row
    if item_type == "dq_rule" and inline and set(inline) & RULE_ITSELF:
        got = st.session_state.get(f"tried_{item_id}") or {}
        shown = {
            **row,
            "dryrun_rows_failed": got.get("rows_failed"),
            "dryrun_rows_checked": got.get("rows_checked"),
            **({"evidence_json": '["dry run: could not run"]'} if got.get("error") else {}),
        }
    if item_type == "source_system":
        shown = {**row, "after_approve": m.after_system(row)}
    if item_type == "mapping" and (counted := m.grouping_sql(row)):
        shown = {**row, "grouping_sql": counted}
    elif item_type == "mapping":
        shown = {**row, **m.source_choices(row)}
    advice = m.rule_advice(item_id) if item_type == "dq_rule" and shown is row else None
    if item_type == "business_rule":  # said above, beside the rows it matches
        advice = m.rule_doubts(row)
    elif advice:
        shown = {**row, "advice": advice["says"]}
    ask = asks.ask_for(item_type, asks.with_evidence(shown, d["evidence"]), question(item_type, shown))
    if ask and item_type == "pipeline_artifact" and m.alone():
        ask = asks.in_one(ask, shown)
    if ask:
        st.markdown(asks.head(ask), unsafe_allow_html=True)
    if owner_call:
        who = own.owner or own.reviewer
        st.markdown(
            f'<div class="gaia-meta">{html.escape("You" if m.is_me(str(who)) else evidence_words.person(_group_name(who)))} {"own" if m.is_me(str(who)) else "owns" if own.owner or "@" in str(who) else "own"} this'
            + (f" ({html.escape(str(own.domain))})" if own.owner and own.domain else "")
            + ".</div>",
            unsafe_allow_html=True,
        )
        if not own.owner:
            st.caption(
                "No business domain covers this table yet, so it goes to the table's catalog owner. "
                + (
                    "Set domains, owners and stewards in Settings → Business owners."
                    if m.is_admin()
                    else "Ask a Gaia admin to add a business domain for it."
                )
            )
    said_of = {"evidence_json": json.dumps(d["evidence"])} if item_type == "map_filter" else {}
    if rest := no_match(said_of):
        st.markdown(f'<div class="gaia-meta">{html.escape(rest[0])}.</div>', unsafe_allow_html=True)
        _no_match_choice(m, {**row, **said_of}, item_id, "item", st)
    if asked := asks.asked_by_someone(row, m.actor.name):
        st.markdown(asked, unsafe_allow_html=True)
    if said := PERSONAL.get(str(row.get("pii") or "")):
        st.markdown(
            _note(
                said
                + (
                    " Approving marks it, so Governance can suggest a mask."
                    if "governance" in m.installed()
                    else ""
                )
            ),
            unsafe_allow_html=True,
        )
    if m.wrote(item_type, row):
        st.markdown(asks.yours(row), unsafe_allow_html=True)
        rule = item_type == "business_rule"
        if rule and m.review.may(m.actor, row, item_type, "send_to_owner"):
            _ask_someone(
                m, st.container(horizontal=True, key="decide_more"), item_type, item_id, row, own, None
            )
        if m.review.may(m.actor, row, item_type, "reject"):
            with st.popover("Reject it" if rule else "Withdraw it", width="stretch"):
                why = _typed_in(st.text_input, "Why?", key=f"wd_{item_id}")
                if (
                    need.button("Reject" if rule else "Withdraw", key=f"wdb_{item_id}", needs=why)
                    and _guard(m.reject, item_type, item_id, why) is not None
                ):
                    st.rerun()
        return
    if not m.review.may(m.actor, row, item_type, "approve"):
        st.markdown(asks.waits_for(row, m.is_me), unsafe_allow_html=True)
        answer_form(m, item_type, item_id, row)
        if m.review.may(m.actor, row, item_type, "send_to_owner"):
            _ask_someone(
                m, st.container(horizontal=True, key="decide_more"), item_type, item_id, row, own, None
            )
        return
    changed, unanswered = bool(inline), False
    words = st.session_state.get("ref_unsaved", {}).get(item_id) if item_type == "ref_table" else None
    changed = changed or words is not None
    if item_type == "dq_correction":
        from gaia.services.quality import correct

        unanswered = correct.approval_problem(m.g, row) is not None  # the page says what to choose first
    # a key the data breaks can't be approved: the page says why, and the button is off (D-257)
    blocked = key_problem({**row, **(inline or {})}) if item_type == "table_key" else None
    if item_type == "business_rule" and row.get("statement_approved_by") and not changed:
        blocked = m.rule_matches(row).get("error")
    if asks_if_personal(item_type, row):
        pii = personal_answer(row, f"pii_{item_id}_{row['version']}")
        unanswered = pii is None
        if inline is not None and pii is not None:
            inline = {**inline, "pii": pii}
    if ask:
        st.markdown(asks.outcome(ask), unsafe_allow_html=True)
    if _is_copies(item_type, row):
        if said := _copies_decision(m, row, "item", st.container(key="decide_buttons"), "stretch"):
            _after_decision(
                m,
                item_type,
                item_id,
                said,
                int(row["version"]),
                rejected=bool((st.session_state.get("item_undo") or {}).get("rejected")),
            )
        return
    name = _item_title(item_type, row, d["asset"])[0]
    note = _typed_in(st.text_input, "Note (optional)", key=f"item_note_{item_id}_{row['version']}")
    yes = _count_words(str(shown["grouping_sql"])) if shown.get("grouping_sql") and not changed else "Approve"
    if shown.get("recommends") and not changed:
        yes = f"Use {shown['recommends']}"
    outside = asks.keep_or_put_back(ask)
    other = (
        asks.other_name(row)
        if item_type == "column_meaning" and not (inline or {}).get("business_name")
        else ""
    )
    if outside:
        yes = outside.yes
    elif other:
        yes = f"Use “{row['business_name']}”"
    foot = st.container(key="decide_buttons")
    if (
        blocked and not changed and data_problem(row)
    ):  # nothing to approve: the button does what Gaia recommends
        if (
            foot.button("Set aside for now", type="primary", width="stretch", key=f"item_later_{item_id}")
            and _guard(m.reject, item_type, item_id, UNTIL_FIXED) is not None
        ):
            said = f"Set aside until the data is fixed: {name}."
            _after_decision(m, item_type, item_id, said, int(row["version"]), rejected=True)
        waits = True
    else:
        waits = False
    st.divider()
    on_behalf = _on_behalf_form(item_id, own.owner if owner_call else None)
    if item_type == "business_rule":
        yes = "Approve the formula" if row.get("statement_approved_by") else "Approve the words"
    better = (advice or {}).get("edits") if not changed else None
    if (
        better
        and foot.button(
            better_words(row),
            key=f"item_better_{item_id}_{row['version']}",
            type="primary",
            icon=":material/check:",
            width="stretch",
            disabled=on_behalf is False,
        )
        and (
            res := _guard(
                m.approve,
                item_type,
                item_id,
                note=note or None,
                edits=better,
                on_behalf=on_behalf or None,
            )
        )
        is not None
    ):
        _after_decision(
            m,
            item_type,
            item_id,
            _approved_words(res, True, name).replace("with your changes", "as Gaia recommends"),
            _undoable(res, row),
        )
    if not waits and (
        foot.button(
            "Save and approve" if changed and not other else yes,
            type="secondary"
            if not changed and (better or (advice or {}).get("verdict") in ("reject", "change"))
            else "primary",
            icon=":material/check:",
            width="stretch",
            # of this version: a second click doesn't approve what has come in its place
            key=f"item_ok_{item_id}_{row.get('version')}",
            disabled=on_behalf is False or inline is None or unanswered or bool(blocked),
        )
        and (
            res := _guard(
                m.approve_ref_values if words is not None else m.approve,
                *((item_id, *words) if words is not None else (item_type, item_id)),
                note=note or None,
                edits=inline or None,
                on_behalf=on_behalf or None,
            )
        )
        is not None
    ):
        st.session_state.get("ref_unsaved", {}).pop(item_id, None)
        _after_decision(m, item_type, item_id, _approved_words(res, changed, name), _undoable(res, row))
    if (
        other
        and foot.button(
            f"Use “{other}”",
            key=f"item_name2_{item_id}_{row['version']}",
            icon=":material/check:",
            width="stretch",
            disabled=on_behalf is False or inline is None,
        )
        and (
            res := _guard(
                m.approve,
                item_type,
                item_id,
                note=note or None,
                edits={**(inline or {}), "business_name": other},
                on_behalf=on_behalf or None,
            )
        )
        is not None
    ):
        _after_decision(m, item_type, item_id, f"Approved with the name {other}.", _undoable(res, row))
    for use in shown.get("others") or [] if not changed else []:
        if (
            foot.button(
                f"Use {use['column']}",
                key=f"item_use_{use['column']}_{item_id}_{row['version']}",
                width="stretch",
                disabled=on_behalf is False,
            )
            and (
                res := _guard(
                    m.approve,
                    item_type,
                    item_id,
                    note=note or None,
                    edits={"transform_expr": use["sql"]},
                    on_behalf=on_behalf or None,
                )
            )
            is not None
        ):
            _after_decision(
                m, item_type, item_id, f"Approved with {use['column']}: {name}.", _undoable(res, row)
            )
    a = d2 = foot.container(horizontal=True, key="decide_more")
    if not in_place and item_type != "dq_correction":  # what was tried is what is approved
        with a.popover("Edit and approve"):
            form = f"edit_{item_id}_{row['version']}"
            mine = _yours(item_type, item_id, row["version"])
            edits = _item_fields(m, item_type, row, _editable(d), form, mine)
            edits = _meaning_too(m, item_type, row, edits, form)
            if item_type == "kpi":
                st.caption(
                    "If you change the formula, it is saved and "
                    + ("approved in one step." if m.alone() else "someone else approves it.")
                )
            if (
                st.button("Save and approve", type="primary", disabled=edits is None or on_behalf is False)
                and (
                    res := _guard(
                        m.approve,
                        item_type,
                        item_id,
                        note=note or None,
                        edits=edits,
                        on_behalf=on_behalf or None,
                    )
                )
                is not None
            ):
                _after_decision(m, item_type, item_id, _approved_words(res, True, name), _undoable(res, row))
    if outside:  # an answer, not a mistake to explain
        if (
            foot.button(outside.no, key=f"item_no_{item_id}_{row['version']}", width="stretch")
            and _guard(m.reject, item_type, item_id, f"{outside.no}.") is not None
        ):
            _after_decision(
                m, item_type, item_id, f"What was approved goes back to Databricks: {name}.", None
            )
        _ask_someone(m, d2, item_type, item_id, row, own, note)
        return
    no: Literal["primary", "secondary"] = (
        "primary" if not changed and (advice or {}).get("verdict") == "reject" else "secondary"
    )
    with a.popover("Reject", type=no):
        reason = _typed_in(
            st.text_input,
            "Why is it wrong?",
            reject_reason(advice),
            key=f"item_why_{item_id}_{row['version']}",
        )
        if (
            need.button("Reject it", key=f"item_no_{item_id}_{row['version']}", needs=reason)
            and _guard(m.reject, item_type, item_id, reason) is not None
        ):
            title = (
                rule_words.said(row) if item_type == "dq_rule" else _item_title(item_type, row, d["asset"])[0]
            )
            said = f"Rejected: {title}." + back_in_use(m, item_type, item_id)
            _after_decision(m, item_type, item_id, said, int(row["version"]), rejected=True)
    _ask_someone(m, d2, item_type, item_id, row, own, note)


def _group_name(who: Any) -> str:
    """``admins`` starts the sentence with a capital; a person's address or a group's own name stays as it is."""
    return "Admins" if str(who) == "admins" else str(who)


def _count_words(sql: str) -> str:
    return "Approve the count" if sql.upper().startswith("COUNT(") else "Approve it"


def ask_form(m: AppModel, key: str, assets: list[str], first: str = "") -> tuple[str, str, bool]:
    """Whom to ask and what, the same everywhere (D-258): (who, the question, whether Send was pressed). Never the
    person themselves. Someone who couldn't answer is said before it is sent."""
    known = m.answerers()
    own = (
        first
        if first in known
        else next((o for a in assets if (o := str(m.owner_of(a).reviewer or "")) in known), "")
    )
    people = [p for p in dict.fromkeys([own, *known]) if p]
    if not people:
        st.markdown(
            "Gaia knows nobody else who could answer this. You can decide it yourself, or type somebody's address below."
        )
    who = st.selectbox(
        "Who decides",
        people,
        index=0 if own else None,
        key=f"{key}_who",
        accept_new_options=True,
        placeholder="Pick or type a name or email" if people else "Type an email address or a group",
        help="Everyone with a role in Gaia who can answer. You can type someone else. They need access to this app.",
    )
    if who and str(who) not in people:  # part of a name and Enter adds it as a new one
        near = [p for p in people if str(who).strip().lower() in p.lower()]
        who = near[0] if len(near) == 1 else who
        if len(near) == 1:
            st.caption(f"This goes to {who}.")
    ask = _typed_in(st.text_input, "What do you want to know? (optional)", key=f"{key}_say")
    # what an admin asks someone, that person may decide; from anyone else it takes a role on the table
    out = bool(who) and m.shut_out(str(who))
    reads = bool(who) and not out and not m.can_answer(str(who))
    lacks = m.cannot_decide(str(who), assets) if who and not out and not m.is_admin() else []
    if out:
        st.warning(
            f"Gaia finds no role for {who}. Unless they are in a group that has one, they can't open Gaia to answer. "
            + ("Give them one first" if m.is_admin() else "An admin gives them one")
            + " in Settings, under Users and roles. Viewer is enough to read the question and answer it."
        )
    elif reads:
        st.warning(
            f"{who} is an auditor. Auditors read the audit log only, so they would never see this question. Pick "
            "someone else."
        )
    elif lacks:
        where = _short(lacks[0]) if len(lacks) == 1 else f"{len(lacks):,} of these tables"
        st.warning(
            f"Gaia finds no role for {who} on {where}. They can write you an answer, and then it comes back to "
            "you to decide."
        )
    send = st.button("Send", key=f"{key}_send", type="primary", disabled=not who or reads)
    return str(who or ""), ask.strip(), send


def answer_form(m: AppModel, item_type: str, item_id: str, row: dict[str, Any]) -> None:
    """For someone who was asked and can't decide: their answer goes back to whoever asked (D-261)."""
    who = m.asker(item_type, row)
    if not who:
        return
    said = _typed_in(st.text_area, "Your answer", key=f"reply_{item_id}_{row.get('version')}", height=90)
    if (
        need.button(f"Send to {who}", key=f"replyb_{item_id}", needs=said, type="primary")
        and _guard(m.reply, item_type, item_id, said) is not None
    ):
        _run().clear()
        _done(f"Sent to {who}, who decides it.")


def back_in_use(m: AppModel, item_type: str, item_id: str) -> str:
    """After a change was rejected: that what was approved before it still counts. "" when nothing was."""
    now = _guard(m.item, item_type, item_id)
    on = now is not None and now["row"]["status"] in ("approved", "published")
    return " The version approved before it stays in use." if on else ""


def _ask_someone(
    m: AppModel, place: Any, item_type: str, item_id: str, row: dict[str, Any], own: Any, note: str | None
) -> None:
    with place.popover("Ask someone else"):
        who, ask, send = ask_form(
            m, f"item_{item_id}", [str(row.get("asset") or "")], str(own.reviewer or "")
        )
        fn = m.reassign if row["status"] == "needs_owner" else m.send_to_owner
        if send and _guard(fn, item_type, item_id, who, ask or note or None) is not None:
            _run().clear()
            _shut()
            st.toast(f"Sent to {who}.")
            st.rerun()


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
    status = str(row["status"])
    if row.get("reviewer"):
        st.markdown(
            f"**{ITEM_STATUS.get(status, status)}** by {row['reviewer']}"
            + (f", {_near(row.get('reviewed_at'))}" if row.get("reviewed_at") else "")
        )
    else:
        st.markdown(f"**{ITEM_STATUS.get(status, status)}**")
    with st.expander("History", expanded=True):
        _history(d)


def _all_new(diff: str) -> list[tuple[str, str]]:
    """The files of a first version, as plain code: with nothing to compare, plus signs only get in the way."""
    files: list[tuple[str, list[str]]] = []
    for line in diff.splitlines():
        if line.startswith(("--- a/", "@@ -0,0 ")):
            continue
        if line.startswith("+++ b/"):
            files.append((line[6:].strip(), []))
        elif files and line.startswith("+"):
            files[-1][1].append(line[1:])
        else:
            return []
    return [(name, "\n".join(body)) for name, body in files]


def _diff_view(diff: str) -> None:
    if new := _all_new(diff):
        st.caption("All of this is new.")
        with st.container(height=440, border=False):
            for name, body in new:
                st.markdown(f"`{name}`")
                st.code(body, language=_code_language(name))
    elif diff:
        with st.container(height=440, border=False):
            st.code(diff, language="diff")
    else:
        st.caption("Nothing to compare yet.")


def _files_view(m: Any, pid: str, files: dict[str, str], *, key: str) -> None:
    """Read-only code browser; downloading the bundle deploys nothing."""
    if not files:
        st.caption("No code yet.")
        return
    # the code that fills the tables first, and what only sets tags on them last
    order = sorted(files, key=lambda x: (not x.startswith(("transformations/", "tasks/")), x))
    f = st.selectbox(f"File ({len(files)})", order, key=f"pfile_{key}")
    with st.container(height=440, border=False):
        st.code(files[f], language=_code_language(f))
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
            if m.can_download_pipeline(pid)
            else "The bundle can hold values from the tables it reads: it needs the data viewer, engineer, owner or admin role on each of them.",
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
    here = [{k: v[k] for k in ("source_code", "target_value", "source_system", "rows")} for v in vals]
    with st.container(key=f"ref_{zlib.crc32(ref_id.encode()):08x}"):
        edited = st.data_editor(
            _df(here),
            column_config={
                "source_code": st.column_config.TextColumn("Code", required=True),
                "target_value": st.column_config.TextColumn("Translates to"),
                "source_system": st.column_config.TextColumn("Only for system"),
                "rows": st.column_config.NumberColumn("Rows seen", disabled=True),
            },
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            key=f"ref_ed_{ref_id}_{row['version']}",
        )
        old = str(row.get("default_value") or "")
        default = st.text_input("Any other code becomes", value=old, key=f"ref_def_{ref_id}_{row['version']}")
        did = st.session_state.get(f"ref_ed_{ref_id}_{row['version']}") or {}
        changed = default != old or any(did.get(k) for k in ("edited_rows", "added_rows", "deleted_rows"))
        # Approve reads this, so it never approves the words that were there before (D-258)
        unsaved = st.session_state.setdefault("ref_unsaved", {})
        unsaved.pop(ref_id, None)
        if not changed:
            return
        unsaved[ref_id] = (edited.to_dict("records"), default or None)
        st.caption("You changed this list and haven't saved it yet.")
        if st.button("Save for review", icon=":material/save:", key=f"ref_save_{ref_id}"):
            try:
                with st.spinner("Saving…"):
                    m.save_ref_values(ref_id, edited.to_dict("records"), default or None)
                st.toast("Saved. The new version is waiting for review.")
                st.rerun()
            except (ValueError, PermissionError) as ex:
                st.error(_err(ex))


def _join_choice_label(adv: dict[str, Any], t: str, imp: dict[str, Any]) -> str:
    """One join type as a radio label: what it keeps, in plain words (labels render Markdown)."""
    text = (adv.get("choices") or {}).get(t) or (
        f"Left: keep all {int(imp.get('left_rows', 0)):,} rows"
        if t == "left"
        else f"Inner: keep the {int(imp.get('inner_join_rows', 0)):,} matched rows"
    )
    return shell._plain(text + (" (Gaia recommends this)" if adv.get("recommended") == t else ""))


def _join_choices(adv: dict[str, Any], chosen: str) -> str:
    """The join types a reviewer can pick, what each keeps, which one this join uses and which Gaia recommends."""
    out = ["<div class='gaia-section'>Which rows stay</div><ul class='gaia-list'>"]
    for t, text in (adv.get("choices") or {}).items():
        name, _, rest = str(text).partition(": ")
        tags = [
            w
            for w, on in (("this join", t == chosen), ("Gaia recommends it", t == adv.get("recommended")))
            if on
        ]
        out.append(
            f"<li><b>{html.escape(name)}</b>"
            + (f" ({html.escape(', '.join(tags))})" if tags else "")
            + f": {html.escape(rest)}</li>"
        )
    out.append("</ul>")
    for k in ("why", "note", "other_table"):
        if adv.get(k):
            out.append(f"<div class='gaia-meta'>{html.escape(str(adv[k]))}</div>")
    if chosen not in (adv.get("choices") or {}):
        out.append(
            f"<div class='gaia-meta'>This join is stored as a {html.escape(chosen or 'blank')} join, which Gaia "
            "can't build. Choose left or inner.</div>"
        )
    return "".join(out)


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
    adv = j.get("advice") or {}
    if adv and not j["fan_out"]:
        st.html(_join_choices(adv, str(row.get("join_type") or "")))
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
    _join_fixed(m, join_id)
    if j["fan_out"] and st.button(
        "Fix it for me",
        type="primary",
        key=f"fixai_{join_id}",
        icon=":material/auto_fix_high:",
        disabled=desk.going(m, f"fix_join_{join_id}"),
    ):
        _fix_join(m, join_id)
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
            "Which rows stay",
            ["left", "inner"],
            index=0 if row.get("join_type") != "inner" else 1,
            format_func=lambda t: _join_choice_label(adv, t, imp),
            key=f"jt_{join_id}",
        )
        if adv:
            st.caption(shell._plain(str(adv["why"])))
        flt = st.text_input(
            "Join filter (right-side rows to join)",
            j["filter"] or "",
            placeholder=f"{str(row.get('right_asset')).split('.')[-1]}.ADDR_TYPE = 'PRI'",
            key=f"jf_{join_id}",
        )
        if st.button("Measure again", type="primary", key=f"jm_{join_id}"):
            _guard(m.revise_join, join_id, join_type=jt, join_filter_sql=flt)


PRECEDENCE = CHOICE_WORDS["strategy"]

GLOSSARY_KIND = {"column": "Column meaning", "kpi": "KPI", "glossary": "Business term"}


def _definitions_switch(m: AppModel, current: str) -> None:
    """Business rules and Glossary are one menu entry, Definitions, with a switch between the two (D-175)."""
    if not {"Business rules", "Glossary"} <= set(_pages()) or m.read_only():
        return
    names = ["Business rules", "Glossary"]
    with st.container(key="tabrow"):
        pick = st.segmented_control(
            "Definitions", names, default=current, key=f"def_switch_{current}", label_visibility="collapsed"
        )
    if pick and pick != current:
        st.session_state.pop(f"def_switch_{current}", None)
        st.switch_page(_pages()[pick])


def glossary() -> None:
    from gaia.ui.browse import glossary as page

    page()


RULE_TYPE = {
    "classification": "Classification (puts rows in a group)",
    "filter": "Filter (which rows count)",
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
    "typed": "the words someone typed",
}


def _rule_from(r: dict[str, Any]) -> str:
    if r.get("origin") == "typed" and own_words.TYPED in str(r.get("evidence_json") or ""):
        return "SQL a person wrote"  # not when only the words of Gaia's own draft were changed
    return RULE_ORIGIN.get(str(r.get("origin")), str(r.get("origin")))


def _rule_today(m: AppModel, r: dict[str, Any], reopen: bool = False) -> None:
    """What someone should know before they approve a rule: how many rows it matches today, a condition that can
    never be true, and SQL that is older than the words. ``reopen``: shown in a window, which comes back after an
    answer."""
    from gaia.services.business_rules import sql_behind

    if sql_behind(r):
        st.warning(
            "The words changed after the SQL was written, so the two may no longer say the same. Read the SQL and "
            "change it where it differs, before you approve it."
        )
    if not r.get("expression_sql"):
        return
    with st.spinner("Trying the formula on today's rows…"):
        got = m.rule_matches(r)
    if got.get("error"):
        st.warning(
            f"**This formula can't run, so it can't be approved yet.** {_plain(got['error'])} Change the words, and "
            "Gaia writes the formula again, or change the SQL."
        )
        return
    of = f"{got['rows']:,} rows of {_short(got['table'])}" if got else ""
    if got.get("never"):
        st.warning("**No row matches this rule today.** " + " ".join(_plain(x) for x in got["never"]))
    elif got.get("groups"):
        more = got["kinds"] - len(got["groups"])
        st.markdown(
            f"**Today the formula gives these values** for the {of}: "
            + ", ".join(f"{_plain(v)} ({n:,})" for v, n in got["groups"])
            + (f", and {more:,} other values." if more > 0 else ".")
        )
    elif got.get("matching"):
        n = got["matching"]
        st.markdown(
            f"**Today {n:,} of {of} match this rule.**"
            + (
                " That is every row, so check that it leaves out what it should."
                if n == got["rows"]
                else f" The other {got['rows'] - n:,} are left out. Gaia shows them before the formula is approved."
                if r.get("rule_type") == "filter"
                else ""
            )
        )
    elif got and not got["rows"] and got["table"]:
        st.markdown("**The table has no rows yet**, so Gaia can't say how many match.")
    rule_against(m.rule_doubts(r))
    _rule_question(m, r, reopen)
    _rule_examples(m, r)


def _rule_question(m: AppModel, r: dict[str, Any], reopen: bool) -> None:
    """What Gaia asks after a second look at the words and the formula, with the answer it recommends."""
    asked = m.rule_question(r)
    if asked is None:
        return
    rid = str(r["rule_id"])
    with st.container(border=True):
        st.markdown(
            f"**Gaia looked again and asks:** {_plain(asked.question or 'Is this what the rule means?')}"
        )
        if asked.found:
            st.markdown(_plain(asked.found))
        if asked.answer:
            st.markdown(f"**Gaia recommends:** {_plain(asked.answer)}")
        if asked.better:
            with st.expander("The formula Gaia recommends"):
                st.code(
                    readable(asked.better["expression_sql"], asked.better["inputs_json"]),
                    language="sql",
                    wrap_lines=True,
                )
            then = m.rule_matches({**r, **asked.better})
            if then.get("matching") is not None and then.get("rows") and not then.get("groups"):
                st.caption(f"With it, {then['matching']:,} of {then['rows']:,} rows match.")
        else:
            st.caption("Change the words or the SQL if Gaia is right.")
        a, b = st.columns(2)
        yes = asked.better and a.button("Yes, change the formula", key=f"br_yes_{rid}", type="primary")
        no = b.button("No, keep it as it is", key=f"br_no_{rid}")
        if (yes or no) and _guard(m.answer_rule_question, rid, bool(yes)) is not None:
            _run().clear()
            if reopen:
                st.session_state["br_reopen"] = rid
            st.toast(
                "Changed. The formula waits for its approval."
                if yes
                else "Noted. The formula stays as it is.",
                icon=":material/check_circle:",
            )
            st.rerun()


def _rule_examples(m: AppModel, r: dict[str, Any]) -> None:
    """Some rows of both sides, so a person can judge the rule without reading its SQL."""
    from gaia.ui.rule_rows import why_hidden

    got = m.rule_rows(r)
    if got["withheld"]:
        st.caption(str(got["withheld"]))
    if not (got["yes"] or got["no"]):
        return
    if got["yes"]:
        st.markdown("**Some rows that match**" if got["no"] else "**Some of the rows**")
        _own_rows(got["yes"][:3])
    if got["no"]:
        st.markdown("**Some that don't**")
        _own_rows(got["no"][:3])
    if got["hidden"]:
        st.caption(why_hidden(got["hidden"]))


def rule_against(found: dict[str, Any] | None) -> None:
    """What speaks against a business rule, and what Gaia recommends."""
    if found:
        st.warning(" ".join(_plain(x) for x in [*found["why"], found["says"]] if x))


def _rule_halves(r: dict[str, Any], yours: str | None = None, alone: bool = False) -> str:
    """``yours``: the half this person can approve now. ``alone``: they may approve the other half too."""

    def half(label: str, who: Any, when: Any, waiting: str) -> str:
        if who:
            return f"✅ {label} approved by {who}, {_near(when)}"
        return f"⏳ {label}: waiting for {waiting}"

    return "  \n".join(
        [
            half(
                "Words",
                r.get("statement_approved_by"),
                r.get("statement_approved_at"),
                "you" if yours == "statement" else "the business owner",
            ),
            half(
                "Formula",
                r.get("sql_approved_by"),
                r.get("sql_approved_at"),
                "you" if yours == "sql" else "you, after the words" if yours and alone else "an engineer",
            ),
        ]
    )


APPROVED_NOW = ("approved", "published")


def same_condition_said(kpis: list[str]) -> str:
    """HTML. That official KPIs have a rule's condition in their own formula."""
    names = ", ".join(html.escape(n) for n in kpis[:3])
    more = f" and {len(kpis) - 3:,} more" if len(kpis) > 3 else ""
    one = len(kpis) == 1
    return f"{names}{more} {'has' if one else 'have'} the same condition in {'its' if one else 'their'} own formula"


def _rule_card(m: AppModel, r: dict[str, Any]) -> None:
    rid = str(r["rule_id"])
    status = ITEM_STATUS.get(str(r["status"]), str(r["status"]))
    ap = m.rule_approvals(r)
    if ap["pending"]:  # the same person as in the lines below
        who = (
            "you"
            if ap["can_approve"]
            else "the business owner"
            if ap["pending"] == "statement"
            else "an engineer"
        )
        status = f"Waiting for {who}"
    st.markdown(
        f"**{r['name']}** · {status} · "
        + (
            f"used in {r['uses']} place{'s' if r['uses'] != 1 else ''}"
            if r["uses"]
            else "no KPI, mapping or quality rule uses it yet"
        )
    )
    st.markdown(f"> {r['statement']}")
    if r.get("expression_sql"):
        # the sentence is for everyone; the SQL opens by itself only for the person who is asked to approve it
        with st.expander("The formula, in SQL", expanded=ap["pending"] == "sql" and ap["can_approve"]):
            st.code(str(r["expression_sql"]), language="sql", wrap_lines=True)
            if inputs := json.loads(r.get("inputs_json") or "[]"):
                _table(
                    _df(inputs, ["name", "term", "column"]).rename(
                        columns={"name": "Input", "term": "Business term", "column": "Column"}
                    ),
                    hide_index=True,
                )
    st.caption(
        f"{RULE_TYPE.get(str(r['rule_type']), r['rule_type'])} · from {_rule_from(r)}"
        + (f" · owner {r['owner']}" if r.get("owner") else "")
        + f" · version {r['version']}"
    )
    if r["status"] in ("rejected", "retired"):
        said = f"{status} by {r.get('reviewer') or 'Gaia'}, {_near(r.get('reviewed_at'))}"
        st.markdown(said + (f": {r['review_note']}" if r.get("review_note") else "."))
        if (
            m.review.may(m.actor, r, "business_rule", "reopen")
            and st.button("Put it back in review", key=f"br_back_{rid}")
            and _guard(m.reopen_item, "business_rule", rid) is not None
        ):
            _run().clear()
            st.toast(f"{r['name']} waits for a decision again.", icon=":material/check_circle:")
            st.rerun()
    else:
        st.markdown(_rule_halves(r, ap["pending"] if ap["can_approve"] else None, m.alone()))
        if r["status"] in WAITING:
            _rule_today(m, r, reopen=True)
    if alike := m.rules_written_out([r]).get(rid):
        st.markdown(
            f"{same_condition_said(alike)}. A change to this rule doesn't change "
            f"{'it' if len(alike) == 1 else 'them'}.",
            unsafe_allow_html=True,
        )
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
        if ap["can_approve"]:
            if ask := asks.ask_for("business_rule", r):
                st.markdown(asks.head(ask) + asks.outcome(ask), unsafe_allow_html=True)
            label = "Approve the words" if ap["pending"] == "statement" else "Approve the formula"
            wait = ap["pending"] == "sql" and bool(m.rule_matches(r).get("error"))
            if (
                st.button(label, key=f"br_ok_{rid}", type="primary", disabled=wait)
                and _guard(m.approve, "business_rule", rid) is not None
            ):
                _run().clear()
                now = m.review.get("business_rule", rid) or {}
                if m.rule_approvals({**r, **now})["can_approve"]:  # the same person may go on with the SQL
                    st.session_state["br_reopen"] = rid
                    st.toast("The words are approved. Now check the formula.", icon=":material/check_circle:")
                else:
                    said = (
                        "waits for an engineer to approve its formula"
                        if now.get("status") not in APPROVED_NOW
                        else "is approved"
                    )
                    st.toast(f"{r['name']} {said}.", icon=":material/check_circle:")
                st.rerun()
        elif ap["pending"]:
            st.caption(
                "Waiting for the business owner or a helper."
                if ap["pending"] == "statement"
                else "Waiting for someone else to approve the formula, because you approved the words."
                if ap["own_first"]
                else "Waiting for an engineer."
            )
        if st.button("Change or reject it" if ap["can_approve"] else "See everything", key=f"br_open_{rid}"):
            _open_item("business_rule", rid)
    elif r["status"] in ("approved", "published") and m.can_edit_rules():
        with st.popover("Change this rule"):
            st.caption(
                "A change is a new version. It needs both approvals again; then everything that uses the "
                "rule goes back to review, and code changes only after each is approved."
            )
            at = f"br_change_{rid}_{r['version']}"
            name = _typed_in(st.text_input, "Name", r["name"], key=f"{at}_name")
            stmt = _typed_in(st.text_area, "Statement", r["statement"], key=f"{at}_words", height=80)
            sql = _typed_in(st.text_area, "SQL", r.get("expression_sql"), key=f"{at}_sql", height=80)
            note = _typed_in(st.text_input, "Why", key=f"{at}_why")
            if need.button(
                "Save as a new version",
                key=f"{at}_save",
                type="primary",
                needs=name.strip() and stmt.strip(),
                say="Give the rule a name and say it in words.",
            ):
                edits = {"name": name.strip(), "statement": stmt, "expression_sql": sql}
                if _guard(m.change_item, "business_rule", rid, edits, note) is not None:
                    _shut()
                    _run().clear()
                    st.session_state["br_reopen"] = rid
                    st.toast("Saved as a new version. Its words are approved first, then its formula.")
                    st.rerun()
        if m.review.may(m.actor, r, "business_rule", "retire"):
            with st.popover("Retire it"):
                st.caption(
                    "Nothing new can use a retired rule. You can put it back in review later."
                    + (" What uses it now is listed above, so check that first." if uses else "")
                )
                why = _typed_in(st.text_input, "Why?", key=f"br_gone_why_{rid}")
                if (
                    need.button("Retire the rule", key=f"br_gone_{rid}", needs=why)
                    and _guard(m.retire_item, "business_rule", rid, why) is not None
                ):
                    _shut()
                    _run().clear()
                    st.toast(f"Retired: {r['name']}.", icon=":material/check_circle:")
                    st.rerun()


def _write_business_rule(m: AppModel) -> None:
    a = st.columns([2, 2])
    name = _typed_in(a[0].text_input, "Name", placeholder="Large order", key="br_sql_name")
    rtype = a[1].selectbox("Kind", list(RULE_TYPE), format_func=lambda k: RULE_TYPE[k], key="br_sql_kind")
    stmt = _typed_in(
        st.text_area,
        "Statement, in the business owner's words",
        placeholder="An order is large when its total is 1,000 or more.",
        height=70,
        key="br_sql_words",
    )
    sql = _typed_in(st.text_area, "SQL", placeholder="orders.total >= 1000", height=70, key="br_sql")
    st.caption("Write the columns as you know them. Gaia finds them in your tables.")
    inputs, missing = _rule_columns(m, sql) if sql.strip() else ([], "")
    owner = _typed_in(st.text_input, "Business owner (optional)", key="br_sql_owner")
    st.caption("The rule then waits in the list. The words are approved first, then the SQL.")
    left = (
        "Give the rule a name."
        if not name.strip()
        else "Write the statement."
        if not stmt.strip()
        else missing
    )
    if (
        need.button("Save the rule", type="primary", key="br_sql_go", needs=not left, say=left)
        and (row := _guard(m.propose_business_rule, name, stmt, rtype, sql, inputs, owner)) is not None
    ):
        _start_again("br_sql_name", "br_sql_words", "br_sql", "br_sql_owner")
        st.session_state["br_saved"] = str(row["rule_id"])
        _run().clear()
        st.rerun()


def _rule_columns(m: AppModel, sql: str) -> tuple[list[dict[str, Any]], str]:
    """The columns Gaia finds in typed SQL: said when it is sure, asked with its best guess when it isn't. Returns
    them, and what is still missing."""
    got = m.rule_sql(sql)
    if got.problem:
        st.warning(got.problem)
        return [], got.problem
    found = [x for x in got.inputs if x.sure]
    if found:
        lines = [
            f"<b>{html.escape(_short(x.column))}</b>" + (f", {html.escape(x.term)}" if x.term else "")
            for x in found
        ]
        st.markdown(
            f'<div class="gaia-meta">Gaia found {"this column" if len(found) == 1 else "these columns"}:<br>'
            + "<br>".join(lines)
            + "</div>",
            unsafe_allow_html=True,
        )
    out = [{"name": x.name, "column": x.column} for x in found]
    missing = ""
    for x in got.inputs:
        if x.sure:
            continue
        pick = st.selectbox(
            f"Which column is {x.name}?",
            x.options,
            index=0 if x.column else None,
            format_func=_short,
            placeholder="Choose a column",
            key=f"br_col_{x.name}_{x.column}",
            help="Gaia isn't sure, so check this one. You can type to search.",
        )
        out.append({"name": x.name, "column": pick})
        missing = missing or ("" if pick else f"Say which column {x.name} is.")
    return out, missing


def business_rules_screen() -> None:
    from gaia.ui.browse import rules

    rules()


def _draft_result(res: Any) -> None:
    if res.proposed:
        st.success(
            f"Drafted {len(res.proposed)} rules. Review them below."
            if len(res.proposed) > 1
            else "Drafted one rule. Review it below."
        )
    elif res.errors:
        st.error(" ".join(res.errors))
    elif res.skipped:
        st.info("No new rules. What Gaia found and left out is listed below.")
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
    "An admin can allow replacing it in Settings → Review and publishing.",
    "off": "Writing descriptions to Unity Catalog is turned off, so the description stays in Gaia.",
}


def _comment_compare(plan: dict[str, Any], key: str) -> None:
    """The table comment now, and what it becomes once the description is published (D-140)."""
    with st.expander("Compare with the comment in Unity Catalog"):
        a, b = st.columns(2)
        # a box keeps the text it was first drawn with, so its key changes with the text
        v = hash((plan.get("current"), plan.get("proposed"), plan.get("action")))
        a.text_area("Now", plan.get("current") or "(no comment)", disabled=True, key=f"cmt_now_{key}_{v}")
        after = plan.get("proposed") if plan.get("action") in ("write", "same") else plan.get("current")
        b.text_area("After publishing", after or "(no comment)", disabled=True, key=f"cmt_after_{key}_{v}")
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
    """The table's description on the Tables screen (D-140): an AI suggestion to approve, edit, reject or
    regenerate, or one written by hand. Approving goes through the review contract."""
    d = m.table_description(aid)
    if not d["installed"]:
        return
    row, plan = d["row"], d["plan"]
    status = str(row["status"]) if row else ""
    waiting = status in ("proposed", "needs_owner")
    ai = waiting and str(row.get("proposed_by") or "").startswith("ai:")
    with st.container(key=f"g-inset-descbox_{aid}"):
        st.markdown('<div class="gaia-cardtitle">Description</div>', unsafe_allow_html=True)
        said = f"desc_{aid}"
        _undo_strip(m, said)
        if row is None or not row.get("description") or status in ("rejected", "retired"):
            st.caption(
                ("The last draft was rejected. " if status == "rejected" else "No description yet. ")
                + (
                    f"{'Regenerate' if row else 'Draft it with AI'} for a new suggestion, or write one."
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
                meta.insert(0, _sure_chip({**row, "item_type": "table_description"}))
            if who.startswith("user:"):
                meta.append(f"<span>Written by {html.escape(who[5:])}</span>")
            word, keys = d["keys"]
            if keys:
                meta.append(f"<span>{word}: {html.escape(', '.join(keys))}</span>")
            if row.get("source_system"):
                meta.append(f"<span>Source: {html.escape(str(row['source_system']))}</span>")
            with st.container():
                if ai:
                    st.markdown(":material/auto_awesome: **Gaia suggests**")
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
        if d.get("key_id") and st.button(
            "Open the key",
            key=f"desc_key_{aid}",
            type="tertiary",
            help="Read it, or retire it if it is wrong",
        ):
            _open_item("table_key", d["key_id"])
        elif (
            d.get("key_waits")
            and not d.get("key_id")
            and st.button(
                "Decide the key",
                key=f"desc_key_waits_{aid}",
                type="tertiary",
                help="Approve the key Gaia suggests, or reject it",
            )
        ):
            _open_item("table_key", d["key_waits"])
        if not d["can_edit"]:
            return
        decides = (
            row is None
            or status in ("rejected", "retired")
            or m.review.may(m.actor, row, "table_description", "approve")
        )
        if not decides and row is not None and waiting:
            st.markdown(asks.waits_for(row, m.is_me), unsafe_allow_html=True)
        bar = st.container(horizontal=True, gap="small", vertical_alignment="center", key=f"descact_{aid}")
        accept = (
            decides
            and waiting
            and bar.button("Approve", type="primary", icon=":material/check:", key=f"desc_ok_{aid}")
        )
        if accept and _guard(m.approve, "table_description", aid) is not None:
            _remember(said, "Description approved.", [("table_description", aid, int(row["version"]))])
            st.rerun()
        has_text = row is not None and row.get("description") and status not in ("rejected", "retired")
        if decides:
            with bar.popover("Edit" if has_text else "Write one", icon=":material/edit:"):
                text = _typed_in(
                    st.text_area,
                    "Description",
                    str(row.get("description") or "")
                    if has_text and row
                    else str(d.get("current_comment") or "")[:1000],  # what people read now, to start from
                    key=f"desc_text_{aid}_{(row or {}).get('version')}",
                    height=120,
                    max_chars=1000,
                    help="One to three sentences: what one row is, its keys, the source system and any caveat.",
                )
                save = st.button("Save and approve", type="primary", key=f"desc_save_{aid}")
                if save and _guard(m.write_description, aid, text) is not None:
                    _shut()
                    st.toast("Description saved.")
                    st.rerun()
        if decides and waiting:
            with bar.popover("Reject", icon=":material/close:"):
                reason = _typed_in(
                    st.text_input, "Why is it wrong?", key=f"desc_why_{aid}_{(row or {}).get('version')}"
                )
                if (
                    need.button("Reject it", key=f"desc_no_{aid}", needs=reason)
                    and _guard(m.reject, "table_description", aid, reason) is not None
                ):
                    _remember_rejected(
                        said,
                        {**row, "item_type": "table_description", "item_id": aid},
                        "Description rejected.",
                    )
                    st.rerun()
        work = f"describe_{aid}"
        if d["drafting"] and bar.button(
            "Regenerate" if row else "Draft it with AI",
            icon=":material/auto_awesome:",
            key=f"desc_ai_{aid}",
            disabled=desk.going(m, work),
        ):
            says = BUSY["regenerate_description"]
            desk.start(m, work, says, lambda _: m.regenerate_description(aid))
        desk.show(m, work, lambda _: _done(f"Gaia drafted a description of {_short(aid)}."))


def asset_view() -> None:
    from gaia.ui.browse import tables

    tables()


def _asset_lineage(a: dict[str, Any]) -> None:
    lin = a["lineage"] or {}
    unread = bool(lin.get("unread") or lin.get("error"))
    if unread:
        st.info(
            "Gaia isn't allowed to read where Databricks tables come from, so it can only show the tables it made "
            "itself. A Databricks "
            "account admin can allow it: give Gaia's app SELECT on system.access.table_lineage and column_lineage. The permission script "
            "under Settings, Grants has the lines.",
            icon=":material/lock:",
        )
    lc = st.columns(2)
    for col, key, title in (
        (lc[0], "upstream", "Feeds this table"),
        (lc[1], "downstream", "Fed by this table"),
    ):
        with col, st.container(key=f"g-inset-lin_{key}"):
            st.markdown(f'<div class="gaia-cardtitle">{title}</div>', unsafe_allow_html=True)
            names = lin.get(key) or []
            if names:
                st.markdown("\n".join(f"- `{n}`" for n in names))
            else:
                st.caption("Gaia made none itself." if unread else "None found.")
    if kpis := lin.get("kpis"):
        with st.container(key="g-inset-lin_kpis"):
            st.markdown(
                '<div class="gaia-cardtitle">KPIs calculated from this table</div>', unsafe_allow_html=True
            )
            st.markdown("\n".join(f"- {md_plain(n)}" for n in kpis))


def run_screen() -> None:
    from gaia.ui.jobs_page import page

    page()


def _start(m: Any, job: str, label: str, params: dict[str, str] | None = None) -> None:
    from gaia.ui import job_status

    try:
        with st.spinner(f"Starting {label}…"):
            run_id = m.start_job(job, params) if params else m.start_job(job)
    except (PermissionDenied, PermissionError, ValueError) as e:
        st.error(_err(e))
        return
    job_status.started(run_id, label)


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
    "np_goal",
    "np_ai_call",
    "np_drafted",
    "np_existing",
    "np_audit",
    "np_list",
    "np_home",
    "np_notes",
    "np_named",
    "np_slug",
    "np_suggested",
)


def _clear_project_form(*, blank: bool = False) -> None:
    if blank:
        redraw.forget(k for k in NP_KEYS if k != "np_rows")
    for k in (*NP_KEYS, "np_kept"):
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
    ss["np_goal"] = model.purpose or ""
    ss["np_existing"], ss["np_audit"] = model.existing_table, model.audit_columns
    ss["np_list"] = model.one_row_per
    ss["np_home"] = m.project_schema(project_id)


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


# --- guided flows (D-062) -----------------------------------------------------------------------------
PLURAL = {
    "column_meaning": "column meanings",
    "table_meaning": "table names",
    "table_description": "table descriptions",
    "table_key": "keys and relationships",
    "dq_rule": "quality rules",
    "dq_correction": "corrections",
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
    "source_system": "systems to connect",
    "pipeline_artifact": "pipeline code",
    "gov_control": "access changes",
}
SINGULAR = {
    "column_meaning": "column meaning",
    "table_meaning": "table name",
    "table_description": "table description",
    "table_key": "key or relationship",
    "dq_rule": "quality rule",
    "dq_correction": "correction",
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
    "source_system": "system to connect",
    "gov_control": "access change",
}


def _no_alias(sql: str) -> str:
    """SQL without the names its tables have in the code: ``DATE_TRUNC('MONTH', loads.day)`` -> ``... day)``."""
    return re.sub(r"(?<![\w'.])`?[A-Za-z_]\w*`?\.(?=[`A-Za-z_])", "", sql)


def _short(asset: Any) -> str:
    a = str(asset or "")
    return a.split(".", 1)[-1] if a.count(".") == 2 else a


def _conf_word(conf: Any, sure: float = 0.9) -> tuple[str, str]:
    """(words, color class) for a confidence: the percentage (D-281), green from what approve-all takes (D-175)."""
    c = float(conf or 0)
    # never rounded up: 89.7% isn't in approve-all, so it doesn't read as 90%
    return f"{int(c * 100 + 1e-6)}% confident", "hi" if c >= sure else "mid" if c >= 0.6 else "lo"


def _sure_chip(r: dict[str, Any], sure: float = 0.9) -> str:
    """How sure Gaia is of a draft. One that asks whether its column is personal gets no percentage (D-216), and neither is
    one that asks anything else (D-227)."""
    if asks_if_personal(str(r["item_type"]), r):
        return '<span class="gaia-chip mid">Needs your answer</span>'
    if r["item_type"] == "gov_control" and by_a_person("gov_control", r):
        return f'<span class="gaia-chip">{access_from(r)}</span>'
    if str(r.get("proposed_by") or "").startswith("drift:"):  # nobody drafted it, so nobody is sure of it
        return '<span class="gaia-chip mid">Changed outside Gaia</span>'
    if needs_answer(str(r["item_type"]), r):
        sure_of = "" if r.get("confidence") is None else f", {_conf_word(r['confidence'])[0]}"
        return f'<span class="gaia-chip mid">Needs your answer{sure_of}</span>'
    if by_a_person(str(r["item_type"]), r):
        return f'<span class="gaia-chip">{"Formula written by Gaia" if evidence_words.by_gaia(r) else "Written by a person"}</span>'
    if _doubted(r):  # the second model's doubt counts, whatever the first one's confidence
        said = "" if r.get("confidence") is None else f", {_conf_word(r['confidence'])[0]}"
        return f'<span class="gaia-chip mid">Check this one{said}</span>'
    return _conf_chip(r.get("confidence"), sure)


def access_from(r: dict[str, Any]) -> str:
    """Where an access change comes from when it isn't Gaia's suggestion, "" when it is."""
    by = str(r.get("proposed_by") or "")
    return (
        "Asked for by a person"
        if by.startswith("user:")
        else "Changed outside Gaia"
        if by.startswith("drift:")
        else ""
    )


def alone_why(item_type: str, r: dict[str, Any], sure: float = 0.9) -> str:
    """Why a draft with a high enough percentage isn't approved together with the others, in one sentence. Empty
    when it is, when its percentage is lower, or when its chip already says why."""
    if float(r.get("confidence") or 0) < sure or (
        approvable_together(item_type, r, sure) and not _doubted(r)
    ):
        return ""
    if (
        asks_if_personal(item_type, r)
        or needs_answer(item_type, r)
        or by_a_person(item_type, r)
        or _doubted(r)
    ):
        return ""
    if str(r.get("proposed_by") or "").startswith("drift:"):
        return ""
    says = "Decide this one by itself: "
    if str(r.get("proposed_by") or "").startswith("user:"):
        return says + "a person wrote it, so the percentage isn’t Gaia’s."
    if item_type == "table_key" and (why := key_problem(r)):
        return says + why[:1].lower() + why[1:]
    if item_type == "dq_rule" and could_not_run(r):
        return says + "Gaia couldn’t try the rule on your data."
    if takes_out(item_type, r):
        return says + "approving it can leave rows out, so look at them first."
    if r.get("assigned_role") == Role.OWNER.value or r.get("status") == "needs_owner":
        return says + "it was sent to the person who owns the data."
    return says + "approving it changes something in Databricks, or what everyone works with."


def by_a_person(item_type: str, r: dict[str, Any]) -> bool:
    """Something someone wrote by hand. Gaia didn't work it out, so it can't say how sure it is (D-227). A draft of
    Gaia's that somebody put back to decide on again also has their name, and keeps Gaia's own confidence."""
    if item_type in own_words.TEXT_OF:
        return own_words.by_a_person(item_type, r)
    by = str(r.get("proposed_by") or "")
    if item_type == "gov_control":  # nor of an access change it only wants to put back
        return by.startswith(("user:", "drift:"))
    if not by.startswith("user:"):
        return False
    conf = r.get("confidence")
    return (
        item_type in ("kpi", "dq_correction")
        or r.get("origin") in ("manual", "import")
        or conf is None
        or float(conf) >= 1
    )


def doubt_says(op: dict[str, Any], sure: Any) -> str:
    """What to make of a second model's doubt, and what Gaia recommends."""
    how = _conf_word(sure)[0]
    if op.get("verdict") == "disagree":
        return (
            f"The first model was {how}, but don't go by that alone. Gaia recommends reading the reason above: if it "
            "is right, change the text and approve. If you know the draft is right, approve it as it is."
        )
    return (
        f"The first model was {how}, and nothing contradicts it. Gaia recommends approving it if it fits what you "
        "know. If you don't know this column, ask someone who does."
    )


GUESS = 0.7  # below it, what Gaia drafted is its best guess, and it says so
GUESS_SAYS = (
    "<b>This is Gaia's best guess</b><br>Gaia recommends approving it if the name and the description fit what you "
    "know. If they don't, change them above first. If you don't know this, ask someone who does."
)


def a_guess(r: dict[str, Any]) -> bool:
    """A draft Gaia isn't sure of, where nothing else on the page says what to do with it."""
    t = str(r["item_type"])
    sure = r.get("confidence")
    return (
        sure is not None
        and float(sure) < GUESS
        and not (needs_answer(t, r) or asks_if_personal(t, r) or by_a_person(t, r) or _doubted(r))
    )


def why_title(item_type: str, r: dict[str, Any]) -> str:
    """Over the reasons for a draft: Gaia's own, or a person's."""
    if str(r.get("proposed_by") or "").startswith("drift:"):
        return "What happened"
    if by_a_person(item_type, r) and not evidence_words.by_gaia(r):
        return "Who wrote it and why"
    return "Why Gaia thinks so"


def better_words(r: dict[str, Any]) -> str:
    """The button that approves a rule with the change Gaia recommends."""
    return "Widen the range and approve" if r.get("rule_type") == "range" else "Change it and approve"


def reject_reason(advice: dict[str, Any] | None) -> str:
    """The reason that stands in the box already when Gaia recommends rejecting a rule."""
    if not advice or advice["verdict"] != "reject":
        return ""
    if why := advice.get("why"):
        return str(why[0])
    return str(advice["says"]).removeprefix("Gaia recommends rejecting it. ")


def _conf_chip(conf: Any, sure: float = 0.9) -> str:
    word, cls = _conf_word(conf, sure)
    return f'<span class="gaia-chip {cls}">{word}</span>'


SECOND_OPINION = {
    "agree": ("A second model agrees", "verified"),
    "disagree": ("A second model disagrees", "error"),
    "unsure": ("A second model wasn't sure", "help"),
}


def _doubted(r: dict[str, Any]) -> bool:
    """A second model looked at this draft and didn't agree: a person reads it before it is approved (D-187, D-212)."""
    return (r.get("second_opinion") or {}).get("verdict") in ("disagree", "unsure")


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


PIPE_STYLE = {"sdp": "Declarative pipelines", "sql_job": "SQL job tasks"}
KEY_EFFECT = (
    "Unity Catalog will show this as the table's key. From then on, a load that leaves the key blank fails. "
    "Repeated values aren't blocked."
)


def key_rows(m: AppModel, r: dict[str, Any], key: str) -> None:
    """The rows that keep a key from being approved, for whoever has to fix them."""
    from gaia.ui import rule_rows

    checks = checks_of(r)
    if r.get("kind") != "primary" or r.get("status") not in WAITING or not key_problem(r):
        return
    if not (checks.get("blank_rows") or checks.get("repeated_rows")) or m.read_only():
        return
    if not st.toggle("Show the rows to fix", key=f"{key}_rows_{r.get('item_id') or r.get('key_id')}"):
        return
    with st.spinner("Reading the rows…"):
        found = m.key_rows(str(r.get("item_id") or r.get("key_id")))
    if not found:
        st.caption("Gaia can't show them right now. Try again, or look at the table in Databricks.")
    for part in found:
        st.markdown(f"**{html.escape(part['title'])}**", unsafe_allow_html=True)
        rule_rows.draw(part["got"], part["rule"])


def key_effect(status: str) -> str:
    """What the key does, or will do. Nothing for one that was turned down or retired."""
    if status == "published":
        return KEY_EFFECT.replace("will show", "shows").replace("From then on, a load", "A load")
    return KEY_EFFECT if status in (*WAITING, "approved") else ""


def unique_note(checks: dict[str, Any]) -> str:
    """Why these columns can be the key: what Gaia counted in this table."""
    n = int(checks.get("rows") or 0)
    if not n:
        return "Gaia hasn't counted its values yet."
    return f"Each of the {n:,} rows has its own value, and none is blank."


def orphan_note(checks: dict[str, Any]) -> str:
    n, total = int(checks.get("orphan_rows") or 0), int(checks.get("rows") or 0)
    if not n:
        return f"Every one of the {total:,} rows with a value finds its match."
    return f"{n:,} of {total:,} rows point to something that isn't in the other table."


def schedule_said(r: dict[str, Any]) -> str:
    """When a pipeline runs, in words: "Every day, 05:00 UTC"."""
    from gaia.ui import job_status

    if not r.get("schedule"):
        return "none, it runs by hand"
    return str(job_status.said({"cron": r["schedule"], "timezone": r.get("timezone")}))


def _raw(text: Any) -> str:
    return f"<span class='gaia-raw'>{html.escape(str(text))}</span>"


def _card_parts(r: dict[str, Any]) -> tuple[str, list[str], str, list[str]]:
    """What a waiting item says, as HTML: business title, technical names, proposal, facts (D-068)."""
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
            title = f"Key of {name}: {e(cols)}"
            sub = ["Primary key", _raw(table)]
            body = e(key_problem(r) or unique_note(checks))
        else:
            ref = _short(r.get("ref_asset"))
            title = f"{name} points to {e(ref)}"
            sub = ["Relationship", _raw(f"{table}.{cols}"), _raw(ref)]
            body = e(key_problem(r) or orphan_note(checks))
    elif t == "dq_rule":
        title = e(rule_words.said(r))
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
            seen = int(r.get("dryrun_rows_checked") or 0)
            meta.append(
                f"No row broke it {tried_when(r)} ({_many(seen, 'row')} checked)"
                if seen
                else "The table has no rows yet"
            )
        elif rate is not None:
            meta.append(
                f"{share(int(r.get('dryrun_rows_failed') or 0), int(r.get('dryrun_rows_checked') or 0))} of rows broke it {tried_when(r)} "
                f"({int(r.get('dryrun_rows_failed') or 0):,} of {int(r.get('dryrun_rows_checked') or 0):,})"
            )
    elif t == "mapping":
        title = e(f"{r.get('target_entity')}.{r.get('target_column')}")
        if r.get("branch_id"):
            title += f" <span class='gaia-chip'>from {e(str(r['branch_id']).rsplit(':', 1)[-1])}</span>"
        srcs = json.loads(r.get("source_refs_json") or "[]")
        expr = str(r.get("transform_expr") or r.get("transform_type") or "")
        if [expr.split(".")[-1].lower()] != [str(x).split(".")[-1].lower() for x in srcs]:
            body = f"<code>{e(expr)}</code>"  # a plain copy needs no code: "From" says it
        if r.get("transform_type") == "unmapped" and not srcs:
            body = "No source found yet"
        if r.get("grouping_sql"):
            body = f"<code>{e(str(r['grouping_sql']))}</code> when rows are grouped"
        if srcs:
            sub = ["From " + ", ".join(_raw(x) for x in srcs)]
        if ":code_fix." in str(r.get("proposed_by") or ""):  # why an approved mapping is back (D-165)
            old = json.loads(r.get("evidence_json") or "[]")[:2]
            meta += [e(x) for x in evidence_words.lines([*old, r.get("rationale")])]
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
        if is_copies(r):
            body = "One of each row stays. The source table keeps them all."
        sub = [e(_short(r.get("asset_id")))]
        if r.get("target_entity"):  # two new tables can leave out the same rows of one source
            sub.append(f"for {e(str(r['target_entity']))}")
        counted = f"{int(r.get('rows_removed') or 0):,} of {int(r.get('rows_total') or 0):,}"
        said = json.loads(r.get("evidence_json") or "[]")
        if main := r.get("only_blanks"):
            meta.append(
                f"Doesn't use {counted} rows of {e(_short(r.get('asset_id')))}. Every row of {e(str(main))} stays, "
                "and what comes from the rows not used is left blank"
            )
        elif said and leaves_rows(r):  # it names the table whose rows it counted
            meta.append(e(str(said[0])[:1].upper() + str(said[0])[1:]))
        elif r.get("rows_total"):
            meta.append(f"Leaves out {counted} rows")
        if (rest := no_match(r)) and not r.get("only_blanks"):
            meta.append(e(rest[0]))
        meta += [e(x) for x in json.loads(r.get("evidence_json") or "[]") if str(x).startswith(CHANGES)]
    elif t == "map_aggregation":
        title = f"Aggregate into {e(str(r.get('target_grain') or r.get('target_entity') or ''))}"
        aggs = json.loads(r.get("aggregates_json") or "[]")
        body = "<br>".join(f"{e(a['target_column'])} = <code>{e(a['expr'])}</code>" for a in aggs)
        sub = [
            "Group by " + ", ".join(e(_no_alias(str(x))) for x in json.loads(r.get("group_by_json") or "[]"))
        ]
        meta.append(f"From {e(str(r.get('source_grain') or ''))}")
    elif t == "map_artifact":
        title = f"Code for {e(str(r.get('target_entity') or ''))}"
        sub = ["Writes " + _raw(r.get("target_object") or "")]
        meta.append(f"Checks: {e(CHECK_LABEL.get(str(r.get('validation_status')), 'Not run yet'))}")
    elif t == "kpi_candidate":
        title = e(str(r.get("kpi_name") or ""))
        sub = [e(table)]
        body = e(without_ids(r.get("diff_summary")) or "")
    elif t == "pipeline_expectation":
        title = e(str(r.get("description") or r.get("expectation_name") or ""))
        sub = [_raw(r.get("expectation_name")), e(str(r.get("dataset") or ""))]
        body = e(check_words.said(str(r.get("expectation_sql") or "")))
        meta.append(
            f"When a row fails: {e(PIPE_ACTION.get(str(r.get('action')), str(r.get('action') or '')))}"
        )
    elif t == "pipeline_source":
        title = e(_short(r.get("asset_id")))
        sub = [e(INGEST_LABEL.get(str(r.get("ingestion_path")), str(r.get("ingestion_path") or "")))]
        if r.get("landing_table"):
            sub.append("Lands in " + _raw(r["landing_table"]))
        body = e("; ".join(json.loads(r.get("gaps_json") or "[]")))
        if not body:  # nothing is missing: how it is loaded is what Gaia drafted
            body, sub = sub[0], sub[1:]
    elif t == "pipeline":
        title = e(str(r.get("name") or ""))
        sub = [e(str(r.get("subject_area") or "")), e(PIPE_STYLE.get(str(r.get("style")), ""))]
        meta.append(f"Schedule: {e(schedule_said(r))}")
        if r.get("monthly_cost_alert"):
            meta.append(f"Cost alert at ${float(r['monthly_cost_alert']):,.0f} a month")
    elif t == "pipeline_artifact":
        pipe = str(r.get("pipeline_id") or "").removeprefix("pl:")
        title = f"Code v{e(str(r.get('pipeline_version') or ''))} for the {e(pipe)} pipeline"
        sub = [e(CHANGE_LABEL.get(str(r.get("change_class") or "new"), str(r.get("change_class") or "")))]
        body = e("; ".join(json.loads(r.get("change_reasons_json") or "[]")))
        if "owner" in json.loads(r.get("approvals_needed_json") or "[]"):
            meta.append("Breaking change: the business owner approves first, then an engineer")
    elif t == "dq_correction":
        title = e(str(r.get("title") or ""))
        sub = [f"{e(tlabel)} {_raw(table)}" if tlabel else e(table)]
        body = e(str(r.get("summary") or ""))
    elif t == "source_system":
        title = e(str(r.get("name") or ""))
        sub = [e(str(r.get("system") or "")), "Lands in " + _raw(r.get("lands_in"))]
        body = e(str(r.get("rationale") or ""))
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
        from gaia.ui.browse import formula_fold

        agreed = bool(r.get("statement_approved_by"))
        body = e(str(r.get("statement") or "")) + formula_fold(r, agreed)
        meta.append("Needs the formula approved" if agreed else "Needs the words approved")
    elif t == "kpi":
        title = e(str(r.get("name") or ""))
        sub = [e(table)] if table else []
        body = e(str(r.get("business_definition") or ""))
        if r.get("expression_sql"):  # approving makes this official, so it is read next to the words (D-227)
            body += f"<br>Calculated as <code>{e(str(r['expression_sql']))}</code>"
            if by_a_person(t, r):
                meta.append("Check that the calculation does what the words say")
    else:
        title = e(str(r.get("name") or r.get("title") or ""))
        body = e(str(r.get("business_definition") or r.get("summary") or ""))
    who = r.get("assigned_to") or ("the table owner" if r.get("assigned_role") == "owner" else "")
    if who:
        meta.append(f"For {e(str(who))}")
    if asked := question(str(r["item_type"]), r):
        meta.append("Question: " + e(asked))
    if op := r.get("second_opinion"):
        words = SECOND_OPINION.get(str(op.get("verdict")), ("", ""))[0]
        if words and op.get("verdict") != "agree" and op.get("reason"):
            words += ": " + e(str(op["reason"]))
        if words:
            meta.append(words)
    return title, [x for x in sub if x], body, meta


def _card(r: dict[str, Any], sure: float = 0.9) -> str:
    title, sub, body, meta = _card_parts(r)
    dot = " &nbsp;·&nbsp; "
    # the page that asks Gaia's own question shows it in the meta line; here is what Approve would answer
    ask = asks.ask_for(str(r["item_type"]), r) if r.get("status") in WAITING else None
    return (
        "<div class='gaia-card'>"
        + (f"<div class='gaia-card-ask'>{html.escape(ask.question)}</div>" if ask else "")
        + f"<div class='gaia-card-title'>{title}</div>"
        + (f"<div class='gaia-card-sub'>{dot.join(sub)}</div>" if sub else "")
        + (f"<div class='gaia-card-main'>{body}</div>" if body else "")
        + f"<div class='gaia-card-meta'>{_sure_chip(r, sure)}"
        + "".join(f"<span>{x}</span>" for x in meta)
        + "</div></div>"
    )


def _recheck_due(item_type: str) -> None:
    """A mapping decision can make the next draft possible: look for it on the next page draw (D-175)."""
    if item_type in {*CODEGEN_INPUTS, "map_artifact"}:
        st.session_state.pop("_due_at", None)


def _fix_join(m: AppModel, join_id: str) -> None:
    """Gaia tries fixes for a join that repeats rows and measures each; the page may be left meanwhile."""
    desk.start(m, f"fix_join_{join_id}", BUSY["fix_join"], lambda _: m.fix_join(join_id))


def _join_fixed(m: AppModel, join_id: str) -> None:
    desk.show(m, f"fix_join_{join_id}", lambda _: _done("Gaia is done with the join. Check it, then decide."))


def _shut() -> None:
    """Close the open popover on the next draw: Streamlit leaves it open over the page its button just changed."""
    st.session_state["_shut"] = True


def _close_popover() -> None:
    if st.session_state.pop(
        "_shut", False
    ):  # the time makes each script new to the browser, which runs one once
        st.html(
            f"<script>/* {datetime.now().timestamp()} */ if (document.querySelector('[data-testid=\"stPopoverBody\"]')) "
            "document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, "
            "bubbles: true}));</script>",
            unsafe_allow_javascript=True,
        )


def _code_language(name: str) -> str:
    return {"yml": "yaml", "yaml": "yaml", "py": "python"}.get(name.rsplit(".", 1)[-1], "sql")


def _done(msg: str) -> None:
    _shut()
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


def _approve_many(
    m: AppModel, key: str, todo: dict[str, list[str]], versions: dict[tuple[str, str], int]
) -> None:
    """Approve all, one store write per item: in the background, so leaving the page doesn't cut it short."""

    def run(report: Any) -> Any:
        out: dict[str, Any] = {}
        every = sum(len(ids) for ids in todo.values())
        for t, ids in todo.items():
            ok = sum(len(x.approved) for x in out.values())  # one count for all kinds together
            not_ok = sum(len(x.skipped) for x in out.values())

            def tick(res: Any, _total: int, ok: int = ok, not_ok: int = not_ok) -> None:
                done, left_out = ok + len(res.approved), not_ok + len(res.skipped)
                report(
                    _bulk_progress_text(done, left_out, every, kinds),
                    (done + left_out) / every if every else 1.0,
                )

            out[t] = m.bulk_approve(t, ids, progress=tick)
        return out, versions

    kinds = PLURAL[next(iter(todo))] if len(todo) == 1 else "drafts"
    desk.start(m, f"approve_{key}", f"Approving the confident {kinds}…", run)


def _approved_what(r: dict[str, Any]) -> str:
    """What was approved, as a person would say it, for the kinds whose title is only the table's name."""
    t = str(r["item_type"])
    if t == "map_branch":
        return f"what one row of {_short(r.get('driving_asset'))} means"
    if t == "map_aggregation":
        return f"how the rows of {r.get('target_entity')} are grouped"
    if t == "map_filter":
        return f"the row filter on {_short(r.get('asset_id'))}" + (
            f", {str(r['description']).rstrip('.')}" if r.get("description") else ""
        )
    return str(r.get("title") or r["item_id"])


def _forget_undo() -> None:
    """Something newer was decided: an earlier list's line about the one before would mislead (D-257)."""
    for k in [str(k) for k in st.session_state if str(k).endswith("_undo")]:
        if isinstance(st.session_state[k], dict):
            del st.session_state[k]


def _hold() -> None:
    """After a decision the next draft moves up to where the last click was. For a moment no button there does
    anything, so a second click can't decide on a draft nobody has read."""
    n = st.session_state["_holds"] = int(st.session_state.get("_holds") or 0) + 1
    st.html(
        f"<style>@keyframes gaia-hold-{n} {{ from, 99% {{ pointer-events: none; }} }} "
        f'[data-testid="stMain"] .stButton button {{ animation: gaia-hold-{n} 1.5s; }}</style>'
    )


def _remember(key: str, text: str, decided: list[tuple[str, str, int]]) -> None:
    """The decision just made on a list, said on the next draw with an Undo (D-177)."""
    if text.endswith("..") and not text.endswith("..."):  # the draft's own text ended with a full stop
        text = text[:-1]
    _forget_undo()
    _shut()  # an open Reject box would now belong to the next draft
    st.session_state[f"{key}_undo"] = {
        "text": text,
        "decided": decided,
        "at": st.session_state.get("_step_at"),
        "since": time.monotonic(),
    }


STRIP_SECONDS = 120.0  # how long the line about a decision stays on a page that is open


def _drop_told() -> None:
    """Another page opens: what a decision did was said on the page before (an item's own page and its list are
    one place)."""
    ss = st.session_state
    if ss.get("_at") == TITLES.get("Review item", "Review item"):
        return
    ss.pop("goal_said", None)
    for k in [str(k) for k in ss if str(k).endswith("_undo")]:
        if isinstance(ss[k], dict) and ss[k].get("told"):
            del ss[k]


def _strip_is_old(key: str, last: dict[str, Any]) -> bool:
    """Said long enough ago, and nobody has just pressed one of its buttons."""
    pressed = any(st.session_state.get(f"{key}_{b}_go") for b in ("undo", "back", "open"))
    since = last.get("since")
    return bool(last.get("told") and not pressed and since and time.monotonic() - since > STRIP_SECONDS)


def _said_on_the_step_before(module: str, idx: int) -> None:
    """The last decision on a step makes the page open the next one, which said nothing about it and had no Undo
    (D-265). ``idx``: the step that is open now."""
    for k, v in list(st.session_state.items()):
        at = v.get("at") if str(k).endswith("_undo") and isinstance(v, dict) else None
        if at and at[0] == module and at[1] != idx:
            _undo_strip(_model(), str(k).removesuffix("_undo"))
            st.session_state["_strips_above"].add(str(k).removesuffix("_undo"))


def _remember_rejected(key: str, r: dict[str, Any], said: str = "Rejected.") -> None:
    _remember(key, said, [(str(r["item_type"]), str(r["item_id"]), int(r["version"]))])
    st.session_state[f"{key}_undo"]["rejected"] = True


def _how_to_retire(decided: list[tuple[str, str, int]]) -> str:
    if all(d[0] == "kpi" for d in decided):  # certified ones are in the list on the same page
        return "press Retire next to it in the list"
    if all(d[0] == "business_rule" for d in decided):
        return "open the rule under Definitions and retire it"
    return "open it from the table and retire it"


def _undo_strip(m: AppModel, key: str) -> None:
    """What was just decided here, with Undo. It stays until the next decision, or until it's undone."""
    from gaia.services.review import RETIRED_TO_UNDO, TAKEN_BACK, UNDOABLE

    last = st.session_state.get(f"{key}_undo")
    if not last or key in st.session_state.get("_strips_above", ()):  # the page has said it above this step
        return
    if _strip_is_old(key, last):
        del st.session_state[f"{key}_undo"]
        return
    if not last.get("told"):  # said here only: the strip stays in sight, and a toast would cover the filters
        last["told"] = True
        _hold()
        st.session_state["_held"] = True
    decided = [d for d in last["decided"] if last.get("rejected") or d[0] in UNDOABLE | TAKEN_BACK]
    retired = [d for d in last["decided"] if not decided and d[0] in RETIRED_TO_UNDO]
    with st.container(
        key=f"okstrip_{key}", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        st.markdown(
            f'<span class="gmi" aria-hidden="true">check</span>&ensp;{html.escape(last["text"])}'
            + (  # one text, which wraps in a narrow panel
                f' <span class="gaia-meta">To take it back, {_how_to_retire(last["decided"])}.</span>'
                if last["decided"] and not decided and not retired
                else ""
            ),
            unsafe_allow_html=True,
            width="stretch",
        )
        if (
            retired
            and st.button("Take it back", key=f"{key}_back_go", type="tertiary")
            and _guard(m.take_back, retired) is not None
        ):
            _run().clear()
            _remember(
                key,
                "Taken back. If the catalog has it already, Gaia removes it there within minutes.",
                [],
            )
            st.session_state[f"{key}_undo"] |= {"open": retired[0][:2], "on": last.get("on")}
            st.rerun()
        if last.get("open") and st.button("Open it", key=f"{key}_open_go", type="tertiary"):
            _open_item(*last["open"])
        if decided and st.button("Undo", key=f"{key}_undo_go", type="tertiary"):
            res = _guard(m.undo_decisions, decided)
            keys_ = [] if last.get("rejected") else [d for d in last["decided"] if d[0] in RETIRED_TO_UNDO]
            if res is not None and keys_ and _guard(m.take_back, keys_) is None:
                keys_ = []  # the message above says why; the rest is undone
            if res is not None:
                st.session_state.pop(f"{key}_undo", None)
                for t in {d[0] for d in decided}:
                    _recheck_due(t)
                n, kept = res["undone"] + len(keys_), res["kept"]
                _run().clear()
                back = "Undone. It waits for your decision again." if n == 1 else f"{n:,} undone. " * bool(n)
                if kept:
                    back += (f" {len(kept):,} stayed as they are. " if len(kept) > 1 else " ") + kept[0]
                # said where the decision was said, in place of it: a toast alone is easy to miss
                if yours := res.get(
                    "yours"
                ):  # Gaia's draft waits again, and what they wrote is still in its boxes
                    st.session_state.setdefault("_yours", {}).update(yours)
                    back += " What you wrote is still filled in."
                _remember(key, " ".join(back.split()), [])
                st.session_state[f"{key}_undo"]["on"] = last.get("on")
                if key.removeprefix("queue_") in QUEUE_GROUPS:  # To review had gone on to another kind
                    st.session_state["_queue_again"] = key.removeprefix("queue_")
                st.rerun()


def _gaia_approved_strip(m: AppModel, key: str) -> None:
    """What Gaia approved without a person in the last week, with one Undo for all of it (D-187)."""
    try:
        mine = m.approved_by_gaia()
    except Exception:  # before the update that adds second opinions has run
        return
    if not mine or m.read_only():
        return
    n = len(mine)
    what = PLURAL["column_meaning"] if n > 1 else SINGULAR["column_meaning"]
    with st.container(
        key=f"okstrip_{key}_auto",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            '<span class="gmi" aria-hidden="true">verified</span>&ensp;'
            f"Gaia approved {n:,} {what} by itself this week, because a second model agreed.",
            unsafe_allow_html=True,
            width="stretch",
        )
        if st.button("Undo", key=f"{key}_auto_undo", type="tertiary"):
            res = _guard(m.undo_decisions, mine)
            if res is not None:
                _run().clear()
                kept = res["kept"]
                _done(
                    f"{res['undone']:,} back in the list."
                    + (f" {len(kept):,} stayed approved: {kept[0]}" if kept else "")
                )


def _waiting_rows(
    m: AppModel,
    item_types: list[str],
    key: str,
    *,
    asset_like: str | None = None,
    mine: bool = False,
    role: str | None = None,
    min_confidence: float | None = None,
    below: float | None = None,
    only: set[str] | None = None,
) -> tuple[list[dict[str, Any]], set[str] | None]:
    """What waits here, within the focus and the goal's tables, and those tables (None: everything)."""
    from gaia.ui.intent import lens, lens_banner

    rows = m.waiting(item_types, asset_like, mine, role=role, min_confidence=min_confidence, below=below)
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
    for i, r in enumerate(rows):  # its old question, where the column comes from, is answered by the grouping
        if r["item_type"] == "mapping" and (sql := m.grouping_sql(r)):
            rows[i] = {**r, "grouping_sql": sql, "question_for_owner": None}
    return rows, in_focus


def _nothing_waiting(m: AppModel, in_focus: set[str] | None, mine: bool = False) -> None:
    from gaia.ui import job_status

    if in_focus is None and job_status.state(m, "gaia-core-discover").busy:
        st.info(
            "Gaia is reading your tables now. Its drafts and questions show up here as they are ready.",
            icon=":material/hourglass_top:",
        )
        return
    st.success(
        "Nothing was sent to you or your groups by name. Turn off **Assigned to me** to see everything."
        if mine
        else "Nothing in focus is waiting. Show everything to see the rest."
        if in_focus is not None
        else "Nothing is waiting for you here.",
        icon=":material/task_alt:",
    )


def _approved_many(key: str, result: Any) -> None:
    """Approve all is done: say how many, with an Undo, and draw the list again."""
    out, version = result
    ok = [(t, str(i)) for t, res in out.items() for i in res.approved]
    skipped = sum(len(res.skipped) for res in out.values())
    why = next((str(x) for res in out.values() for x in res.skipped.values()), "").rstrip(".") + "."
    word = (
        (PLURAL[next(iter(out))] if len(ok) != 1 else SINGULAR[next(iter(out))])
        if len(out) == 1
        else "drafts"
    )
    text = f"{len(ok):,} {word} approved." + (f" {skipped} skipped: {why}" if skipped else "")
    _remember(key, text, [(t, i, version[t, i]) for t, i in ok if (t, i) in version])
    for x in ("showsure", "page", "at", "sel"):  # the list starts at its top again
        st.session_state.pop(f"{key}_{x}", None)
    _run().clear()
    st.rerun()


@st.dialog("Approve these together", width="large")
def _keys_dialog(m: AppModel, key: str, sure: list[dict[str, Any]], go: Callable[[], None]) -> None:
    """Approving a key also changes how a table can be loaded, so everything is listed before the one approval."""
    e = html.escape
    keys = [r for r in sure if r["item_type"] == "table_key"]
    primary = [r for r in keys if r.get("kind") == "primary"]
    links = [r for r in keys if r.get("kind") != "primary"]
    rest = [r for r in sure if r["item_type"] != "table_key"]

    def line(r: dict[str, Any], says: str) -> str:
        cols, table = ", ".join(columns_of(r)), _short(r.get("asset_id"))
        return f"<li><b>{e(table)}</b>: {e(cols)}{e(says)}</li>"

    st.markdown(
        "Gaia recommends approving these, because it checked each one on your data and is sure about it."
        + (
            f" {len(rest):,} other draft{'s' if len(rest) != 1 else ''} it is sure about {'go' if len(rest) != 1 else 'goes'} "
            "with them, listed last."
            if rest
            else ""
        )
    )
    if primary:
        st.markdown(f"**What tells the rows of a table apart ({len(primary):,})**")
        st.markdown(
            '<ul class="gaia-list">'
            + "".join(line(r, f". {unique_note(checks_of(r))}") for r in primary)
            + "</ul>",
            unsafe_allow_html=True,
        )
        st.info(
            "Unity Catalog shows these as the tables' keys. From then on, a load that leaves a key blank fails. "
            "Repeated values aren't blocked."
        )
    if links:
        st.markdown(f"**What connects two tables ({len(links):,})**")
        st.markdown(
            '<ul class="gaia-list">'
            + "".join(
                line(r, f" points to {_short(r.get('ref_asset'))}. {orphan_note(checks_of(r))}")
                for r in links
            )
            + "</ul>",
            unsafe_allow_html=True,
        )
    if rest:
        st.markdown(f"**The other draft{'s' if len(rest) != 1 else ''} ({len(rest):,})**")
        titles = [_item_title(str(r["item_type"]), r, str(r.get("asset_id") or "") or None) for r in rest]
        st.markdown(
            '<ul class="gaia-list">'
            + "".join(f"<li><b>{e(name)}</b>: {where}</li>" for name, where in titles)
            + "</ul>",
            unsafe_allow_html=True,
        )
    with st.container(horizontal=True, key=f"decide2_{key}_keys"):
        if st.button(f"Approve all {len(sure):,}", key=f"{key}_keys_ok", type="primary"):
            go()
            st.rerun()
        if st.button("Cancel", key=f"{key}_keys_cancel"):
            st.rerun()


def _sure_banner(
    m: AppModel,
    rows: list[dict[str, Any]],
    key: str,
    in_focus: set[str] | None,
    *,
    look_first: bool = True,
    within: tuple[set[str], str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """The drafts Gaia is sure about, approved together in one click. Returns the rows to list below, and
    whether those are only the ones that need a person's eye (D-175). ``look_first``: off where they are all
    on the page anyway. ``within``: the item ids the list is filtered to, and the filter in words (D-227)."""

    thr = m.g.cfg.review.bulk_approve_min_confidence
    if not m.can_bulk():
        return rows, False
    desk.show(m, f"approve_{key}", lambda res: _approved_many(key, res))
    shown = st.session_state.pop(
        f"{key}_go", None
    )  # "Approve all" was pressed for these, and for no newer ones
    sure = [r for r in rows if approvable_together(str(r["item_type"]), r, thr) and not _doubted(r)]
    if within is not None:
        sure = [r for r in sure if str(r["item_id"]) in within[0]]
    others = 0
    if scope := m.role_tables():  # a role for some tables: the button counts only what it approves
        may = [r for r in sure if m.review.may(m.actor, r, str(r["item_type"]), "approve")]
        sure, others = may, len(sure) - len(may)
    if not sure:
        return rows, False
    meanings = [r for r in sure if r["item_type"] == "column_meaning"]
    checked = sum(1 for r in meanings if (r.get("second_opinion") or {}).get("verdict") == "agree")
    them = "them" if len(meanings) == len(sure) else "the column meanings"
    second = (
        f" A second model checked {them} and agrees."
        if checked and checked == len(meanings)
        else f" A second model checked {checked:,} of {them} and agrees."
        if checked
        else ""
    )
    if others:
        second += (
            f" It is also sure about {others:,} that someone else approves, because your role is for "
            f"{html.escape(' and '.join(scope))}."
        )
    types = list(dict.fromkeys(str(r["item_type"]) for r in sure))
    n, left = len(sure), len(rows) - len(sure)
    what = (PLURAL[types[0]] if n > 1 else SINGULAR[types[0]]) if len(types) == 1 else "drafts"
    show = bool(st.session_state.get(f"{key}_showsure")) or not left
    fail = [r for r in rows if r["item_type"] == "dq_rule" and rows_break_it(r)]
    held = ""
    if fail:
        names = ", ".join(f"“{rule_words.said(r).rstrip('.')}”" for r in fail[:3])
        more = f" and {len(fail) - 3:,} more" if len(fail) > 3 else ""
        held = (
            f" Rows break {_many(len(fail), 'other rule')} today, so {'it isn' if len(fail) == 1 else 'they aren'}'t "
            f"among these. Decide {'it' if len(fail) == 1 else 'them'} one by one: {html.escape(names)}{more}."
        )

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
            f'<div class="gaia-meta">Its confidence is {thr:.0%} or higher.{second} '
            f"{'Approve them all at once' if n > 1 else 'Approve it here'}, or "
            f"{'look first' if look_first and not show else 'decide each one below'}. "
            f"You can change any of them later.{' They come first below.' if show and left else ''}{held}</div>"
            "</div></div>",
            unsafe_allow_html=True,
            width="content",
        )
        act = st.container(horizontal=True, width="content", vertical_alignment="center")
        if left and look_first:
            act.button(
                "Hide" if show else ("Look at them first" if n > 1 else "Look at it first"),
                key=f"{key}_look",
                on_click=look,
            )

        def press(these: list[tuple[str, str, int]]) -> None:
            st.session_state[f"{key}_go"] = these

        act.button(
            (f"Approve all {n:,}" if n > 1 else "Approve it")
            + (
                ("" if n == 1 else f" {within[1]}")
                if within is not None
                else " in focus"
                if in_focus is not None
                else ""
            ),
            key=f"{key}_bulk",
            type="primary",
            disabled=desk.going(m, f"approve_{key}"),
            on_click=press,
            args=([(str(r["item_type"]), str(r["item_id"]), int(r["version"])) for r in sure],),
        )
        if shown:
            sure = [r for r in sure if (str(r["item_type"]), str(r["item_id"]), int(r["version"])) in shown]
            if not sure:
                st.toast("These drafts have changed since the page was shown. Look again before you approve.")
            todo = {t: [str(r["item_id"]) for r in sure if r["item_type"] == t] for t in types}
            version = {(str(r["item_type"]), str(r["item_id"])): int(r["version"]) for r in rows}

            def go() -> None:
                for t in types:
                    _recheck_due(t)
                _approve_many(m, key, {t: ids for t, ids in todo.items() if ids}, version)

            if len(sure) > 1 and todo.get("table_key"):
                _keys_dialog(m, key, sure, go)
            elif sure:
                go()
    if show:  # these first, so that they are the ones someone looks at
        first = {(r["item_type"], r["item_id"]) for r in sure}
        return sorted(rows, key=lambda r: (r["item_type"], r["item_id"]) not in first), False
    ids = {(r["item_type"], r["item_id"]) for r in sure}
    return [r for r in rows if (r["item_type"], r["item_id"]) not in ids], True


def _is_copies(item_type: Any, r: dict[str, Any]) -> bool:
    return item_type == "map_filter" and is_copies(r)


def _no_match_choice(m: AppModel, r: dict[str, Any], iid: str, key: str, at: Any) -> None:
    """A filter reads a joined table: a person says what becomes of the rows that have no match there."""
    rest = no_match(r) if r.get("status") in WAITING and m.can_run_jobs() and not m.read_only() else None
    if rest is None:
        return
    does = "Leave out the rows without a match" if rest[1] else "Keep the rows without a match"
    if at.button(does, key=f"{key}_nomatch_{iid}_{r['version']}", type="tertiary") and _guard(
        m.set_no_match, iid, not rest[1], _said=lambda _: ""
    ):
        _run().clear()
        st.rerun()


COPIES_COUNT = "Every row counts, the copies too."


def _copies_decision(m: AppModel, r: dict[str, Any], key: str, act: Any, width: str = "content") -> str:
    """Exact copies of rows: look at them, then say whether they count. Both answers are a decision, so neither has
    to be explained. Returns what was decided, in words."""
    iid, table = str(r.get("item_id") or r["filter_id"]), _short(r.get("asset_id"))
    if act.button("See the rows", key=f"{key}_rows_{iid}", type="tertiary", width=width):
        leaving.again(m.rows_left_out("map_filter", iid))
    if act.button(
        "Leave the copies out", key=f"{key}_ok_{iid}_{r['version']}", type="primary", width=width
    ) and _guard(m.approve, "map_filter", iid):
        said = f"The new table counts one of each row of {table}."
        _remember(key, said, [("map_filter", iid, int(r["version"]))])
        return said
    if act.button("Count every row", key=f"{key}_no_{iid}", width=width) and _guard(
        m.reject, "map_filter", iid, COPIES_COUNT
    ):
        said = f"The new table counts every row of {table}, the copies too."
        _remember_rejected(key, {**r, "item_type": "map_filter", "item_id": iid}, said)
        return said
    return ""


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
    keep: Callable[[dict[str, Any]], bool] | None = None,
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
    if keep is not None:
        rows = [r for r in rows if keep(r)]
    if not rows:
        _undo_strip(m, key)
        _nothing_waiting(m, in_focus)
        return
    thr = m.g.cfg.review.bulk_approve_min_confidence
    rows, closer = _sure_banner(m, rows, key, in_focus)
    _undo_strip(m, key)
    if closer:
        st.markdown(
            f'<div class="gaia-section">{len(rows):,} to check one by one</div>',
            unsafe_allow_html=True,
        )
    pages = max(1, -(-len(rows) // page_size))
    page = min(int(st.session_state.get(f"{key}_page", 0)), pages - 1)
    start = page * page_size
    going = desk.going(m, f"approve_{key}")
    day: dict[str, dict[str, str]] = {}
    if kpis := [r for r in rows[start : start + page_size] if r["item_type"] == "kpi"]:
        from gaia.ui.build import kpi_day, kpi_numbers_said

        day = kpi_day(
            m, kpis, f"wait_{key}", say=key.startswith("queue")
        )  # the library says it for its own list
    for r in rows[start : start + page_size]:
        t, iid = r["item_type"], r["item_id"]
        # already being approved with the others
        busy = going and approvable_together(str(t), r, thr) and not _doubted(r)
        with st.container(border=True, key=f"rc_{key}_{iid}"):
            c = st.columns([3, 1.4], vertical_alignment="center")
            c[0].markdown(_card(r, thr), unsafe_allow_html=True)
            if alone := alone_why(str(t), r, thr):
                c[0].markdown(f'<div class="gaia-meta">{html.escape(alone)}</div>', unsafe_allow_html=True)
            if t == "map_filter":
                _no_match_choice(m, r, str(iid), key, c[0])
            if t == "kpi" and (now := day.get(str(r["kpi_id"]))):
                c[0].markdown(f"**{md_plain(now['says'])}**")
                kpi_numbers_said(m, now, str(r["source_asset"]), f"{key}_{iid}", c[0])
            act = c[1].container(
                horizontal=True, gap="small", horizontal_alignment="right", key=f"rcact_{key}_{iid}"
            )
            own = m.wrote(t, r)
            if t in INLINE_APPROVE and (own or not m.review.may(m.actor, r, t, "approve")):
                c[0].markdown(asks.yours(r) if own else asks.waits_for(r, m.is_me), unsafe_allow_html=True)
                if act.button("Details", key=f"{key}_open_{iid}", type="tertiary"):
                    _open_item(t, iid)
            elif _is_copies(t, r):
                said = _copies_decision(m, r, key, act)
                if said:
                    st.rerun()
                if act.button("Details", key=f"{key}_open_{iid}", type="tertiary"):
                    _open_item(t, iid)
            elif t in INLINE_APPROVE and not asks_if_personal(t, r):
                if t == "map_join" and r.get("fan_out"):  # can't be approved: Gaia tries first (D-160)
                    if m.can_run_jobs() and act.button(
                        "Fix it for me",
                        key=f"{key}_fix_{iid}",
                        type="primary",
                        disabled=desk.going(m, f"fix_join_{iid}"),
                    ):
                        _fix_join(m, iid)
                    _join_fixed(m, iid)
                elif act.button(
                    _count_words(str(r["grouping_sql"])) if r.get("grouping_sql") else "Approve",
                    # of this version: a click doesn't approve what has come in its place
                    key=f"{key}_ok_{iid}_{r['version']}",
                    type="primary",
                    disabled=bool(problem := key_problem(r) if t == "table_key" else None) or busy,
                    help=problem or ("Gaia is approving it now." if busy else None),
                ) and _guard(m.approve, t, iid):
                    _recheck_due(t)
                    _remember(key, f"Approved: {_approved_what(r)}.", [(t, str(iid), int(r["version"]))])
                    st.rerun()
                with act.popover("Reject", key=f"{key}_rej_{iid}"):
                    reason = st.text_input("Why is it wrong?", key=f"{key}_why_{iid}")
                    if need.button("Reject", key=f"{key}_no_{iid}", needs=reason) and _guard(
                        m.reject, t, iid, reason
                    ):
                        _remember_rejected(key, r, f"Rejected: {r.get('title') or iid}.")
                        st.rerun()
                if t == "map_filter" and act.button("See the rows", key=f"{key}_rows_{iid}", type="tertiary"):
                    leaving.again(m.rows_left_out(t, iid))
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
    "quality": {"draft": "draft", "run": "run", "fix": "fix"},
    "mapping": {"propose": "propose", "review": "review", "code": "code"},
    "pipelines": {"draft": "build", "review": "review", "test": "dev", "release": "release"},
    "semantics": {"find": "find", "certify": "choose", "publish": "publish"},
    "governance": {"find": "find", "review": "review", "watch": "watch"},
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
        if kw.get("quiet"):  # a button on another page, not a goal's plan: nothing to say about a goal
            ss.pop(f"_goal_ctx_{screen}", None)
            return {**kw, "_fresh": True}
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
    from gaia.ui import job_status

    what = f"{label} for these {len(tables)} table{'s' if len(tables) != 1 else ''}"
    if (
        job_status.button(m, job, what, key=f"goal_job_{job}", icon=":material/filter_center_focus:")
        and (run := _guard(m.run_for_tables, job, tables)) is not None
    ):
        job_status.started(run, what[0].lower() + what[1:])
    job_status.busy_note(job_status.state(m, job))
    job_status.watch(m, {job: None})


def _wizard(
    module: str,
    steps: list[Any],
    panels: dict[str, Any],
    *,
    right: Any = None,
    open_: frozenset[str] = frozenset(),
    moves: bool = True,
    rest: str | None = None,
) -> None:
    """The steps in one slim bar, each a button, and the open one below it. ``right``: where "Next" goes, the
    end of the page's title. ``open_``: steps that draw their own panels; the others get one (D-176).
    ``moves``: whether there is a Back button too, for a page that has one of its own. ``rest``: the step the page opens
    on when none but the last is still open."""
    _just_started()
    key = f"wizard_{module}"
    first_open = next((i for i, s in enumerate(steps) if not s.done), len(steps) - 1)
    if rest and first_open == len(steps) - 1:
        first_open = [s.key for s in steps].index(rest)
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
            # a phone shows only the open step's words, so it also says where that step is (D-218)
            where = f"Step {i + 1} of {len(steps)}" + (
                f" · Next: {steps[i + 1].title}" if i == idx and i + 1 < len(steps) else ""
            )
            with col.container(key=f"wizgo_{module}_{s.key}"):
                st.markdown(
                    f'<div class="gaia-ws {cls}"{aria}><div class="gaia-wn">{mark}</div><div>'
                    f'<div class="gaia-wk">{html.escape(where)}</div>'
                    f'<div class="gaia-wt" title="{html.escape(s.title)}">{html.escape(s.title)}</div>'
                    f'<div class="gaia-wd" title="{html.escape(s.status)}">{html.escape(s.status)}</div></div></div>',
                    unsafe_allow_html=True,
                )
                if i != idx:
                    st.button(
                        f"Go to step {i + 1}: {s.title}", key=f"{key}_go_{s.key}", on_click=go, args=(i,)
                    )
    step = steps[idx]
    st.session_state["_step_at"] = (module, idx)
    st.session_state["_help_step"] = step.key
    st.session_state["_strips_above"] = set()
    if key not in st.session_state:
        _said_on_the_step_before(module, idx)
    _crumb(step.title)
    if idx > 0 and moves:
        (right or st).button("Back", key=f"{key}_back", on_click=go, args=(idx - 1,), type="tertiary")
    if right is not None and idx < len(steps) - 1:
        right.button(f"Next: {steps[idx + 1].title}", key=f"{key}_fwd", on_click=go, args=(idx + 1,))
    if step.key in open_:
        panels[step.key]()
    else:
        with st.container(border=True, key=f"wizstep_{module}"):
            st.markdown(
                f'<div class="gaia-steptitle">{html.escape(step.title)}</div>', unsafe_allow_html=True
            )
            panels[step.key]()
    # After the page is drawn, as on Home: the look for the next job empties what the page has read (D-204)
    with contextlib.suppress(Exception):  # never breaks a module page
        st.session_state["_due_started"] = _start_due(_model())
    if st.session_state.get("_due_started"):
        st.rerun()  # so the page shows what was started


def _more() -> Any:
    """The one place on a step for everything that isn't its main action (D-175)."""
    return st.expander("More options", icon=":material/more_horiz:")


def _why(text: str) -> None:
    st.markdown(f'<div class="gaia-why">{text}</div>', unsafe_allow_html=True)


def _job_step(m: AppModel, job: str, label: str, note: str = "", *, allowed: bool = False) -> None:
    """A step whose action is a job: where it stands, then the button. ``allowed``: a role other than engineer
    or admin may start this one."""
    from gaia.ui import job_status

    s = job_status.line(m, job)
    job_status.went_wrong(m, s)
    job_status.busy_note(s)
    job_status.watch(m, {job: None})
    if not (allowed or m.can_run_jobs()):
        st.info("An engineer or admin starts this.")
        return
    if job_status.button(m, job, label, key=f"wiz_{job}", type="primary", icon=":material/play_arrow:"):
        _start(m, job, label)
    if note:
        st.caption(note)


# Column meanings (Core) -------------------------------------------------------------------------------
def column_meanings() -> None:
    from gaia.ui import steps
    from gaia.ui.workbench import meanings_review

    m = _model()
    head = _header("Meanings", "Gaia drafts what each table and column means. You correct and approve.")
    goal = _from_goal("Column meanings", "core")

    def scope() -> None:
        if m.is_admin():
            _scope_tab(m, m.settings())
            return
        with st.container(key="panel_scope"):
            _scope_read_only()

    def _scope_read_only() -> None:
        st.markdown('<div class="panel-title">Tables Gaia looks at</div>', unsafe_allow_html=True)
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
        steps.meanings_find(m, goal)

    def review() -> None:
        meanings_review(m, "wiz_core", only=set(goal.get("assets") or []) or None)

    def publish() -> None:
        steps.meanings_publish(m)

    def sync() -> None:
        steps.meanings_sync(m)

    _wizard(
        "core",
        m.steps("core"),
        {"scope": scope, "find": find, "review": review, "publish": publish, "sync": sync},
        right=head,
        open_=frozenset({"scope", "find", "review", "publish", "sync"}),
    )


# Data quality ---------------------------------------------------------------------------------------------
def _quality_sub(m: AppModel) -> str:
    """Says when the checks really run: an admin can change or pause their schedule."""
    from gaia.ui.steps import runs_when

    when = runs_when(m, "gaia-dq-run").replace("on its own schedule", "on a schedule")
    return "Set the rules your data should follow" + (
        f", and Gaia checks them {when}." if when else ", then run the checks when you want."
    )


def quality() -> None:
    from gaia.ui import steps

    m = _model()
    head = _header("Data quality", _quality_sub(m))
    goal = _from_goal("Quality", "quality")

    def draft() -> None:
        steps.quality_draft(m, goal)

    def review() -> None:
        from gaia.ui.workbench import review as review_rules

        review_rules(m, ["dq_rule"], "wiz_dq", only=set(goal.get("assets") or []) or None)
        steps.decided_rules(m)
        with _more():
            _rule_files(m)

    def run() -> None:
        steps.quality_run(m, goal)

    def fix() -> None:
        steps.quality_fix(m)

    _wizard(
        "quality",
        m.steps("quality"),
        {"draft": draft, "review": review, "run": run, "fix": fix},
        right=head,
        open_=frozenset({"draft", "review", "run", "fix"}),
    )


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
            need.button(INCIDENT_ACTION[status], key=key, needs=why)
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

TABLE_RULES = {"unique_combination", "freshness", "row_count_change", "custom_sql"}


def _one_table(m: AppModel, job: str, label: str, key: str, *, force: bool) -> None:
    """Run a job for one table instead of all of them."""
    if not m.can_run_jobs() or not m.assets():
        return
    from gaia.ui import job_status

    with st.expander(label):
        row = st.container(horizontal=True, gap="small", vertical_alignment="bottom")
        asset = row.selectbox("Table", m.assets(), format_func=_short, key=f"{key}_t", width=420)
        go = job_status.button(m, job, "Start", key=f"{key}_go", where=row, type="primary")
        again = st.checkbox("Redo decisions already made for this table", key=f"{key}_f") if force else False
        job_status.busy_note(job_status.state(m, job))
        if go and (run := _guard(m.run_for_table, job, asset, force=again)) is not None:
            job_status.started(run, label[0].lower() + label[1:])


OWN_RULES = {
    "not_null": "Always filled in",
    "unique": "Each value appears once",
    "unique_combination": "Each combination of columns appears once",
    "accepted_values": "One of a list of values",
    "range": "Between two values",
    "pattern": "Written in a certain way (pattern)",
    "max_length": "No longer than so many characters",
    "not_future": "Never in the future",
    "column_comparison": "Two columns compared",
    "referential": "Exists in another table",
    "freshness": "Loaded recently enough",
    "row_count_change": "Row count doesn't jump",
    "custom_sql": "A condition in SQL",
}
CHOICE_WORDS["rule_type"] = OWN_RULES


def _rule_settings(m: AppModel, asset: str, rtype: str, key: str) -> tuple[dict[str, Any], str]:
    """What a rule needs to know, asked in fields (D-229). Returns the settings and what is still missing."""
    cols = m.table_columns(asset)

    def value(x: str) -> Any:
        """A number where one was typed; a date or a word stays as it is."""
        try:
            return int(x) if x.strip().lstrip("-").isdigit() else float(x)
        except ValueError:
            return x.strip() or None

    if rtype == "unique_combination":
        picked = st.multiselect("Columns", cols, key=f"{key}_columns", select_all=False)
        return {"columns": picked}, "" if len(picked) > 1 else "at least two columns"
    if rtype == "accepted_values":
        typed = st.text_area(
            "Allowed values",
            key=f"{key}_values",
            height=90,
            placeholder="One on each line",
            help="One on each line.",
        )
        values = list(dict.fromkeys(x.strip() for x in typed.splitlines() if x.strip()))
        return {"values": values}, "" if values else "the allowed values"
    if rtype == "range":
        a, b = st.columns(2)
        lo = value(a.text_input("Lowest allowed", key=f"{key}_min", placeholder="No limit"))
        hi = value(b.text_input("Highest allowed", key=f"{key}_max", placeholder="No limit"))
        got = {k: v for k, v in (("min", lo), ("max", hi)) if v is not None}
        return got, "" if got else "a lowest or a highest value"
    if rtype == "pattern":
        regex = st.text_input(
            "Pattern (regular expression)", key=f"{key}_regex", placeholder="^[A-Z]{2}[0-9]{4}$"
        )
        return {"regex": regex}, "" if regex.strip() else "the pattern"
    if rtype == "max_length":
        return {"max": int(st.number_input("Most characters", 1, 10_000, 50, key=f"{key}_len"))}, ""
    if rtype == "column_comparison":
        a, b, c = st.columns([2, 1, 2])
        left = a.selectbox("First column", cols, key=f"{key}_left")
        op = b.selectbox(
            "How they compare",
            [">=", ">", "<=", "<", "="],
            key=f"{key}_op",
            format_func=CHOICE_WORDS["op"].__getitem__,
        )
        right = c.selectbox("Second column", cols, index=min(1, len(cols) - 1), key=f"{key}_right")
        return {"left": left, "op": op, "right": right}, "" if left != right else "two different columns"
    if rtype == "referential":
        a, b = st.columns(2)
        ref = a.selectbox(
            "Table that must hold it",
            [x for x in m.assets() if x != asset],
            index=None,
            format_func=_short,
            key=f"{key}_ref",
        )
        there = b.selectbox(
            "Column in that table", m.table_columns(ref) if ref else [], index=None, key=f"{key}_refc_{ref}"
        )
        return {"ref_asset": ref, "ref_column": there}, "" if ref and there else "a table and its column"
    if rtype == "freshness":
        a, b = st.columns(2)
        ts = a.selectbox("Column with the load time", cols, index=None, key=f"{key}_ts")
        hours = int(b.number_input("Hours it may be old", 1, 8760, 24, key=f"{key}_hours"))
        return {"timestamp_column": ts, "max_age_hours": hours}, "" if ts else "the column with the load time"
    if rtype == "row_count_change":
        pct = st.number_input(
            "Most it may change from one run to the next (%)", 1, 1000, 50, key=f"{key}_pct"
        )
        return {"max_change_pct": int(pct)}, ""
    if rtype == "custom_sql":
        cond = st.text_input(
            "Condition every row meets (SQL)", key=f"{key}_sql", placeholder="amount >= discount"
        )
        return {"row_condition": cond}, "" if cond.strip() else "the condition"
    return {}, ""


def _write_rule(m: AppModel) -> None:
    if not m.assets():
        return
    with st.expander("Write a rule yourself"):
        st.caption("Gaia test-runs it on today's data, then it goes to review like any drafted rule.")
        c = st.columns(3)
        asset = c[0].selectbox("Table", m.assets(), format_func=_short, key="wr_t")
        rtype = c[1].selectbox("Kind of rule", list(OWN_RULES), format_func=OWN_RULES.__getitem__, key="wr_k")
        sev = c[2].selectbox(
            "When it fails",
            FIELD_CHOICES["severity"],
            format_func=CHOICE_WORDS["severity"].__getitem__,
            key="wr_s",
        )
        cols = m.table_columns(asset) if rtype not in {*TABLE_RULES, "column_comparison"} else []
        column = st.selectbox("Column", cols, key="wr_c") if cols else ""
        params, missing = _rule_settings(m, asset, rtype, f"wr_{rtype}_{asset}")
        desc = st.text_input("What it checks, in words (optional)", key="wr_d")
        if missing:
            st.caption(f"Still needed: {missing}.")
        if st.button("Test and propose", type="primary", disabled=bool(missing), key="wr_go"):
            st.session_state.pop("wr_made", None)
            out = _guard(m.write_rule, asset, rtype, column or "", params, sev, desc, _said=lambda _: "")
            if out and out["errors"]:
                st.error("; ".join(out["errors"]))
            elif out:
                st.session_state["wr_made"] = (out["rule_id"], bool(out["proposed"]))
        if made := st.session_state.get("wr_made"):
            made_strip(m, "wr", made[0], "Proposed" if made[1] else "This rule is there already")


def made_strip(m: AppModel, key: str, rule_id: str, head: str) -> None:
    """The rule somebody just wrote: what it finds today, and the way to it."""
    try:
        r = m.review.get("dq_rule", rule_id)
    except KeyError:
        return
    bad, seen = int(r.get("dryrun_rows_failed") or 0), int(r.get("dryrun_rows_checked") or 0)
    waits = r["status"] in WAITING
    found = f" Today {bad:,} of {seen:,} rows ({share(bad, seen)}) break it." if seen and waits else ""
    state = "" if waits else f" It is {ITEM_STATUS.get(str(r['status']), str(r['status'])).lower()}."
    with st.container(key=f"okstrip_{key}_rule", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f"**{head}:** {html.escape(rule_words.said(r).rstrip('.'))}.{state}{found}", width="stretch"
        )
        if st.button("Open to decide" if waits else "Open the rule", key=f"{key}_open"):
            _open_item("dq_rule", rule_id)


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
                else f"Rule files can hold values from the table: only {access.WHO_SEES} can download them."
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
            out = _guard(m.import_rules, up.getvalue().decode("utf-8"), _said=lambda _: "")
            if out:
                if out["proposed"] or not out["errors"]:
                    st.success(f"{_many(out['proposed'], 'rule')} proposed for review.")
                if out["errors"]:
                    st.error("Skipped: " + "; ".join(out["errors"]))


# Mapping ----------------------------------------------------------------------------------------------------
def _row_filter_form(m: AppModel, pid: str, key: str = "rf", said: str = "") -> None:
    """``said``: a condition of the purpose that this filter answers. ``key`` must belong to that condition alone."""

    def draft(asset: str, words: str) -> Any:
        row = m.draft_row_filter(pid, asset, words)
        if said:  # here, not when the page next looks: another line may stand in its place by then
            m.settle_condition(pid, said, "filter")
        return row

    def done() -> None:
        _done("Filter added. Check it, then approve it.")

    srcs = json.loads(m.project(pid).get("sources_json") or "[]")
    a = st.selectbox("Source table", srcs, format_func=_short, key=f"{key}_asset")
    dsc = st.text_input(  # the purpose can say which rows to keep, so the question fits both
        "What should this filter do?" if said else "Which rows should be left out?",
        said,
        placeholder="Leave out test customers",
        key=f"{key}_desc",
    )
    if len(srcs) > 1:
        st.caption(
            "The filter leaves rows out of the new table. To keep them and only leave blank what comes from a joined "
            "table, use Change the join."
        )
    if not st.toggle("Write the SQL myself", key=f"{key}_own"):
        st.caption("Gaia writes the condition, measures it, and adds it here to approve.")
        work = f"row_filter_{pid}" + (f"_{key}" if said else "")
        if st.button("Write the filter", type="primary", key=f"{key}_ai", disabled=desk.going(m, work)):
            desk.start(m, work, BUSY["draft_row_filter"], lambda _: draft(a, dsc))
        desk.show(m, work, lambda _: done())
        return
    f = st.text_input(
        "Rows to keep (Spark SQL condition)",
        placeholder="COALESCE(IS_TEST, 'N') <> 'Y'   or   RULE('active-member')",
        key=f"{key}_sql",
    )
    if st.button("Measure and propose", type="primary", key=f"{key}_go", disabled=not f) and _guard(
        m.add_row_filter, pid, a, f, dsc
    ):
        if said:
            m.settle_condition(pid, said, "filter")
        done()


def mapping_workbench() -> None:
    from gaia.ui import address, build, job_status

    m = _model()
    head = _header(
        "Mapping", "Describe the table you need, and Gaia works out how to fill it from the data you have."
    )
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
            ss["np_name"] = _free_name(str(goal.get("name") or ""), [str(p["name"]) for p in every])
            ss["np_goal"] = str(goal.get("goal") or "")
            ss["np_open"] = True
            ss["wizard_mapping"] = 0
    said = address.opened(
        _URLS["Mapping workbench"], lambda: {"project": str(ss.get("map_project") or "")} if projects else {}
    )
    if said and said.get("project") in names_by_id and not goal["_fresh"]:
        ss["map_project"] = said["project"]  # a reload, a bookmark or Back
    pid: str | None = None
    if (made := ss.pop("np_made", None)) in names_by_id:
        ss["map_project"] = made
    if projects:
        names = {p["project_id"]: p["name"] for p in projects}
        if ss.get("map_project") not in names:
            ss["map_project"] = ss["map_last"] if ss.get("map_last") in names else projects[0]["project_id"]
        if ss.get("np_open") and not ss.get("wizard_mapping"):  # the form is not about any of them
            pid = ss["map_project"]
            head.selectbox(
                "Project",
                ["", *names],
                format_func=lambda i: f"Project: {names[i]}" if i else "New project, not saved yet",
                key="map_project_new",
                width=280,
                label_visibility="collapsed",
                on_change=lambda: ss.update(
                    np_open=False, map_last=ss["map_project_new"], map_project=ss["map_project_new"]
                ),
            )
            _crumb("New project")
        else:
            pid = head.selectbox(
                "Project",
                list(names),
                format_func=lambda i: f"Project: {names[i]}",
                key="map_project",
                width=280,
                label_visibility="collapsed",
                on_change=lambda: ss.update(np_open=False),  # picking a project leaves the form for a new one
            )
            _crumb(names[pid])
        if (
            ss.get("wizard_mapping")  # step 1 has its own, beside the form
            and m.can_create_mapping_project()
            and not m.read_only()
            and head.button("New project", key="np_new_top", icon=":material/add:")
        ):
            _clear_project_form(blank=True)
            ss["np_open"], ss["wizard_mapping"] = True, 0
            st.rerun()
        ss["map_last"] = pid
        if ss.get("_undo_of") not in (None, pid):
            _forget_undo()  # its Undo would take back what was decided for another table
        ss["_undo_of"] = pid
    address.update()
    if ss.pop("np_not_deployed", False):
        st.warning(
            "Project saved, but Gaia couldn't start proposing: the Mapping jobs aren't deployed, or the app "
            "isn't allowed to run them. Deploy the Mapping bundle with app_principal set, then press "
            "Propose for this project.",
            icon=":material/warning:",
        )

    def review() -> None:
        from gaia.ui.workbench import mapping_review

        if not pid:
            build.none_yet("review", "No project yet", "Describe the table you need first.")
            return
        mapping_review(m, pid, "wiz_map", others=m.mapping_waiting_elsewhere(pid))

    if pid and any(
        a["status"] == "approved" and not a.get("publish_error")
        for a in m.mapping_workbench(pid)["artifacts"]
    ):  # the bar and the last step say that it is being built, until it is
        job_status.watch(m, {PUBLISH_JOB: None})
    steps = m.steps("mapping", project=pid)
    if (
        pid and ss.get("np_open") and not ss.get("wizard_mapping")
    ):  # the form is for a table that isn't there yet
        steps = [
            dataclasses.replace(x, done=False, status="New table" if i == 0 else "Not started")
            for i, x in enumerate(steps)
        ]
    _wizard(
        "mapping",
        steps,
        {
            "project": lambda: build.mapping_target(m, pid, projects),
            "propose": lambda: build.mapping_propose(m, pid),
            "review": review,
            "code": lambda: build.mapping_code(m, pid),
            "build": lambda: build.mapping_build(m, pid, names_by_id.get(str(pid), "mapping")),
        },
        right=head,
        open_=frozenset({"project", "propose", "review", "code", "build"}),
    )


# KPIs -------------------------------------------------------------------------------------------------------
def kpi_library() -> None:
    from gaia.ui import build

    m = _model()
    head = _header(
        "KPIs", "Pick one official way to calculate each KPI, so every report shows the same number."
    )
    _from_goal("KPI library", "semantics")
    lib = m.kpi_library()
    steps = m.steps("semantics")
    # publishing goes by itself: with nothing to decide, the page is the list of KPIs and the form for a new one
    rest = None if lib["publishing"]["failed"] or lib["publishing"]["blocked"] else "library"
    if (
        m.kpi_tables()
        and not m.read_only()
        and head.button("Add your own KPI", key="kpi_add_own", icon=":material/add:")
    ):
        st.session_state["wizard_semantics"] = [s.key for s in steps].index("library")
        st.session_state["kpi_add_here"] = True
        st.rerun()
    _wizard(
        "semantics",
        steps,
        {
            "find": lambda: build.kpi_find(m, lib),
            "choose": lambda: build.kpi_choose(m, lib),
            "library": lambda: build.kpi_list(m, lib),
            "publish": lambda: build.kpi_publish(m, lib),
        },
        right=head,
        open_=frozenset({"find", "choose", "library", "publish"}),
        rest=rest,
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


def _sees(row: dict[str, Any], c: dict[str, Any]) -> None:
    """Two boxes: who sees what after an access change, the same on its page and in the list."""
    st.markdown(
        '<div class="sees">'
        + "".join(
            f"<div>{html.escape(x['who'])}<b>{html.escape(x['value'])}</b>{html.escape(x['text'])}</div>"
            for x in c["sees"]
        )
        + "</div>"
        + ('<div class="gaia-meta">Example values, not your data.</div>' if row["kind"] == "mask" else ""),
        unsafe_allow_html=True,
    )


def _still_checking(m: Any) -> None:
    from gaia.ui import job_status

    st.info("Gaia is checking this against the table. It can be approved in a few minutes.")
    job_status.watch(m, {"gaia-gov-apply": None})  # the page says so by itself when it is done


def _control_page(m: Any, item_id: str, row: dict[str, Any], d: dict[str, Any]) -> None:
    """One access change (D-171): what changes for people, the exact statements, then the decision."""
    c = d["control"]
    if row["status"] in WAITING:
        _sees(row, c)
    st.markdown(f"**What changes:** {c['summary']}")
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
            _still_checking(m)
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
        _control_history(d)


def _control_history(d: dict[str, Any]) -> None:
    """The versions of an access change. Each says whether it was the change or taking it off again."""

    def became(r: dict[str, Any]) -> str:
        status = str(r.get("status") or "")
        if status == "published":
            return "Taken off" if r.get("operation") == "remove" else "Put in place"
        return ITEM_STATUS.get(status, status)

    _table(
        _df(
            [
                {
                    "Change": str(r.get("title") or ""),
                    "Status": became(r),
                    "Asked for by": _who_words(r.get("proposed_by")),
                    "Asked": _near(r.get("proposed_at")),
                    "Decided by": _who_words(r.get("reviewer")),
                    "Decided": _near(r.get("reviewed_at")),
                    "Note": evidence_words.note(r.get("review_note")),
                }
                for r in d["history"]
            ]
        ),
        hide_index=True,
    )


def _decide_control(m: Any, item_id: str, row: dict[str, Any], c: dict[str, Any]) -> None:
    mine = c["proposer"] == m.actor.name
    if not c["can_approve"]:
        who = (
            ", ".join(c["approvers"]) or "nobody else yet (an admin adds them in Settings → Users and roles)"
        )
        st.info(
            f"You proposed this, so someone else has to approve it. Who can: {who}."
            if mine
            else f"Someone who approves access decides this: {who}."
        )
        if mine:
            why = _typed_in(st.text_input, "Why withdraw it", key=f"gv_back_{item_id}")
            if need.button("Withdraw", needs=why) and _guard(m.reject, "gov_control", item_id, why):
                _run().clear()
                st.rerun()
        return
    note = _typed_in(st.text_input, "Note (optional)", key=f"gv_note_{item_id}")
    a, _ = button_row(f"decide_{item_id}", right=True)
    if (
        a.button(
            "Approve and apply", type="primary", disabled=c["unchecked"] or bool(c["needs"]), help=c["needs"]
        )
        and _guard(m.approve, "gov_control", item_id, note=note or None) is not None
    ):
        _run().clear()
        _done(f"Approved: {row.get('title')}. This page shows when it is in place.")
    with a.popover("Reject"):
        reason = _typed_in(st.text_input, "Why is it wrong?", key=f"gv_why_{item_id}")
        if need.button("Reject it", needs=reason) and _guard(m.reject, "gov_control", item_id, reason):
            _run().clear()
            _done(m.where_rejected(item_id, str(row.get("title") or "")))
    st.caption(
        c["needs"]
        if c["needs"]
        else "Gaia reads the table again first. If it changed since, this comes back to you instead."
    )


def _decided_control(m: Any, item_id: str, row: dict[str, Any], c: dict[str, Any]) -> None:
    status = str(row["status"])
    label = {"approved": "Approved, being applied", "published": "In place"}.get(
        status, ITEM_STATUS.get(status, status)
    )
    if status == "published" and row["operation"] == "remove":
        label = "Taken off"
    by = f" · approved by {row['reviewer']}, {_near(row.get('reviewed_at'))}" if row.get("reviewer") else ""
    if status == "rejected" and row.get("reviewer"):
        by = f" by {row['reviewer']}, {_near(row.get('reviewed_at'))}"
    st.markdown(f"**{label}**{by}")
    if row.get("review_note"):
        note = str(row["review_note"])
        st.caption(note[:1].upper() + note[1:])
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
    off = status == "published" and row["operation"] == "remove"
    if not m.can_propose_access() or not (removable or off or status in ("rejected", "drifted")):
        return
    verb = "Propose removing it" if removable else "Propose putting it back" if off else "Propose it again"
    what = {"mask": "mask", "row_filter": "filter", "policy_tag": "tag"}.get(str(row["kind"]), "access")
    st.caption(
        f"The {what} is in place now. It stays until somebody approves taking it off, under Governance, Review "
        "changes."
        if removable
        else "Gaia checks the table again, and the change waits under Governance, Review changes."
    )
    why = st.text_input("Why", key=f"gv_why_{item_id}")
    fn = m.propose_control_removal if removable else m.propose_control_again
    if need.button(verb, needs=why) and _guard(fn, item_id, why) is not None:
        _run().clear()
        st.rerun()


def _groups(text: str) -> list[str]:
    return [x.strip() for x in text.replace("\n", ",").split(",") if x.strip()]


def _propose_control(m: Any, gov: dict[str, Any]) -> None:
    """A person's own proposal: pick the table and what should change."""
    from gaia.domain.governance import filterable
    from gaia.domain.sensitivity import name_category

    if not m.can_propose_access():
        return
    cfg = gov["cfg"]
    with st.expander("Propose a change yourself", icon=":material/add:"):
        st.caption(
            "Hide a column, limit rows, or change who can read or owns a table. It waits in the list above until someone "
            "approves it."
        )
        c = st.columns(2)
        kinds = [k for k in CONTROL_KIND if k != "policy_tag" or cfg.policy_tag_key]
        kind = c[0].selectbox("What", kinds, format_func=lambda k: CONTROL_KIND[k], key="gv_kind")
        asset = c[1].selectbox("Table", m.assets(), format_func=_short, key="gv_asset")
        if not asset:
            st.caption("Gaia hasn't found any tables yet.")
            return
        types = m.column_types(asset)
        values: dict[str, Any] = {}
        known = m.access_groups()
        masked = m.masked_by_gaia(asset) if kind in ("mask", "row_filter") else {}

        def said(n: str) -> str:
            return f"{n} (already masked)" if n.lower() in masked else n

        c = st.columns(2)
        if kind == "mask":
            open_first = sorted(types, key=lambda n: (n.lower() in masked, name_category(n) is None))
            # none picked beforehand: Send would mask whatever happens to be first
            col = c[0].selectbox(
                "Column",
                open_first,
                index=None,
                format_func=said,
                key="gv_col",
                placeholder="Choose a column",
            )
            values = {
                "column": col,
                "strategy": c[1].selectbox(
                    "What others see",
                    m.mask_ways(asset, str(col or "")),
                    format_func=lambda x: STRATEGY_LABEL[x],
                    key="gv_strategy",
                ),
            }
            who = st.multiselect(
                "Who sees real values",
                list(dict.fromkeys([*known, *(x for x in gov["sees_values"] if "@" in x)])),
                key="gv_clear",
                accept_new_options=True,
                placeholder="The same as in step 1",
                help="Databricks account groups, or people by email. Empty uses the ones chosen in step 1.",
            )
            st.caption(
                ("" if who else "Left empty, the choice of step 1 counts. ")
                + m.who_really_sees(who or gov["sees_values"])
                + " Everyone else sees the masked value."
            )
            if who:
                values["groups"] = who
        elif kind == "row_filter":
            # a code first: Databricks refuses a masked column, and Gaia refuses personal data
            codes = sorted(
                (n for n, t in types.items() if filterable(t)),
                key=lambda n: (n.lower() in masked, name_category(n) is not None),
            )
            values["column"] = c[0].selectbox(
                "Limit rows by",
                codes,
                format_func=said,
                key="gv_fcol",
                help="A code, like a region or site. Not personal data.",
            )
            values["full_access"] = c[1].multiselect(
                "Groups that see every row",
                known,
                key="gv_full",
                accept_new_options=True,
                placeholder="Choose groups",
            )
            st.caption(
                "Which values each other group may see. Groups not listed see no rows."
                + (f" Groups Gaia knows: {', '.join(known[:12])}." if known else "")
            )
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
                "group": st.selectbox(
                    "Group",
                    list(dict.fromkeys([*known, "account users"])),
                    index=None,
                    key="gv_group",
                    accept_new_options=True,
                    placeholder="Choose a group",
                    help="A group, never one person.",
                )
                or "",
            }
        elif kind == "owner":
            values["group"] = (
                c[0].selectbox(
                    "New owner (a group)",
                    known,
                    index=None,
                    key="gv_owner",
                    accept_new_options=True,
                    placeholder="Choose a group",
                )
                or ""
            )
        else:
            values["column"] = c[0].selectbox("Column", list(types), key="gv_tcol")
            if cfg.policy_tag_value:
                c[1].text_input("Tag", f"{cfg.policy_tag_key} = {cfg.policy_tag_value}", disabled=True)
            else:
                values["value"] = c[1].text_input(f"Value of {cfg.policy_tag_key}", key="gv_tval")
        why = st.text_input("Why", key="gv_reason", help="The approver reads this.")
        if need.button(
            "Send for approval",
            type="primary",
            key="gv_send",
            needs=why and (kind != "mask" or values["column"]),
        ):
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
                "Since": _near(r.get("published_at")),
            }
            for r in rows
        ]
    )


def governance_screen() -> None:
    from gaia.ui import control

    m = _model()
    head = _header(
        "Governance",
        "Control who can see sensitive data. Gaia suggests changes, and nothing changes until someone approves them. "
        "A mask hides a column's real values: people you don't choose see something else instead, such as [hidden]. The "
        "data in the table stays as it is.",
    )
    _from_goal("Governance", "governance")
    gov = m.governance()

    def review() -> None:
        from gaia.ui.workbench import access_review

        access_review(m, "wiz_gov")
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

    _wizard(
        "governance",
        m.steps("governance"),
        {
            "who": lambda: control.governance_who(m, gov),
            "find": lambda: control.governance_find(m, gov),
            "review": review,
            "watch": lambda: control.governance_keep(m, gov),
        },
        right=head,
        open_=frozenset({"who", "find", "review", "watch"}),
    )
    if st.session_state.get("_step_at") != (
        "governance",
        2,
    ):  # said once, not again when they come back to it
        st.session_state.pop("wiz_gov_said", None)


NO_UNITS = (
    "You can set the unit after an admin starts the update that waits in Settings, under Updates. Until then Gaia works "
    "it out from the formula."
)


def _kpi_form(m: AppModel, k: dict[str, Any], key: str, button: str) -> None:
    """Change a KPI's calculation, breakdown or definition. Saved as a new version, then published again."""
    kid = str(k["kpi_id"])
    cols = m.kpi_columns(str(k["source_asset"]))
    dims: list[str] = list(k["dims"]) if k.get("dims") is not None else m.kpi_dims(k)
    with st.form(f"{key}_{kid}", border=False):
        sql = st.text_input(
            "Calculation", str(k["expression_sql"]), help="An aggregate over the table, like SUM(AMT)."
        )
        unit = None
        if m.keeps_units():
            unit = st.text_input(
                "Unit",
                m.kpi_unit(k),
                placeholder="minutes, USD, %, orders",
                help="What the number is counted in.",
            )
        else:
            st.caption(NO_UNITS)
        picked = st.multiselect(
            "Break it down by",
            list(cols),
            [d for d in dims if d in cols],
            format_func=lambda c: cols.get(c, c),
            help="Only columns of the table. Gaia leaves out anything Databricks can't build.",
            select_all=False,
        )
        definition = st.text_area("Business definition", str(k.get("business_definition") or ""), height=80)
        note = st.text_input("Note (optional)", key=f"{key}_note_{kid}", placeholder="Why this change")
        saved = st.form_submit_button(button, type="primary")
    asks, numbers = f"{key}_words_{kid}", None
    if saved:
        st.session_state.pop(asks, None)
        if sql.strip() != str(k["expression_sql"]).strip():  # another number: shown before anything is saved
            saved = False
            if (numbers := _guard(m.kpi_change, kid, sql, unit, _said=lambda _: "")) is not None:
                same = definition.strip() == str(k.get("business_definition") or "").strip()
                said = m.kpi_words(str(k["source_asset"]), sql) if same else ""
                st.session_state[asks] = (sql, picked, definition, note, unit, same, said, numbers)
    if held := st.session_state.get(asks):
        sql, picked, definition, note, unit, same, said, numbers = held
        _now_and_then(*numbers)
        if same:  # the formula was changed and what it means wasn't
            st.warning(
                "You changed the formula, and the definition still describes the one before."
                + (f" Gaia suggests: “{said}”" if said else " Change it above, or save it as it is."),
                icon=":material/edit_note:",
            )
        bar = button_row(f"{asks}_bar")
        if (
            st.session_state.get(f"{asks}_seen") is not held
        ):  # each Save makes a new one. It comes below what the box shows of itself
            st.session_state[f"{asks}_seen"] = held
            bring_into_view(f"{ROW_PREFIX}{asks}_bar")
        new = bool(said) and bar.button("Save with these words", type="primary", key=f"{asks}_new")
        old = "Save with the old words" if same else "Save this formula"
        saved = new or bar.button(old, type="secondary" if said else "primary", key=f"{asks}_old")
        definition = said if new else definition
    if saved and (row := _guard(m.fix_kpi, kid, sql, picked, definition, note, unit)) is not None:
        st.session_state.pop(asks, None)
        if unit and row.get("unit") is not None and unit == m.kpi_unit(k) != str(row["unit"]):
            now = f"is now “{row['unit']}”" if row["unit"] else "is now empty"
            st.toast(f"The unit {now}, because the formula changed. You can set another one.")
        _formula_waits(row)
        _publish_kpi(m, row)
        _run().clear()
        if _waits(row):
            _shut()
            st.rerun()
        _remember_kpi(row, numbers)
        _done(f"{k['name']} is saved as version {row['version']}. Gaia publishes it now.")


def _kpi_repair(m: AppModel, k: dict[str, Any]) -> None:
    """What Gaia found for a KPI that failed to publish: a fix to approve, or what it needs to know."""
    kid, fix = str(k["kpi_id"]), k.get("fix") or {}
    if fix.get("expression_sql"):
        st.markdown("**Gaia's fix**")
        st.markdown(html.escape(str(fix.get("rationale") or "")))
        st.code(str(fix["expression_sql"]), language="sql", wrap_lines=True)
        cols = m.kpi_columns(str(k["source_asset"]))
        dims = ", ".join(cols.get(d, d) for d in fix.get("dimensions") or [])
        st.caption(f"Broken down by {dims}." if dims else "No breakdown columns.")
        if fix.get("built") is False:
            st.caption(
                "Gaia tried it on the table, and it runs. The app may not make views here, so it couldn't try it in the "
                "metric view. When you approve it, the publishing job does that first, and it replaces nothing "
                "if it fails."
            )
            if not fix.get("same_number"):
                st.warning(
                    "The formula that failed gives no number to compare with. Check that this one means the same.",
                    icon=":material/warning:",
                )
        elif fix.get("same_number"):
            st.caption("Tested: it publishes and gives the same number as the official calculation.")
        else:
            st.warning(
                "It publishes, but the official calculation no longer runs, so Gaia couldn't compare the "
                "numbers. Check that it means the same.",
                icon=":material/warning:",
            )
        if (
            st.button("Approve and publish again", type="primary", key=f"kfix_{kid}")
            and _guard(m.accept_kpi_fix, kid) is not None
        ):
            if m.g.cfg.publish.mode != "auto_on_approve" and m.can_run_jobs():
                m.start_job(PUBLISH_JOB, again=True)
            _run().clear()
            st.rerun()
        return
    if fix.get("question"):
        tried = max(len(fix.get("tried") or []) - 1, 0)
        st.info(
            (f"Gaia tried {tried} fix{'es' if tried != 1 else ''}. " if tried else "") + str(fix["question"]),
            icon=":material/help:",
        )
    work = f"fix_kpi_{kid}"
    if k.get("repairable") and st.button(
        "Try again" if fix else "Fix it for me",
        type="secondary" if fix else "primary",
        key=f"kfind_{kid}",
        disabled=desk.going(m, work),
    ):
        desk.start(m, work, "Gaia is testing fixes on your data…", lambda _: m.find_kpi_fix(kid))
    desk.show(m, work, lambda _: _done("Gaia is done looking for a fix."))


def _failed_kpi(m: AppModel, k: dict[str, Any], view: str) -> None:
    """A KPI that didn't publish: why, and what to do about it (fix and publish again, or remove it)."""
    kid = str(k["kpi_id"])
    with st.container(border=True):
        st.markdown(
            f"<div class='gaia-card-title'>{html.escape(str(k['name']))}</div>"
            f"<div class='gaia-card-sub'>{html.escape(str(view or _short(k['source_asset'])))}</div>",
            unsafe_allow_html=True,
        )
        st.error(k["reason"], icon=":material/error:")
        with st.expander("Technical details"):
            st.code(_err(str(k["publish_error"]))[:4000], language=None)
        _kpi_repair(m, k)
        fix, remove = st.tabs(["Change it yourself", "Remove from the library"])
        with fix:
            st.caption(
                "Saving approves it and publishes it again."
                if m.alone()
                else "A calculation you change is approved by someone else before it publishes."
            )
            _kpi_form(m, k, "fix", "Save")
        with remove:
            st.caption(
                "It leaves the KPI library and stops blocking anything. The versions Gaia found stay on record."
            )
            reason = st.text_input("Why", key=f"wd_{kid}")
            if (
                need.button("Remove KPI", key=f"wdb_{kid}", needs=reason)
                and _guard(m.withdraw_kpi, kid, reason) is not None
            ):
                _run().clear()
                st.rerun()


def _lines(text: str) -> list[str]:
    return [x.strip() for x in text.splitlines() if x.strip()]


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


OTHER_NAME = "\0other"
OTHER_SAYS = "Another name, not in this list…"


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
    aside: str = "",
) -> str:
    """A dropdown of names read from the workspace. A name it doesn't list is typed in a box of its own: a
    dropdown that takes new names puts "Add: adm" above the match, and Return picks that. It falls back to a text
    box when nothing can be listed. ``blank`` labels an empty choice. ``aside``: words for a box to tick above the
    dropdown, whose open list would cover one below it, instead of a choice in it, which is gone as soon as someone
    types."""
    where = where or st
    try:
        opts = _option_list(kind, arg)
    except Exception:
        opts = []
    if not opts:
        return str(where.text_input(label, current, key=key, help=help)).strip()
    first = [""] if blank is not None else []
    if aside and where.checkbox(aside, key=f"{key}_aside"):
        return str(
            where.text_input(label, key=f"{key}_typed", placeholder="The exact name or email address")
        ).strip()
    other = [] if aside else [OTHER_NAME]
    choices = list(dict.fromkeys([*first, *([current] if current else []), *other, *opts]))
    start = current if current in choices else choices[0] if first else opts[0]
    picked = where.selectbox(
        label,
        choices,
        index=choices.index(start),
        key=key,
        help=help,
        format_func=lambda x: OTHER_SAYS if x == OTHER_NAME else x or (blank or ""),
    )
    if picked == OTHER_NAME:
        picked = where.text_input(f"{label}: the name", key=f"{key}_typed", placeholder="The exact name")
    return str(picked or "").strip()


def _unknown_names(m: AppModel, names: list[str]) -> None:
    """Say so when Databricks has nobody by these names: usually a typing mistake."""
    if odd := m.not_in_databricks(names):
        st.warning(
            f"Databricks has no person or group called {' or '.join(odd)} in this workspace. Check the spelling: "
            "a wrong name gives nobody anything."
        )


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
    if pending:  # set, not only forgotten: the browser would keep showing the old picks
        st.session_state[f"{key}_scope"], st.session_state[f"{key}_key"] = scope0, key0
    _set_secret_popover(label, key, where)
    just_set = st.session_state.get(f"{key}_saved")
    if just_set and just_set == saved:  # the card was saved with it
        st.session_state.pop(f"{key}_saved", None)
    elif just_set:
        where.caption("Saved in the secret scope. Press Save changes to use it.")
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


_SCOPE_KEYS = (
    "scope_sel",
    "scope_under",
    "scope_built",
    "scope_adv",
    "scope_exc",
    "scope_text",
    "scope_tree",
    "scope_inc",
)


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
    under: dict[str, set[str]] = st.session_state.setdefault("scope_under", {})
    if st.session_state.get(key):
        prefix = pattern[:-1]  # "cat." or "cat.schema.": a whole catalog or schema replaces its own picks
        under[pattern] = {p for p in sel if p.startswith(prefix)}
        sel -= under[pattern]
        sel.add(pattern)
    else:
        sel.discard(pattern)
        sel |= under.pop(pattern, set())  # ticked by mistake: what was picked inside it comes back


def _sc_tables(cat: str, sch: str, key: str) -> None:
    sel: set[str] = st.session_state["scope_sel"]
    sel -= {p for p in sel if p.startswith(f"{cat}.{sch}.")}
    sel |= {f"{cat}.{sch}.{t}" for t in st.session_state.get(key) or []}


def _sc_one(cat: str, sch: str, t: str, key: str) -> None:
    sel: set[str] = st.session_state["scope_sel"]
    one = f"{cat}.{sch}.{t}"
    if st.session_state.get(key):
        sel.add(one)
    else:
        sel.discard(one)


def _sc_built(aid: str, key: str) -> None:
    """A table Gaia built is in without a pattern, so taking it out means naming it under Left out."""
    ss = st.session_state
    out = [p for p in _lines(ss.get("scope_exc") or "") if p.lower() != aid]
    ss["scope_exc"] = "\n".join(out if ss.get(key) else [*out, aid])


def _sc_pattern() -> None:
    """Add the typed pattern to the ones already included."""
    ss = st.session_state
    new = str(ss.get("scope_pat") or "").strip()
    if new:
        have = _lines(ss.get("scope_adv") or "")
        full = ".".join([*new.split("."), "*", "*"][:3]) if new.count(".") < 2 else new
        ss["scope_adv"] = "\n".join(dict.fromkeys([*have, full]))
        ss["scope_pat"] = ""


TICK_TABLES = 40  # a schema with more tables gets a searchable list instead of one tick box each


def _scope_picker(m: Any, cfg: Any, side: Any) -> tuple[list[str], list[str]]:
    """Which tables Gaia reads: schemas and tables to tick, and typed patterns in ``side`` (None: a fold below)."""
    from gaia.ui.browse import panel_head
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
    adv, exc = _lines(ss["scope_adv"]), _lines(ss["scope_exc"])
    inc = list(dict.fromkeys([*sorted(sel), *adv]))
    total = sum(len(ts) for schemas in tree.values() for ts in schemas.values())
    known = {str(r["asset_id"]).lower(): r for r in m.g.store.select("gaia_assets")}
    names = {k.lower(): v for k, v in m.table_names().items()}
    if "scope_built" not in ss:
        ss["scope_built"] = m.built_tables()
    built: list[str] = ss["scope_built"]
    taken = [*inc, *built]  # what Gaia built comes in by itself

    with st.container(key="panel_rows_scope"):
        tools = panel_head("scope", f"{tables_in(tree, taken, exc)} of {total} tables chosen")
        q = str(
            tools.text_input(
                "Find a table",
                key="scope_q",
                placeholder="Find a table",
                icon=":material/search:",
                label_visibility="collapsed",
                width=210,
            )
            or ""
        )
        q = q.strip().lower()
        if tools.button(
            "", key="scope_refresh", icon=":material/refresh:", help="Read the list of tables again"
        ):
            ss.pop("scope_tree", None)
            ss.pop("scope_built", None)
            st.rerun()
        if not tree:
            with st.container(key="prow_scope_none"):
                st.markdown(
                    "Gaia can't list any tables yet. Give Gaia's app USE CATALOG, USE SCHEMA and SELECT on a "
                    "catalog, then refresh this list. Or add tables by pattern."
                )
        if left_out := ss["scope_tree"].get("left_out"):
            with st.container(key="prow_scope_own"):
                st.markdown(
                    f'<div class="gaia-meta">{html.escape(" and ".join(left_out))} '
                    f"{'is' if len(left_out) == 1 else 'are'} left out: Databricks makes "
                    f"{'it' if len(left_out) == 1 else 'them'}, and they don't hold your data. To read one anyway, add it "
                    "by pattern.</div>",
                    unsafe_allow_html=True,
                )
        found = False
        for cat, schemas in tree.items():
            shown = {
                sch: ts
                for sch, ts in schemas.items()
                if not q
                or q in cat
                or q in sch
                or any(q in f"{t} {names.get(f'{cat}.{sch}.{t}', '')}".lower() for t in ts)
            }
            if not shown:
                continue
            found = True
            whole = f"{cat}.*" in sel
            with st.container(key=f"prow_cat_{cat}"):
                key = f"sc_cat_{cat}"
                ss[key] = whole
                st.checkbox(
                    f"Everything in the catalog **{cat}**, and schemas added later",
                    key=key,
                    on_change=_sc_toggle,
                    args=(f"{cat}.*", key),
                )
            if whole:
                continue
            for i, (sch, ts) in enumerate(shown.items()):
                n = tables_in({cat: {sch: ts}}, taken, exc)
                with st.container(key=f"pflat_{cat}_{sch}"):
                    opened = bool(q) or (i == 0 and len(tree) == 1)
                    with st.expander(f"**{sch}** :small[{n} of {len(ts)} tables]", expanded=opened):
                        _scope_schema(cat, sch, ts, q, known, names, set(built), exc)
        if tree and not found:
            with st.container(key="prow_scope_nomatch"):
                st.markdown("No table matches.")

    with side.container(key="panel_side2") if side is not None else st.expander("Add tables by pattern"):
        if side is not None:
            st.markdown('<div class="panel-title">Add by pattern</div>', unsafe_allow_html=True)
        st.text_input(
            "Pattern",
            key="scope_pat",
            placeholder="sales_*.orders",
            help="Use * for any name, like sales.*.* or crm.customers.*. Matching tables join as they appear.",
        )
        st.button("Add pattern", key="scope_pat_add", on_click=_sc_pattern, width="stretch")
        with (
            st.expander("Patterns in use", expanded=bool(adv or exc)) if side is not None else st.container()
        ):
            st.text_area("Included, one per line", height=90, key="scope_adv")
            st.text_area("Left out, one per line", height=90, key="scope_exc")
    ss["scope_text"] = (ss["scope_adv"], ss["scope_exc"])
    ss["scope_inc"] = "\n".join(inc)
    return inc, exc


def _scope_schema(
    cat: str,
    sch: str,
    ts: list[str],
    q: str,
    known: dict[str, Any],
    names: dict[str, str],
    built: set[str],
    exc: list[str],
) -> None:
    from gaia.domain.assets import Scope

    ss = st.session_state
    sel: set[str] = ss["scope_sel"]

    def row(
        label: str, note: str, key: str, on: bool, fn: Any, args: tuple[Any, ...], locked: bool = False
    ) -> None:
        ss[key] = on
        with st.container(
            key=f"tick_{key}", horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"
        ):
            st.checkbox(label, key=key, on_change=fn, args=args, disabled=locked)
            st.markdown(
                f'<div class="gaia-meta">{html.escape(note)}</div>', unsafe_allow_html=True, width="content"
            )

    k = f"sc_sch_{cat}.{sch}"
    every = f"{cat}.{sch}.*" in sel
    row(f"Everything in {sch}", "New tables join on their own", k, every, _sc_toggle, (f"{cat}.{sch}.*", k))
    made = [t for t in ts if f"{cat}.{sch}.{t}" in built]
    if len(ts) > TICK_TABLES and every:
        ts = made
    elif len(ts) > TICK_TABLES:
        kt = f"sc_tbl_{cat}.{sch}"
        ss[kt] = [t for t in ts if f"{cat}.{sch}.{t}" in sel]
        st.multiselect(
            f"Tables in {sch}",
            [t for t in ts if t not in made or t in ss[kt]],
            key=kt,
            on_change=_sc_tables,
            args=(cat, sch, kt),
            placeholder="Or pick single tables",
            label_visibility="collapsed",
        )
        ts = made
    for t in ts:
        aid = f"{cat}.{sch}.{t}"
        name = names.get(aid, "")
        if q and not (q in cat or q in sch or q in f"{t} {name}".lower()):
            continue
        n = (known.get(aid) or {}).get("row_count_est")
        out = Scope(include=[aid], exclude=exc).matches(aid) is False
        mine = "Gaia built it" if aid in built else ""
        note = ", ".join(
            x for x in (name, f"about {int(n):,} rows" if n not in (None, "") else "", mine) if x
        )
        key = f"sc_one_{aid}"
        if aid in built:
            named = aid in {p.lower() for p in exc}
            row(f"`{t}`", note, key, not out, _sc_built, (aid, key), out and not named)
        elif out:
            row(f"`{t}`", "Under Left out", key, False, _sc_one, (cat, sch, t, key), True)
        else:
            row(f"`{t}`", note, key, every or aid in sel, _sc_one, (cat, sch, t, key), every)


def grant_reach(m: Any, patterns: list[str] | None = None, exclude: list[str] | None = None) -> None:
    """Beside a grant script: what it can't open or close by itself."""
    r = m.grant_reach(patterns, exclude)
    if r["also_open"]:
        more = len(r["also_open"]) - 20
        st.warning(
            "**This script also opens tables you left out.** Gaia makes tables in the same schemas, and Databricks can "
            "only grant that for a whole schema. To keep them closed, move them, or let Gaia write somewhere else.\n\n"
            + "\n".join(f"- {_plain(x)}" for x in r["also_open"][:20])
            + (f"\n- and {more} more, listed at the end of the script" if more > 0 else "")
        )
    if r["temporary"]:
        st.caption(
            f"Temporary tables (names like {_names(r['temporary'])}) in the schemas Gaia writes to are open to it too. "
            "Gaia doesn't read them."
        )
    if r["partly"]:
        whole = r["chosen_whole"]
        part = [x for x in r["partly"] if x not in whole]
        said = [f"You chose only part of {_names(part)}."] if part else []
        if whole:
            said.append(
                f"In {_names(whole)}, Gaia leaves out tables with names like {_names(r['leaves_out'])}."
            )
        st.info(
            f"{' '.join(said)} So Gaia gets access table by table. The script has a query that writes the lines for "
            "those tables. Run the query, then run the lines it returns. Do it again when new tables arrive."
        )


def _names(xs: list[str]) -> str:
    return ", ".join(map(_plain, xs))


def _plain(name: str) -> str:
    return re.sub(r"([\\`*_\[\]~])", r"\\\1", name)


# said wherever the script for reading tables is shown: MODIFY looks like more than Gaia does with it
MODIFY_WHY = (
    "The script asks for MODIFY, because Databricks lets nobody write a description without it. MODIFY would also "
    "allow changing rows. Gaia changes rows only in a table you ask it to fill, after someone approves the code."
)


def _scope_waiting(m: Any, waiting: list[str]) -> None:
    if not waiting:
        return
    with st.container(key="notestrip_grants", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f"**Gaia can't read {', '.join(waiting)} yet.** You chose tables there. Someone who manages it in Databricks "
            "runs the script below. Then press Try again.",
            width="stretch",
        )
        if st.button("Try again", key="scope_try"):
            still = _guard(m.check_scope_grants)
            if still and set(still) <= set(
                m.closed_schemas()
            ):  # found already: only the app's access is missing
                st.toast("Gaia still can't read them. Has the script been run?", icon=":material/lock:")
                return
            if still:  # only reading them shows whether the script has been run
                _start(m, "gaia-core-discover", "Find and describe tables")
                return
            if still is not None:
                st.toast("Gaia can read them now.")
            _reload()
    if st.session_state.pop("_scope_script", False):
        bring_into_view("notestrip_grants")
    if m.is_admin():
        with st.expander("The script that gives Gaia access", icon=":material/key:"):
            st.caption(
                f"It lets Gaia read these tables and write their descriptions. {MODIFY_WHY} Gaia doesn't run the script "
                "itself."
            )
            try:
                grant_reach(m, [f"{w}.*" for w in waiting])
                st.code(m.grant_script([f"{w}.*" for w in waiting]), language="sql", wrap_lines=True)
            except (PermissionError, ValueError) as x:
                st.error(_err(x))


def _scope_tab(m: Any, s: dict[str, Any]) -> None:
    """The picker beside its Save, as a step of Meanings. Settings draws the same picker on its own page."""
    from gaia.ui import journey

    cfg = s["cfg"]
    _scope_waiting(m, s["waiting_grants"])
    left, right = st.columns([2.1, 1], gap="medium")
    save = right.container()
    with left:
        inc, exc = _scope_picker(m, cfg, right)
        journey.not_here(m)
    with save.container(key="panel_side"):
        st.markdown(
            '<div class="panel-title">When you save</div><div class="panel-text">Gaia reads these tables and drafts '
            "a meaning for every column. It never changes your data.</div>",
            unsafe_allow_html=True,
        )
        p, note = _scope_preview(m, inc, exc) if _scope_changed(cfg, inc, exc) else (None, "")
        if (
            st.button("Save tables", type="primary", key="scope_save", disabled=p is None, width="stretch")
            and p is not None
        ):
            _commit_scope(m, inc, exc, p, note)


def _not_there(
    m: Any, inc: list[str], gone: dict[str, str] | None = None, exc: list[str] | None = None
) -> None:
    """Say which chosen schemas Databricks doesn't show, with the name that was probably meant and a button to take
    it. Databricks can also answer "not found" for one Gaia may not see, so the grant script is there too."""
    from gaia.ui.model import _where

    if gone is None:  # what is saved: only names without tables have to be looked up
        known = {".".join(str(r["asset_id"]).lower().split(".")[:2]) for r in m.g.store.select("gaia_assets")}
        known |= {k.split(".")[0] for k in known}
        gone = m.not_there(w for w in map(_where, inc) if w and w.lower() not in known)
    for x, near in gone.items():
        what = "schema" if "." in x else "catalog"
        st.warning(
            f"**Databricks shows Gaia no {what} called {_plain(x)}**, so Gaia finds no tables there. Either the name "
            f"is wrong, or Gaia has no access to it. "
            + (f"Did you mean {_plain(near)}?" if near else "Check the spelling first.")
        )
        if near:
            st.button(f"Use {near} instead", key=f"scope_use_{x}", on_click=_sc_instead, args=(x, near))
    if pats := [p for p in inc if _where(p) in gone]:
        with st.expander("The name is right: get the grants for it"):
            st.markdown("A catalog admin runs these grants. Gaia runs nothing itself.")
            grant_reach(m, pats, exc)
            st.code(m.grant_script(pats, exclude=exc), language="sql")
            _download(
                st,
                "Download grants",
                lambda: m.download_grant_script(pats, exclude=exc),
                "gaia_scope_grants.sql",
                "text/plain",
                key="scope_unseen_dl",
            )


def _sc_instead(wrong: str, right: str) -> None:
    from gaia.ui.model import _where

    ss = st.session_state
    lines = [right + p[len(wrong) :] if _where(p) == wrong else p for p in _lines(ss.get("scope_adv") or "")]
    ss["scope_adv"] = "\n".join(dict.fromkeys(lines))


def _scope_changed(cfg: Any, inc: list[str], exc: list[str]) -> bool:
    from gaia.ui.model import plain_scope

    return plain_scope(inc) != plain_scope(cfg.scope.include) or set(exc) != set(cfg.scope.exclude)


def _scope_preview(m: Any, inc: list[str], exc: list[str]) -> tuple[dict[str, Any] | None, str]:
    """What saving would do, and a note for it. None when a pattern isn't valid."""
    try:
        p = m.scope_preview(inc, exc)
    except Exception as e:
        st.error(f"Those patterns aren't valid: {e}")
        return None, ""
    for label, rows in (("Tables coming in", p["added"]), ("Tables dropping out", p["dropped"])):
        st.metric(label, len(rows))
        if rows:  # by name, without a click: this is what the person is about to approve
            more = [f"- and {len(rows) - 200:,} more"] if len(rows) > 200 else []
            with st.container(height=260 if len(rows) > 10 else "content"):
                st.markdown("\n".join([*(f"- `{x}`" for x in rows[:200]), *more]))
    if p["dropped"]:
        st.caption(
            "Drafts about the tables that drop out are put on hold and come back when you choose the tables again. "
            "Masks that are on them stay, but Gaia doesn't check them any more."
        )
    if new := len(p["anyway"]):
        st.caption(
            f"{new} of those coming in {'is' if new == 1 else 'are'} new since Gaia last looked. "
            f"{'It joins' if new == 1 else 'They join'} at the next run even without this change."
        )
    if p["not_there"]:
        _not_there(m, inc, p["not_there"], exc)
    elif p["added"] and not p["needs_grants"]:
        st.caption("When you save, Gaia starts to find and describe the new tables at once.")
    if not p["readable"] and not p["not_there"]:
        st.caption("Gaia can't list the new tables yet, so this count may be short.")
    if p["needs_grants"]:
        st.info(
            f"Gaia can't read {', '.join(p['needs_grants'])} yet. A catalog admin runs these grants; Gaia runs "
            "nothing itself."
        )
        st.caption(MODIFY_WHY)
        grant_reach(m, p["new_patterns"], exc)
        st.code(m.grant_script(p["new_patterns"], exclude=exc), language="sql")
        pats = list(p["new_patterns"])
        _download(
            st,
            "Download grants",
            lambda: m.download_grant_script(pats, exclude=exc),
            "gaia_scope_grants.sql",
            "text/plain",
            key="scope_grants_dl",
        )
    elif whole := [x for x in p["new_patterns"] if x.count(".") < 2 or x.split(".")[1] == "*"]:
        st.caption(
            f"{', '.join(whole)} takes in every schema, also ones Gaia has no access to. Home says so once Gaia has "
            "looked."
        )
    return p, st.text_input(
        "Why this change (optional)", key="note_scope", placeholder="Goes in the audit log"
    )


def _commit_scope(m: Any, inc: list[str], exc: list[str], p: dict[str, Any], note: str) -> None:
    if _guard(m.save_scope, inc, exc, note) is None:
        return
    if p["needs_grants"]:  # what to do about it stands above the list, often out of sight
        st.session_state["_scope_script"] = True
    if p["added"] and not p["needs_grants"]:  # look at the new tables now, not tonight
        with contextlib.suppress(Exception):  # the scope is saved either way; the nightly run picks it up
            if m.start_job("gaia-core-discover", again=True):
                st.toast("Gaia is finding and describing the new tables.", icon=":material/auto_awesome:")
    st.toast("Saved which tables to include.", icon=":material/check_circle:")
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
    "gaia": "Gaia puts it in production after approval",
}
TIMEZONES = [
    "UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Toronto", "America/Sao_Paulo", "Europe/London", "Europe/Paris", "Europe/Berlin",
    "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney",
]  # fmt: skip


def settings() -> None:
    from gaia.ui import settings_page

    settings_page.page()


def _guide() -> str:
    """The user guide: packaged in the wheel, or docs/USER_GUIDE.md in a source checkout."""
    from importlib.resources import files

    packaged = files("gaia.ui").joinpath("USER_GUIDE.md")
    if packaged.is_file():
        return packaged.read_text()
    src = Path(__file__).resolve().parents[3] / "docs" / "USER_GUIDE.md"
    return src.read_text() if src.exists() else "The user guide isn't included in this build."


SAME_WORDS = {  # what people call it -> what the guide calls it
    "colleague": "user role",
    "access": "role users",
    "permission": "role",
    "money": "cost budget tokens",
    "spending": "cost budget tokens",
    "spend": "cost budget tokens",
    "expensive": "cost budget tokens",
    "back": "undo reopen",
    "mistake": "undo reopen",
    "wrong": "undo reopen reject",
    "remove": "retire delete",
    "hide": "mask",
}
SMALL_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "can",
        "do",
        "does",
        "for",
        "from",
        "give",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "stop",
        "take",
        "the",
        "this",
        "to",
        "what",
        "where",
        "who",
        "with",
    ]
)


def _in_guide(parts: list[str], q: str) -> list[str]:
    """The parts of the guide that a search means: the exact words, or else the ones with most of them."""
    if not q or (exact := [p for p in parts if q in p.lower()]):
        return exact if q else parts
    asked = [w for w in re.findall(r"[a-z0-9]+", q) if w not in SMALL_WORDS]
    found = []
    for p in parts:
        low, head = p.lower(), p.partition("\n")[0].lower()
        score = 0
        for w in asked:
            forms = [w.rstrip("s") if len(w) > 3 else w, *SAME_WORDS.get(w, "").split()]
            hits = [f for f in forms if re.search(rf"\b{re.escape(f)}", low)]
            score += (
                bool(hits) * 2
                + sum(3 for f in hits if f in head)
                + min(3, sum(low.count(f) for f in hits) // 4)
            )
        if score:
            found.append((score + 4 * head.startswith("how do i"), p))  # the short answers come first
    found.sort(key=lambda x: -x[0])
    return [p for _, p in found[:3]]


# The part of the guide about each page, so Help opens where the question came from
GUIDE_PART = {
    "Home": "Say what you want (Home)",
    "Review queue": "Reviewing one item",
    "Review item": "Reviewing one item",
    "Asset": "Meanings",
    "Business rules": "Business rules",
    "Glossary": "Glossary",
    "Column meanings": "Meanings",
    "Mapping workbench": "Mapping",
    "Match records": "Match records",
    "Quality": "Data quality",
    "Pipelines": "Pipelines",
    "KPI library": "KPIs",
    "Governance": "Governance",
    "Run": "Running jobs",
    "Audit": "For auditors",
    "Settings": "Settings",
}


def _part_about(parts: list[str], came: str) -> str | None:
    """The guide's part about the page someone came from (its title in the menu)."""
    name = next((k for k, v in TITLES.items() if v == came), came)
    want = GUIDE_PART.get(name)
    return next((p for p in parts if p.partition("\n")[0].strip() == want), None) if want else None


def help_screen() -> None:
    from gaia.ui import help_panel

    help_panel.page()


# Pipelines (spec 12) ---------------------------------------------------------------------------------
PIPE_ACTION = CHOICE_WORDS["action"]
INGEST_LABEL = {
    "unity_catalog": "Already in your catalog",
    "auto_loader": "Files dropped in a folder, loaded as they arrive",
    "lakeflow_connect": "Managed connector (Lakeflow Connect)",
    "flag": "Not in Databricks yet",
}
CHANGE_LABEL = {
    "new": "First version",
    "compatible": "Compatible change",
    "unchanged": "Same tables, new code",
    "breaking": "Breaking change",
    "drift": "Edit kept from the workspace",
}
DEPLOY_MODE = {
    "git": "Gaia opens a pull request with the code. Your own release process puts it in production after it is merged.",
    "git_then_gaia": "Gaia opens a pull request with the code. After it is merged, Gaia puts exactly that code in production.",
    "gaia": "Gaia puts the code in production a few minutes after you approve it. You see what it does first.",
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
    say: Any = None,
    about: str = "",
) -> None:
    """``say`` is where its answer shows, when the button sits in a row too narrow for a sentence, and
    ``about`` names the pipeline there, since several can run at once."""
    say = say or st
    if not m.can_run_jobs():
        return
    from gaia.ui import job_status

    params: job_status.Params = {"pipeline": pid}
    if (now := job_status.state(m, job, params)).busy or now.state == job_status.FAILED:
        with say.container():
            st.markdown(f"**{html.escape(f'{about}: {label.lower()}' if about else label)}**")
            job_status.line(m, job, params=params)
            job_status.busy_note(now)
            job_status.went_wrong(m, now)
    job_status.watch(m, {job: params})
    if job_status.button(
        m,
        job,
        label,
        key=f"pj_{job}_{pid}",
        where=where,
        params=params,
        type="primary" if primary else "secondary",
        disabled=disabled,
        help=help or None,
    ):
        try:
            with st.spinner(f"Starting {label.lower()}…"):
                run_id = m.start_pipeline_job(job, pid)
        except (PermissionDenied, PermissionError, ValueError) as e:
            say.error(_err(e))
            return
        if run_id:
            # stay on this step to see how it goes, also when the job completes the step
            if (
                at := {"gaia-pipe-validate": 2, "gaia-pipe-deploy": 2, "gaia-pipe-release": 3}.get(job)
            ) is not None:
                st.session_state["wizard_pipelines"] = at
            job_status.started(run_id, label[0].lower() + label[1:])
        else:
            say.warning(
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


def pipelines_screen() -> None:
    from gaia.ui import control

    m = _model()
    head = _header(
        "Pipelines",
        "A pipeline loads new rows into the tables you built, on a schedule. Gaia writes it and keeps it up to date, "
        + (
            "and nothing changes in production until you approve it. This page is for an engineer. If that isn't you, "
            "start from Home."
            if m.can_run_jobs()
            else "and an engineer or admin approves it. You don't need to do anything here."
        ),
    )
    goal = _from_goal("Pipelines", "pipelines")
    if goal["_fresh"] and goal.get("connect"):
        st.session_state["connect_open"] = str(goal.get("system") or "")
    pls = m.pipelines()
    pid: str | None = None
    ss, steps = st.session_state, m.steps("pipelines")
    first = next((i for i, s in enumerate(steps) if not s.done), len(steps) - 1)
    step = steps[min(int(ss.get("wizard_pipelines", first)), len(steps) - 1)].key
    if pls:
        names = {p["pipeline_id"]: f"{control._area(p)}  ({p['name']})" for p in pls}
        if goal["_fresh"] and goal.get("pipeline") in names:
            ss["pipe_pick"] = goal["pipeline"]
        if (nxt := ss.pop("pipe_next", None)) in names:
            ss["pipe_pick"] = nxt
        if ss.get("pipe_pick") not in names:
            # the one this person was on, also after a reload. Only the first visit looks for one with work: another
            # step that changes the pipeline puts "Approve code" under someone's hand for the wrong one
            was = next(
                (x for x in (ss.get("pipe_last"), st.query_params.get("pipeline")) if x in names), None
            )
            ss["pipe_pick"] = was or control.with_work(m, pls, step, str(pls[0]["pipeline_id"]))
        pid = head.selectbox(
            "Pipeline",
            list(names),
            format_func=lambda i: f"Pipeline: {names[i].split('  (')[0]}",
            key="pipe_pick",
            width=280,
            label_visibility="collapsed",
        )
        # from the second drawing on: naming it at once would add a step the browser's Back can't get past
        if ss.get("pipe_last") and pid and st.query_params.get("pipeline") != pid:
            st.query_params["pipeline"] = pid
        ss["pipe_last"] = pid
    d = m.pipeline(pid) if pid else None
    _wizard(
        "pipelines",
        steps,
        {
            "build": lambda: control.pipes_draft(m, pls, pid),
            "review": lambda: control.pipes_review(m, d, pid),
            "dev": lambda: control.pipes_test(m, pls, pid),
            "release": lambda: control.pipes_release(m, pls, pid),
            "watch": lambda: control.pipes_watch(m, pls, pid),
        },
        right=head,
        open_=frozenset({"build", "review", "dev", "release", "watch"}),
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


def audit_screen() -> None:
    from gaia.ui import audit_page

    audit_page.page()


def match_records() -> None:
    from gaia.ui import matches

    matches.page()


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
    "Match records": match_records,
    "Pipelines": pipelines_screen,
    "KPI library": kpi_library,
    "Governance": governance_screen,
    "Audit": audit_screen,
    "Settings": settings,
    "Help": help_screen,
}


def _drawn(name: str) -> Any:
    def page() -> None:
        st.session_state["_strips_above"] = set()
        redraw.drawn(SCREEN_FNS[name])

    return page


def _closed(m: AppModel, name: str) -> Any:
    def page() -> None:
        closed_page(m, name)

    return page


def closed_page(m: AppModel, name: str) -> None:
    """For someone who opens the address of a page that isn't in their Gaia: it exists, so say why it is closed."""
    from gaia.ui.model import MODULE_SCREENS

    title = TITLES.get(name, name)
    _header(title)
    off = MODULE_SCREENS.get(name) if not m.read_only() else None
    if off and off not in m.installed():
        said = f"{title} is turned off in this Gaia. " + (
            "You can turn it on in Settings, under Modules."
            if m.is_admin()
            else "An admin can turn it on in Settings, under Modules."
        )
    else:
        said = (
            "Your role doesn't open this page. "
            + ("Only an admin can. " if name == "Settings" else "")
            + "If you need it, ask an admin to change your role in Settings, under Users and roles."
        )
    st.info(said, icon=":material/lock:")
    home = "Audit" if m.read_only() else "Home"
    if st.button(f"Go to {home}", key="closed_home", type="primary"):
        st.switch_page(_pages()[home])


def render(name: str) -> None:
    """One screen on its own (tests use this through AppTest)."""
    _run().clear()
    _drawn(name)()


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
        ("Match records", ":material/join_inner:"),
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
BUILDER_SCREENS = {"Column meanings", "Mapping workbench", "Match records", "Pipelines", "Run"}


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
            f'<div class="gaia-user"><b>{html.escape(m.actor.name)}</b><br>' + _roles_told(roles) + "</div>",
            unsafe_allow_html=True,
        )
        if m.is_admin():
            st.button(
                "Users and roles",
                key="who_roles",
                type="tertiary",
                icon=":material/group:",
                on_click=lambda: st.session_state.update(open_settings="roles"),
            )
        elif not m.read_only():
            st.caption("An admin changes roles in Settings, Users and roles.")
        if m.read_only():
            st.caption("Auditor: read only. Nothing can be changed from this account.")
        else:
            from gaia.ui.intent import focus_switcher

            focus_switcher(m)
    if off := m.modules_off():
        shell.modules_off(off, lambda: st.session_state.update(open_modules=True))
    counts: dict[str, int] = {}
    if not m.read_only():
        with contextlib.suppress(Exception):  # a count never breaks a page
            counts = m.waiting_counts()
    st.markdown(
        shell.sidebar_css(", ".join(ROLE_WORD.get(r, r.capitalize()) for r in roles), counts, _URLS),
        unsafe_allow_html=True,
    )


def _roles_told(roles: list[str]) -> str:
    """Each role with what it lets the person do. An admin can do everything, so the rest would only repeat it."""
    from gaia.domain.enums import Role
    from gaia.ui.settings_page import ROLES

    told = [ROLES[Role(r)] for r in (["admin"] if "admin" in roles else roles)]
    return "".join(
        f'<span class="gaia-pill">{html.escape(name)}</span><div class="gaia-meta">{html.escape(what.split(". ")[0])}.</div>'
        for name, what in told
    )


ROLE_WORD = {"data_viewer": "Data viewer"}
_URLS = {name: name.lower().replace(" ", "-") for pages in NAV.values() for name, _ in pages}


def page_config() -> dict[str, Any]:
    """Browser tab title and icon (D-067)."""
    return {"page_title": brand.PAGE_TITLE, "page_icon": brand.page_icon(), "layout": "wide"}


def main() -> None:
    from gaia.ui.theme import CSS, brand_css, busy_css, command_css, font_css, review_css

    st.set_page_config(**page_config())
    st.html(font_css())
    st.markdown(CSS + brand_css() + busy_css() + command_css() + review_css(), unsafe_allow_html=True)
    _run().clear()
    _hold_typed()
    with snapshot.drawing():  # D-204; around the start of the app too, so its reads count for this page
        snapshot.ahead(_gaia().store, "frame", usual=first_reads.frame, then=_page_reads(_opening()))
        _main()


def _opening() -> str:
    """The title of the page this run draws, before the menu is made; empty when it can't be told yet."""
    from streamlit.runtime.scriptrunner import get_script_run_ctx
    from streamlit.util import calc_hash

    ctx = get_script_run_ctx()
    at = str(getattr(ctx, "page_script_hash", "") or "")
    names = {calc_hash(url): TITLES.get(name, name) for name, url in _URLS.items()}
    return names.get(at) or str(st.session_state.get("_at") or "")


def _page_reads(title: str) -> tuple[str, ...]:
    """What the reads of a page are remembered by: the page and who has it open, and on an item's own page the
    item, because the next one reads other rows."""
    who = str(st.session_state.get("_who") or "")
    item = st.session_state.get("item")
    if not title or not who:
        return ()
    return (title, ":".join(map(str, item)), who) if title == "Review item" and item else (title, who)


def _main() -> None:
    from gaia.ui import entry

    try:
        m = _model()
    except SignInExpired:
        entry.expired()
        return
    except PermissionError as e:  # no signed-in user
        entry.signed_out(_err(e))
        with contextlib.suppress(Exception):  # logging must not hide the message
            _signin_denied(_gaia(), _session_id(), str(e))
        return
    with audit_context.bind(m.audit_context(audit_context.new_id())):  # one request per rerun (D-111)
        _page(m)


def _alone(draw: Any) -> None:
    """One page without a menu, whatever address was opened."""
    st.navigation([st.Page(draw, title="Gaia", url_path="start", default=True)], position="hidden").run()


def _page(m: AppModel) -> None:
    from gaia.ui import entry, help_panel

    try:
        if not m.setup_done():
            _alone(lambda: entry.not_ready(m))
            return
        if not m.roles():
            _alone(lambda: entry.no_role(m))
            return
        visible = set(m.screens())
    except PermissionError as e:
        st.markdown(f'<div class="gaia-brand">{brand.mark(40)}</div>', unsafe_allow_html=True)
        st.error(_err(e))
        return
    _sidebar(m)
    address.leave()
    st.session_state["_step_at"] = None  # set by a page that has steps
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
                nav.setdefault(group, []).append(  # not in ``known``: nothing in the app links to it
                    st.Page(
                        _closed(m, name),
                        title=TITLES.get(name, name),
                        url_path=_URLS[name],
                        visibility="hidden",
                    )
                )
                continue
            hidden = name not in menu
            known[name] = st.Page(
                _drawn(name),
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
    if st.session_state.pop("open_modules", False):
        from gaia.ui.journey import go_settings

        go_settings("modules")
    if section := st.session_state.pop("open_settings", None):
        from gaia.ui.journey import go_settings

        go_settings(str(section))
    if st.session_state.get("_at") != page.title:  # coming back to Home shows Home, not the open goal
        _drop_told()
        st.session_state["_came_from"] = st.session_state.get("_at")
        st.session_state["_at"] = page.title
        st.session_state.pop("intent_open", None)
        st.session_state.pop("home_new", None)
        for k in ("wiz_gov_said", "queue_access_said"):  # what a decision did is said until the page is left
            st.session_state.pop(k, None)
    desk.tell(m, page.title)
    title = page.title
    st.session_state["_who"] = m.actor.name
    item = st.session_state.get("item")
    snapshot.ahead(
        m.g.store,
        *_page_reads(title),
        usual=lambda: (
            first_reads.item(*map(str, item))
            if title == "Review item" and item
            else first_reads.screen(title, m.installed())
        ),
    )
    name = next((k for k, p in known.items() if p is page or p.title == title), "")
    panel = shell.top_bar(m, _path(m, page.title), known, _run(), name)
    help_panel.arrive(name)
    page.run()
    if panel is not None:
        panel.draw(help_panel.step_at(name))
    if st.session_state.pop("_held", False):
        _hold()  # again: the drafts were drawn after the message
    st.session_state["_page_drawn"] = page.url_path  # so a page knows when someone has just come to it
    _close_popover()


def _path(m: AppModel, title: str) -> list[str]:
    """The path in the top bar: the menu group and the page, or the catalog on Home."""
    came = _pages().get(str(st.session_state.get("item_from")))
    if title == "Review item" and came is not None and came.title not in ("Home", "Review item"):
        title = came.title  # the page it was opened from, where its Back button goes too
    title = {"Review item": "To review", "Glossary": "Definitions"}.get(title, title)
    if title == "Home":
        catalogs = {a.split(".")[0] for a in m.assets()}
        return [*(catalogs if len(catalogs) == 1 else []), title]
    group = next(
        (g for g, pages in NAV.items() for name, _ in pages if TITLES.get(name, name) == title),
        "",
    )
    return [*([group] if group else []), title]
