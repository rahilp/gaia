"""Systems to connect (D-208), on the first step of Pipelines: what a system is, how it can be read, and what each
person does next. The form has no field for a login."""

from __future__ import annotations

import html
from typing import Any

import pandas as pd
import streamlit as st

from gaia.ui import job_status, redraw
from gaia.ui import screens as ui
from gaia.ui.browse import chip, mono, panel_head
from gaia.ui.model import WAITING, AppModel
from gaia.ui.steps import fill, loads, meta, nothing, text

e = html.escape

AUTO, TEAM = "", "team"
KEEP = {
    "Latest rows": "latest",
    "Every version": "history",
    "Only add new rows": "add",
}
COLUMNS = ["database", "schema", "table", "keys", "changed_by", "keep", "deleted_when", "lands_as"]
SHOWN = {  # what each kind of system needs to know about a table
    "database": COLUMNS,
    "mounted": COLUMNS,
    "app": ["table", "keep", "lands_as"],
    "report": ["table", "keys", "keep", "lands_as"],
    TEAM: ["database", "schema", "table", "keys", "changed_by", "lands_as"],
}


def panel(m: AppModel) -> None:
    rows = m.systems()
    asked = st.session_state.pop("connect_open", None)
    if asked is not None and m.can_connect():  # opened from a goal or from choosing tables (D-218)
        _open(m, None, asked)
    with st.container(key="panel_rows_systems"):
        head = panel_head("systems", "Systems to connect", "Data that isn't in Databricks yet")
        if m.can_connect() and head.button("Connect a system", key="sys_new", icon=":material/add:"):
            _open(m, None)
        if not rows:
            nothing(
                "systems",
                "None yet. Gaia drafts the setup for systems Databricks has a ready-made connector for, and writes "
                "a handoff for the rest.",
            )
            return
        with st.container(key="thead_psrc_sys"):
            st.markdown(
                '<div class="rowk"><div>System</div><div>How it arrives</div><div>Lands in</div><div></div></div>',
                unsafe_allow_html=True,
            )
        for r in rows:
            _row(m, r)


def _row(m: AppModel, r: dict[str, Any]) -> None:
    sid = str(r["system_id"])
    n = len(loads(r["landing_json"], []))
    how = "Your data team" if r["connector"] == TEAM else m.connector_name(str(r["connector"]))
    what = str(r["system"] or "")
    if what.lower() == str(r["name"]).lower() or what.lower() in how.lower():  # said already beside it
        what = ""
    with st.container(key=f"prow_job_src_{sid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<div class="rowk"><div><b>{e(str(r["name"]))}</b><span class="gaia-meta">{e(what)}'
            f"</span></div><span>{e(how)}</span>{mono(r['lands_in'])}<span>{chip(*r['state'])}</span></div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        box = st.container(key=f"small_src_{sid}", width="content")
        if box.button("Review" if r["status"] in WAITING else "Open", key=f"sys_{sid}"):
            ui._open_item("source_system", sid)
    more = r.get("can_create") or r.get("arrived") or r.get("pr_url") or r.get("problem")
    whole = not n and r["state"][0] == "Set up"
    if not (more or whole):
        return
    with st.container(key=f"pad_{sid}"):
        if r.get("problem"):
            st.warning(str(r["problem"]), icon=":material/error:")
        if r.get("can_create"):
            _create(m, r)
        if r.get("arrived"):
            meta(f"{r['arrived'][0]} of {r['arrived'][1]} tables are in Databricks.")
        elif whole:
            meta("It copies whole schemas, so Gaia can't say how many tables to expect.")
        if r.get("pr_url"):
            st.link_button("Open the pull request", str(r["pr_url"]), icon=":material/open_in_new:")


def _create(m: AppModel, r: dict[str, Any]) -> None:
    sid = str(r["system_id"])
    if not m.can_connect():
        return
    mine = m.two_to_release() and str(r.get("reviewer") or "").lower() == m.actor.name.lower()
    git = m.g.cfg.pipelines.deploy_mode() != "gaia"
    with st.container(horizontal=True, vertical_alignment="center"):
        if st.button(
            "Open the pull request"
            if git
            else "Try again"
            if r.get("problem")
            else "Create it in Databricks",
            key=f"sysgo_{sid}",
            disabled=mine,
        ):
            missing = not git and m.connection_seen(str(r.get("connection_name") or "")) is False
            st.session_state[f"sysmiss_{sid}"] = missing
            if not missing:
                _go(m, sid)
        meta(
            "You approved the setup, so a different engineer has to create it."
            if mine
            else "Sign in to the connection in Databricks first. Open the setup for the steps."
            if r.get("connection_name")
            else "Open the setup for the steps to do first."
        )
    if st.session_state.get(f"sysmiss_{sid}") and not mine:  # said now, not after the job has waited its turn
        st.warning(
            f"Gaia finds no connection {ui._plain(str(r['connection_name']))} in Databricks, so nothing was started. An admin "
            "adds it and signs in there, then runs the grants listed in the setup. Then press the button again."
        )
        if st.button("It's there, start it anyway", key=f"sysany_{sid}"):
            _go(m, sid)


def _go(m: AppModel, sid: str) -> None:
    st.session_state.pop(f"sysmiss_{sid}", None)
    ui._run().clear()
    ui._pipe_request(m, sid, "connect", {}, "Approved. Gaia is carrying it out.")


# -- the form ------------------------------------------------------------------------------------------------
def ask(m: AppModel) -> None:
    """The empty form, over whatever page is open."""
    _open(m, None)


def _open(m: AppModel, row: dict[str, Any] | None, system: str = "") -> None:
    ss = st.session_state
    for k in [k for k in ss if str(k).startswith("sf_")]:
        del ss[k]
    req = loads((row or {}).get("request_json"), {}) or {}
    words = {v: k for k, v in KEEP.items()}
    ss["sf_rows"] = [
        {**t, "keys": ", ".join(t.get("keys") or []), "keep": words.get(t.get("keep"), "Latest rows")}
        for t in req.get("tables") or []
    ]
    if system:
        ss["sf_system"] = system
    _form(m, req)


def _clean(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Typed rows without the empty ones; an empty cell is None or NaN."""
    out = []
    for r in rows:
        c = {k: str(v).strip() for k, v in r.items() if isinstance(v, str) and v.strip()}
        if set(c) - {"keep"}:
            out.append(c)
    return out


def _suggest(m: AppModel, name: str) -> None:
    """Fill in where the tables land and the connection's name from the system's name. What the person typed there
    themselves stays."""
    said = m.suggest_landing(name)
    fill("sf_lands", said["lands_in"])
    fill("sf_conn", said["connection"])


@st.dialog("Connect a system", width="large", on_dismiss=redraw.closed("sf_"))
def _form(m: AppModel, req: dict[str, Any]) -> None:
    known = m.connectors()
    text(
        "Tell Gaia what it is and what to copy. Don't type a password or key here: the login goes into Databricks."
    )
    a, b = st.columns(2)
    name = a.text_input(
        "Name", req.get("name", ""), key="sf_name", placeholder="Claims database", disabled=bool(req)
    )
    system = b.text_input(
        "What kind of system is it?",
        req.get("system", ""),
        key="sf_system",
        placeholder="Oracle, Salesforce, an in-house app",
    )
    if not req:
        _suggest(m, name)
    guess = m.match_system(system)
    ways = [AUTO, *known, TEAM]
    labels = {AUTO: "Let Gaia decide", TEAM: "My data team brings it in"}
    way = st.selectbox(
        "How to connect it",
        ways,
        ways.index(req["connector"]) if req.get("connector") in ways else 0,
        format_func=lambda x: labels.get(x) or known[x].name,
        key="sf_way",
    )
    c = known.get(way) or (guess.connector if way == AUTO and guess.sure else None)
    if way == AUTO and system.strip():
        _verdict(guess)
    kind = c.kind if c else TEAM
    a, b = st.columns(2)
    lands_in = a.text_input(
        "Where the tables land",
        req.get("lands_in", ""),
        key="sf_lands",
        placeholder="catalog.schema",
        help="A schema for raw copies. Keep it apart from tables people already use. If it isn't there yet, the "
        "setup says who creates it.",
    )
    connection = ""
    if c and kind != "mounted":
        connection = b.text_input(
            "Name of the connection in Databricks",
            req.get("connection", ""),
            key="sf_conn",
            placeholder="claims_db",
            help="It doesn't have to exist yet. An admin creates it and signs in there.",
        )
    jar = (
        st.text_input("Driver file", req.get("jar_path", ""), key="sf_jar", placeholder="/Volumes/…/NQjc.jar")
        if c and c.needs_jar
        else ""
    )
    method = "schedule"
    if c and c.change_log:
        how = st.radio(
            "How to read it",
            ["schedule", "change_log"],
            1 if req.get("method") == "change_log" else 0,
            format_func=lambda x: {
                "schedule": "Look for changed rows on a schedule",
                "change_log": "Follow the database's change log",
            }[x],
            key="sf_method",
            help="The change log catches deleted rows, but a second pipeline runs all day.",
        )
        method = str(how)
    rows = _tables(kind, c.thing if c else "table")
    cron, zone = req.get("schedule") or "0 0 5 * * ?", req.get("timezone") or job_status.zone().key
    if c:
        a, b = st.columns(2)
        crons = list(dict.fromkeys([cron, *ui.SCHEDULES]))
        cron = a.selectbox(
            "How often",
            crons,
            0,
            format_func=lambda x: ui.SCHEDULES.get(x, _words(x)),
            key="sf_cron",
            accept_new_options=True,
            help="Pick one, or type a Quartz cron expression.",
        )
        zone = b.selectbox(
            "Time zone",
            list(dict.fromkeys([zone, *ui.TIMEZONES])),
            0,
            key="sf_tz",
            accept_new_options=True,
        )
    note = req.get("note", "")
    if not c:
        note = st.text_area(
            "What the data team should know",
            note,
            key="sf_note",
            placeholder="Who owns it, how people get data out of it today, how fresh it has to be",
        )
    if not st.button("Draft the setup", type="primary", key="sf_go"):
        return
    raw = {
        "name": name,
        "system": system,
        "connector": way,
        "connection": connection,
        "lands_in": lands_in,
        "method": method,
        "tables": [{**r, "keep": KEEP.get(r.get("keep", ""), "latest")} for r in _clean(rows)],
        "schedule": cron,
        "timezone": zone,
        "jar_path": jar,
        "note": note,
    }
    try:
        with st.spinner("Checking…"):
            row = m.draft_system(raw)
    except Exception as x:  # what to fix; everything typed stays
        found = getattr(x, "problems", None) or [ui._err(x)]
        st.error("\n".join(f"- {p}" for p in found[:12]) + _more(len(found) - 12))
        return
    ui._run().clear()
    if req:  # changed on its own page: Back and Approve still go to where that was opened from
        st.rerun()
    ui._open_item("source_system", str(row["system_id"]))


def _more(n: int) -> str:
    return f"\n- and {n} more like these" if n > 0 else ""


def _words(cron: str) -> str:
    from gaia.services import schedules as sched

    said = sched.words({"cron": cron, "timezone": ""})
    return cron if sched.describe(cron)["kind"] == "custom" else said


def _verdict(g: Any) -> None:
    if g.connector and g.sure:
        st.info(f"Databricks has a ready-made connector for {g.connector.name}. Gaia drafts the setup.")
    elif g.connector:
        st.warning(
            f"This may be {g.connector.name}. If it is, choose it above. If not, choose your data team."
        )
    elif g.by_hand:
        st.info(
            f"Databricks has a ready-made connector for {g.by_hand}, but Gaia doesn't draft it. Gaia writes a handoff "
            "for the engineer who sets it up."
        )
    else:
        st.info(
            g.say
            or "Gaia knows no ready-made connector for this. It writes a handoff for your data team instead."
        )


def _tables(kind: str, thing: str) -> list[dict[str, Any]]:
    """The rows as they are typed. Another kind of system needs other columns, so the grid is made again then,
    with what was typed so far."""
    ss = st.session_state
    if ss.get("sf_kind") != kind:
        ss["sf_kind"], ss["sf_seed"] = kind, ss["sf_rows"]
    st.markdown(f"**{thing[:1].upper() + thing[1:]}s to copy**")
    from gaia.services.pipelines.connect import WHOLE_KINDS, WHOLE_SCHEMA

    meta("You can paste rows from a spreadsheet." + (f" {WHOLE_SCHEMA}" if kind in WHOLE_KINDS else ""))
    col = st.column_config
    first = {"mounted": "Foreign catalog", "report": "Report address", "app": thing[:1].upper() + thing[1:]}
    seed = pd.DataFrame(ss["sf_seed"], columns=COLUMNS).astype(object)
    grid = st.data_editor(
        seed.where(seed.notna(), ""),  # an empty cell with None in it shows the word
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=f"sf_grid_{kind}",
        column_order=SHOWN[kind],
        column_config={
            "database": col.TextColumn(first["mounted"] if kind == "mounted" else "Database", default=""),
            "schema": col.TextColumn("Schema", default=""),
            "table": col.TextColumn(first.get(kind, "Table") if kind != "mounted" else "Table", default=""),
            "keys": col.TextColumn(
                "Key columns", help="What makes a row unique. Separate them with commas.", default=""
            ),
            "changed_by": col.TextColumn(
                "Changed-at column",
                help="A date or number that goes up whenever a row changes.",
                default="",
            ),
            "keep": col.SelectboxColumn("Keep", options=list(KEEP), default="Latest rows"),
            "deleted_when": col.TextColumn(
                "Deleted when",
                help="A condition that marks a deleted row, like is_deleted = true.",
                default="",
            ),
            "lands_as": col.TextColumn(
                "Name in Databricks", help="Empty: Gaia makes one from the table's name.", default=""
            ),
        },
    )
    rows = [{str(k): v for k, v in r.items()} for r in grid.to_dict("records")]
    ss["sf_rows"] = _clean(rows)
    return rows


# -- the review page -----------------------------------------------------------------------------------------
def details(m: AppModel, ro: bool, item_id: str, d: dict[str, Any]) -> None:
    s = d["system"]
    ui._part("What each person does")
    for i, x in enumerate(s["steps"], start=1):
        st.markdown(f"{i}. **{x['who']}:** {x['what']}")
        if x["sql"]:
            st.code(x["sql"], language="sql")
    if s["warnings"]:
        ui._part("Good to know")
        st.markdown("\n".join(f"- {w}" for w in s["warnings"]))
    ui._part("Tables")
    st.dataframe(pd.DataFrame(s["tables"]).fillna(""), hide_index=True, width="stretch")
    ui._part("The setup")
    for f, body in s["files"].items():
        with st.expander(f):
            st.code(body, language="yaml" if f.endswith(".yml") else "markdown")
    ui._download(
        st,
        "Download the files (.zip)",
        lambda: m.download_system(item_id),
        f"{item_id.split(':')[-1]}.zip",
        "application/zip",
        icon=":material/download:",
        key=f"syszip_{item_id}",
    )
    if not ro and m.can_connect() and st.button("Change it", key="sys_change", icon=":material/edit:"):
        _open(m, d["row"])
