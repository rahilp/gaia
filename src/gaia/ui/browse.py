"""Tables and Jobs: what Gaia knows about each table, and the work it does on its own (D-176)."""

from __future__ import annotations

import html
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

import streamlit as st

from gaia.domain import rule_words
from gaia.services import items
from gaia.services.meanings import NOT_READ
from gaia.services.review import could_not_run
from gaia.ui import desk, layout, need, redraw
from gaia.ui import screens as ui
from gaia.ui.model import AppModel

e = html.escape
LOW_SCORE = 0.9
TIMES_SECONDS = 600  # how long a session keeps the jobs' schedules it read


ENDED = {"manual": "Turned on again by hand", "expired": "Turned on again by itself, the time was up"}


def windows_table(windows: list[dict[str, Any]]) -> str:
    """When masking was turned off and on again, for Settings and the audit log."""
    rows = []
    for w in windows:
        off = str(w.get("state")) == "off"
        what = "Turned off" if off else ENDED.get(str(w.get("ended_reason")), "Turned on again")
        until = ui._near(w["expires_at"]) if off and w.get("expires_at") else ""
        cells = (ui._near(w.get("recorded_at")), what, w.get("actor"), w.get("reason"), until)
        rows.append([e(str(x or "")) for x in cells])
    return html_table(["When", "Masking", "Who", "Why", "Until at most"], rows)


def html_table(heads: Sequence[str], rows: Iterable[Sequence[str]], *, right: Iterable[int] = ()) -> str:
    """A plain table; cells are HTML. ``right``: the columns that hold numbers."""
    num = set(right)

    def cell(tag: str, i: int, x: str) -> str:
        return f"<{tag}{' class=num' if i in num else ''}>{x}</{tag}>"

    return (
        '<div class="gt"><table><thead><tr>'
        + "".join(cell("th", i, e(h)) for i, h in enumerate(heads))
        + "</tr></thead><tbody>"
        + "".join("<tr>" + "".join(cell("td", i, x) for i, x in enumerate(r)) + "</tr>" for r in rows)
        + "</tbody></table></div>"
    )


def chip(word: str, cls: str = "") -> str:
    return f'<span class="gaia-chip {cls}">{e(word)}</span>'


def status_chip(status: Any) -> str:
    s = str(status or "")
    word = ui.ITEM_STATUS.get(s, s.replace("_", " ").capitalize())
    if s in ("proposed", "needs_owner"):
        word = "Waiting"
    cls = {"approved": "hi", "published": "hi", "proposed": "mid", "needs_owner": "mid", "rejected": "lo"}
    return chip(word, cls.get(s, ""))


def not_read(c: dict[str, Any]) -> bool:
    return c.get("status") == "ai_failed" and c.get("rationale") == NOT_READ


def mono(x: Any) -> str:
    return f'<span class="mono">{e(str(x or ""))}</span>'


def panel_head(key: str, title: str, sub: str = "") -> Any:
    """A panel's first line: its title, and a place at the right end for buttons."""
    head = st.container(
        key=f"panelhead_{key}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    )
    head.markdown(
        f'<div class="panel-title">{e(title)}</div>' + (f'<div class="panel-sub">{sub}</div>' if sub else ""),
        unsafe_allow_html=True,
        width="content",
    )
    return head.container(horizontal=True, width="content", vertical_alignment="center")


# Tables -----------------------------------------------------------------------------------------------------
def tables() -> None:
    from gaia.ui.intent import lens, lens_banner

    m = ui._model()
    ui._header("Tables", "Pick a table to see what it means, how good its data is and where it comes from.")
    assets = m.assets()
    if not assets:
        st.info(
            "No tables yet. Start **Find and describe tables** on the Meanings page."
            if m.can_run_jobs()
            else "No tables yet. They show here once an admin has chosen them and Gaia has read them."
        )
        return
    goal = ui._from_goal("Asset")
    ss = st.session_state
    focus = lens(m)
    if goal["_fresh"]:
        ss.pop("asset_open", None)
    want = goal.get("asset") if goal["_fresh"] and goal.get("asset") in assets else None
    found = ss.get("asset_open")  # picked in the search: listed even outside the focused goal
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
        ss["asset_pick"] = want
    first = _back_and_forth(assets)
    aid = str(ss["asset_pick"])
    layout.name_address("asset", {"table": aid} if first else None)
    ui._crumb(ui._short(aid))
    names, scores = m.table_names(), m.table_scores()
    left, right = st.columns([1, 3.35], gap="medium")
    with left:
        _table_list(m, assets, aid, names, scores)
    with right:
        _one_table(m, aid, names.get(aid, ""), scores.get(aid))


def _back_and_forth(assets: list[str]) -> bool:
    """The browser's Back goes to the table someone looked at before, not to the page before Tables (D-263). The
    address names the table from the second one on: naming the first here would add a step Back can't get past.
    Returns whether this is such a first one, which the browser then names by itself."""
    ss = st.session_state
    said, now = st.query_params.get("table"), ss.get("asset_pick")
    chosen = now in assets and now != ss.get("_table_drawn")  # in the list or the search, just now
    if ss.get("_page_drawn") != "asset":
        if said in assets and not chosen:
            now = said
        ss["_table_first"], ss["_table_url"] = None if said else (now if now in assets else assets[0]), said
    elif said != ss["_table_url"] and not chosen:  # Back or Forward
        now, ss["_table_url"] = said or ss["_table_first"], said
    ss["asset_pick"] = now = now if now in assets else assets[0]
    if now != (said or ss["_table_first"] or now):
        st.query_params["table"] = ss["_table_url"] = now
    ss["_table_drawn"] = now
    return not said and ss.get("_page_drawn") != "asset"


def told_apart(assets: list[str], names: dict[str, str]) -> dict[str, str]:
    """What each table is called in a list. Tables with the same name also say the part of their full name that
    tells them apart."""
    out = {a: names.get(a) or a.split(".")[-1] for a in assets}
    same: dict[str, list[str]] = {}
    for a, name in out.items():
        same.setdefault(name.lower(), []).append(a)
    for group in (g for g in same.values() if len(g) > 1):
        parts = [a.split(".") for a in group]
        if len({len(p) for p in parts}) == 1:
            differs = [i for i in range(len(parts[0])) if len({p[i].lower() for p in parts}) > 1]
            # one part that is different everywhere, the schema before the table, or else all that differ
            one = next(
                (i for i in (1, 2, 0) if i in differs and len({p[i] for p in parts}) == len(parts)), None
            )
            tell = [[p[one]] if one is not None else [p[i] for i in differs] for p in parts]
        else:
            tell = parts
        for a, t in zip(group, tell, strict=True):
            out[a] += f" ({'.'.join(t)})"
    return out


def _table_list(
    m: AppModel, assets: list[str], aid: str, names: dict[str, str], scores: dict[str, float]
) -> None:
    ss = st.session_state

    def pick(a: str) -> None:
        ss["asset_pick"] = a

    with st.container(key="panel_rows_tables"):
        with st.container(key="pad_small_tables"):
            ui._keep("asset_find")
            q = st.text_input(
                "Find a table",
                key="asset_find",
                placeholder="Find a table or column",
                label_visibility="collapsed",
                icon=":material/search:",
            )
        words = (q or "").lower().split()
        found = [a for a in assets if all(w in f"{a} {names.get(a, '')}".lower() for w in words)]
        by_column = m.columns_like(words)
        found += [a for a in assets if a in by_column and a not in found]
        if not found:
            with st.container(key="prow_tables_none"):
                st.markdown(
                    f"No table or column is called “{e(q or '')}”. The page still shows "
                    f"{e(names.get(aid) or aid.split('.')[-1])}.",
                    unsafe_allow_html=True,
                )
        called = told_apart(assets, names)
        with st.container(key="scroll_tables", gap=None):
            for i, a in enumerate(found[:200]):
                score = scores.get(a)
                bad = " bad" if score is not None and score < LOW_SCORE else ""
                name = called[a]
                with st.container(key=f"pick_{'on_' if a == aid else ''}table_{i}"):
                    st.markdown(
                        f'<div class="rowq"><div><b>{e(name)}</b><span class="mono">{e(ui._short(a))}</span>'
                        + (
                            f'<span class="gaia-meta">Column {e(by_column[a])}</span>'
                            if a in by_column
                            else ""
                        )
                        + "</div>"
                        + (
                            f'<span class="score{bad}" title="Data quality, from the last check">'
                            f"{ui._score(score)}</span>"
                            if score is not None
                            else ""
                        )
                        + "</div>",
                        unsafe_allow_html=True,
                    )
                    st.button(f"Open {name}", key=f"asset_go_{i}", on_click=pick, args=(a,))
        if len(found) > 200:
            with st.container(key="prow_tables_more"):
                st.markdown(f"{len(found) - 200:,} more. Type to narrow the list.")


def _one_table(m: AppModel, aid: str, name: str, score: float | None) -> None:
    own, a = m.owner_of(aid), m.asset(aid, lineage=False)
    info, cols = a["asset"], a["columns"]
    with st.container(key="panel_table"):
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.markdown(
                f'<div class="side-title"><b>{e(name or aid.split(".")[-1])}</b></div>{mono(aid)}',
                unsafe_allow_html=True,
                width="content",
            )
            if m.can_run_jobs():
                act = st.container(horizontal=True, width="content")
                _run_for(m, act, aid, "quality" in m.installed())
        # its name isn't approved yet: the technical one stands there, so say where to give it one
        if draft := None if name else m.name_draft(aid):
            _name_waits(m, aid, draft)
        elif (
            name
            and m.can_describe(aid)
            and st.button("Change the name", key=f"name_change_{aid}", type="tertiary")
        ):
            ui._open_item("table_meaning", aid)
        ui._description_panel(m, aid)
    rows = info.get("row_count_est")
    done = sum(1 for c in cols if c.get("status") in ("approved", "published"))
    owner = str(info.get("owner") or "Unknown")
    facts = [
        ("Business owner", own.owner or "Not set", f"Catalog owner: {owner}"),
        (
            "Rows",
            f"{int(rows):,}" if rows not in (None, "") else "Not counted",
            "At the last read" if rows else "",
        ),
        ("Meanings", f"{done} of {len(cols)}", "approved"),
    ]
    if "rules" in a:
        facts.insert(
            2,
            (
                "Quality",
                ui._score(score) if score is not None else "Checking" if _checking(m, aid) else "Not checked",
                "Gaia is checking it now"
                if _checking(m, aid)
                else "From the last check"
                if score is not None
                else "No check has run",
            ),
        )
    st.markdown(
        '<div class="gaia-facts">'
        + "".join(
            f'<div><span>{e(k)}</span><b title="{e(v)}">{e(v)}</b><small>{e(x)}</small></div>'
            for k, v, x in facts
        )
        + "</div>",
        unsafe_allow_html=True,
    )
    with st.container(key="panel_rows_tabletabs"):
        names = ["Columns", *(["Quality"] if "rules" in a else []), "Where it comes from"]
        tab = dict(zip(names, st.tabs(names), strict=True))
        with tab["Columns"]:
            _columns(m, aid, cols)
        if "rules" in a:
            with tab["Quality"]:
                _quality(m, aid, a)
        with tab["Where it comes from"], st.container(key="pad_lineage"):
            # last: Databricks takes seconds to say it, and the rest of the table needn't wait
            ui._asset_lineage({"lineage": m.asset_lineage(aid)})


def _name_waits(m: AppModel, aid: str, draft: dict[str, Any]) -> None:
    with st.container(horizontal=True, vertical_alignment="center", key=f"name_waits_{aid}"):
        st.markdown(
            f"Gaia suggests the name <b>{e(str(draft['business_name']))}</b>. It waits for approval.",
            unsafe_allow_html=True,
            width="content",
        )
        may = m.review.may(m.actor, draft, "table_meaning", "approve")
        if st.button(
            "Approve or change the name" if may else "See why", key=f"name_open_{aid}", type="tertiary"
        ):
            ui._open_item("table_meaning", str(draft["asset_id"]))


def _checking(m: AppModel, aid: str) -> bool:
    """Whether a quality check that covers this table is queued or running."""
    from gaia.ui import job_status

    if not job_status.state(m, "gaia-dq-run").busy:
        return False
    runs = [r.get("params") or {} for r in m.active_jobs() or [] if r["job"] == "gaia-dq-run"]
    return not runs or any(not p.get("asset") or aid in str(p["asset"]).split(",") for p in runs)


def _run_for(m: AppModel, act: Any, aid: str, quality: bool) -> None:
    from gaia.ui import job_status

    job_status.watch(
        m, {j: None for j in ("gaia-core-infer-meanings", *(["gaia-dq-run"] if quality else []))}
    )
    with act.popover("Describe again"):
        st.markdown("Gaia reads this table again and drafts what's missing or changed.")
        again = st.checkbox("Redo approved meanings too", key=f"redo_{aid}")
        if (
            job_status.button(
                m, "gaia-core-infer-meanings", "Describe again", key=f"rerun_{aid}", type="primary"
            )
            and (run := ui._guard(m.run_for_table, "gaia-core-infer-meanings", aid, force=again)) is not None
        ):
            job_status.started(run, "describing the table again")
        job_status.busy_note(job_status.state(m, "gaia-core-infer-meanings"))
    if (
        quality
        and job_status.button(m, "gaia-dq-run", "Check quality", key=f"check_{aid}", where=act)
        and (run := ui._guard(m.run_for_table, "gaia-dq-run", aid)) is not None
    ):
        job_status.started(run, "checking quality")


CLICK_COLUMNS = 80  # a wider table is drawn as plain text, with a list to pick a column from


def _columns(m: AppModel, aid: str, cols: list[dict[str, Any]]) -> None:
    hidden = m.masked_by_gaia(aid)

    def personal(c: dict[str, Any]) -> str:
        said = e(ui.PII_LABEL.get(str(c["pii"]), "No") if c.get("pii") else "Not known")
        mask = hidden.get(str(c["column_name"]).lower())
        return said + (f'<div class="gaia-meta">{e(str(mask["summary"]))}</div>' if mask else "")

    if not cols:
        with st.container(key="pad_columns"):
            st.markdown("Gaia hasn't described this table's columns yet.")
        return
    if n := sum(1 for c in cols if not_read(c)):
        what = "this table" if n == len(cols) else f"{n} of these {len(cols)} columns"
        st.markdown(
            '<div class="gaia-note"><span class="gmi" aria-hidden="true">warning</span><div><b>'
            f"Gaia couldn't read {what}.</b><br>It didn't draft a meaning for what it couldn't read. An engineer "
            "can check that Gaia has access and read the table again.</div></div>",
            unsafe_allow_html=True,
        )
    heads = ["Column", "Meaning", "Description", "Status", "Personal data"]
    lines = [
        (
            mono(c["column_name"]),
            f"<b>{e(str(c.get('business_name') or ''))}</b>",
            e(str(c.get("description") or "")),
            chip("Couldn't read", "lo") if not_read(c) else status_chip(c.get("status")),
            personal(c),
        )
        for c in cols
    ]
    if len(cols) <= CLICK_COLUMNS:  # each row opens its column (D-266)
        with st.container(key="cols_table", gap=None):
            st.markdown(
                '<div class="rowc head">' + "".join(f"<span>{e(h)}</span>" for h in heads) + "</div>",
                unsafe_allow_html=True,
            )
            for i, (c, x) in enumerate(zip(cols, lines, strict=True)):
                with st.container(key=f"pick_col_{i}"):
                    st.markdown(
                        '<div class="rowc">' + "".join(f"<div>{y}</div>" for y in x) + "</div>",
                        unsafe_allow_html=True,
                    )
                    if st.button(f"Open {c['column_name']}", key=f"col_go_{aid}_{i}"):
                        ui._open_item("column_meaning", str(c["meaning_id"]))
        return
    st.markdown(html_table(heads, lines), unsafe_allow_html=True)
    with st.container(key="pad_columns_open"):
        ui._open_picker(
            m, "column_meaning", cols, "meaning_id", lambda r: str(r["column_name"]), f"col_{aid}"
        )


def _quality(m: AppModel, aid: str, a: dict[str, Any]) -> None:
    latest = m.table_results(aid)
    rules = [r for r in a["rules"] if r.get("status") not in ("rejected", "retired")]
    gone = sum(1 for r in a["rules"] if r.get("status") in ("rejected", "retired"))
    if gone:
        with st.container(key="pad_rules_gone"):
            st.markdown(
                f'<div class="gaia-meta">{gone} rejected or retired rule{"" if gone == 1 else "s"} '
                f"{'isn’t' if gone == 1 else 'aren’t'} in this list. Find {'it' if gone == 1 else 'them'} in Data "
                "quality, step Review rules, under Rules already decided.</div>",
                unsafe_allow_html=True,
            )
    if not rules:
        with st.container(key="pad_rules"):
            st.markdown("No quality rules in use for this table.")
        return

    def result(r: dict[str, Any]) -> tuple[str, str, str]:
        x = latest.get(str(r["rule_id"]))
        if x is not None and x.get("rule_version") not in (None, r.get("version")):
            x = None  # it was about the rule before someone changed it
        got = json.loads(x["samples_json"] or "[]") if x is not None and x.get("samples_json") else []
        if could_not_run(r) if x is None else isinstance(got, dict) and got.get("error"):
            return chip("Can't run", "lo"), "", ""
        if x is None:
            return status_chip(r.get("status")), "", ""
        ok = bool(x.get("passed"))
        return (
            chip("Passing", "hi") if ok else chip("Failing", "lo"),
            f"{int(x.get('rows_failed') or 0):,}",
            f"{int(x.get('rows_checked') or 0):,}",
        )

    rules.sort(key=lambda r: bool((latest.get(str(r["rule_id"])) or {"passed": True}).get("passed")))
    st.markdown(
        html_table(
            ["Rule", "Result", "Rows failing", "Rows checked"],
            [(e(rule_words.said(r)), *result(r)) for r in rules],
            right=(2, 3),
        ),
        unsafe_allow_html=True,
    )
    with st.container(key="pad_rules_open"):
        ui._open_picker(
            m,
            "dq_rule",
            rules,
            "rule_id",
            lambda r: rule_words.said(r),
            f"rule_{aid}",
        )
        for x in [i for i in a["incidents"] if i.get("status") not in ("resolved", "dismissed")]:
            said = m.problem_words(x, ui._near)  # an earlier version stored its own words with it
            st.markdown(
                f'<div class="gaia-note"><span class="gmi" aria-hidden="true">warning</span><div><b>'
                f"{e(said.title)}</b><br>{e(said.todo)}</div></div>",
                unsafe_allow_html=True,
            )


# Jobs -------------------------------------------------------------------------------------------------------
def _plans(m: AppModel) -> dict[str, dict[str, Any] | None]:
    """Every scheduled job's schedule, kept for a while: reading them asks the platform job by job."""
    ss = st.session_state
    at, got = ss.get("_job_plans") or (0.0, None)
    if got is None or time.monotonic() - at > TIMES_SECONDS:
        got = m.job_plans()
        ss["_job_plans"] = (time.monotonic(), got)
    return dict(got)


RUN_CHIP = {
    "succeeded": ("Finished", "hi"),
    "failed": ("Failed", "lo"),
    "running": ("Running", "mid"),
    "cancelled": ("Cancelled", ""),
}


NOT_ALL = ("Not all done", "lo")


def run_chip(r: dict[str, Any]) -> tuple[str, str]:
    """How a run ended: (words, color). One that couldn't do part of its work isn't only finished."""
    from gaia.services.job_state import unfinished

    if unfinished(r)[0]:
        return NOT_ALL
    return RUN_CHIP.get(str(r["status"]).lower(), (str(r["status"]).capitalize(), ""))


def took(r: dict[str, Any]) -> str:
    """How long a run took, from its own start and end; nothing when either is missing."""
    import pandas as pd

    a, b = (pd.to_datetime(r.get(k), utc=True, errors="coerce") for k in ("started_at", "ended_at"))
    if pd.isna(a) or pd.isna(b) or b < a:
        return ""
    s = int((b - a).total_seconds())
    return (
        f"took {s}\u00a0s"
        if s < 90
        else f"took {round(s / 60)}\u00a0min"
        if s < 5400
        else f"took {s / 3600:.1f}\u00a0h"
    )


# What a job's own counts say, in words; one it doesn't know reads as its name
RUN_SAYS = {
    "new": "New tables",
    "changed": "Tables whose columns changed",
    "removed": "Tables no longer included",
    "unchanged": "The same as before",
    "profiled": "Tables read",
    "skipped": "Skipped, nothing new in them",
    "kept_existing": "Text someone else wrote, left alone",
    "blocked_by_drift": "Waiting because someone changed it outside Gaia",
    "withdrawn": "Taken out of the catalog",
    "fixes_found": "Fixes found",
    "failed": "Couldn't be done",
    "drifted": "Changed outside Gaia",
    "llm_calls": "Calls to the AI model",
    "ai_failed": "Calls to the AI model that failed",
    "pending_ai": "Left for the next run",
    "assets": "Tables",
    "things": "Kinds of records looked at",
    "sensitive_columns": "Columns with personal data",
    "tables": "Tables looked at",
    "skipped_cached": "Tables that didn't change since the last time",
    "columns_proposed": "Column meanings drafted",
    "columns_inherited": "Column meanings taken over from an approved one",
    "needs_owner": "Drafts with a question for a person",
    "not_read": "Columns that couldn't be read",
    "descriptions_drafted": "Table descriptions drafted",
    "description_calls": "Calls to the AI model for table descriptions",
    "keys_proposed": "Table keys drafted",
    "relationships_proposed": "Links between tables drafted",
    "links_followed": "Meanings changed because of a link between tables",
    "second_opinions": "Drafts checked by a second model",
    "second_opinion_calls": "Calls to the second model",
    "second_disagreed": "Drafts the second model disagreed with",
    "auto_approved": "Drafts approved without a person",
    "budget_exhausted": "Stopped because the limit for AI use was reached",
    "baseline": "Rules drafted from what the data looks like",
    "ai": "Rules drafted by the AI model",
    "replaced_baseline": "Simple rules replaced by a better one",
    "invalid": "Drafts that couldn't run, left out",
    "proposed": "Drafts waiting for a decision",
    "kept_decided": "Already decided, left as they are",
    "dropped": "Drafts left out because today's data shows they are wrong",
    "flagged_high_fail": "Rules that many rows break today",
    "rules": "Rules checked",
    "failed_error": "Rules counted as an error that rows break",
    "queries": "Queries on your data",
    "row_pass_queries": "Queries that checked many rules at once",
    "suggested": "Fixes suggested for rules",
    "corrections": "Corrections drafted",
    "candidates": "Possible problems looked at",
    "incidents": "New problems found",
    "already_open": "Problems that were known already",
    "explained": "Problems explained",
    "explain_failed": "Problems Gaia couldn't explain",
    "rules_proposed": "Rules drafted",
    "notified": "Messages sent",
    "projects": "Mappings looked at",
    "sources_inferred": "Source tables Gaia found by itself",
    "joins_proposed": "Joins drafted",
    "joins_kept": "Joins left as they are",
    "unjoined": "Tables with no join yet",
    "mappings_proposed": "Columns mapped",
    "mappings_kept": "Mapped columns left as they are",
    "unmapped": "Columns with no source yet",
    "blockers": "Things to settle before the code can be written",
    "invalid_expressions": "Formulas that didn't run",
    "repaired": "Fixed by Gaia after a check failed",
    "filters_proposed": "Row filters drafted",
    "precedence_proposed": "Choices drafted of which system wins",
    "grain_mismatches": "Tables where one row means something else than in the new table",
    "schema_changed": "Mappings whose source tables changed",
    "reopened": "Opened again for a decision",
    "generated": "Tables with new code",
    "waiting": "Waiting for something else first",
    "failed_validation": "Code that didn't pass its checks",
    "drafted": "Drafted",
    "checked": "Checked",
    "written": "Results written",
    "nothing_to_match": "Nothing to match",
    "published": "Published",
    "statements": "Queries read",
    "observations": "Calculations found in them",
    "metric_view_measures": "Calculations found in the catalog",
    "kept": "KPIs kept from before",
    "below_min_usage": "Calculations used too rarely to suggest",
    "invalid_sql": "Calculations that couldn't be read",
    "bi_observations": "Reports and dashboards read",
    "bi_notes": "Notes about reports",
    "pipelines": "Pipelines",
    "refused": "Couldn't be drafted",
    "expectations": "Checks drafted for pipelines",
    "dataset_rules": "Rules about a whole table",
    "flagged": "Sources someone has to load first",
    "protected_columns": "Columns already protected",
    "inherited_access": "Access given higher up, which Gaia can't change",
    "decided": "Decided by someone while Gaia worked",
    "turned_down": "Not applied, because it wouldn't work",
    "applied": "Access changes made",
    "back_to_review": "Sent back for a decision",
    "events": "Changes made outside Gaia",
    "started": "Jobs started",
    "retried": "Jobs run again",
    "gave_up": "Jobs Gaia stopped retrying",
    "done": "Done",
    "ok": "Worked",
    "seals_checked": "Seals checked",
    "rows_checked": "Rows of the log checked",
    "unsealed_rows": "Rows of the log not sealed yet",
    "findings": "Problems found in the log",
    "acknowledged": "Problems someone accepted",
    "notices": "Things to know",
    "checks": "Kinds of checks",
    "archived": "Kinds of records archived",
    "history_purged": "Old records deleted",
}
# The same word means something else in these jobs
RUN_SAYS_IN = {
    ("gaia-dq-run", "failed"): "Rules that rows break",
    ("gaia-kpi-discover", "candidates"): "KPIs found",
}


def run_result(r: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    """What a run did: (what, how many, the tables by name). Counts and table names only, never a data value."""
    out: list[tuple[str, str, list[str]]] = []
    got = items.loads(r.get("stats_json"), {})
    for k, v in (got if isinstance(got, dict) else {}).items():
        if k in ("errors", "samples", "messages") or v in (None, 0, False, [], {}, ""):
            continue
        says = RUN_SAYS_IN.get((str(r.get("job")), k)) or RUN_SAYS.get(k) or k.replace("_", " ").capitalize()
        if v is True:
            out.append((says, "Yes", []))
        elif isinstance(v, int | float):
            out.append((says, f"{v:,}", []))
        elif isinstance(v, list | dict):
            names = [x for x in v if isinstance(x, str) and re.fullmatch(r"[\w$-]+(\.[\w$ -]+){2}", x)]
            out.append((says, f"{len(v):,}", names))
    return out


@st.dialog("A run", width="large")
def _run_dialog(m: AppModel, r: dict[str, Any]) -> None:
    """What one run did, how long it took, who asked for it, and what went wrong."""
    from gaia.services.job_state import unfinished, when
    from gaia.ui import job_status

    word, cls = run_chip(r)
    st.markdown(
        f"<b>{e(ui.JOB_TITLES.get(str(r['job']), str(r['job'])))}</b> {chip(word, cls)}",
        unsafe_allow_html=True,
    )
    by = str(r.get("requested_by") or "")
    asked = items.loads(r.get("parameters_json"), {}) or {}
    about = str(asked.get("asset") or asked.get("asset_flag") or "")
    facts = [
        ("Started", job_status.clock(when(r.get("started_at")))),
        ("Ended", job_status.clock(when(r.get("ended_at")))),
        ("Time", took(r).removeprefix("took ")),
        ("Asked for by", "you" if by and m.is_me(by) else by or "Its schedule, or the step before it"),
        ("Only for", about.replace(",", ", ")),
    ]
    st.html(
        "<div class='gaia-facts'>"
        + "".join(f"<div><span>{e(k)}</span><b>{e(v)}</b></div>" for k, v in facts if v)
        + "</div>"
    )
    if r.get("error"):
        st.markdown(ui.md_plain(ui.why_failed(r)))
        with st.expander("The full error"):
            st.code(ui._err(str(r["error"]))[-1500:], language=None, wrap_lines=True)
    did, got = run_result(r), items.loads(r.get("stats_json"), {})
    n, wrong = unfinished(r)
    if not n and isinstance(got, dict):  # a run that failed wrote down what went wrong too
        wrong = [str(x) for x in got.get("errors") or []]
    if did:
        st.markdown(
            html_table(["What it did", "How many"], [[e(a), e(b)] for a, b, _ in did]), unsafe_allow_html=True
        )
        for says, _, names in did:
            if names:
                with st.expander(f"{says}: {len(names)} by name", expanded=len(names) <= 10):
                    st.markdown("\n".join(f"- `{x}`" for x in names[:200]))
    elif str(r["status"]).lower() == "succeeded" and not wrong:
        st.markdown("It found nothing to do.")
    elif str(r["status"]).lower() == "running":
        st.markdown("It is still running. What it did shows here when it is done.")
    if wrong:
        st.markdown(f"**{len(wrong)} thing{'' if len(wrong) == 1 else 's'} couldn't be done**")
        if str(r["job"]) == "gaia-pipe-act":
            st.markdown(
                "Put this right first. Then ask for it again on the Pipelines page, where you approved it."
            )
        else:
            st.markdown("Put this right first. Then run the job again. It only does what is left.")
        st.code("\n".join(ui._err(x) for x in wrong[:20]), language=None, wrap_lines=True)


def _recent(m: AppModel, rows: list[dict[str, Any]]) -> None:
    from gaia.services.job_state import unfinished, when
    from gaia.ui import job_status

    ss = st.session_state
    with st.container(key="panel_rows_recent"):
        panel_head("recent", "Recent runs")
        if not rows:
            with st.container(key="prow_recent_none"):
                st.markdown("No jobs have run yet.")
            return
        n = len(rows) if ss.get("runs_all") else 8
        for i, r in enumerate(rows[:n]):
            word, cls = run_chip(r)
            line = ", ".join(x for x in (job_status.clock(when(r.get("started_at"))), took(r)) if x)
            with st.container(key=f"prow_run_{i}"):
                st.markdown(
                    f'<div class="rowq"><div><b>{e(ui.JOB_TITLES.get(str(r["job"]), str(r["job"])))}</b>'
                    f'<span class="gaia-meta">{e(line)}</span></div>{chip(word, cls)}</div>',
                    unsafe_allow_html=True,
                )
                failed = "What went wrong" if r.get("error") or unfinished(r)[0] else "Details"
                if st.button(failed, type="tertiary", key=f"run_open_{i}"):
                    _run_dialog(m, r)
        if len(rows) > n:
            _more(f"Show {len(rows) - n} more", "runs_more", lambda: ss.update(runs_all=True))


def _more(label: str, key: str, fn: Callable[[], None]) -> None:
    with st.container(key=f"more_{key}"):
        st.button(label, key=key, on_click=fn, type="tertiary")


# Definitions: business rules and the glossary ---------------------------------------------------------------
DEFINITIONS_SUB = "What your business terms and rules mean, so everyone uses the same definition."
FROM = {"All": None, "Columns": "column", "KPIs": "kpi", "Added": "glossary"}
FROM_CHIP = {"column": "Column", "kpi": "KPI", "glossary": "Added"}
TERMS_PAGE = 12


def _page_foot(key: str, n: int, size: int) -> tuple[int, int]:
    """The page to show (start, end), kept in the session."""
    pages = max(1, -(-n // size))
    page = min(int(st.session_state.get(f"{key}_page", 0)), pages - 1)
    return page * size, min(n, (page + 1) * size)


def _draw_foot(key: str, n: int, size: int) -> None:
    ss = st.session_state
    start, end = _page_foot(key, n, size)

    def go(by: int) -> None:
        ss[f"{key}_page"] = start // size + by

    with st.container(
        key=f"tfoot_{key}", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        st.markdown(
            f'<div class="gaia-meta">{start + 1}–{end} of {n:,}</div>',
            unsafe_allow_html=True,
            width="content",
        )
        nav = st.container(horizontal=True, width="content", key=f"small_{key}_pages")
        if start:
            nav.button("Previous page", key=f"{key}_prev", on_click=go, args=(-1,))
        if end < n:
            nav.button("Next page", key=f"{key}_next", on_click=go, args=(1,))


def _segments(where: Any, options: list[str], key: str) -> str:
    box = where.container(key=f"seg_{key}", width="content")
    return str(
        box.segmented_control(
            "Show", options, default=options[0], key=key, label_visibility="collapsed", required=True
        )
        or options[0]
    )


def _chosen(show: str, words: str) -> tuple[str, list[str]]:
    """What the filters hold, read before they are drawn: the title beside them counts what they leave."""
    ss = st.session_state
    return str(ss.get(show) or "All"), str(ss.get(words) or "").strip().lower().split()


def _counted(shown: int, every: int, one: str) -> str:
    said = f"{every:,} {one}{'' if every == 1 else 's'}"
    return said if shown == every else f"{shown:,} of {said}"


def _filter(where: Any, key: str) -> str:
    return (
        str(
            where.text_input(
                "Filter",
                key=key,
                placeholder="Filter",
                label_visibility="collapsed",
                icon=":material/search:",
                width=190,
            )
            or ""
        )
        .strip()
        .lower()
    )


def glossary() -> None:
    m = ui._model()
    head = ui._header("Definitions", DEFINITIONS_SUB, leaf="Glossary")
    rows, edit = m.glossary(), m.can_edit_glossary()
    ss = st.session_state
    if found := ss.pop("glossary_find", None):  # from the search in the top bar
        ss["gl_q"] = found
        ss["gl_page"] = 0
    if edit:
        _term_actions(m, head, rows)
    ui._definitions_switch(m, "Glossary")
    left, right = st.columns([2.1, 1], gap="medium") if edit else (st.container(), None)
    with left.container(key="panel_rows_terms"):
        picked, words = _chosen("gl_kind", "gl_q")
        kind = FROM.get(picked)
        shown = [
            r
            for r in rows
            if (kind is None or r["kind"] == kind)
            and all(
                w
                in " ".join(
                    str(r.get(k) or "") for k in ("term", "definition", "used_in", "synonyms")
                ).lower()
                for w in words
            )
        ]
        tools = panel_head("terms", _counted(len(shown), len(rows), "term"))
        _segments(tools, list(FROM), "gl_kind")
        _filter(tools, "gl_q")
        if not shown:
            with st.container(key="prow_terms_none"):
                st.markdown(
                    "Nothing matches. Clear the filter to see the rest."
                    if rows
                    else "No terms yet. Approve column meanings, certify KPIs, or add a term."
                )
        else:
            start, end = _page_foot("gl", len(shown), TERMS_PAGE)
            same = Counter(
                str(r["term"]).lower() for r in rows
            )  # two alike are told apart by where they are used
            st.markdown(
                html_table(
                    ["Term", "Definition", "Comes from", "Owner"],
                    [
                        (
                            f'<b title="{e(str(r.get("used_in") or ""))}">{e(str(r["term"]))}</b>',
                            e(str(r.get("definition") or ""))
                            + (
                                f'<div class="gaia-meta">Also called {e(str(r["synonyms"]))}</div>'
                                if r.get("synonyms")
                                else ""
                            )
                            + (
                                f'<div class="gaia-meta">{e(str(r["used_in"]))}</div>'
                                if r.get("used_in") and same[str(r["term"]).lower()] > 1
                                else ""
                            ),
                            chip(FROM_CHIP.get(str(r["kind"]), str(r["kind"]))),
                            e(_whose(str(r.get("owner") or ""))),
                        )
                        for r in shown[start:end]
                    ],
                ),
                unsafe_allow_html=True,
            )
            _draw_foot("gl", len(shown), TERMS_PAGE)
    if right is not None:
        with right.container(key="panel_side"):
            st.markdown('<div class="panel-title">Add or change a term</div>', unsafe_allow_html=True)
            n = int(st.session_state.get("gl_saved", 0))  # a saved term leaves an empty form for the next one
            # not a form: what is typed in one never leaves the browser before it is sent, so it can't be kept
            term = ui._typed_in(st.text_input, "Term", key=f"gl_term_{n}")
            definition = ui._typed_in(st.text_area, "Definition", height=90, key=f"gl_definition_{n}")
            syn = ui._typed_in(
                st.text_input,
                "Synonyms (optional)",
                placeholder="another name; an old name",
                key=f"gl_syn_{n}",
            )
            owner = ui._typed_in(st.text_input, "Owner (optional)", key=f"gl_owner_{n}")
            if (
                st.button("Save term", key="gl_save", type="primary", width="stretch")
                and ui._guard(m.save_term, term, definition, syn, owner) is not None
            ):
                st.session_state["gl_saved"] = n + 1
                ui._run().clear()
                ui._done("Term saved.")


def _term_actions(m: AppModel, head: Any, rows: list[dict[str, Any]]) -> None:
    own = [str(r["term"]) for r in rows if r["kind"] == "glossary"]
    if own:
        with head.popover("Remove a term"):
            st.caption(
                "Only terms that people added. Column meanings and KPIs are retired on their own pages."
            )
            pick = st.selectbox("Term", own, index=None, placeholder="Choose a term", key="gl_remove")
            if (
                need.button("Remove term", needs=pick, say="Choose a term first.")
                and ui._guard(m.delete_term, pick) is not None
            ):
                ui._run().clear()
                ui._done("Term removed.")
    with head.popover("Import a CSV"):
        st.caption(
            "Columns: term, definition, and optionally synonyms (separated by ;) and owner. A term already there "
            "is replaced."
        )
        up = st.file_uploader("Glossary CSV", type=["csv"])
        if up is not None and st.button("Import", type="primary"):
            n = ui._guard(m.import_glossary, up.getvalue().decode("utf-8-sig"))
            if n is not None:
                ui._run().clear()
                ui._done(f"Imported {n} terms.")


def _whose(owner: str) -> str:
    return "Gaia" if owner.startswith(("gaia:", "ai:", "rule:")) else owner.split("@")[0]


def formula_fold(r: Mapping[str, Any], open_: bool = False) -> str:
    """The SQL of a business rule, folded away under its sentence: ``open_`` for the person who is asked about it.
    Its inputs are shown as the columns they stand for."""
    from gaia.domain.business_rules import readable

    sql = readable(r.get("expression_sql"), r.get("inputs_json"))
    if not sql:
        return ""
    return f'<details class="fold"{" open" if open_ else ""}><summary>Formula</summary>{mono(str(sql))}</details>'


def _rule_status(r: dict[str, Any]) -> str:
    if r["status"] in ("proposed", "needs_owner"):
        half = "Words to approve" if not r.get("statement_approved_by") else "Formula to approve"
        return chip(half, "mid")
    return status_chip(r["status"])


def rules() -> None:
    m = ui._model()
    head = ui._header("Definitions", DEFINITIONS_SUB, leaf="Business rules")
    ui._definitions_switch(m, "Business rules")
    goal = ui._from_goal("Business rules")
    if goal["_fresh"] and goal.get("text"):
        st.session_state["br_text"] = str(goal["text"])[:2000]
        st.info("Your goal is pasted below under Draft rules. Say where it came from, then draft.")
    every, edit = m.business_rules(), m.can_edit_rules()
    fresh: set[str] = set()
    if edit:
        busy = desk.going(m, "business_rules")
        if head.button(
            "Find in query history",
            key="br_hist",
            help="Conditions people write again and again",
            disabled=busy,
        ):
            says = "Looking for logic that repeats in your queries…"
            desk.start(m, "business_rules", says, lambda _: m.draft_business_rules("query_history"))
        if head.button("Write a rule", key="br_write"):
            _write_rule_dialog(m)
        desk.show(m, "business_rules")
        if saved := st.session_state.pop("br_saved", None):  # typed with its SQL
            fresh = {saved}
            every = sorted(every, key=lambda r: str(r["rule_id"]) != saved)
            st.success(f"Saved {every[0]['name']}. It waits for approval, first in the list below.")
        waits = {str(r["rule_id"]) for r in every if r["status"] in ui.WAITING}
        if (res := desk.result(m, "business_rules")) is not None:
            if not res.proposed or waits & {str(x) for x in res.proposed}:  # not once they're all decided
                ui._draft_result(res)
            said = str(st.session_state.get("br_said") or "")
            if res.proposed:
                fresh |= {str(x) for x in res.proposed}  # first in the list, so nobody has to look for them
                every = sorted(every, key=lambda r: str(r["rule_id"]) not in fresh)
                st.session_state.pop("br_said", None)
                box, sent = st.session_state.pop("br_sent", ("", ""))
                if box and st.session_state.get(box, sent) == sent:  # they are here: it is for the next ones
                    ui._start_again(box)
            elif said:
                why = " ".join(
                    x.rstrip(".") + "." for x in res.skipped[:2]
                )  # such as "No table has a score."
                st.markdown(
                    f'<div class="gaia-meta">Gaia couldn’t turn this into a rule: “{e(said.strip().rstrip("."))}”. '
                    f"{e(why)} Name the table or column it is about, or say which values count, and try again. "
                    "Nothing was saved.</div>",
                    unsafe_allow_html=True,
                )
                if st.button("Change the words", key="br_again"):
                    _write_rule_dialog(m)
    with st.container(key="panel_rows_rules"):
        show, words = _chosen("br_show", "br_q")
        want = {
            "Waiting": ("proposed", "needs_owner"),
            "Approved": ("approved", "published"),
            "Rejected or retired": ("rejected", "retired"),
        }.get(show)
        shown = [
            r
            for r in every
            if (
                want is None
                or r["status"] in want
                or (str(r["rule_id"]) in fresh and r["status"] in ui.WAITING)
            )
            and all(
                w
                in " ".join(
                    str(r.get(k) or "") for k in ("name", "statement", "expression_sql", "inputs_json")
                ).lower()
                for w in words
            )
        ]
        tools = panel_head("rules", _counted(len(shown), len(every), "business rule"))
        _segments(tools, ["All", "Waiting", "Approved", "Rejected or retired"], "br_show")
        _filter(tools, "br_q")
        if not shown:
            with st.container(key="prow_rules_none"):
                st.markdown(
                    "No rule is rejected or retired."
                    if show == "Rejected or retired" and not words
                    else "Nothing matches."
                    if every
                    else "No business rules yet. Write one, or let Gaia draft them from code, notes or query history."
                )
        start, end = _page_foot("br", len(shown), TERMS_PAGE)
        alike = m.rules_written_out(shown[start:end])
        for r in shown[start:end]:
            new = str(r["rule_id"]) in fresh and r["status"] in ui.WAITING
            _rule_row(m, r, new, alike.get(str(r["rule_id"])))
        if again := st.session_state.pop("br_reopen", None):  # the statement was just approved: on to the SQL
            for r in every:
                if str(r["rule_id"]) == again:
                    _rule_dialog(m, r)
        if len(shown) > TERMS_PAGE:
            _draw_foot("br", len(shown), TERMS_PAGE)
    if edit:
        _draft_rules(m, goal)


def _rule_row(m: AppModel, r: dict[str, Any], new: bool = False, alike: list[str] | None = None) -> None:
    rid, uses = str(r["rule_id"]), int(r["uses"] or 0)
    live = r["status"] in (
        "approved",
        "published",
    )  # a rule nobody approved can't be used, so nothing is said
    used = f"Used in {uses} place{'' if uses == 1 else 's'}" if uses else "Not used yet" if live else ""
    if alike:  # they don't follow the rule, so "Not used yet" alone would hide that they have to match it
        used += f"<br>{ui.same_condition_said(alike)}"
    kind = ui.RULE_TYPE.get(str(r["rule_type"]), str(r["rule_type"])).split(" (")[0]
    with st.container(
        key=f"prow_rule_{rid}",
        horizontal=True,
        vertical_alignment="center",
        horizontal_alignment="distribute",
    ):
        st.markdown(
            f'<div class="rowrule"><div><b>{e(str(r["name"]))}</b> {chip("New", "hi") if new else ""} {_rule_status(r)}<p>{e(str(r["statement"]))}</p>'
            + formula_fold(r)
            + f"</div><div>{e(kind)}<br>{used}"
            "</div></div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        if st.container(key=f"small_rule_{rid}", width="content").button("Open", key=f"br_open_row_{rid}"):
            _rule_dialog(m, r)


@st.dialog("Business rule", width="large", on_dismiss=redraw.closed("br_gone_why_"))
def _rule_dialog(m: AppModel, r: dict[str, Any]) -> None:
    ui._rule_card(m, r)


@st.dialog(
    "Write a rule",
    width="large",
    on_dismiss=redraw.closed("br_how", "br_words", "br_said", "br_sql", "br_col_"),
)
def _write_rule_dialog(m: AppModel) -> None:
    how = st.segmented_control(
        "How", ["In your own words", "With SQL"], default="In your own words", key="br_how", required=True
    )
    if how == "With SQL":
        ui._write_business_rule(m)
        return
    words = ui._typed_in(
        st.text_area,
        "What is the rule?",
        key="br_words",
        height=110,
        placeholder="An order is large when its total is 1,000 or more.",
    )
    st.caption(
        "Gaia finds the columns it needs and writes the formula. The rule then waits in the list, where its business "
        "owner approves the words and an engineer approves the formula."
    )
    if need.button(
        "Draft the rule",
        type="primary",
        key="br_words_go",
        needs=words,
        say="Write the rule first.",
        disabled=desk.going(m, "business_rules"),
    ):
        st.session_state["br_said"] = words
        st.session_state["br_sent"] = ("br_words", words)
        desk.start(
            m,
            "business_rules",
            "Writing the formula for your rule…",
            lambda _: m.draft_business_rules("typed", words),
        )
        st.rerun()


def _draft_rules(m: AppModel, goal: dict[str, Any]) -> None:
    with st.container(key="panel_draftrules"):
        st.markdown(
            '<div class="panel-title">Draft rules from code or notes</div><div class="panel-sub">Paste old SQL, a '
            "stored procedure or workshop notes. Gaia drafts the rules it finds, and people approve every one.</div>",
            unsafe_allow_html=True,
        )
        text = ui._typed_in(
            st.text_area,
            "Paste it here",
            height=130,
            key="br_text",
            placeholder="Paste it here",
            label_visibility="collapsed",
        )
        with st.container(horizontal=True, vertical_alignment="center"):
            go = need.button(
                "Draft rules",
                type="primary",
                key="br_draft",
                disabled=desk.going(m, "business_rules"),
                needs=text,
                say="Type or paste something first.",
            )
            kind = st.radio(
                "What is it?",
                ["existing_code", "workshop_notes"],
                format_func=lambda k: {"existing_code": "Code", "workshop_notes": "Notes or a transcript"}[k],
                horizontal=True,
                key="br_kind",
                label_visibility="collapsed",
            )
        if go:
            same = text.strip() == str(goal.get("text") or "")[:2000].strip()
            ref = goal.get("origin_ref") if same else None
            st.session_state["br_sent"] = ("br_text", text)
            desk.start(
                m,
                "business_rules",
                "Reading it and drafting rules…",
                lambda _: m.draft_business_rules(kind, text, ref),
            )
