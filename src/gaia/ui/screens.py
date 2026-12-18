"""GAIA review app screens (spec 12.1), Streamlit. ``gaia/ui/app.py`` is the entry point.

Layout only: what to show and every action live in ``gaia.ui.model.AppModel``.
"""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import streamlit as st

from gaia.domain.enums import Role
from gaia.domain.review import Actor
from gaia.services.items import ITEM_TYPES
from gaia.services.review import PermissionDenied
from gaia.ui.model import AppModel
from gaia.ui.session import build_app_gaia, config_from_env, databricks_actor, user_groups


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


def _model() -> AppModel:
    if "model" not in _RUN:
        g = _gaia()
        _RUN["model"] = AppModel(g, _actor(g))
    return _RUN["model"]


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
def home() -> None:
    m = _model()
    st.title("GAIA")
    st.caption(f"Signed in as {m.actor.name}. AI drafts, people approve.")
    h = m.home()
    c = st.columns(5)
    c[0].metric("Assets in scope", h["assets_in_scope"])
    c[1].metric(
        "Columns with approved meanings",
        f"{h['pct_columns_approved']}%",
        f"{h['columns_approved']} of {h['columns']}",
    )
    c[2].metric(
        "Waiting for review", sum(h["pending_by_module"].values()), f"{h['assigned_to_me']} assigned to you"
    )
    c[3].metric("Open incidents", h.get("open_incidents", "-"))
    c[4].metric(
        "AI tokens this month", f"{h['ai_tokens_month']:,}", f"of {h['ai_budget_month']:,}", delta_color="off"
    )
    st.subheader("Pending reviews by module")
    st.bar_chart(pd.Series(h["pending_by_module"], name="items")) if h["pending_by_module"] else st.write(
        "Nothing waiting."
    )
    if h.get("quality_trend"):
        st.subheader("Quality score trend")
        frames = [
            pd.DataFrame(pts, columns=["scored_at", "overall"]).assign(asset=a)
            for a, pts in h["quality_trend"].items()
        ]
        trend = pd.concat(frames).pivot_table(index="scored_at", columns="asset", values="overall")
        st.line_chart(trend)
    st.subheader("AI spend this month")
    st.write(f"{h['ai_calls_month']} model calls, estimated cost {h['ai_cost_month']}")
    st.subheader("Recent jobs")
    st.dataframe(_df(h["recent_runs"], ["job", "status", "started_at", "ended_at", "error"]), hide_index=True)


def review_queue() -> None:
    m = _model()
    st.title("Review queue")
    f = st.columns(5)
    module = f[0].selectbox("Module", ["(all)", *m.installed()])
    role = f[1].selectbox("Assigned role", ["(any)", "engineer", "owner"])
    conf = f[2].slider("Min confidence", 0.0, 1.0, 0.0, 0.05)
    asset = f[3].text_input("Asset (pattern)", "")
    mine = f[4].toggle("Assigned to me")
    rows = m.queue(
        module=None if module == "(all)" else module,
        role=None if role == "(any)" else role,
        min_confidence=conf or None,
        asset_like=(asset if "*" in asset else f"*{asset}*") if asset else None,
        mine=mine,
    )
    st.caption(f"{len(rows)} item(s), highest confidence first")
    df = _df(
        rows,
        [
            "item_type",
            "item_id",
            "asset",
            "title",
            "summary",
            "confidence",
            "status",
            "assigned_role",
            "assigned_to",
        ],
    )
    if df.empty:
        st.info("Nothing to review with these filters.")
        return
    picked = st.dataframe(
        df, hide_index=True, on_select="rerun", selection_mode="multi-row", key="queue_table"
    )
    sel = [rows[i] for i in picked.selection.rows] if picked and picked.selection else []
    a, b = st.columns(2)
    if len(sel) == 1 and a.button("Open selected item"):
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
    st.title("Review item")
    current = st.session_state.get("item")
    with st.expander("Open by id", expanded=current is None):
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
    c[2].metric("Assigned", f"{row.get('assigned_role') or '-'}: {row.get('assigned_to') or '-'}")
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
        st.dataframe(_df(d["alternatives"]), hide_index=True)
    if d.get("samples"):
        st.markdown("**Sample values (masked)**")
        st.dataframe(_df(d["samples"]), hide_index=True)
    if d.get("dry_run"):
        dr = d["dry_run"]
        rate = dr["fail_rate"]
        st.markdown(
            f"**Dry run:** would fail {rate:.1%} of rows today ({dr['rows_failed']} of {dr['rows_checked']})"
            if rate is not None
            else "**Dry run:** not run"
        )
        if dr["samples"]:
            st.dataframe(_df(dr["samples"]), hide_index=True)
    if d.get("variants"):
        st.markdown("**Variants side by side**")
        st.dataframe(_df(d["variants"]), hide_index=True)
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
        st.dataframe(
            _df(
                d["history"],
                ["version", "status", "proposed_by", "proposed_at", "reviewer", "reviewed_at", "review_note"],
            ),
            hide_index=True,
        )


def asset_view() -> None:
    m = _model()
    st.title("Asset")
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
    st.dataframe(
        _df(
            a["columns"],
            ["column_name", "business_name", "description", "semantic_type", "status", "confidence"],
        ),
        hide_index=True,
    )
    _run_button(m, "gaia-core-infer-meanings", "Re-run column meanings")
    st.subheader("Lineage neighbours")
    st.json(a["lineage"])
    if "rules" in a:
        st.subheader("Rules")
        st.dataframe(
            _df(
                a["rules"],
                ["rule_type", "column_name", "severity", "status", "dryrun_fail_rate", "description"],
            ),
            hide_index=True,
        )
        st.subheader("Latest scores")
        st.dataframe(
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
        st.dataframe(
            _df(a["incidents"], ["opened_at", "status", "summary", "likely_cause", "suggested_action"]),
            hide_index=True,
        )


def quality() -> None:
    m = _model()
    st.title("Quality")
    c = st.columns(2)
    with c[0]:
        _run_button(m, "gaia-dq-draft", "Draft quality rules")
    with c[1]:
        _run_button(m, "gaia-dq-run", "Run approved rules")
    q = m.quality()
    if q["trend"]:
        frames = [
            pd.DataFrame(p, columns=["scored_at", "overall"]).assign(asset=a) for a, p in q["trend"].items()
        ]
        st.line_chart(pd.concat(frames).pivot_table(index="scored_at", columns="asset", values="overall"))
    st.subheader("Latest rule results")
    st.dataframe(
        _df(q["results"], ["asset_id", "rule_id", "passed", "rows_checked", "rows_failed", "fail_rate"]),
        hide_index=True,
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
    st.title("Run")
    if not m.can_run_jobs():
        st.info("Engineers and admins start GAIA's jobs. They also run on their own schedule.")
    else:
        st.caption(
            "Each one runs as a Databricks job in the background. Results show up in the queue and screens."
        )
        for j in m.runnable_jobs():
            c = st.columns([3, 1])
            c[0].markdown(f"**{j.label}**  \n{j.what}")
            if c[1].button("Run now", key=f"run_{j.job}"):
                _start(m, j.job, j.label)
    st.subheader("Recent runs")
    st.dataframe(_df(m.recent_runs(), ["job", "status", "started_at", "ended_at", "error"]), hide_index=True)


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
    st.title("Mapping workbench")
    projects = m.mapping_projects()
    if m.can_run_jobs():
        with st.expander("New mapping project", expanded=not projects):
            _new_mapping_project(m)
    if not projects:
        if not m.can_run_jobs():
            st.info("No mapping projects yet. An engineer creates them here.")
        return
    c = st.columns(2)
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
    st.dataframe(_df(rows), hide_index=True)
    st.subheader("Join plan")
    st.dataframe(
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
    st.title("KPI library")
    _run_button(m, "gaia-kpi-discover", "Find KPIs now")
    lib = m.kpi_library()
    st.subheader("Certified KPIs")
    st.dataframe(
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
            st.dataframe(_df(variants), hide_index=True)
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
    st.dataframe(_df(lib["publications"]), hide_index=True)


def settings() -> None:
    m = _model()
    st.title("Settings")
    s = m.settings()
    st.subheader("Installed modules")
    st.dataframe(
        _df(s["installed"], ["module", "version", "status", "migration_version", "installed_at"]),
        hide_index=True,
    )
    st.subheader("Roles")
    st.dataframe(_df(s["roles"], ["principal", "role", "scope_pattern", "created_by"]), hide_index=True)
    if m.is_admin():
        with st.form("add_role"):
            c = st.columns(3)
            who = c[0].text_input("User or group")
            role = c[1].selectbox("Role", [r.value for r in Role])
            scope = c[2].text_input("Scope (pattern)", "*")
            if st.form_submit_button("Grant role") and who:
                _guard(m.add_role, who, role, scope)
    c1, c2 = st.columns(2)
    c1.subheader("Scope")
    c1.json(s["scope"])
    c1.subheader("Review thresholds")
    c1.json(s["thresholds"])
    c2.subheader("Model endpoints")
    c2.json(s["endpoints"])
    c2.subheader("Token budgets")
    c2.json(s["budgets"])
    c2.subheader("Publishing")
    c2.json(s["publish"])
    st.caption("Scope, thresholds and endpoints come from gaia.yaml; change them there and redeploy.")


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
}
PAGES: dict[str, Any] = {}


def render(name: str) -> None:
    """One screen on its own (tests use this through AppTest)."""
    _RUN.clear()
    SCREEN_FNS[name]()


def main() -> None:
    st.set_page_config(page_title="GAIA", layout="wide")
    _RUN.clear()
    try:
        visible = _model().screens()
    except PermissionError as e:
        st.error(str(e))
        return
    for name in visible:
        fn = SCREEN_FNS[name]
        PAGES[name] = st.Page(fn, title=name, url_path=name.lower().replace(" ", "-"), default=name == "Home")
    st.navigation([PAGES[n] for n in visible]).run()
