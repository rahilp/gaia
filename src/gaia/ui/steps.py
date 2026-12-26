"""The steps of each module that aren't a review list: the job behind a step, what its last run did, and what
came of it (D-176). Every panel states what happens next and holds one main button."""

from __future__ import annotations

import difflib
import html
import json
import re
import zlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

import streamlit as st

from gaia.domain import rule_words
from gaia.domain.keys import columns_of
from gaia.domain.rule_words import share
from gaia.domain.scrub import plain_error
from gaia.services.items import ITEM_TYPES
from gaia.services.publish import CORRECT_JOB
from gaia.services.quality import failing, problem_words
from gaia.services.quality.correct import NO_SCHEMA, PREVIEW
from gaia.services.quality.drafting import AlreadyThere, Asks
from gaia.services.quality.origin import NOT_ONE_COLUMN
from gaia.services.quality.problem_words import plain
from gaia.services.semantics.today import outside_words
from gaia.ui import desk, job_status, layout, leaving, need, redraw, rule_rows
from gaia.ui import screens as ui
from gaia.ui.browse import _draw_foot, _filter, _page_foot, chip, html_table, mono, panel_head
from gaia.ui.model import PUBLISH_JOB, AppModel

e = html.escape
LOW_SCORE = 0.9


# Pieces -----------------------------------------------------------------------------------------------------
def text(x: str) -> None:
    """A panel's plain sentence (HTML)."""
    st.markdown(f'<div class="panel-text">{x}</div>', unsafe_allow_html=True)


def title(x: str) -> None:
    st.markdown(f'<div class="panel-title">{e(x)}</div>', unsafe_allow_html=True)


def fill(key: str, value: str) -> None:
    """Put Gaia's suggestion in a text box, and a newer one in its place. What a person typed there stays. An empty box
    is filled again: someone who types on fast interrupts the page before the browser has the suggestion, and the
    browser then sends the empty box back as if it had been emptied."""
    ss = st.session_state
    ours: list[str] = ss.setdefault(f"{key}_ours", [])
    if not (now := ss.get(key)) or now in ours:
        ss[key] = value
        if value and value not in ours:
            ss[f"{key}_ours"] = [*ours, value]


def meta(x: str) -> None:
    st.markdown(f'<div class="gaia-meta">{x}</div>', unsafe_allow_html=True)


def lines(rows: Iterable[tuple[str, Any]]) -> None:
    """Names on the left, values on the right. A value that isn't known is left out."""
    st.markdown(
        '<div class="sumrows">'
        + "".join(
            f"<div><span>{e(k)}</span><b>{f'{v:,}' if isinstance(v, int) else v}</b></div>"
            for k, v in rows
            if v not in (None, "")
        )
        + "</div>",
        unsafe_allow_html=True,
    )


def numbers(key: str, head: str, rows: Iterable[tuple[str, Any]], note: str = "") -> None:
    """What a run did. Nothing is drawn when nothing is known."""
    known = [(k, v) for k, v in rows if v not in (None, "")]
    if not known:
        return
    with st.container(key=f"panel_did_{key}"):
        title(head)
        lines(known)
        if note:
            meta(note)


def totals(rows: Sequence[tuple[str, int, str]]) -> None:
    """Three big numbers in one strip: (label, number, what is counted, singular)."""
    st.markdown(
        '<div class="gaia-facts big">'
        + "".join(
            f"<div><span>{e(k)}</span><b>{n:,} <small>{e(one)}{'' if n == 1 else 's'}</small></b></div>"
            for k, n, one in rows
        )
        + "</div>",
        unsafe_allow_html=True,
    )


def nothing(key: str, says: str) -> None:
    with st.container(key=f"prow_none_{key}"):
        st.markdown(says)


def schedule(m: AppModel, job: str) -> str:
    """When the job runs without anyone starting it. Nothing to say for one that only its button starts."""
    said = job_status.by_itself(m, job)
    if not said:
        return ""
    return "Also runs by itself: " + ", ".join(x[:1].lower() + x[1:] for x in said.split(". ") if x)


def runs_when(m: AppModel, job: str) -> str:
    """The job's schedule inside a sentence, like "every day at 06:00"; empty when it has none or it's paused."""
    from gaia.ui.browse import _plans

    plans = _plans(m)
    if job not in plans:
        return ""
    s = plans[job]
    when = job_status.said(s) if s else "On its own schedule"
    if when in ("By hand", "Paused"):
        return ""
    return f"{when[0].lower()}{when[1:]}"


def start(
    m: AppModel,
    job: str,
    label: str,
    where: Any = None,
    *,
    primary: bool = True,
    wide: bool = False,
    params: dict[str, str] | None = None,
) -> None:
    """The button that starts a job; off while it is queued or running."""
    if job_status.button(
        m,
        job,
        label,
        key=f"wiz_{job}",
        where=where,
        type="primary" if primary else "secondary",
        icon=":material/play_circle:" if primary else None,
        width="stretch" if wide else "content",
    ):
        ui._start(m, job, label, params)


def job_panel(
    m: AppModel,
    job: str,
    head: str,
    says: str,
    label: str,
    then: str = "",
    *,
    allowed: bool = False,
    extra: Any = None,
    params: dict[str, str] | None = None,
) -> None:
    """A step whose action is a job: what it does, its button, where it stands, and when it runs alone."""
    with st.container(key=f"panel_job_{job}"):
        title(head)
        text(says)
        may = allowed or m.can_run_jobs()
        row = st.container(horizontal=True, vertical_alignment="center", key=f"jobrow_{job}")
        if may:
            start(m, job, label, row, params=params)
        s = job_status.line(m, job, row)
        job_status.went_wrong(m, s)
        if s.busy:
            job_status.busy_note(s)
        elif not may:
            st.info("An engineer or admin starts this.")
        job_status.watch(m, {job: None})
        if extra is not None:
            extra()
        foot = "".join(f"<span>{e(x)}</span>" for x in (then, schedule(m, job)) if x)
        if foot:
            st.markdown(f'<div class="panel-foot">{foot}</div>', unsafe_allow_html=True)


def side_job(
    m: AppModel, job: str, head: str, says: str, label: str, *, primary: bool = False, allowed: bool = False
) -> None:
    """The same in a side panel, for a job that mostly runs by itself."""
    with st.container(key="panel_side"):
        title(head)
        text(says)
        if allowed or m.can_run_jobs():
            start(m, job, label, primary=primary, wide=True)
        s = job_status.line(m, job)
        job_status.busy_note(s)
        job_status.watch(m, {job: None})
        meta(e(schedule(m, job)))
        job_status.went_wrong(m, s)


def genie_card(m: AppModel) -> None:
    """The Genie space Gaia keeps from approved work: where it is, what is in it, and how many official KPI
    questions Genie answered the way the official formula does (D-188). Before there is one it says what it
    is waiting for, so nobody has to look for it."""
    try:
        sp = m.genie_space()
    except Exception:  # before the update that adds it has run
        return
    if not sp:
        return
    with st.container(key="panel_genie"):
        title("Ask in Genie")
        if sp["pending"]:
            text(
                "Gaia writes a Genie space from approved work, so people can ask the data questions in "
                f"plain words. There isn't one yet: the link shows up here, and on Home, {m.publish_wait()} "
                "of the first approved meaning or official KPI."
            )
            return
        if sp["removed"] or not sp["url"]:
            text(
                "The Genie space was deleted in Databricks, so Gaia stopped keeping one."
                if sp["removed"]
                else "Gaia couldn't make the Genie space."
            )
            if sp["error"]:
                meta(e(ui._err(str(sp["error"]))[:300]))
            if (
                m.can_run_jobs()
                and st.button("Make it again", key="genie_again", width="stretch")
                and ui._guard(m.genie_again) is not None
            ):
                ui._done(f"Gaia writes it on the next publish run, {m.publish_wait()}.")
            return
        n, k = sp["tables"], sp["kpis"]
        text(
            f"Gaia keeps a Genie space written from approved work: {n:,} table{'' if n == 1 else 's'}"
            + (f" and {k:,} official KPI{'' if k == 1 else 's'}" if k else "")
            + ". People ask it questions in plain words."
        )
        st.link_button("Open in Genie", str(sp["url"]), width="stretch")
        _genie_share(m, sp)
        _genie_areas(sp)
        ck = sp["check"]
        bits = [f"Updated {ui._near(sp['updated_at'])}"]
        if ck and ck["status"] == "running":
            bits.append("Genie is answering the official KPI questions now")
        elif ck and ck["status"] == "done" and ck["questions"]:
            bits.append(
                f"Gaia tested Genie with {ck['questions']:,} question{'' if ck['questions'] == 1 else 's'} about the "
                f"official KPIs: "
                f"{ck['correct']:,} answered right" + ("" if ck["current"] else ", before the latest change")
            )
        meta("<br>".join(e(x) for x in bits))
        if sp["error"]:
            meta(e("The last update didn't go through: " + ui._err(str(sp["error"]))[:300]))
            if (
                m.can_run_jobs()
                and st.button("Try again", key="genie_again", type="tertiary")
                and ui._guard(m.genie_again) is not None
            ):
                ui._done(f"Gaia tries again on the next publish run, {m.publish_wait()}.")
        wrong = (ck or {}).get("wrong") or []
        if ck and ck["status"] == "done" and wrong:
            with st.expander(f"{len(wrong):,} Genie answered differently"):
                for w in wrong[:10]:
                    st.markdown(f"**{e(str(w.get('question') or ''))}**", unsafe_allow_html=True)
                    if w.get("sql"):
                        st.code(str(w["sql"])[:1500], language="sql", wrap_lines=True)
                    else:
                        meta("Genie didn't answer with a query.")
                meta(
                    "An official KPI's meaning or the column meanings it uses may need clearer words. "
                    "Gaia asks again after the next change."
                )


def _genie_share(m: AppModel, sp: dict[str, Any]) -> None:
    """Who can ask the space, and adding a group or a person (D-193). Opening the space and reading the
    tables are two things: this gives the first and says so."""
    with st.popover("Share", icon=":material/group_add:", width="stretch"):
        title("Who can ask")
        shared = [str(x) for x in sp.get("shared_with") or []]
        text(
            "Shared with " + ", ".join(e(x) for x in shared) + "."
            if shared
            else "Not shared yet. Whoever runs Gaia's jobs and workspace admins can open it."
        )
        waiting = [str(x) for x in sp.get("share_pending") or []]
        if waiting:
            meta("Being added now: " + ", ".join(e(x) for x in waiting) + ". It takes a minute or two.")
        if sp.get("share_error"):
            meta(e(str(sp["share_error"])))
        if m.can_share_genie():
            who = st.text_input(
                "Add a group or a person",
                key="genie_share_who",
                placeholder="analysts, or name@company.com",
                help="A group's name as Databricks has it, or the email address a person signs in with. "
                "Separate several with commas.",
            )
            if need.button(
                "Share", key="genie_share", type="primary", needs=who, say="Say who to share it with first."
            ):
                added = ui._guard(m.genie_share, who)
                if added:
                    ui._done("Gaia is adding " + ", ".join(added) + ". It takes a minute or two.")
        else:
            meta("An engineer or admin can add people.")
        meta(
            "They can open the space and ask. Genie answers each person only from tables they can already "
            "read, so someone without access to the data gets no answer. Sharing here gives no access to "
            "data. To take someone off, use Share in the space in Databricks."
        )
        st.caption("Link to send")
        st.code(str(sp["url"]), language=None, wrap_lines=True)


def _genie_areas(sp: dict[str, Any]) -> None:
    """What didn't fit in the space for everything, and each schema's own space when Gaia keeps them (D-192)."""
    areas, out = sp.get("areas") or [], int(sp.get("left_out") or 0)
    if out:
        text(
            f"{out:,} more approved table{'' if out == 1 else 's'} didn't fit in this space. "
            + (
                "Each schema's own space has them."
                if areas
                else "It keeps the tables official KPIs use, then the best described."
            )
        )
    if not areas:
        return
    rows = []
    for a in areas:
        name, n = e(str(a["schema"])), int(a["tables"])
        if a["removed"]:
            rows.append(f"{name}: deleted in Databricks")
        elif not a["url"]:
            rows.append(f"{name}: Gaia couldn't make it")
        else:
            url = html.escape(str(a["url"]), quote=True)
            more = f", {a['left_out']:,} left out" if a["left_out"] else ""
            rows.append(
                f'<a href="{url}" target="_blank" rel="noopener">{name}</a> · {n:,} table{"" if n == 1 else "s"}{more}'
            )
    meta("One space per schema:<br>" + "<br>".join(rows))


def job_and_numbers() -> tuple[Any, Any]:
    left, right = st.columns([3, 2], gap="medium")
    return left, right


# Meanings ---------------------------------------------------------------------------------------------------
def meanings_find(m: AppModel, goal: dict[str, Any]) -> None:
    left, right = job_and_numbers()
    with left:
        job_panel(
            m,
            "gaia-core-discover",
            "Find tables and describe them",
            "Gaia reads the structure, a small masked sample and how people query each table. Then it drafts a "
            "plain meaning for every table and column.",
            "Find and describe tables",
            "You'll find the drafts under Review meanings. Nothing is published until it's approved.",
            extra=lambda: ui._goal_tables_job(m, goal, "gaia-core-infer-meanings", "Describe"),
        )
    did, c = m.last_stats("gaia-core-infer-meanings"), m.item_counts("column_meaning")
    with right:
        numbers(
            "core",
            "What Gaia has found",
            [
                ("Tables Gaia reads", len(m.assets())),
                ("Columns described", c["total"]),
                ("Columns drafted by the last run", did.get("columns_proposed")),
                ("Waiting for you, Gaia is sure", c["high"]),
                ("Waiting for you, Gaia is less sure", c["waiting"] - c["high"]),
                ("Already approved", c["approved"] + c["published"]),
            ]
            if c["total"]
            else [],
        )


def in_catalog(
    m: AppModel,
    key: str,
    heads: Sequence[str],
    rows: list[Sequence[str]],
    empty: str,
    size: int = 8,
    items: list[tuple[str, str]] | None = None,
) -> None:
    """What is in the catalog now, a page at a time. ``items``: what each row is, to open it."""
    opens = list(items or [])
    with st.container(key=f"panel_rows_{key}"):
        head = panel_head(key, "In the catalog now")
        if not rows:
            nothing(key, empty)
            return
        if len(rows) > size:  # a decided one isn't in the list of what waits: here it is found again
            find = _filter(head, f"{key}_find")
            keep = [
                i
                for i, r in enumerate(rows)
                if find in html.unescape(re.sub(r"<[^>]+>", " ", " ".join(r))).lower()
            ]
            rows, opens = [rows[i] for i in keep], [opens[i] for i in keep] if opens else []
            if not rows:
                nothing(key, "Nothing in the catalog matches that.")
                return
        a, b = _page_foot(key, len(rows), size)
        st.markdown(html_table(heads, rows[a:b]), unsafe_allow_html=True)
        if len(rows) > size:
            _draw_foot(key, len(rows), size)
        if opens:
            _open_one(key, rows[a:b], opens[a:b])


def _open_one(key: str, rows: Sequence[Sequence[str]], opens: Sequence[tuple[str, str]]) -> None:
    """Open one of the rows above, to change it or retire it."""
    says = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", " · ".join(r[:2]))).split()) for r in rows]
    with st.container(key=f"small_open_{key}", horizontal=True, vertical_alignment="bottom"):
        pick = st.selectbox(
            "Open one to change it or retire it",
            range(len(says)),
            index=None,
            format_func=lambda i: says[i],
            placeholder="Choose one from the list above",
            key=f"{key}_pick",
        )
        if need.button("Open", key=f"{key}_open", needs=pick is not None, say="Choose one first.") and (
            pick is not None
        ):
            ui._open_item(*opens[pick])


def _what(t: str, r: dict[str, Any]) -> str:
    where = ui._short(r["asset_id"])
    return mono(f"{where}.{r['column_name']}" if t == "column_meaning" else where)


def _says(t: str, r: dict[str, Any]) -> str:
    if t == "table_key":
        cols = ", ".join(columns_of(r))
        if r.get("kind") == "foreign":
            return e(f"Link: {cols} points to {ui._short(r.get('ref_asset'))}")
        return e(f"Key: {cols}")
    return "Table description" if t == "table_description" else e(str(r.get("business_name") or ""))


def meanings_publish(m: AppModel) -> None:
    got = m.to_catalog()
    got["published"].sort(key=lambda x: str(x[1].get("published_at") or ""), reverse=True)
    totals(
        [
            ("Ready to publish", len(got["waiting"]), "item"),
            ("Published", len(got["published"]), "item"),
            ("Could not publish", len(got["failed"]), "item"),
        ]
    )

    def which(t: str, r: dict[str, Any]) -> tuple[str, str]:
        return t, str(r[ITEM_TYPES[t].id_col])

    left, right = st.columns([2, 1], gap="medium")
    with left:
        if got["failed"]:
            with st.container(key="panel_rows_notpublished"):
                panel_head("notpublished", "Could not publish")
                st.markdown(
                    html_table(
                        ["Where", "What", "Why"],
                        failed := [
                            (_what(t, r), _says(t, r), e(ui._err(str(r["publish_error"]))[:300]))
                            for t, r in got["failed"][:50]
                        ],
                    ),
                    unsafe_allow_html=True,
                )
                _open_one("notpublished", failed, [which(*x) for x in got["failed"][:50]])
        in_catalog(
            m,
            "incatalog",
            ["Where", "What", "Published"],
            [(_what(t, r), _says(t, r), e(ui._near(r.get("published_at")))) for t, r in got["published"]],
            "Nothing is in the catalog yet. Approve meanings and Gaia writes them there.",
            items=[which(*x) for x in got["published"]],
        )
    with right:
        auto = m.g.cfg.publish.mode == "auto_on_approve"
        side_job(
            m,
            "gaia-core-publish",
            "Publishing is automatic" if auto else "Publish what's approved",
            "Approved meanings and descriptions become comments in Unity Catalog, and approved keys are declared on the tables. "
            + (
                "Use this when you don't want to wait."
                if auto
                else "They stay in Gaia until someone publishes them."
            ),
            "Publish now",
            primary=not auto and bool(got["waiting"]),
        )
        genie_card(m)


def not_there_yet(m: AppModel) -> str:
    """What was approved and isn't in the catalog, so nobody reads that the two are the same. "" when they are."""
    got = m.to_catalog()
    new, failed = len(got["waiting"]), len(got["failed"])
    if not new and not failed:
        return ""
    is_, it = ("is", "it") if new == 1 else ("are", "them")
    said = f"{new} approved {'item' if new == 1 else 'items'} {is_} not in the catalog yet." if new else ""
    if new and m.g.cfg.publish.mode == "auto_on_approve":
        said += f" Gaia is adding {it}."
    if failed:
        said += (
            f" {failed} could not be published."
            if new
            else f"{failed} approved {'item' if failed == 1 else 'items'} could not be published."
        )
    where = "Publish to the catalog shows why." if failed else f"You see {it} under Publish to the catalog."
    return f"What Gaia published is unchanged. {said} {where}"


def meanings_sync(m: AppModel) -> None:
    changes = m.outside_changes()
    left, right = st.columns([2, 1], gap="medium")
    with left:
        if not changes:
            with st.container(key="panel_nochange"):
                if m.last_finished("gaia-core-drift"):
                    title("Nothing has changed outside Gaia")
                    text(not_there_yet(m) or "What people see in the catalog is what was approved here.")
                else:
                    title("Not checked yet")
                    text(
                        "Gaia compares the catalog with what was approved once a day, or when you ask for it here."
                    )
        elif len(changes) > 1:
            meta(f"{len(changes)} things were changed outside Gaia.")
        for ev in changes[:20]:
            _outside_change(m, ev)
        if len(changes) > 20:
            meta(f"{len(changes) - 20} more. They show here as you answer these.")
    with right:
        side_job(
            m,
            "gaia-core-drift",
            "Check for outside changes",
            "Gaia compares the catalog with what was approved.",
            "Check for outside changes now",
        )


def _outside_change(m: AppModel, ev: dict[str, Any]) -> None:
    row, t, iid = ev["row"], str(ev["entity_type"]), str(ev["entity_id"])
    kind = ui.KIND_LABEL.get(t, t.replace("_", " "))
    name, where = ui._item_title(t, row, row.get("asset_id"))

    def says(text: Any) -> str:
        return e(outside_words(text) or "Nothing").replace("\n", "<br>")

    with st.container(key=f"panel_drift_{ev['drift_id']}"):
        by = str(ev.get("changed_by") or "unknown")
        what = "a KPI" if kind == "KPI" else f"a {kind.lower()}"
        title(
            f"{what[0].upper()}{what[1:]} was changed outside Gaia"
            if by == "unknown"
            else f"Someone changed {what} outside Gaia"
        )
        who = "Databricks doesn't say who changed it." if by == "unknown" else f"Changed by {e(by)}."
        st.markdown(f"<b>{e(name)}</b><br>{where}", unsafe_allow_html=True)
        st.markdown(
            '<div class="twobox"><div><span>Approved in Gaia</span>'
            f"{says(ev.get('gaia_value'))}</div>"
            f'<div class="warn"><span>In the catalog now</span>{says(ev.get("platform_value"))}'
            "</div></div>",
            unsafe_allow_html=True,
        )
        if m.review.may(m.actor, row, t, "approve") and not m.read_only():
            bar = st.container(horizontal=True)
            if bar.button("Restore Gaia's text", type="primary", key=f"dr_back_{ev['drift_id']}") and (
                ui._guard(m.reject, t, iid, "Restored what Gaia had approved") is not None
            ):
                ui._run().clear()
                ui._done("Restoring it in the catalog.")
            if bar.button("Keep the new text", key=f"dr_keep_{ev['drift_id']}") and (
                ui._guard(m.approve, t, iid, note="Kept the change made outside Gaia") is not None
            ):
                ui._run().clear()
                ui._done("Kept. It's now the approved text.")
            meta(
                f"{who} Gaia recommends restoring its text, because a person approved that one. Keep the new text if "
                "it says it better. Either answer goes in the audit log."
            )
        else:
            meta(f"{who} Waiting for {e(str(row.get('assigned_to') or 'an engineer'))}.")


# Data quality -----------------------------------------------------------------------------------------------
def quality_draft(m: AppModel, goal: dict[str, Any]) -> None:
    left, right = job_and_numbers()
    with left:
        job_panel(
            m,
            "gaia-dq-draft",
            "Draft quality rules",
            "Gaia looks at each table you chose and drafts rules for you to approve, such as which columns "
            "can never be blank. It tries every rule on today's data first.",
            "Draft quality rules",
            "You'll find the new rules under Review rules.",
            extra=lambda: ui._goal_tables_job(m, goal, "gaia-dq-draft", "Draft rules"),
        )
    did, c = m.last_stats("gaia-dq-draft"), m.item_counts("dq_rule")
    with right:
        numbers(
            "dq",
            "What Gaia has drafted",
            [
                ("Tables profiled by the last run", did.get("tables")),
                ("Rules drafted", c["total"]),
                ("Waiting for you, Gaia is sure", c["high"]),
                ("Waiting for you, Gaia is less sure", c["waiting"] - c["high"]),
                ("Approved", c["approved"] + c["published"]),
            ]
            if c["total"]
            else [],
        )
    if m.can_run_jobs() and m.assets():
        _own_rule(m)
        with ui._more():
            ui._one_table(m, "gaia-dq-draft", "Draft rules for one table", "dq_draft1", force=False)
            ui._write_rule(m)


def _own_rule(m: AppModel) -> None:
    ss = st.session_state
    if ss.get("own_made") and "own_words" not in ss:  # back on the page, and that sentence is a rule by now
        ui._keep_no_more("own_words", "own_t")
    ui._keep("own_words", "own_t")
    with st.container(key="panel_ownrule"):
        title("Write your own rule")
        a, b = st.columns([2, 3])
        tables = m.assets()

        def another() -> None:
            """What Gaia said about the table picked before isn't about this one."""
            ss.update(own_by_hand=True, own_why="", own_made=None, own_asks=None)

        if (said := str(ss.get("own_words") or "").strip()) and ss.get("own_read") != said:
            # the table this sentence is about. A pick for another sentence doesn't count for this one
            same = difflib.SequenceMatcher(None, str(ss.get("own_read") or said), said).ratio() > 0.6
            picked = ss.get("own_t") if ss.get("own_by_hand") and same else None
            if ss.get("own_read"):  # what came of the sentence before isn't about this one
                ss["own_made"] = ss["own_asks"] = None
            ss["own_read"] = said
            guess = {"table": picked, "why": ""} if picked else m.rule_table_for(said)
            ss["own_t"], ss["own_why"] = guess["table"], guess["why"]
            ss["own_by_hand"] = bool(picked)
        asset = a.selectbox(
            "Table",
            tables,
            index=None,
            format_func=ui._short,
            key="own_t",
            placeholder="Pick a table",
            on_change=another,
        )
        words = b.text_input(
            "What must be true", key="own_words", placeholder="An order never ships before it was placed"
        )
        if said and ss.get("own_why"):
            meta(e(str(ss["own_why"])) + (" Pick another if that is wrong." if asset else ""))
        row = st.container(horizontal=True, vertical_alignment="center")
        go = need.button(
            "Draft it",
            key="own_go",
            disabled=desk.going(m, "own_rule"),
            needs=words and asset,
            say="Pick the table first." if words else "Say what the rule checks first.",
            on=row,
        )
        row.markdown(
            '<div class="gaia-meta">Gaia turns your sentence into a check for you to approve.</div>',
            unsafe_allow_html=True,
            width="content",
        )
        if go and asset:
            ss["own_asks"] = None
            ss.pop("own_made", None)  # the last one's line doesn't belong beside this one's answer
            says = "Writing the rule and trying it on today's data…"
            desk.start(m, "own_rule", says, lambda _: _drafted(m, asset, words))

        def drafted(got: dict[str, Any]) -> None:
            ss["own_asks"] = got.get("asks")
            if not got.get("asks"):
                ss["own_made"] = (str(got["rule_id"]), bool(got.get("already")))

        desk.show(m, "own_rule", drafted)
        if (asks := ss.get("own_asks")) and asset and words and not desk.going(m, "own_rule"):
            with st.container(key="notestrip_own_asks"):
                st.markdown(f"<b>Gaia has a question first:</b> {e(str(asks))}", unsafe_allow_html=True)
                meta(
                    "If this table holds no such thing, no rule can check it here. Pick another table above."
                )
                answer = st.text_input(
                    "Your answer",
                    key=f"own_answer_{zlib.crc32(str(asks).encode())}",
                    placeholder="The column is…",
                )
                if need.button(
                    "Answer and draft it", key="own_answered", needs=answer, say="Type your answer first."
                ):
                    full = f"{words.rstrip('. ')}. {answer.strip()}"
                    ss["own_asks"] = None  # before the start, which draws the page again
                    desk.start(
                        m,
                        "own_rule",
                        "Writing the rule and trying it on today's data…",
                        lambda _: _drafted(m, asset, full),
                    )
                    st.rerun()
        if made := ss.get("own_made"):
            ui.made_strip(m, "own", made[0], "This table has that rule already" if made[1] else "Drafted")


def _drafted(m: AppModel, asset: str, words: str) -> dict[str, Any]:
    """The rule from somebody's sentence, or the one that says the same already."""
    try:
        return m.draft_rule(asset, words)
    except AlreadyThere as x:
        return {"rule_id": x.rule_id, "already": True}
    except Asks as x:
        return {"asks": x.question}


RULES_PAGE = 10
RULE_STATES = {
    "Approved": ("approved", "published"),
    "Rejected": ("rejected",),
    "Retired": ("retired",),
}


def decided_rules(m: AppModel) -> None:
    """Every rule someone decided, to find and open again: the review list only has what still waits."""
    rows = m.decided_rules()
    if not rows:
        return
    count = {k: sum(1 for r in rows if r["status"] in v) for k, v in RULE_STATES.items()}
    kinds = [k for k in RULE_STATES if count[k]]
    said = ", ".join(f"{count[k]:,} {k.lower()}" for k in kinds)
    ui._keep("decided_rules")  # still open when someone comes back from a rule
    if st.session_state.pop("decided_rules_shown", False):  # it is below the rules that wait, out of sight
        layout.bring_into_view("decided_rules")
    with st.expander(f"Rules already decided ({said})", key="decided_rules", on_change="rerun") as box:
        if not box.open:
            return
        meta("Open a rule to read it, change it, retire it, or bring it back for a new decision.")
        ui._keep("dr_kind", "dr_find")
        a, b = st.columns([1, 2])
        kind = a.selectbox("Show", kinds, format_func=lambda k: f"{k} ({count[k]:,})", key="dr_kind")
        q = b.text_input("Find a rule", key="dr_find", placeholder="A table, a column or a word of the rule")
        names = m.table_names()
        words = (q or "").lower().split()

        def about(r: dict[str, Any]) -> str:
            return f"{rule_words.said(r)} {r['asset_id']} {names.get(str(r['asset_id']), '')} {r.get('column_name')}".lower()

        found = [
            r for r in rows if r["status"] in RULE_STATES[str(kind)] and all(w in about(r) for w in words)
        ]
        if not found:
            meta("No rule matches. Try fewer words, or another choice under Show.")
            return
        start, end = _page_foot("dr", len(found), RULES_PAGE)
        for r in found[start:end]:
            with st.container(
                key=f"prow_job_dr_{r['rule_id']}", horizontal=True, vertical_alignment="center"
            ):
                state = f" {chip('Can’t run', 'lo')}" if r["cant_run"] else ""
                by = f" · {e(str(r['reviewer']))}" if r.get("reviewer") else ""
                st.markdown(
                    f"{e(rule_words.said(r))}{state}<div class='gaia-meta'>{mono(ui._short(r['asset_id']))}{by}"
                    f" {e(ui._near(r.get('reviewed_at')))}</div>",
                    unsafe_allow_html=True,
                    width="stretch",
                )
                if st.button("Open", key=f"dr_open_{r['rule_id']}"):
                    ui._open_item("dq_rule", str(r["rule_id"]), back=("Quality", "Back to the rules"))
        if len(found) > RULES_PAGE:
            _draw_foot("dr", len(found), RULES_PAGE)


def took_back(stats: dict[str, Any]) -> str:
    """The drafts the last check withdrew, so a rule that waited yesterday isn't gone without a word."""
    n = int(stats.get("taken_back") or 0)
    if not n:
        return ""
    return f" The last check also took back {n:,} drafted rule{' that no longer fits' if n == 1 else 's that no longer fit'} your data."


def quality_run(m: AppModel, goal: dict[str, Any]) -> None:
    q, names, scores = m.quality(), m.table_names(), m.table_scores()
    rules = [r for r in q["results"] if not str(r["rule_id"]).startswith("stat:")]
    c = m.item_counts("dq_rule")
    live = c["approved"] + c["published"]
    right, left = st.columns(
        [1, 2], gap="medium"
    )  # on a narrow window the button comes before the long table
    with left, st.container(key="panel_rows_scores"):
        head = panel_head("scores", "Quality by table")
        by: dict[str, list[dict[str, Any]]] = {}
        for r in rules:
            by.setdefault(str(r["asset_id"]), []).append(r)
        to_fix = m.rules_to_fix()
        bad = {a: sum(str(r["rule_id"]) in to_fix for r in rs) for a, rs in by.items()}
        fixed = {a: sum(not r["passed"] for r in rs) - bad[a] for a, rs in by.items()}
        if any(bad.values()) and head.button("Fix what fails", key="run_fix"):
            st.session_state["wizard_quality"] = 3
            st.rerun()
        waits = m.unchecked_rules()
        if waits and by:
            n, some = sum(waits.values()), len(waits)
            with st.container(key="foot_scores"):
                text(
                    f"{n:,} approved rule{' hasn' if n == 1 else 's haven'}’t been checked yet, in {some:,} "
                    f"table{'' if some == 1 else 's'}. Run the approved rules to check {'it' if n == 1 else 'them'}. "
                    "They also run by themselves with each quality check."
                )
        if not by:
            nothing(
                "scores", "No checks have run yet." if live else "Approve rules first, then run the checks."
            )
        else:
            st.markdown(
                html_table(
                    ["Table", "Score", "Failing", "To check"],
                    [
                        (
                            f"<b>{e(names.get(a) or a.split('.')[-1])}</b><br>{mono(ui._short(a))}"
                            f"<div class='gaia-meta'>Checked {e(ui._near(max(str(r.get('evaluated_at') or '') for r in by[a])))}</div>",
                            _bar(scores.get(a)),
                            (
                                chip(f"{bad[a]} rule{'' if bad[a] == 1 else 's'}", "lo")
                                if bad[a]
                                else chip("None", "hi")
                            )
                            + (f'<div class="gaia-meta">{fixed[a]} corrected</div>' if fixed[a] else ""),
                            f"{waits[a]} rule{'' if waits[a] == 1 else 's'}" if waits.get(a) else "",
                        )
                        for a in sorted(by, key=lambda a: (scores.get(a, 1.0), a))
                    ]
                    + [
                        (
                            f"<b>{e(names.get(a) or a.split('.')[-1])}</b><br>{mono(ui._short(a))}",
                            "",
                            chip("Not checked yet", "mid"),
                            f"{waits[a]} rule{'' if waits[a] == 1 else 's'}",
                        )
                        for a in sorted(set(waits) - set(by), key=lambda a: (-waits[a], a))[:UNCHECKED_SHOWN]
                    ],
                ),
                unsafe_allow_html=True,
            )
    with right:
        with st.container():
            side_job(
                m,
                "gaia-dq-run",
                "Run checks",
                (
                    f"Runs the {live} approved rule{'' if live == 1 else 's'} against today's data."
                    if live
                    else "Checks run once there are approved rules."
                )
                + took_back(m.last_stats("gaia-dq-run")),
                "Run approved rules",
                primary=True,
            )
        if live:
            st.button(
                "See the approved rules",
                key="run_see_rules",
                type="tertiary",
                on_click=lambda: st.session_state.update(
                    wizard_quality=1, decided_rules=True, decided_rules_shown=True
                ),
            )
        ui._goal_tables_job(m, goal, "gaia-dq-run", "Check")
        if m.can_run_jobs() and m.assets():
            with ui._more():
                ui._one_table(m, "gaia-dq-run", "Check one table now", "dq_run1", force=False)


UNCHECKED_SHOWN = 20  # tables without any result, below the checked ones


def _bar(score: float | None) -> str:
    if score is None:
        return ""
    bad = " bad" if score < LOW_SCORE else ""
    shown = ui._score(score).replace(".0%", "%")
    return f'<div class="bar{bad}"><i><u style="width:{score:.1%}"></u></i><b>{shown}</b></div>'


def quality_fix(m: AppModel) -> None:
    q = m.quality()
    names = m.table_names()
    todo = [i for i in q["incidents"] if i["status"] in ("open", "acknowledged")]
    _just_corrected(m)
    _to_decide(m, {str(r["rule_id"]) for r in q["results"] if not r["passed"]})
    late = m.late_problems(todo)
    if len(late) > 1:
        _all_late(m, late, names)
    single = [i for i in todo if len(late) < 2 or str(i["incident_id"]) not in late]
    for inc in single[:10]:
        _problem(m, inc, names)
    if len(single) > 10:
        meta(f"{len(single) - 10} more problems. They show here as you close these.")
    bad = [r for r in q["results"] if not r["passed"] and not str(r["rule_id"]).startswith("stat:")]
    above = {
        str(i.get("rule_id"))
        for i in [*single[:10], *(i for i in todo if len(late) > 1 and str(i["incident_id"]) in late)]
    }
    shown = _failing(m, bad, bool(q["results"]), bool(todo), above)
    corrected_readers(m)
    _corrected_tables(m, shown)
    done = [i for i in q["incidents"] if i not in todo]
    if done:
        with st.expander(f"Closed problems ({len(done)})"):
            for inc in done[:50]:
                row = st.container(
                    horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
                )
                why = f". {inc['close_reason']}" if inc.get("close_reason") else ""
                row.markdown(
                    f"**{e(_problem_title(m, inc))}**  \n{ui.INCIDENT_STATUS.get(str(inc['status']))}"
                    f"{e(_by(m, inc.get('closed_by')))}, {ui._near(inc.get('closed_at'))}{e(why)}",
                    width="stretch",
                )
                if (
                    not m.read_only()
                    and row.button("Reopen", key=f"{inc['incident_id']}_open")
                    and ui._guard(m.set_incident, inc["incident_id"], "open") is not None
                ):
                    st.rerun()
    if q["trend"]:
        with st.expander("Quality score over time"):
            ui._trend(q["trend"])


def _by(m: AppModel, who: Any) -> str:
    return f" by {'you' if m.is_me(str(who)) else ui._who_words(who)}" if who else ""


def _problem_title(m: AppModel, inc: dict[str, Any]) -> str:
    if text := plain(inc.get("summary")):
        return text
    try:
        return str(m.problem_words(inc, ui._near).title)
    except Exception:  # its table or rule is gone
        return str(inc.get("summary") or str(inc["kind"]).replace("_", " ").capitalize())


def _to_decide(m: AppModel, failing_now: Collection[str]) -> None:
    """The corrections that wait for this person, at the top: they stand under their rules, pages further down."""
    try:
        n = sum(rid in failing_now for rid in m.corrections_waiting(mine=True).values())
    except Exception:  # before the update that adds corrections has run
        return
    if not n:
        return
    with st.container(key="notestrip_to_decide", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f"<b>{n} correction{' waits' if n == 1 else 's wait'} for you.</b> Gaia worked out what wrong values should "
            f"be. {'It stands' if n == 1 else 'They stand'} under {'its rule' if n == 1 else 'their rules'} in the list of failing rules.",
            unsafe_allow_html=True,
            width="stretch",
        )
        show = st.button(
            "Show it" if n == 1 else "Show them",
            key="to_decide_show",
            on_click=lambda: _show_kind(failing.READY),
        )
    if show:
        layout.bring_into_view("panel_rows_failing")


def _show_kind(kind: str) -> None:
    st.session_state["failing_kind"] = kind
    st.session_state["failing_first"] = kind  # a short list has no filter: these come first in it
    for k in ("failing_page", "failing_table"):
        st.session_state.pop(k, None)


def _just_corrected(m: AppModel) -> None:
    """What came of the correction someone approved on its own page, at the top, where this page opens."""
    if not (cid := st.session_state.get("fix_first")):
        return
    try:
        c = m.review.get("dq_correction", str(cid))
    except KeyError:
        c = {}
    if c.get("status") not in ("approved", "published"):
        st.session_state.pop("fix_first", None)
        return
    left = int(c.get("after_failed") or 0)
    now = (
        f"It isn't in the corrected table yet: {e(plain_error(str(c['publish_error'])))}"
        if c.get("publish_error")
        else "It is in the corrected table."
        if c["status"] == "published"
        else "Gaia is updating the corrected table now."
    )
    rest = (
        f"{left:,} row{' still fails' if left == 1 else 's still fail'} the rule, which is the first one in the list "
        "of failing rules below."
        if left
        else "The rule has no failing rows left."
    )
    called = rule_words.with_names(str(c["title"]), m.column_names(str(c["asset_id"])))
    with st.container(key="okstrip_corrected", horizontal=True, vertical_alignment="center"):
        st.markdown(f"<b>Approved: {e(called)}.</b> {now} {rest}", unsafe_allow_html=True, width="stretch")
        st.button(
            "Close",
            key="fix_first_close",
            type="tertiary",
            on_click=lambda: st.session_state.pop("fix_first", None),
        )


def _all_late(m: AppModel, late: dict[str, tuple[dict[str, Any], Any]], names: dict[str, str]) -> None:
    """Several tables that got no new data are one problem: most often one job that didn't run. One entry says which
    tables, since when, and whom to ask, and is taken or closed for all of them at once."""
    said = {i: m.problem_words(inc, ui._near) for i, (inc, _) in late.items()}
    ids = [i for i, (inc, _) in late.items() if m.can_fix(str(inc["asset_id"]))]
    looking = [i for i, (inc, _) in late.items() if inc["status"] == "acknowledged"]
    with st.container(key="panel_problem_late"):
        title(f"{len(late)} tables have had no new data")
        who = {str(late[i][0].get("assignee") or "") for i in looking} - {""}
        me = bool(who) and all(m.is_me(x) for x in who)
        state = "You are looking into it" if me else f"{', '.join(sorted(who))} is looking into it"
        all_ = len(looking) == len(late)
        state = state if all_ else f"{state} for {len(looking)} of them"
        meta_ = chip(state, "mid") if looking else chip("Open problem", "lo")
        cause = "When several tables stop at the same time, the job that loads them most likely didn't run."
        todo = (
            "Ask whoever loads these tables whether the last load ran. Once new data is in, run the checks again. If "
            "nobody loads a table any more, retire its rule."
        )
        st.markdown(
            f'<div class="gaia-meta">{meta_}</div>'
            f'<div class="twobox"><div><span>Likely cause</span>{e(cause)}</div>'
            f"<div><span>What to do</span>{e(todo)}</div></div>",
            unsafe_allow_html=True,
        )
        rows = [
            (
                (f"<b>{e(names[a])}</b><br>" if names.get(a := str(inc["asset_id"])) else "")
                + mono(ui._short(a)),
                e(ui._near(t)) if t else "No date found",
                e(dict(said[i].measured).get("New data is expected", "")),
                e(m.owner_name(str(inc["asset_id"])) or "Nobody is set"),
                chip("In order again", "hi") if said[i].over else chip("Still waiting", "lo"),
            )
            for i, (inc, t) in sorted(late.items(), key=lambda x: str(x[1][1] or ""))
        ]
        st.markdown(
            html_table(["Table", "Newest data", "Expected", "Owner", "Last check"], rows),
            unsafe_allow_html=True,
        )
        if not ids:
            return

        def each(status: str, reason: str | None = None) -> bool:
            some = [i for i in ids if str(late[i][0]["status"]) != status]
            return all(ui._guard(m.set_incident, i, status, reason) is not None for i in some)

        some = zlib.crc32("|".join(sorted(ids)).encode())  # the next time tables are late is another problem
        why = ui._typed_in(
            st.text_input, "What fixed it", key=f"late_why_{some}", placeholder="Needed to resolve"
        )
        bar = st.container(horizontal=True)
        n = "both" if len(ids) == 2 else f"all {len(ids)}"
        if need.button(
            f"Resolve {n}",
            key="late_resolved",
            type="primary",
            needs=why,
            say="Write what fixed it first.",
            on=bar,
        ) and each("resolved", why):
            ui._run().clear()
            ui._done("Resolved.")
        if not all_ and bar.button("I am looking into it", key="late_acknowledged") and each("acknowledged"):
            ui._run().clear()
            ui._done("You are looking into it now. Everyone sees that, here and on Home.")
        if (
            looking
            and bar.button("Stop looking into it" if me else "Put it back to open", key="late_open")
            and each("open")
        ):
            ui._run().clear()
            ui._done("It is open again, so others see that it still needs someone.")
        with bar.popover("Not a problem", type="tertiary"):
            reason = ui._typed_in(st.text_input, "Why?", key=f"late_dismissed_why_{some}")
            if need.button("Dismiss", key="late_dismissed", needs=reason) and each("dismissed", reason):
                st.rerun()


def _problem(m: AppModel, inc: dict[str, Any], names: dict[str, str]) -> None:
    iid, aid = str(inc["incident_id"]), str(inc["asset_id"])
    said = m.problem_words(inc, ui._near)
    left, right = st.columns([2.1, 1], gap="medium")
    with left, st.container(key=f"panel_problem_{iid}"):
        title(said.title.rstrip("."))
        looking = inc["status"] == "acknowledged"
        looker = str(inc.get("assignee") or "")
        mine = looking and m.is_me(looker)
        state = "You are looking into it" if mine else f"{looker} is looking into it"
        state = state if looker else "Being looked at"
        st.markdown(
            f'<div class="gaia-meta">{chip(state, "mid") if looking else chip("Open problem", "lo")} '
            f"{e(names.get(aid) or ui._short(aid))}</div>"
            f'<div class="twobox"><div><span>Likely cause</span>{e(said.cause)}</div>'
            f"<div><span>What to do</span>{e(said.todo)}</div></div>",
            unsafe_allow_html=True,
        )
        if said.over:
            text(f"<b>{e(said.over)}</b> If nothing else is wrong, say what fixed it and press Resolve.")
        if not m.can_fix(aid):
            return
        if looking:
            row = st.container(key=f"small_taken_{iid}", horizontal=True, vertical_alignment="center")
            row.markdown(
                f"{'You took this on' if mine else 'Someone is on it'}. It stays here until someone writes what fixed "
                "it and presses Resolve.",
                width="stretch",
            )
            if (
                row.button("Stop looking into it" if mine else "Put it back to open", key=f"{iid}_open")
                and ui._guard(m.set_incident, iid, "open") is not None
            ):
                ui._run().clear()
                ui._done("It is open again, so others see that it still needs someone.")
        a, b = st.columns([1, 1.3])
        people = list(dict.fromkeys(x for x in (str(inc.get("assignee") or ""), *m.reviewers()) if x))
        who = a.selectbox(
            "Assign to",
            people,
            index=0 if inc.get("assignee") else None,
            # one list per answer: the old one would still hold the name from before, and read as a new choice
            key=f"inc_who_{iid}_{zlib.crc32(str(inc.get('assignee') or '').encode())}",
            accept_new_options=True,
            placeholder="A Databricks user or group",
        )
        if who and who != inc.get("assignee") and ui._guard(m.assign_incident, iid, str(who)) is not None:
            st.toast(f"Assigned to {who}.")
            inc["assignee"] = who
        why = ui._typed_in(
            b.text_input, "What fixed it", key=f"{iid}_resolved_why", placeholder="Needed to resolve"
        )
        bar = st.container(horizontal=True)
        if (
            need.button(
                "Resolve",
                key=f"{iid}_resolved",
                type="primary",
                needs=why,
                say="Write what fixed it first. It is kept in the audit log.",
                on=bar,
            )
            and ui._guard(m.set_incident, iid, "resolved", why) is not None
        ):
            ui._run().clear()
            ui._done("Resolved.")
        if (
            not looking
            and bar.button("I am looking into it", key=f"{iid}_acknowledged")
            and ui._guard(m.set_incident, iid, "acknowledged") is not None
        ):
            ui._run().clear()
            ui._done("You are looking into it now. Everyone sees that, here and on Home.")
        with bar.popover("Not a problem", type="tertiary"):
            reason = ui._typed_in(st.text_input, "Why?", key=f"{iid}_dismissed_why")
            if (
                need.button("Dismiss", key=f"{iid}_dismissed", needs=reason)
                and ui._guard(m.set_incident, iid, "dismissed", reason) is not None
            ):
                st.rerun()
    with right, st.container(key=f"panel_measured_{iid}"):
        title("How this is measured")
        found = ("Found", e(ui._near(inc.get("opened_at"))))
        lines([*((a, e(b)) for a, b in said.measured if b), found])


def _why_not(r: dict[str, Any]) -> str:
    """The error that kept a rule from being checked, or "". It isn't a rule that fails."""
    try:
        got = json.loads(r.get("samples_json") or "{}")
    except (TypeError, ValueError):
        return ""
    return str(got.get("error") or "") if isinstance(got, dict) else ""


def _failing(
    m: AppModel, rows: list[dict[str, Any]], checked: bool, problems: bool, above: Collection[str] = ()
) -> set[str]:
    """The failing rules with what can be done about each, the most serious first. Returns the corrections in use it
    showed. ``above``: the rules with an open problem further up."""
    waits = sum(m.unchecked_rules().values())
    rest = (
        f"{waits:,} approved rule{' hasn' if waits == 1 else 's haven'}’t been checked yet." if waits else ""
    )
    with st.container(key="panel_rows_failing"):
        n = len(rows)
        if not rows:
            panel_head(
                "failing",
                "Nothing has been checked yet"
                if not checked
                else "Every rule checked so far passes"
                if waits
                else "Every rule passes",
            )
            nothing(
                "failing",
                f"{rest} Run the approved rules to check {'it' if waits == 1 else 'them'}."
                if checked and waits
                else "The latest check found nothing to fix."
                if checked and not problems
                else "The approved rules all pass."
                if checked
                else "Approve rules and run the checks. What fails shows here.",
            )
            return set()
        head = st.empty()
        with st.container(key="foot_failing"):
            if rest:
                text(f"<b>{rest}</b> What they find is added to this list.")
            text(
                "Rows in these tables break these rules. When the data shows what a value should be, Gaia drafts a "
                "correction for you to approve. For the rest, correct the values yourself or send the message to the "
                "table's owner. If the rows are fine and the rule is wrong, open the rule under See rows and change it. "
                "The most serious come first."
            )
        said = {
            str(r["rule_id"]): r
            for r in m.g.store.select(
                "gaia_dq_rules", {"rule_id": [str(r["rule_id"]) for r in rows], "is_current": True}
            )
        }
        broken = {str(r["rule_id"]) for r in rows if _why_not(r)}

        def weight(r: dict[str, Any], done: bool = False) -> tuple[int, ...]:
            rid = str(r["rule_id"])
            return failing.weight(r, said.get(rid, {}), done=done, broken=rid in broken)

        rows = sorted(rows, key=lambda r: (weight(r), str(r["rule_id"])))
        try:
            fixes = m.dq_fixes([str(r["rule_id"]) for r in rows[:100]])
        except Exception:  # before the update that adds suggestions has run
            fixes = {}
        try:
            data = m.dq_corrections([str(r["rule_id"]) for r in rows[:100]])
        except Exception:  # before the update that adds corrections has run
            data = {}
        # rows an approved correction already puts right aren't left to fix
        left = {k: int(c["left"]) for k, c in data.items() if c.get("left") is not None}
        done = sum(1 for x in left.values() if not x)
        with head.container():
            still = n - done
            panel_head(
                "failing",
                (
                    f"{still} rule{' is' if still == 1 else 's are'} failing"
                    if still
                    else "Nothing is left to fix"
                )
                + (f", {done} {'is' if done == 1 else 'are'} corrected" if done else ""),
            )
        first = next(
            (
                k
                for k, c in data.items()
                if any(str(x["correction_id"]) == st.session_state.get("fix_first") for x in c["in_use"])
            ),
            None,
        )
        rows = rows[:100]
        sooner = st.session_state.get("failing_first") == failing.READY
        weights = {
            rid: (
                rid != first,
                not (sooner and (data.get(rid) or {}).get("waiting")),
                *weight(r, left.get(rid, 1) == 0),
            )
            for r in rows
            if (rid := str(r["rule_id"]))
        }
        groups = failing.grouped(rows, said, weights)
        kinds = {
            (rid := str(r["rule_id"])): failing.kind_of(
                said.get(rid, {}),
                waiting=(data.get(rid) or {}).get("waiting") or (),
                fixes=fixes.get(rid) or (),
                broken=rid in broken,
            )
            for r in rows
        }
        names = m.table_names({str(r["asset_id"]) for r in rows})
        same = [r for r in rows if str(r["rule_id"]) in above and _is_late(said.get(str(r["rule_id"]), {}))]
        if same:  # said once, at the top
            n_ = len(same)
            meta(
                f"{n_} of these rules {'is' if n_ == 1 else 'are'} about "
                f"{'a table' if n_ == 1 else 'tables'} without new data. That is the open problem at the top of this "
                "page, so it isn't repeated here."
            )
            gone = {str(r["rule_id"]) for r in same}
            groups = [x for some in groups if (x := [r for r in some if str(r["rule_id"]) not in gone])]
        _tight(m, m.tight_ranges(said, fixes), names)
        groups = _narrowed(groups, kinds, names)
        st.markdown(
            '<div class="failhead"><span>Rule</span><span>Table</span><span>Rows failing</span></div>',
            unsafe_allow_html=True,
        )
        start, end = _page_foot("failing", len(groups), ON_A_PAGE)
        used: set[str] = set()
        for some in groups[start:end]:
            for i, r in enumerate(some):
                rid = str(r["rule_id"])
                c = data.get(rid)
                _one_failing(
                    m,
                    r,
                    said.get(rid, {}),
                    c,
                    fixes.get(rid, []),
                    names.get(str(r["asset_id"])) or "",
                    fixed=left.get(rid),
                    above=rid in above,
                    copy=i > 0,
                )
                used |= {str(u["correction_id"]) for u in (c or {}).get("in_use") or []}
        if len(groups) > ON_A_PAGE:
            _draw_foot("failing", len(groups), ON_A_PAGE)
        return used


ON_A_PAGE = 10


def _is_late(rule: Mapping[str, Any]) -> bool:
    return rule.get("rule_type") == "freshness"


def _narrowed(
    groups: list[list[dict[str, Any]]], kinds: Mapping[str, str], names: Mapping[str, str]
) -> list[list[dict[str, Any]]]:
    """The failing rules of one kind or one table, picked above the list. Nothing to pick from in a short list."""
    if len(groups) <= 5:
        return groups
    of = [{kinds[str(r["rule_id"])] for r in x} for x in groups]
    count = {k: sum(1 for x in of if k in x) for k in failing.KINDS} | {failing.EVERYTHING: len(groups)}
    tables = sorted(
        {str(x[0]["asset_id"]) for x in groups}, key=lambda a: (names.get(a) or ui._short(a)).lower()
    )
    if not count.get(str(st.session_state.get("failing_kind") or failing.EVERYTHING)):
        st.session_state.pop("failing_kind", None)  # the last one of that kind is decided
    with st.container(key="bar_failing", horizontal=True):
        kind = st.selectbox(
            "Show",
            [k for k in failing.KINDS if count[k]],
            format_func=lambda k: f"{k} ({count[k]})",
            key="failing_kind",
            on_change=lambda: st.session_state.pop("failing_page", None),
        )
        table = st.selectbox(
            "Table",
            ["", *tables],
            format_func=lambda a: f"{names.get(a) or ''} ({ui._short(a)})".strip() if a else "Every table",
            key="failing_table",
            on_change=lambda: st.session_state.pop("failing_page", None),
        )
    out = [
        x
        for x, k in zip(groups, of, strict=True)
        if (kind in (None, failing.EVERYTHING) or kind in k)
        and (not table or any(str(r["asset_id"]) == table for r in x))
    ]
    if not out:
        meta("Nothing like that fails in this table. Pick another kind or another table.")
    return out


def _one_failing(
    m: AppModel,
    r: dict[str, Any],
    rule: dict[str, Any],
    c: dict[str, Any] | None,
    fixes: list[dict[str, Any]],
    name: str,
    *,
    fixed: int | None,
    above: bool,
    copy: bool,
) -> None:
    """One failing rule. A ``copy`` is the same problem in another version of the table, under the first: one line,
    unless there is something to decide about it."""
    rid = str(r["rule_id"])
    what = rule_words.said(rule) if rule else rid.split(":", 1)[-1].replace("_", " ")
    broke, late = _why_not(r), rule.get("rule_type") == "freshness"
    counted = not broke and rule.get("rule_type") not in failing.WHOLE
    how = (
        "Couldn't run"
        if broke
        else "None left"
        if counted and fixed == 0
        else _of(int(r["rows_failed"] or 0) if fixed is None else fixed, int(r["rows_checked"] or 0))
        if counted
        else "No new data"
        if late
        else "Changed too much"
    )
    table = f"{e(name)} {mono(ui._short(r['asset_id']))}" if name else mono(ui._short(r["asset_id"]))
    first = "The same problem in a copy of this table" if copy else e(what)
    with st.container(key=f"prow_job_fail_{rid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<div class="failrow"><span>{first}</span><span>{table}</span>'
            f"<span{' class=counted' if counted else ''}>{how}</span></div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        box = st.container(key=f"small_fail_{rid}", width="content")
        if box.button("See rows" if counted else "See rule", key=f"see_{rid}"):
            if broke:
                ui._open_item("dq_rule", rid, back=("Quality", "Back to Fix what fails"))
            else:
                _rows_dialog(m, rid, what)
    if broke:
        meta(
            f"Gaia couldn't check this rule, so it says nothing about your data: {e(plain_error(broke))} "
            "Open the rule to change it, or retire it."
        )
        return
    says = ["This is an open problem. It stands at the top of this page."] if above else []
    if late:
        says.append(f"{problem_words.late(name or ui._short(r['asset_id']), r, ui._near)}.")
    if counted and fixed is not None and fixed < int(r["rows_failed"] or 0):
        says.append(
            f"{int(r['rows_failed']):,} rows fail in the table as it was loaded. Approved corrections put "
            f"{int(r['rows_failed']) - fixed:,} of them right in the corrected copy."
        )
    if c and (not copy or c["waiting"] or c["in_use"]):
        _correction(m, rid, what, c if counted else {**c, "why_not": "", "origin": "", "facts": []}, says)
    elif says:
        with st.container(key=f"panel_fixdata_{rid}"):
            for x in says:
                text(e(x))
    for f in fixes:
        _suggested(m, f)


def _of(bad: int, seen: int) -> str:
    return f"{bad:,} of {seen:,} ({share(bad, seen)})"


def _suggested(m: AppModel, f: dict[str, Any]) -> None:
    """A tested suggestion under a failing rule: the corrected rule, to apply with one click (D-189)."""
    fid = str(f["fix_id"])
    if f["kind"] != "correct_rule":  # one from before corrections (D-209); the next check removes it
        return
    with st.container(key=f"notestrip_fix_{fid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            '<span class="gmi" aria-hidden="true">lightbulb</span>&ensp;'
            f"<b>If the rule is out of date:</b> {e(str(f['summary']))}",
            unsafe_allow_html=True,
            width="stretch",
        )
        if m.read_only():
            return
        if st.button("Apply", key=f"fix_apply_{fid}", type="primary"):
            did = ui._guard(m.apply_dq_fix, fid)
            if did is not None:
                ui._run().clear()
                ui._done(
                    "Applied. Gaia is checking the table again."
                    if did.get("run_id")
                    else "Applied. The next check uses it."
                )
        if st.button("Not this", key=f"fix_no_{fid}", type="tertiary") and ui._guard(m.dismiss_dq_fix, fid):
            st.rerun()


TOGETHER = 10  # each is shown with its rows, so not more than someone looks at


def _tight(m: AppModel, some: list[dict[str, Any]], names: Mapping[str, str]) -> None:
    """Usual ranges that Gaia itself finds too tight are one decision, not one per rule."""
    if len(some) < 2 or m.read_only():
        return
    with st.container(key="notestrip_tight", horizontal=True, vertical_alignment="center"):
        st.markdown(
            '<span class="gmi" aria-hidden="true">lightbulb</span>&ensp;'
            f"<b>{len(some)} of these ranges look too tight.</b> A few values are just outside the usual range, close "
            "enough to be real. Gaia recommends widening them. Look at the rows first.",
            unsafe_allow_html=True,
            width="stretch",
        )
        n = min(len(some), TOGETHER)
        if st.button(f"Review {n} wider ranges", key="tight_open", type="primary"):
            _tight_dialog(m, some[:TOGETHER], names)


@st.dialog("Widen these ranges", width="large", on_dismiss=redraw.closed("tight_"))
def _tight_dialog(m: AppModel, some: list[dict[str, Any]], names: Mapping[str, str]) -> None:
    text(
        "Each range below misses a few values that look real. Take the tick away where a value is wrong. That range "
        "stays as it is."
    )
    chosen = []
    for f in some:
        rid, fid = str(f["rule_id"]), str(f["fix_id"])
        d = m.item("dq_rule", rid)
        got = d.get("latest") or {}
        with st.container(key=f"pad_tight_{fid}"):
            table = names.get(str(f["asset_id"])) or ui._short(f["asset_id"])
            if st.checkbox(
                f"**{ui._plain(rule_words.said(d['row']))}** · {ui._plain(table)}", True, key=f"tight_{fid}"
            ):
                chosen.append(fid)
            text(e(str(f["summary"]).replace(" Look at the rows first.", "")))
            if d.get("values_withheld"):
                st.info(d["values_withheld"], icon=":material/visibility_off:")
            elif got.get("samples"):
                rule_rows.draw(got, d["row"])
    n = len(chosen)
    if st.button(
        f"Widen {'this range' if n == 1 else f'these {n} ranges'} and approve" if n else "Nothing is ticked",
        key="tight_go",
        type="primary",
        disabled=not n,
    ):
        did = ui._guard(m.apply_dq_fixes, chosen)
        if did is None:
            return
        ui._run().clear()
        if did["failed"]:
            st.warning(
                f"{len(did['applied'])} of {n} are widened. The others stay as they are: "
                + " ".join(dict.fromkeys(did["failed"].values()))
            )
            return
        ui._done(
            f"{n} range{' is' if n == 1 else 's are'} widened."
            + (" Gaia is checking the tables again." if did["checking"] else " The next check uses them.")
        )


# Corrections (D-209) ----------------------------------------------------------------------------------------
def correction_values(
    preview: list[dict[str, Any]],
    swap: Sequence[str] = (),
    names: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
) -> None:
    """The loaded value beside what it becomes. ``swap``: the two columns that change places. ``params``: what the
    correction does, to show the zeros it adds as zeros where the other digits are hidden."""
    if not preview:
        return
    seen: dict[tuple[str, str], int] = {}
    for p in preview:
        was = "(blank)" if p.get("was") in (None, "") else f"{p['was']}"
        now = "(blank)" if p.get("now") is None else _added_zeros(was, f"{p['now']}", params)
        seen[was, now] = seen.get((was, now), 0) + int(p["rows"])
    a, b = (rule_rows.head(c, names) for c in swap) if swap else ("", "")
    ui._table(
        ui._df(
            [
                {a: was, b: now, f"{a} becomes": now, f"{b} becomes": was, "Rows": n}
                if swap
                else {"Loaded value": was, "Becomes": now, "Rows": n}
                for (was, now), n in seen.items()
            ]
        ),
        hide_index=True,
    )
    notes = []
    if any(
        re.fullmatch(r"[9-]{4,}", was) for was, _ in seen
    ):  # their digits are hidden, so many look the same
        notes.append(
            "Each digit shows as 9 here, because such a number can be personal. The real digits are kept."
        )
    if any(_added_zeros(str(p.get("was")), str(p.get("now")), params) != str(p.get("now")) for p in preview):
        notes.append("The zeros in front are the ones it adds.")
    if any(was == now for was, now in seen):
        notes.append("Some look the same before and after, because what changes in them is hidden.")
    if len(preview) >= PREVIEW:
        notes.append("Only the values with the most rows are shown.")
    if notes:
        meta(" ".join(notes))


def _added_zeros(was: str, now: str, params: Mapping[str, Any] | None) -> str:
    """9999 becomes 99999 says nothing: the zeros a correction puts in front come from the correction and not from
    the data, so they show. Digits that aren't hidden are left as they are."""
    pads = any(str(x).startswith("pad_zeros:") for x in (params or {}).get("steps") or [])
    more = len(now) - len(was)
    if pads and more > 0 and set(now[: more + 1]) == {"9"} and now.endswith(was):
        return "0" * more + was
    return now


def corrected_home(m: AppModel, asset: str, key: str) -> bool:
    """What approving does. False, with the way to put it right, while there is no place for corrected tables."""
    from gaia.ui.build import strip  # which imports this module

    says = m.correction_effect(asset)
    if says != NO_SCHEMA:
        meta(e(says))
        return True
    bar = strip(
        f"nohome_{key}",
        "Choose where corrected tables go before you approve. Gaia never changes your own table, so the corrected "
        "one needs a place." + ("" if m.is_admin() else " An admin chooses it in Settings, under Modules."),
    )
    if m.is_admin() and bar.button("Choose it", key=f"nohome_go_{key}"):
        _choose_home(m)
    return False


@st.dialog("Where corrected tables go", width="medium", on_dismiss=redraw.closed("nohome_schema"))
def _choose_home(m: AppModel) -> None:
    """The one setting a correction waits for, chosen where it is missing (D-268)."""
    text(
        "Gaia makes a corrected copy of each table here. Your own tables stay as they are. Everyone who can read this "
        "schema sees the corrected tables, also people who can't read the originals."
    )
    home = ui._pick("Put corrected tables in", "schemas", "", "nohome_schema", blank="Not set")
    if need.button("Save", type="primary", key="nohome_save", needs=home, say="Choose a schema first.") and (
        ui._guard(
            m.save_settings, "quality", {"corrected_schema": home}, "Chosen while approving a correction"
        )
        is not None
    ):
        st.toast(
            f"Saved. Corrected tables go to {home}. You can approve the correction now.",
            icon=":material/check_circle:",
        )
        ui._reload()


def _correction(m: AppModel, rule_id: str, what: str, c: dict[str, Any], says: Sequence[str] = ()) -> None:
    """Under a failing rule: the drafted correction or why there is none, and where the problem started."""
    with st.container(key=f"panel_fixdata_{rule_id}"):
        for x in says:
            text(e(x))
        for w in c["waiting"]:
            cid = str(w["correction_id"])
            text(f"<b>Correction:</b> {e(str(w['summary']))}")
            if w.get("rationale"):
                meta(e(str(w["rationale"])))
            if w["withheld"]:
                meta(e(str(w["withheld"])))
            correction_values(w["preview"], w["swap"], w["names"], w["params"])
            if not w["may"]:
                meta("Waiting for an engineer to decide.")
                continue
            ready = corrected_home(m, str(w["asset_id"]), cid)
            with st.container(key=f"small_fixdata_{cid}", horizontal=True, vertical_alignment="center"):
                if st.button(
                    "Approve",
                    key=f"cor_ok_{cid}",
                    type="primary",
                    icon=":material/check:",
                    disabled=not ready,
                ) and (ui._guard(m.approve, "dq_correction", cid) is not None):
                    ui._run().clear()
                    st.session_state["fix_first"] = (
                        cid  # the strip on top says what came of it, and its rule comes first
                    )
                    st.session_state.pop("failing_page", None)
                    ui._done("Approved.")
                with st.popover("Reject"):
                    reason = ui._typed_in(st.text_input, "Why is it wrong?", key=f"cor_why_{cid}")
                    if need.button("Reject it", key=f"cor_no_{cid}", needs=reason) and (
                        ui._guard(m.reject, "dq_correction", cid, reason) is not None
                    ):
                        ui._run().clear()
                        ui._done("Rejected. Gaia won't draft it again.")
                if st.button("All details", key=f"cor_open_{cid}", type="tertiary"):
                    ui._open_item("dq_correction", cid, back=("Quality", "Back to Fix what fails"))
        for u in c["in_use"]:
            _used(m, u, str(c["corrected"] or ""))
        if back := c.get("taken_back"):
            _off(m, back)
        # written before someone drafted a correction by hand that settles every row
        settled = any(int(w.get("after_failed") or 0) == 0 for w in c["waiting"])
        if c["why_not"] and not settled:
            left = "What is left" if c["waiting"] or c["in_use"] else "No correction"
            text(
                f"<b>{'What Gaia thinks' if c.get('guess') and left == 'No correction' else left}:</b> {e(c['why_not'])}"
            )
        # that Gaia can't look is no help to someone who has to fix it
        if started := " ".join(
            x for x in (c["origin"], *c["facts"]) if x and not x.startswith(NOT_ONE_COLUMN[:40])
        ):
            text(f"<b>Where it started:</b> {e(started)}")
        with st.container(key=f"small_more_{rule_id}", horizontal=True, vertical_alignment="center"):
            if c["note"]:
                with st.popover("Message for the owner", key=f"note_{rule_id}", on_change="rerun") as box:
                    who = f" to {e(c['owner'])}, who looks after the table" if c["owner"] else ""
                    meta(f"Copy this and send it{who}. Gaia doesn't send it.")
                    # the rows in it are read, and logged, when someone opens it
                    if (
                        box.open
                    ):  # never the message without its rows: it could be copied before they are there
                        with st.spinner("Getting the rows for this message…"):
                            words = m.owner_note(rule_id)
                        st.code(words, language=None, wrap_lines=True)
            if c["may_write"] and st.button("Correct it yourself", key=f"cor_own_{rule_id}", type="tertiary"):
                st.session_state.pop("own_correction", None)
                _own_correction(m, rule_id, what)


def _off(m: AppModel, back: dict[str, Any]) -> None:
    """The correction somebody took back or turned down, and the way to get it again: Gaia doesn't draft it twice."""
    cid = back["correction_id"]
    who = f" by {e(back['by'])}" if back["by"] else ""
    when = f", {e(ui._near(back['when']))}" if back["when"] else ""
    why = f" Why: {e(back['why'].rstrip('.'))}." if back["why"] else ""
    with st.container(key=f"small_off_{cid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<div class="panel-text"><b>{"Rejected" if back["rejected"] else "Taken back"}{who}{when}:</b> '
            f"{e(back['title'])}.{why} Gaia doesn't draft it again by itself.</div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        pressed = back["may"] and st.button("Decide it again", key=f"cor_again_{cid}")
        if pressed and ui._guard(m.reopen_item, "dq_correction", cid) is not None:
            ui._run().clear()
            ui._done("It waits for a decision again. Look at the values, then approve or reject it.")


def _used(m: AppModel, u: dict[str, Any], where: str) -> None:
    """An approved correction, and the button that takes it back."""
    cid = str(u["correction_id"])
    state = (
        f"Not in the corrected table yet: {e(str(u['publish_error']))}"
        if u.get("publish_error")
        else "Approved. The corrected table is being updated."
        if u["status"] != "published"
        else "The loaded table passes the rule now, so this may not be needed any more."
        if u.get("fixed_at_source")
        else f"In use in {mono(where)}"
    )
    with st.container(key=f"small_used_{cid}", horizontal=True, vertical_alignment="center"):
        st.markdown(
            f'<div class="panel-text"><b>{e(str(u["title"]))}.</b> {state}</div>',
            unsafe_allow_html=True,
            width="stretch",
        )
        if not u["may"]:
            return
        with st.popover("Take back"):
            meta("The corrected table shows these values as they were loaded again.")
            reason = ui._typed_in(
                st.text_input, "Why?", key=f"cor_off_why_{cid}", placeholder="Needed to take it back"
            )
            if need.button("Take it back", key=f"cor_off_{cid}", needs=reason) and (
                ui._guard(m.retire_item, "dq_correction", cid, reason) is not None
            ):
                ui._run().clear()
                still = any(t["target"] == where and t["leaving"] for t in m.corrected_tables())
                ui._done(
                    "Taken back. Until the corrected table is written again, it still holds the corrected values. See "
                    "Corrected tables on this page."
                    if still
                    else "Taken back. The corrected table shows these values as they were loaded again."
                )


def _corrected_tables(m: AppModel, shown: set[str]) -> None:
    """Corrected copies of tables, with the corrections whose rule isn't in the list above."""
    try:
        got = m.corrected_tables()
    except Exception:  # before the update that adds corrections has run
        return
    if not got:
        return
    going = [t for t in got if t["leaving"]]
    if going or any(c["status"] == "approved" for t in got for c in t["corrections"]):
        job_status.watch(
            m, {CORRECT_JOB: None, PUBLISH_JOB: None}
        )  # the page changes when the copy is written
    with st.expander(f"Corrected tables ({len(got)})", expanded=bool(going)):
        for t in got:
            text(f"{mono(ui._short(t['asset']))} with its corrections is {mono(str(t['target']))}")
            if t["leaving"]:
                st.warning(_leaving(m, t))
            elif not t["corrections"]:
                meta("No corrections are in use. It shows the table as it was loaded.")
            for c in t["corrections"]:
                if str(c["correction_id"]) not in shown:
                    _used(m, c, str(t["target"]))


def _leaving(m: AppModel, t: dict[str, Any]) -> str:
    """What a corrected copy still holds after it was taken back, who reads it, and until when."""
    n = len(t["leaving"])
    what = f"{ui._plain(t['leaving'][0])}" if n == 1 else f"{n} corrections"
    by = [ui._plain(x) for x in t["read_by"]]
    who = (
        f" Until then these still read the corrected values: {', '.join(by)}."
        + (
            " A table that a mapping has built from them changes when it is built again."
            if any(x.startswith("the mapping") for x in by)
            else ""
        )
        if by
        else " No mapping or KPI in Gaia reads it. Someone who opens the table itself still sees the corrected values."
    )
    return (
        f"Taken back, but still in this table: {what}. Gaia is taking {'it' if n == 1 else 'them'} out now. If that "
        f"doesn't work, it tries again {m.publish_wait()}.{who}"
    )


def _several(names: list[str]) -> str:
    return ", ".join(e(x) for x in names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


def corrected_readers(m: AppModel) -> None:
    """Corrections are only worth making when something uses them (D-218): each corrected copy, and what reads it."""
    try:
        got = [t for t in m.corrected_readers() if t["projects"] or t["kpis"]]
    except Exception:  # before the update that adds this has run
        return
    if not got:
        return
    with st.container(key="panel_rows_corrected"):
        panel_head(
            "corrected",
            "Use the corrected data",
            "Each one reads the table as it was loaded, mistakes included, until you choose the corrected data",
        )
        for i, t in enumerate(got):
            asset, name = str(t["asset"]), ui._short(t["asset"])
            for p in t["projects"]:
                what = f"Mapping {e(p['name'])} · reads {mono(name)}"
                on = p["reads"] == "corrected"
                if p["why_not"] and not on:
                    _reader(what, f"Stays on the loaded data: {p['why_not']}.", f"{i}_{p['id']}")
                    continue
                if _reader(
                    what,
                    f"Can't run on the corrected data any more: {p['why_not']}."
                    if on and p["why_not"]
                    else _chosen(p, on)
                    if p["reads"]
                    else "You see the rows that change first. Then Gaia writes the code again, for you to approve."
                    if m.can_run_jobs()
                    else "Reads the table as it was loaded. An engineer chooses this.",
                    f"{i}_{p['id']}",
                    on,
                    m.can_run_jobs(),
                    p["reads"] == "",
                ):
                    _mapping_corrected(m, str(p["id"]), str(p["name"]), asset, not on)
            if t["kpis"]:
                on = t["kpis_read"] == "corrected"
                n = len(t["kpis"])
                says = (
                    f"Decide {_several(t['kpis_wait'])} first: a change to it is waiting for review."
                    if t["kpis_wait"]
                    else "Calculated on the corrected data."
                    if on
                    else "You see each number before and after first. They change together."
                )
                if _reader(
                    f"{'KPI' if n == 1 else f'{n} KPIs'} on {mono(name)} · {_several([str(k['name']) for k in t['kpis']])}",
                    says,
                    f"{i}_kpis",
                    on,
                    bool(t["kpis_may"]),
                    t["kpis_read"] == "",
                ):
                    st.session_state.pop("kpis_corrected", None)
                    _kpis_corrected(m, asset, not on)


def _chosen(p: Mapping[str, Any], on: bool) -> str:
    """What a mapping reads, by its approved code and not by what was chosen a moment ago."""
    want, other = ("corrected", "loaded") if on else ("loaded", "corrected")
    if p["code"] in ("waits", "writing"):
        state = (
            "Its new code waits for approval." if p["code"] == "waits" else "Gaia is writing its code again."
        )
        return f"You chose the {want} data. {state} Until that is approved, its table keeps reading the {other} data."
    if not on:
        return "Reads the table as it was loaded, mistakes included."
    if not p["code"]:
        return "Its code isn't written yet. It will read the corrected data."
    return "Uses the corrected data. Pipelines built from this mapping do too."


@st.dialog("Change what this mapping reads", width="large")
def _mapping_corrected(m: AppModel, pid: str, name: str, asset: str, on: bool) -> None:
    """What changes, before anything does. The choice alone moves no data: the code is written again and approved."""
    with st.spinner("Getting the rows that change…"):
        got = m.mapping_on_corrected(pid, asset)
    want, now = ("corrected", "loaded") if on else ("loaded", "corrected")
    text(
        f"<b>{e(name)}</b> reads {mono(ui._short(asset))} as it was loaded. With the corrected data it gets the "
        "values below instead."
        if on
        else f"<b>{e(name)}</b> reads {mono(ui._short(asset))} with its corrections. With the loaded data it gets the "
        "values below as they were loaded, mistakes included."
    )
    if not got["corrections"]:
        text("No correction is in use in this table now, so no row changes.")
    for c in got["corrections"]:
        text(f"<b>{e(c['title'])}</b>")
        if c["withheld"]:
            st.info(c["withheld"], icon=":material/visibility_off:")
        rule_rows.changed_rows(c["rows"], c["rows_hidden"], c["changed"], c["names"])
    meta(
        f"Gaia then writes the mapping's code again. Its table keeps reading the {now} data until someone approves "
        "that code, under Mapping."
        if got["has_code"]
        else f"This mapping has no code yet, so nothing changes now. The first code reads the {want} data."
    )
    with st.container(horizontal=True, key="mapping_corrected_bar"):
        if st.button(f"Use the {want} data", type="primary", key="mapping_corrected_go") and ui._try(
            m.use_corrected, pid, asset, on
        ):
            ui._run().clear()
            ui._done(
                f"Chosen. Gaia is writing the code of {name} again, for you to approve."
                if got["has_code"]
                else f"Chosen. The first code of {name} reads the {want} data."
            )
        if st.button("Cancel", key="mapping_corrected_no"):
            st.rerun()


def _reader(what: str, says: str, key: str, on: bool = False, may: bool = False, new: bool = False) -> bool:
    with st.container(key=f"prow_reads_{key}", horizontal=True, vertical_alignment="center"):
        st.markdown(f"{what}<div class='gaia-meta'>{says}</div>", unsafe_allow_html=True, width="stretch")
        if not may:
            return False
        return st.button(
            "Use the loaded data" if on else "Use the corrected data",
            key=f"reads_{key}",
            type="primary" if new else "secondary",
        )


@st.dialog("Change what these KPIs are calculated on")
def _kpis_corrected(m: AppModel, asset: str, on: bool) -> None:
    held = st.session_state.get("kpis_corrected") or {}
    if held.get("asset") != asset:
        with st.spinner("Calculating both…"):
            held = {"asset": asset, "rows": m.kpis_on_corrected(asset)}
        st.session_state["kpis_corrected"] = held
    now, then = ("loaded", "corrected") if on else ("corrected", "loaded")

    def shown(v: Any) -> str:
        if isinstance(v, int | float) and not isinstance(v, bool):
            return f"{v:,.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else f"{v:,}"
        return "No value" if v is None else e(str(v))

    def cell(r: dict[str, Any], which: str) -> str:
        if which in r["failed"]:
            return "Couldn't calculate"
        if r["hidden"]:
            return "Hidden" if which == now else f"Hidden, {'it changes' if r['changes'] else 'the same'}"
        return shown(r[which])

    st.markdown(
        f"People approved corrections to {mono(ui._short(asset))}, but these KPIs still use the values as they were "
        "loaded. Look at what changes, then confirm."
        if on
        else f"These KPIs use the corrected values in {mono(ui._short(asset))}. This puts them back on the table as it "
        "was loaded, mistakes included.",
        unsafe_allow_html=True,
    )
    st.markdown(
        html_table(
            ["KPI", "Now", "After"], [(e(r["name"]), cell(r, now), cell(r, then)) for r in held["rows"]]
        ),
        unsafe_allow_html=True,
    )
    if lost := [str(r["name"]) for r in held["rows"] if on and "corrected" in r["failed"]]:
        st.warning(
            f"Gaia couldn't calculate {_several(lost)} on the corrected data, so nobody can see what would change. "
            "Try again later. If it stays, ask an admin to run section 5b of Gaia's grants again."
        )
        return
    meta(
        "The formulas stay the same. Your name goes on each new version, and Gaia publishes them again."
        + (" Corrections approved later change these numbers too." if on else "")
    )
    if st.button(f"Use the {then} data", type="primary", key="kpis_corrected_go") and ui._try(
        m.use_corrected_kpis, asset, on
    ):
        ui._run().clear()
        st.rerun()


OWN = {
    "replace": "Say what each value should be",
    "tidy": "Write the values differently",
    "fill": "Fill blanks from another column",
    "blank": "Leave the bad values blank",
}
KEEP, BLANK = "Leave as it is", "(blank)"


@st.dialog("Correct it yourself", width="large", on_dismiss=redraw.closed("own_correction", "own_"))
def _own_correction(m: AppModel, rule_id: str, what: str) -> None:
    st.markdown(f"**{e(what)}**")
    held = st.session_state.get("own_correction") or {}
    if held.get("rule") != rule_id:  # read once per opening, not on every click in here
        try:
            with st.spinner("Looking at the table…"):
                held = {"rule": rule_id, "o": m.correction_options(rule_id)}
        except (PermissionError, ValueError, KeyError) as x:
            st.error(ui._err(x))
            return
        st.session_state["own_correction"] = held
    o = held["o"]
    if not o["kinds"]:
        st.info(o["why"] or "Gaia found no way to correct these values here.")
        return
    meta("Your own table doesn't change. Gaia keeps a corrected copy beside it, once this is approved.")
    k = f"own_{rule_id}"
    if len(o["kinds"]) == 1:
        kind = o["kinds"][0]
        text(f"<b>{e(OWN[kind])}</b>")
    else:
        kind = st.radio("What should Gaia do?", o["kinds"], format_func=lambda x: OWN[x], key=f"{k}_kind")
    params: dict[str, Any] = {}
    if kind == "replace":
        meta(
            (
                "1 value fails. Write what it should be."
                if len(o["values"]) == 1
                else f"{len(o['values']):,} different values fail. Write what each should be."
            )
            + " Empty rows stay as they are."
        )
        blank = {} if o.get("needed") else {"Make blank": False}
        rows = [
            {"Loaded value": v["value"], "Rows": v["rows"], "Should be": None, **blank} for v in o["values"]
        ]
        choose = (
            st.column_config.SelectboxColumn(options=o["accepted"])
            if 0 < len(o.get("accepted") or []) <= 200
            else st.column_config.TextColumn()
        )
        got = st.data_editor(
            ui._df(rows),
            hide_index=True,
            disabled=["Loaded value", "Rows"],
            column_config={"Should be": choose},
            key=f"{k}_values",
            placeholder="Fill in",
        )
        params["map"] = {
            r["Loaded value"]: None if r.get("Make blank") else str(r["Should be"])
            for r in got.to_dict("records")
            if r.get("Make blank") or (isinstance(r["Should be"], str) and r["Should be"] != "")
        }
    elif kind == "tidy":
        steps = st.multiselect(
            "How should they be written?",
            list(o["steps"]),
            placeholder="Choose one or more steps, in the order Gaia should take them",
            format_func=lambda x: str(o["steps"][x]).capitalize(),
            key=f"{k}_steps",
            select_all=False,
        )
        params["steps"] = steps
        meta("Only values that break the rule change, and only where the result obeys it.")
    elif kind == "fill":
        fills = o.get("fills") or {}
        params["from"] = st.selectbox(
            "Rows that share the same",
            o["columns"],
            format_func=lambda c: (
                f"{c} (fills {fills[c]:,} blank{'' if fills[c] == 1 else 's'})" if c in fills else c
            ),
            key=f"{k}_from",
        )
        meta("A blank is filled only when every other row with the same value there agrees.")
    off = not (params.get("map") or params.get("steps") or params.get("from") or kind == "blank")
    if st.button("Try it on the table", key=f"{k}_go", type="primary", disabled=off):
        row = ui._guard(m.propose_correction, rule_id, kind, params)
        if row is not None:
            ui._run().clear()
            ui._open_item(
                "dq_correction", str(row["correction_id"]), back=("Quality", "Back to Fix what fails")
            )


@st.dialog("What fails", width="large")
def _rows_dialog(m: AppModel, rule_id: str, what: str) -> None:
    d = m.item("dq_rule", rule_id)
    got = d.get("latest") or {}
    st.markdown(f"**{e(what)}**")
    meta(
        f"{ui._short(d['asset'])}, {_of(int(got.get('rows_failed') or 0), int(got.get('rows_checked') or 0))} "
        f"failed, checked {ui._near(got.get('when'))}"
    )
    if d.get("values_withheld"):
        st.info(d["values_withheld"], icon=":material/visibility_off:")
    elif got.get("error"):
        st.error(ui._err(str(got["error"])))
    elif got.get("samples"):
        rule_rows.draw(got, d["row"])
        if not got.get("masked"):
            meta("Personal data is not masked right now.")
        if q := m.failing_query(rule_id, full=True):
            leaving.all_rows(q, "fail_all")
    else:
        text("This rule looks at the whole table, so there are no single rows to show.")
    if st.button("Open the rule", key="fail_open"):
        ui._open_item("dq_rule", rule_id, back=("Quality", "Back to Fix what fails"))


def loads(v: Any, empty: Any) -> Any:
    try:
        got = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return empty
    return got if isinstance(got, type(empty)) else empty
