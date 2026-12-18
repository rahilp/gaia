"""GAIA review app screens (spec 12.1), Streamlit. ``gaia/ui/app.py`` is the entry point.

Layout only: what to show and every action live in ``gaia.ui.model.AppModel``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from gaia.domain.enums import Role
from gaia.domain.review import Actor
from gaia.services.items import ITEM_TYPES
from gaia.services.review import PermissionDenied
from gaia.ui.model import AppModel
from gaia.ui.session import build_app_gaia, config_from_env, databricks_actor, user_groups
from gaia.ui.theme import CHART_COLORS
from gaia.ui.theme import PRIMARY as PRIMARY_COLOR


@st.cache_resource(show_spinner="Connecting to GAIA...")
def _gaia() -> Any:
    return build_app_gaia(config_from_env())


def _actor(g: Any) -> Actor:
    if g.cfg.adapter == "databricks":
        headers = dict(st.context.headers)
        host = g.extras["workspace"].config.host

        @st.cache_data(ttl=600, show_spinner=False)
        def groups(token: str) -> list[str]:
            return user_groups(host, token)

        return databricks_actor(headers, groups)
    # Local demo: no sign-in. Pick a principal from gaia_roles (or type one).
    known = sorted({str(r["principal"]) for r in g.store.select("gaia_roles")})
    with st.sidebar:
        st.caption("Local demo: act as")
        who = st.selectbox("Principal", [*known, "(other)"], key="act_as")
        if who == "(other)":
            who = st.text_input("Name", "eng@crunchyfit.example")
        groups_txt = st.text_input("Groups (comma separated)", "", key="act_groups")
    return Actor(name=who, groups=[x.strip() for x in groups_txt.split(",") if x.strip()])


_RUN: dict[str, AppModel] = {}  # this script run's model (Streamlit re-executes the script on each rerun)


def _accent(title: str) -> str:
    """The last word in the brand gradient, as on the Insight Global site."""
    head, _, last = title.rpartition(" ")
    return f'{head} <span class="accent">{last}</span>' if head else f'<span class="accent">{title}</span>'


def _header(eyebrow: str, title: str, sub: str = "") -> None:
    st.markdown(
        f'<div class="gaia-header"><div class="gaia-eyebrow">{eyebrow}</div>'
        f'<div class="gaia-title">{_accent(title)}</div>'
        + (f'<div class="gaia-sub">{sub}</div>' if sub else "")
        + "</div>",
        unsafe_allow_html=True,
    )


def _model() -> AppModel:
    if "model" not in _RUN:
        g = _gaia()
        _RUN["model"] = AppModel(g, _actor(g))
    return _RUN["model"]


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
}
COLUMN_LABELS = {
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
}
RATE_COLUMNS = {"confidence", "expected_match_rate"}


def _label(col: str) -> str:
    return COLUMN_LABELS.get(col, col.replace("_", " ").capitalize())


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
        if c in RATE_COLUMNS:
            df[c] = pd.to_numeric(df[c], errors="coerce")
            cfg[c] = st.column_config.ProgressColumn(_label(c), min_value=0.0, max_value=1.0, format="%.2f")
        else:
            cfg[c] = _label(c)
    cfg.update(column_config or {})
    kw.setdefault("hide_index", True)
    kw.setdefault("width", "stretch")
    return st.dataframe(df, column_config=cfg, **kw)


def _trend(series: dict[str, list[tuple[str, float | None]]], height: int = 240) -> None:
    """Quality scores over time: dates, or run numbers when every run was on one day (as in a demo)."""
    frames = [
        pd.DataFrame(pts, columns=["scored_at", "overall"]).assign(asset=a) for a, pts in series.items()
    ]
    df = pd.concat(frames)
    df["scored_at"] = pd.to_datetime(df["scored_at"], utc=True, format="mixed")
    if df["scored_at"].dt.date.nunique() > 1:
        df["when"] = df["scored_at"].dt.strftime("%b %d")
        x_label = ""
    else:
        df["when"] = df.groupby("asset").cumcount() + 1
        x_label = "run"
    df["asset"] = df["asset"].map(lambda a: str(a).split(".", 1)[-1])
    trend = df.pivot_table(index="when", columns="asset", values="overall", aggfunc="last")
    colors: list[Any] = (CHART_COLORS * (len(trend.columns) // len(CHART_COLORS) + 1))[: len(trend.columns)]
    st.line_chart(trend, height=height, y_label="score", x_label=x_label, color=colors)


def _df(rows: list[dict[str, Any]], cols: list[str] | None = None) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if cols and not df.empty:
        df = df[[c for c in cols if c in df.columns]]
    return df


def _guard(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        out = fn(*args, **kwargs)
    except (PermissionDenied, PermissionError) as e:
        st.error(f"Not allowed: {e}")
        return None
    except (ValueError, KeyError) as e:
        st.error(str(e))
        return None
    st.success("Done.")
    return out


def _open_item(item_type: str, item_id: str) -> None:
    st.session_state["item"] = (item_type, item_id)
    st.switch_page(PAGES["Review item"])


# --- screens -----------------------------------------------------------------------------------------
def _step(done: bool, title: str, detail: str) -> str:
    mark = "&#10003;" if done else "&bull;"
    return (
        f'<div class="gaia-step"><div class="gaia-dot {"done" if done else "todo"}">{mark}</div>'
        f"<div><b>{title}</b><br><span>{detail}</span></div></div>"
    )


def home() -> None:
    m = _model()
    _header("Overview", "Home", "Where things stand, and what needs you next.")
    h = m.home()
    pending = sum(h["pending_by_module"].values())
    c = st.columns(4)
    c[0].metric("Tables in scope", h["assets_in_scope"])
    c[1].metric(
        "Columns approved",
        f"{h['pct_columns_approved']:.0f}%",
        f"{h['columns_approved']} of {h['columns']}",
        delta_color="off",
        delta_arrow="off",
    )
    c[2].metric(
        "Waiting for review", pending, f"{h['assigned_to_me']} for you", delta_color="off", delta_arrow="off"
    )
    if "open_incidents" in h:
        c[3].metric("Open quality incidents", h["open_incidents"])
    else:
        c[3].metric("AI tokens this month", f"{h['ai_tokens_month']:,}")

    left, right = st.columns([3, 2], gap="large")
    with left, st.container(border=True):
        st.markdown("**What to do next**")
        steps = [
            _step(
                h["assets_in_scope"] > 0,
                "Find your tables",
                f"{h['assets_in_scope']} tables found."
                if h["assets_in_scope"]
                else "Start discovery on the Run page.",
            ),
            _step(
                h["columns"] > 0,
                "Let GAIA describe every column",
                f"{h['columns']} columns have a proposed meaning."
                if h["columns"]
                else "Runs after discovery.",
            ),
            _step(
                h["columns"] > 0 and pending == 0,
                "Review what GAIA drafted",
                f"{pending} items are waiting, {h['assigned_to_me']} of them for you."
                if pending
                else "Nothing waiting right now.",
            ),
            _step(
                h["columns_approved"] > 0,
                "Publish to the catalog",
                f"{h['columns_approved']} approved meanings are in Catalog Explorer."
                if h["columns_approved"]
                else "Approved items publish automatically.",
            ),
        ]
        st.markdown("".join(steps), unsafe_allow_html=True)
        b = st.columns(2)
        if pending and "Review queue" in PAGES:
            b[0].page_link(
                PAGES["Review queue"],
                label="Open the review queue",
                icon=":material/inbox:",
            )
        if m.can_run_jobs() and "Run" in PAGES:
            b[1].page_link(PAGES["Run"], label="Run a job", icon=":material/play_circle:")
    with right, st.container(border=True):
        st.markdown("**Waiting for review, by module**")
        if h["pending_by_module"]:
            st.bar_chart(
                pd.Series(h["pending_by_module"], name="items"),
                height=220,
                color=PRIMARY_COLOR,
                horizontal=True,
            )
        else:
            st.caption("Nothing waiting.")
        st.caption(
            f"AI this month: {h['ai_calls_month']} calls, {h['ai_tokens_month']:,} of "
            f"{h['ai_budget_month']:,} tokens."
        )
    if h.get("quality_trend"):
        with st.container(border=True):
            st.markdown("**Quality score trend**")
            _trend(h["quality_trend"])
    with st.container(border=True):
        st.markdown("**Recent jobs**")
        _runs_table(h["recent_runs"])


STATUS_LABEL = {
    "SUCCEEDED": "✅ Succeeded",
    "FAILED": "❌ Failed",
    "RUNNING": "⏳ Running",
    "PARTIAL": "⚠️ Partial",
}


def _runs_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        st.caption("No jobs have run yet.")
        return
    df = _df(rows, ["job", "status", "started_at", "ended_at", "error"])
    df["status"] = df["status"].map(lambda v: STATUS_LABEL.get(str(v).upper(), v))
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
    _header("Work", "Review queue", "Everything GAIA drafted that is waiting for a person.")
    f = st.columns([1, 1, 1.2, 1.4, 1])
    module = f[0].selectbox("Module", ["(all)", *m.installed()])
    role = f[1].selectbox("For", ["(anyone)", "engineer", "owner"])
    conf = f[2].slider("Confidence at least", 0.0, 1.0, 0.0, 0.05)
    asset = f[3].text_input("Table", "", placeholder="e.g. crm or pos.txn_hdr")
    f[4].markdown("<div style='height:1.9rem'></div>", unsafe_allow_html=True)
    mine = f[4].toggle("Only mine")
    rows = m.queue(
        module=None if module == "(all)" else module,
        role=None if role == "(anyone)" else role,
        min_confidence=conf or None,
        asset_like=(asset if "*" in asset else f"*{asset}*") if asset else None,
        mine=mine,
    )
    if not rows:
        st.info("Nothing to review with these filters.", icon=":material/task_alt:")
        return
    st.caption(
        f"{len(rows)} items, most confident first. Select one to open it, or several to approve together."
    )
    df = _df(rows, ["item_type", "asset", "title", "summary", "confidence", "assigned_role", "assigned_to"])
    df["item_type"] = df["item_type"].map(lambda t: ITEM_LABELS.get(t, str(t).replace("_", " ").capitalize()))
    df["asset"] = df["asset"].map(lambda a: str(a).split(".", 1)[-1] if str(a).count(".") == 2 else a)
    df["assigned_to"] = df["assigned_to"].fillna("")
    picked = st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        on_select="rerun",
        selection_mode="multi-row",
        key="queue_table",
        column_config={
            "item_type": st.column_config.TextColumn("Type", width="medium"),
            "asset": st.column_config.TextColumn("Table", width="small"),
            "title": st.column_config.TextColumn("Item", width="small"),
            "summary": st.column_config.TextColumn("Proposal", width="large"),
            "confidence": st.column_config.ProgressColumn(
                "Confidence", min_value=0.0, max_value=1.0, format="%.2f"
            ),
            "assigned_role": st.column_config.TextColumn("For", width="small"),
            "assigned_to": st.column_config.TextColumn("Assigned to", width="small"),
        },
    )
    sel = [rows[i] for i in picked.selection.rows] if picked and picked.selection else []
    a, b = st.columns(2)
    if len(sel) == 1 and a.button("Open selected item", type="primary", icon=":material/open_in_new:"):
        _open_item(sel[0]["item_type"], sel[0]["item_id"])
    if m.can_bulk():
        thr = m.g.cfg.review.bulk_approve_min_confidence
        types = {r["item_type"] for r in sel}
        if (
            sel
            and len(types) == 1
            and b.button(f"Bulk approve {len(sel)} selected (only those at or above {thr:.2f})")
        ):
            res = _guard(m.bulk_approve, types.pop(), [r["item_id"] for r in sel])
            if res:
                st.write(f"Approved {len(res.approved)}; skipped: {res.skipped or 'none'}")


ITEM_LABELS = {
    "column_meaning": "Column meaning",
    "dq_rule": "Quality rule",
    "mapping": "Mapping",
    "map_join": "Join",
    "map_artifact": "Generated code",
    "kpi": "KPI",
    "kpi_candidate": "KPI versions",
}

# Plain labels for proposal fields; anything else is shown with its name tidied up.
FIELD_LABELS = {
    "business_name": "Proposed meaning",
    "semantic_type": "Kind of value",
    "pii": "Personal data",
    "expression": "Expression",
}


def _item_heading(item_type: str, row: dict[str, Any], asset: str | None) -> str:
    """What is being reviewed, in words: for a column meaning, the column itself."""
    kind = item_type.replace("_", " ").capitalize()
    if item_type == "column_meaning" and row.get("column_name"):
        return f"{kind} for column {row['column_name']} in {asset or row.get('asset_id') or ''}"
    return f"{kind}: {asset or ''}"


def _show_fields(fields: dict[str, Any]) -> None:
    for k, v in fields.items():
        label = FIELD_LABELS.get(k, k.replace("_", " ").capitalize())
        if isinstance(v, dict | list):
            st.markdown(f"**{label}:**")
            st.json(v)
        else:
            st.markdown(f"**{label}:** {'-' if v in (None, '') else v}")


def review_item() -> None:
    m = _model()
    _header("Work", "Review item", "Check the proposal and its evidence, then decide.")
    current = st.session_state.get("item")
    if not current:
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
                    "**Nothing is waiting for review.** New drafts appear here after GAIA's next run."
                )
    with st.expander("Open an item by its id"):
        t = st.selectbox("Type", list(ITEM_TYPES), index=list(ITEM_TYPES).index(current[0]) if current else 0)
        i = st.text_input("Item id", current[1] if current else "")
        if st.button("Open") and i:
            st.session_state["item"] = current = (t, i.strip())
    if not current:
        return
    item_type, item_id = current
    try:
        d = m.item(item_type, item_id)
    except KeyError as e:
        st.error(str(e))
        return
    row = d["row"]
    st.subheader(_item_heading(item_type, row, d["asset"]))
    c = st.columns(3)
    c[0].metric("Confidence", f"{float(row.get('confidence') or 0):.2f}")
    c[1].metric("Status", row["status"])
    who = row.get("assigned_to") or {"engineer": "Engineers", "owner": "Table owner"}.get(
        str(row.get("assigned_role") or ""), "Anyone"
    )
    c[2].metric("Waiting for", who)
    st.markdown("**Proposal**")
    _show_fields({k: row.get(k) for k in d["editable"]})
    if row.get("question_for_owner"):
        st.warning(f"Question for the owner: {row['question_for_owner']}")
    if row.get("rationale"):
        st.markdown(f"**Why:** {row['rationale']}")
    st.markdown("**Evidence**")
    for ev in d["evidence"]:
        st.markdown(f"- {ev}")
    if d.get("alternatives"):
        st.markdown("**Alternatives**")
        _table(_df(d["alternatives"]), hide_index=True)
    if d.get("samples"):
        st.markdown("**Sample values (masked)**")
        _table(_df(d["samples"]), hide_index=True)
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
        st.json(d["validation"])
    if d.get("drift"):
        dr = d["drift"]
        st.markdown("**Changed outside GAIA**")
        a, b = st.columns(2)
        a.text_area("Now on the platform", dr.get("platform_value") or "", disabled=True)
        b.text_area("Approved in GAIA", dr.get("gaia_value") or "", disabled=True)
        st.caption(
            f"Changed by {dr.get('changed_by') or 'unknown'}. Approve keeps the platform text; reject restores GAIA's."
        )
    if row["status"] not in ("proposed", "needs_owner"):
        st.info("This item isn't waiting for a decision.")
        return
    st.divider()
    note = st.text_input("Note (optional)")
    a, b, c2, d2 = st.columns(4)
    if a.button("Approve", type="primary"):
        _guard(m.approve, item_type, item_id, note=note or None)
    with b.popover("Edit and approve"):
        edits = {}
        for k in d["editable"]:
            val = row.get(k)
            new = st.text_area(k, "" if val is None else str(val), key=f"edit_{k}")
            if new != ("" if val is None else str(val)):
                edits[k] = new
        if st.button("Save and approve"):
            _guard(m.approve, item_type, item_id, note=note or None, edits=edits)
    with c2.popover("Reject"):
        reason = st.text_input("Reason (required)", key="reason")
        if st.button("Reject item"):
            _guard(m.reject, item_type, item_id, reason)
    with d2.popover("Send to owner / ask"):
        owner = st.text_input("Owner", row.get("assigned_to") or "", key="owner")
        if st.button("Send to owner"):
            _guard(m.send_to_owner, item_type, item_id, owner, note or None)
        q = st.text_input("Question", key="question")
        if st.button("Add question") and q:
            _guard(m.ask, item_type, item_id, q)
    with st.expander("History"):
        _table(
            _df(
                d["history"],
                ["version", "status", "proposed_by", "proposed_at", "reviewer", "reviewed_at", "review_note"],
            ),
            hide_index=True,
        )


def asset_view() -> None:
    m = _model()
    _header("Browse", "Tables", "What GAIA knows about each table: columns, meanings, lineage and rules.")
    assets = m.assets()
    if not assets:
        st.info("No assets in scope yet. Run gaia-core-discover.")
        return
    aid = st.selectbox("Table", assets)
    a = m.asset(aid)
    info = a["asset"]
    st.caption(
        f"Owner: {info.get('owner') or 'unknown'} | rows (est.): {info.get('row_count_est') or '-'} | last profiled: {info.get('last_profiled_at') or '-'}"
    )
    st.subheader("Columns")
    _table(
        _df(
            a["columns"],
            ["column_name", "business_name", "description", "semantic_type", "status", "confidence"],
        ),
        hide_index=True,
    )
    _run_button(m, "gaia-core-infer-meanings", "Re-run column meanings")
    st.subheader("Lineage")
    lin = a["lineage"] or {}
    lc = st.columns(2)
    for col, key, title in (
        (lc[0], "upstream", "Feeds this table"),
        (lc[1], "downstream", "Fed by this table"),
    ):
        with col, st.container(border=True):
            st.markdown(f"**{title}**")
            names = [x if isinstance(x, str) else str(x.get("asset_id") or x) for x in lin.get(key) or []]
            st.markdown("\n".join(f"- `{n}`" for n in names) if names else "None found.")
    if "rules" in a:
        st.subheader("Rules")
        _table(
            _df(
                a["rules"],
                ["rule_type", "column_name", "severity", "status", "dryrun_fail_rate", "description"],
            ),
            hide_index=True,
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


def quality() -> None:
    m = _model()
    _header("Modules", "Data quality", "Rules, scores and incidents for the tables in scope.")
    c = st.columns([1, 1, 3])
    with c[0]:
        _run_button(m, "gaia-dq-draft", "Draft quality rules")
    with c[1]:
        _run_button(m, "gaia-dq-run", "Run approved rules")
    q = m.quality()
    if q["trend"]:
        with st.container(border=True):
            st.markdown("**Quality score trend**")
            _trend(q["trend"])
    st.subheader("Latest rule results")
    rules = [
        r for r in q["results"] if not str(r.get("rule_id") or "").startswith("stat:")
    ]  # stats: monitoring only
    df = _df(rules, ["asset_id", "rule_id", "passed", "rows_checked", "rows_failed", "fail_rate"])
    if not df.empty:
        df["passed"] = df["passed"].map(
            lambda v: "✅ Passed" if v in (1, True) else "❌ Failed" if v in (0, False) else ""
        )
        df["asset_id"] = df["asset_id"].map(lambda a: str(a).split(".", 1)[-1])
        df["rule_id"] = df["rule_id"].map(lambda r: str(r).split(":", 1)[-1].replace("_", " "))
    _table(
        df,
        empty="No approved rules have run yet.",
        column_config={
            "fail_rate": st.column_config.NumberColumn("Fail rate", format="percent"),
        },
    )
    st.subheader("Incidents")
    for inc in q["incidents"]:
        with st.expander(f"[{inc['status']}] {inc['asset_id']}: {inc.get('summary') or inc['kind']}"):
            st.write(f"Likely cause: {inc.get('likely_cause') or '-'}")
            st.write(f"Suggested action: {inc.get('suggested_action') or '-'}")
            st.caption(f"Assignee: {inc.get('assignee') or '-'} | opened {inc.get('opened_at')}")
            cols = st.columns(3)
            for col, status in zip(cols, ("acknowledged", "resolved", "dismissed"), strict=True):
                if inc["status"] != status and col.button(
                    status.capitalize(), key=f"{inc['incident_id']}_{status}"
                ):
                    _guard(m.set_incident, inc["incident_id"], status)


def run_screen() -> None:
    m = _model()
    _header("Work", "Run", "Start any GAIA job now. They also run on their own schedule.")
    if not m.can_run_jobs():
        st.info("Engineers and admins start GAIA's jobs. They also run on their own schedule.")
    else:
        names = {"core": "Core", "quality": "Data quality", "mapping": "Mapping", "semantics": "KPIs"}
        jobs = m.runnable_jobs()
        for mod in dict.fromkeys(j.module for j in jobs):
            st.markdown(f"**{names.get(mod, mod)}**")
            group = [j for j in jobs if j.module == mod]
            cols = st.columns(3)
            for i, j in enumerate(group):
                with cols[i % 3], st.container(border=True):
                    st.markdown(f"**{j.label}**")
                    st.caption(j.what)
                    if st.button("Run now", key=f"run_{j.job}", icon=":material/play_arrow:"):
                        _start(m, j.job, j.label)
    with st.container(border=True):
        st.markdown("**Recent runs**")
        _runs_table(m.recent_runs())


def _start(m: Any, job: str, label: str) -> None:
    try:
        run_id = m.start_job(job)
    except (PermissionDenied, PermissionError, ValueError) as e:
        st.error(str(e))
        return
    if run_id:
        st.success(f"Started: {label}. It runs in the background; see Recent runs on the Run screen.")
    else:
        st.warning(f"Couldn't start {label}: the job isn't deployed, or the app isn't allowed to run it.")


def _run_button(m: Any, job: str, label: str) -> None:
    if m.can_run_jobs() and st.button(label, key=f"btn_{job}"):
        _start(m, job, label)


def _new_mapping_project(m: Any) -> None:
    from gaia.ui.model import TARGET_TYPES, target_yaml_from_rows

    st.markdown("Describe the table you want, pick the source tables, and GAIA proposes how to fill it.")
    name = st.text_input("Project name", key="np_name")
    target = st.text_input("Target table name", key="np_target")
    desc = st.text_input("What one row of the target means", key="np_desc")
    sources = st.multiselect("Source tables", m.mapping_sources(), key="np_sources")
    st.markdown("**Target columns**")
    grid = st.data_editor(
        pd.DataFrame(
            [{"name": "", "type": "string", "required": False, "business_key": False, "description": ""}]
        ),
        num_rows="dynamic",
        hide_index=True,
        key="np_cols",
        column_config={
            "type": st.column_config.SelectboxColumn("type", options=TARGET_TYPES),
            "business_key": st.column_config.CheckboxColumn("business key"),
        },
    )
    if st.button("Create project and propose mappings", type="primary"):
        try:
            text = target_yaml_from_rows(target, desc, grid.to_dict("records"))
        except ValueError as e:
            st.error(str(e))
            return
        if _guard(m.create_mapping_project, name, text, sources):
            st.success(f"Created {name}.")
            _start(m, "gaia-map-propose", "Propose mappings")


def mapping_workbench() -> None:
    m = _model()
    _header("Modules", "Mapping", "Describe a target table; GAIA proposes how to fill it from your sources.")
    projects = m.mapping_projects()
    if m.can_run_jobs():
        with st.expander("New mapping project", expanded=not projects):
            _new_mapping_project(m)
    if not projects:
        if not m.can_run_jobs():
            st.info("No mapping projects yet. An engineer creates them here.")
        return
    c = st.columns([1, 1, 3])
    with c[0]:
        _run_button(m, "gaia-map-propose", "Propose mappings again")
    names = {p["name"]: p["project_id"] for p in projects}
    pid = names[st.selectbox("Project", list(names))]
    w = m.mapping_workbench(pid)
    st.subheader("Target columns and proposed sources")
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
                "mapping_id": mp.get("mapping_id"),
            }
        )
    _table(_df(rows), hide_index=True)
    st.subheader("Join plan")
    _table(
        _df(
            w["joins"],
            ["left_asset", "right_asset", "join_type", "condition_sql", "expected_match_rate", "status"],
        ),
        hide_index=True,
    )
    st.subheader("Generated code")
    for art in w["artifacts"]:
        with st.expander(
            f"{art['target_entity']} -> {art['target_object']} [{art['status']}, validation {art.get('validation_status')}]"
        ):
            st.json(json.loads(art.get("validation_report_json") or "{}"))
            st.code(art.get("code") or "", language="python")
            if art["status"] in ("proposed", "needs_owner") and st.button(
                "Review this artifact", key=f"art_{art['artifact_id']}"
            ):
                _open_item("map_artifact", art["artifact_id"])
    _run_button(m, "gaia-map-codegen", "Generate code now")


def kpi_library() -> None:
    from gaia.services.semantics.decide import KPIChoice

    m = _model()
    _header("Modules", "KPI library", "Every version of each KPI found in queries, and the certified ones.")
    _run_button(m, "gaia-kpi-discover", "Find KPIs now")
    lib = m.kpi_library()
    st.subheader("Certified KPIs")
    _table(
        _df(
            lib["kpis"],
            [
                "name",
                "business_definition",
                "expression_sql",
                "source_asset",
                "owner",
                "status",
                "published_at",
            ],
        ),
        hide_index=True,
    )
    st.subheader("Waiting for an owner")
    for cand in lib["candidates"]:
        with st.expander(
            f"{cand['kpi_name']} ({cand.get('source_asset')}), assigned to {cand.get('assigned_to')}"
        ):
            st.write(cand.get("diff_summary") or "")
            variants = json.loads(cand.get("variants_json") or "[]")
            _table(_df(variants), hide_index=True)
            st.write(
                f"Recommended: {cand.get('recommended_variant')}. Proposed definition: {cand.get('proposed_definition')}"
            )
            ids = [str(v.get("variant")) for v in variants if v.get("variant")]
            chosen = st.multiselect(
                "Certify which variants (pick several to split)",
                ids,
                default=[cand.get("recommended_variant")] if cand.get("recommended_variant") in ids else [],
                key=f"v_{cand['candidate_id']}",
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
            if choices and st.button("Certify", key=f"c_{cand['candidate_id']}", type="primary"):
                _guard(m.certify, cand["candidate_id"], choices)
    st.subheader("Published")
    _table(_df(lib["publications"]), hide_index=True)


def _lines(text: str) -> list[str]:
    return [x.strip() for x in text.splitlines() if x.strip()]


def _settings_form(m: Any, section: str, title: str, saved: dict[str, Any], body: Any, key: str = "") -> None:
    """One settings section: a form that saves its values, and a reset to the install defaults."""
    key = key or section
    with st.form(f"settings_{key}", border=True):
        st.markdown(f"**{title}**")
        values = body()
        ok = st.form_submit_button("Save", type="primary", disabled=not m.is_admin())
    if ok and _guard(m.save_settings, section, values):
        _reload()
    mine = sorted(k for k in saved.get(section, {}) if k in values)
    if mine:
        c = st.columns([4, 1])
        c[0].caption(f"Changed in the app: {', '.join(mine)}.")
        reset = c[1].button("Reset to defaults", key=f"reset_{key}", disabled=not m.is_admin())
        if reset and _guard(m.reset_settings, section, mine):
            _reload()


def _reload() -> None:
    """Settings changed: rebuild GAIA with them on the next run of the script."""
    _gaia.clear()
    _RUN.clear()
    st.rerun()


def settings() -> None:
    m = _model()
    _header("Admin", "Settings", "Everything GAIA does is configured here. Changes apply from the next run.")
    s = m.settings()
    cfg = s["cfg"]
    saved = s["saved"]
    if not m.is_admin():
        st.info("Only admins change settings. You can see them here.")
    tabs = st.tabs(
        [
            "Scope",
            "Review & publishing",
            "AI models & budgets",
            "Privacy",
            "Quality",
            "Mapping & KPIs",
            "Notifications",
            "People & roles",
            "Modules",
        ]
    )
    with tabs[0]:
        st.caption(
            "Which tables GAIA looks at. Patterns like `sales.*.*` or `crm.customers.*`, one per line."
        )

        def scope() -> dict[str, Any]:
            inc = st.text_area("Include", "\n".join(cfg.scope.include), height=120)
            exc = st.text_area("Exclude", "\n".join(cfg.scope.exclude), height=100)
            return {"include": _lines(inc), "exclude": _lines(exc)}

        _settings_form(m, "scope", "Tables in scope", saved, scope)

        def context() -> dict[str, Any]:
            c = st.columns(2)
            return {
                "query_history_days": int(
                    c[0].number_input("Days of query history to read", 1, 365, cfg.context.query_history_days)
                ),
                "lineage_hops": int(c[1].number_input("Lineage hops", 0, 3, cfg.context.lineage_hops)),
                "query_history_table": st.text_input(
                    "Query history table (leave empty for system.query.history)",
                    cfg.context.query_history_table,
                ),
            }

        _settings_form(m, "context", "Query history and lineage", saved, context)
        st.caption("Changes apply from the next discovery run. Start one from the Run screen.")
    with tabs[1]:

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

        _settings_form(m, "review", "Review", saved, review)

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
                    "Governed mode: only GAIA changes comments", cfg.publish.governed_mode
                ),
            }

        _settings_form(m, "publish", "Publishing", saved, publish)
    with tabs[2]:

        def llm() -> dict[str, Any]:
            c = st.columns(2)
            fmts = ["none", "json_object", "json_schema"]
            return {
                "chat_endpoint": c[0].text_input("Chat model endpoint", cfg.llm.chat_endpoint),
                "embed_endpoint": c[1].text_input("Embedding model endpoint", cfg.llm.embed_endpoint),
                "max_tokens_per_run": int(
                    c[0].number_input("Token budget per run", 1000, None, cfg.llm.max_tokens_per_run, 100000)
                ),
                "max_tokens_per_month": int(
                    c[1].number_input(
                        "Token budget per month", 1000, None, cfg.llm.max_tokens_per_month, 1000000
                    )
                ),
                "concurrency": int(c[0].number_input("Model calls at once", 1, 16, cfg.llm.concurrency)),
                "response_format": c[1].selectbox(
                    "Structured output",
                    fmts,
                    fmts.index(cfg.llm.response_format),
                    help="Keep 'none' for Claude endpoints. GAIA checks the JSON itself.",
                ),
            }

        _settings_form(m, "llm", "Models and budgets", saved, llm)
        st.caption("Endpoint names are on the workspace's Serving page.")
    with tabs[3]:

        def privacy() -> dict[str, Any]:
            return {
                "send_samples": st.toggle("Send sample values to the model", cfg.privacy.send_samples),
                "mask_pii": st.toggle("Mask personal data before sending", cfg.privacy.mask_pii),
                "max_sample_values": int(
                    st.number_input("Sample values per column", 0, 20, cfg.privacy.max_sample_values)
                ),
                "honor_platform_pii_tags": _lines(
                    st.text_area(
                        "Tags that mark a column as personal", "\n".join(cfg.privacy.honor_platform_pii_tags)
                    )
                ),
            }

        _settings_form(m, "privacy", "Privacy", saved, privacy)
    with tabs[4]:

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
            }

        _settings_form(m, "quality", "Quality", saved, quality_s)
    with tabs[5]:

        def mapping_s() -> dict[str, Any]:
            modes = ["table", "view", "merge"]
            return {
                "target_schema": st.text_input(
                    "Write mapped tables to (catalog.schema)", cfg.mapping.target_schema
                ),
                "write_mode": st.radio(
                    "Write as", modes, modes.index(cfg.mapping.write_mode), horizontal=True
                ),
                "row_count_tolerance": st.slider(
                    "Allowed row count difference in checks", 0.0, 0.5, cfg.mapping.row_count_tolerance, 0.01
                ),
            }

        _settings_form(m, "mapping", "Mapping", saved, mapping_s)

        def semantics_s() -> dict[str, Any]:
            return {
                "metric_view_schema": st.text_input(
                    "Publish metric views to (catalog.schema)", cfg.semantics.metric_view_schema
                ),
                "min_usage": int(
                    st.number_input(
                        "Uses before a query pattern counts as a KPI", 1, 100, cfg.semantics.min_usage
                    )
                ),
            }

        _settings_form(m, "semantics", "KPIs", saved, semantics_s)
    with tabs[6]:

        def notify() -> dict[str, Any]:
            return {
                "notify_webhook": st.text_input(
                    "Teams or Slack webhook for review digests",
                    cfg.databricks.notify_webhook,
                    type="password",
                ),
                "app_url": st.text_input("Link to this app (used in messages)", cfg.databricks.app_url),
            }

        _settings_form(m, "databricks", "Review notifications", saved, notify)

        def incidents() -> dict[str, Any]:
            return {
                "notify_webhook": st.text_input(
                    "Teams or Slack webhook for quality incidents",
                    cfg.quality.notify_webhook,
                    type="password",
                )
            }

        _settings_form(m, "quality", "Quality incidents", saved, incidents, key="quality_notify")
    with tabs[7]:
        _table(
            _df(s["roles"], ["principal", "role", "scope_pattern", "created_by"]),
            hide_index=True,
            width="stretch",
        )
        if m.is_admin():
            with st.form("add_role", border=True):
                st.markdown("**Grant a role**")
                c = st.columns(3)
                who = c[0].text_input("User or group")
                role = c[1].selectbox("Role", [r.value for r in Role])
                scope_p = c[2].text_input("Tables (pattern)", "*")
                if st.form_submit_button("Grant", type="primary") and who:
                    _guard(m.add_role, who, role, scope_p)
                    _RUN.clear()
                    st.rerun()
            app_roles = [r for r in s["roles"] if r.get("created_by") != "config"]
            if app_roles:
                pick = st.selectbox(
                    "Remove a role granted in the app",
                    app_roles,
                    format_func=lambda r: f"{r['principal']} - {r['role']} on {r['scope_pattern']}",
                )
                if st.button("Remove role"):
                    _guard(m.remove_role, pick["principal"], pick["role"], pick["scope_pattern"])
                    _RUN.clear()
                    st.rerun()
        st.caption("Roles from the install file come back on each setup; roles granted here stay.")
    with tabs[8]:
        _table(
            _df(s["installed"], ["module", "version", "status", "migration_version", "installed_at"]),
            hide_index=True,
            width="stretch",
        )
        st.caption("Modules are installed or removed with their Databricks bundle (see the install guide).")


def _guide() -> str:
    """The user guide: packaged in the wheel, or docs/USER_GUIDE.md in a source checkout."""
    from importlib.resources import files
    from pathlib import Path

    packaged = files("gaia.ui").joinpath("USER_GUIDE.md")
    if packaged.is_file():
        return packaged.read_text()
    src = Path(__file__).resolve().parents[3] / "docs" / "USER_GUIDE.md"
    return src.read_text() if src.exists() else "The user guide isn't included in this build."


def help_screen() -> None:
    _header("Admin", "Help", "How to use GAIA, screen by screen.")
    text = _guide()
    body = text.split("\n", 1)[1] if text.startswith("# ") else text  # the page header replaces the H1
    st.markdown(body)


SCREEN_FNS = {
    "Home": home,
    "Run": run_screen,
    "Review queue": review_queue,
    "Review item": review_item,
    "Asset": asset_view,
    "Quality": quality,
    "Mapping workbench": mapping_workbench,
    "KPI library": kpi_library,
    "Settings": settings,
    "Help": help_screen,
}
PAGES: dict[str, Any] = {}


def render(name: str) -> None:
    """One screen on its own (tests use this through AppTest)."""
    _RUN.clear()
    SCREEN_FNS[name]()


NAV = {
    "Overview": [("Home", ":material/space_dashboard:")],
    "Work": [
        ("Review queue", ":material/inbox:"),
        ("Review item", ":material/fact_check:"),
        ("Run", ":material/play_circle:"),
    ],
    "Browse": [("Asset", ":material/table_chart:")],
    "Modules": [
        ("Quality", ":material/verified:"),
        ("Mapping workbench", ":material/account_tree:"),
        ("KPI library", ":material/monitoring:"),
    ],
    "Admin": [("Settings", ":material/tune:"), ("Help", ":material/help:")],
}
TITLES = {"Asset": "Tables", "Mapping workbench": "Mapping", "Quality": "Data quality"}


def _sidebar(m: AppModel) -> None:
    roles = sorted(r.value for r in m.roles()) or ["viewer"]
    with st.sidebar:
        st.markdown(
            f'<div class="gaia-tag">Signed in</div><div class="gaia-user">{m.actor.name}<br>'
            + "".join(f'<span class="gaia-pill">{r}</span>' for r in roles)
            + "</div>",
            unsafe_allow_html=True,
        )


def main() -> None:
    from gaia.ui.theme import CSS

    st.set_page_config(page_title="GAIA", page_icon=":material/hub:", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    here = Path(__file__).parent
    st.logo(str(here / "logo.svg"), size="large", icon_image=str(here / "icon.svg"))
    _RUN.clear()
    try:
        m = _model()
        visible = set(m.screens())
    except PermissionError as e:
        st.error(str(e))
        return
    _sidebar(m)
    nav: dict[str, list[Any]] = {}
    for group, pages in NAV.items():
        for name, icon in pages:
            if name not in visible:
                continue
            PAGES[name] = st.Page(
                SCREEN_FNS[name],
                title=TITLES.get(name, name),
                icon=icon,
                url_path=name.lower().replace(" ", "-"),
                default=name == "Home",
            )
            nav.setdefault(group, []).append(PAGES[name])
    st.navigation(nav).run()
