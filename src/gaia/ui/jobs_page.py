"""Jobs: everything Gaia does, in one place (D-202). What is queued or running now, and for each job when it runs
by itself, how it stands, and what it waits for from a person."""

from __future__ import annotations

import html
from dataclasses import replace
from typing import Any

import streamlit as st

from gaia.services.job_state import FAILED, QUEUED, RUNNING, STOPPED, JobState, ended_ids, when
from gaia.ui import desk, job_status, layout
from gaia.ui import screens as ui
from gaia.ui.browse import _recent, panel_head
from gaia.ui.model import AUDIT_JOBS, MODULE_SCREEN, REVIEW_STEP, REVIEW_WORDS, AppModel

e = html.escape

# The jobs whose results a person decides on -> the kinds of draft
DRAFTS: dict[str, tuple[str, ...]] = {
    "gaia-core-discover": tuple(t for t, _ in REVIEW_WORDS["core"]),
    "gaia-dq-draft": ("dq_rule",),
    "gaia-dq-run": ("dq_correction",),
    "gaia-map-propose": tuple(t for t, _ in REVIEW_WORDS["mapping"] if t != "map_artifact"),
    "gaia-map-codegen": ("map_artifact",),
    "gaia-map-match": ("match_set",),
    "gaia-pipe-draft": tuple(t for t, _ in REVIEW_WORDS["pipelines"]),
    "gaia-kpi-discover": ("kpi_candidate",),
    "gaia-gov-scan": ("gov_control",),
}
# What has to be approved before a job has anything to do: (kind, what to say, the step to open)
FIRST: dict[str, tuple[str, str, str]] = {
    "gaia-dq-run": ("dq_rule", "Approve quality rules first", "review"),
    "gaia-pipe-draft": ("map_artifact", "Approve mapping code first", "review"),
}


def page() -> None:
    m = ui._model()
    head = ui._header(
        "Jobs",
        "What Gaia is doing now, what it does by itself and when, and what waits for you. This page is for an "
        "engineer. If that isn't you, start from Home.",
    )
    if m.is_admin() and head.button("Change schedules", key="jobs_schedules", icon=":material/schedule:"):
        st.session_state["set_page"] = "schedules"
        st.switch_page(ui._pages()["Settings"])
    goal = ui._from_goal("Run")
    if goal.get("job") and not goal.get("failed"):
        name = ui.JOB_TITLES.get(str(goal["job"]), str(goal["job"]))
        st.info(f"Next for your goal: **{name}**. Press Run now on it below.")
    if scope := m.role_tables():
        st.info(
            f"Your role is for {' and '.join(scope)}. A job you start works on those tables only. The jobs without a "
            "button look at every table, so an engineer or admin of every table starts them."
        )
    jobs = [j for j in m.runnable_jobs() if not j.per_pipeline]
    ui._run()["job_states"] = {(k, ()): s for k, s in m.job_states([j.job for j in jobs]).items()}
    left, right = st.columns([2.6, 1], gap="medium")
    recent = m.recent_runs()  # read once: the two lists on this page then say the same about a run
    with left:
        _now(m, recent)
        _groups(m, jobs, str(goal.get("job") or ""))
    with right:
        _recent(m, recent)
    if goal.get("failed"):  # from Home's line about it: open at that job, not at the top
        layout.bring_into_view(_row_key(str(goal["job"]), on=True))
    job_status.watch(m, {j.job: None for j in m.runnable_jobs()})


# Now --------------------------------------------------------------------------------------------------------
def _now(m: AppModel, recent: list[dict[str, Any]]) -> None:
    """Every run that is queued or running, each with its own Cancel, and this person's own drafting."""
    from datetime import UTC, datetime

    runs, recorded = m.active_jobs(), {str(r.get("platform_run_id") or ""): r for r in m.running_runs()}
    rows: list[tuple[JobState, str, dict[str, Any] | None]] = []
    over = ended_ids(recent)  # finished, though the platform still lists it
    for r in runs or []:
        if str(r["run_id"]) in over:
            continue
        p = r.get("params") or {}
        s = JobState(
            str(r["job"]),
            str(r["state"]),
            r.get("started_at"),
            by=str(p.get("requested_by") or ""),
            scheduled=bool(r.get("scheduled")),
            run_id=str(r["run_id"]),
        )
        known = ui._run().get("job_states", {}).get((s.job, ()))
        if known is not None and known.run_id == s.run_id:  # it also knows whether the run has begun
            s = replace(s, begun=known.begun, began=known.began)
        about = str(p.get("asset") or "")
        row = recorded.pop(s.run_id, None)
        if row is not None and s.state == QUEUED:  # it writes its record when it begins, as Recent runs shows
            s = replace(s, state=RUNNING, at=when(row.get("started_at")) or s.at)
        rows.append((s, about, row))
    late = datetime.now(UTC) - m.run_timeout()
    for r in recorded.values():  # Gaia's own records: all there is when the platform can't say
        at = when(r.get("started_at"))
        if at is not None and at < late:
            s = JobState(str(r["job"]), FAILED, at, detail=STOPPED)
        elif runs is not None and str(r.get("platform_run_id") or "").isdigit():
            continue  # it has just ended
        else:
            s = JobState(str(r["job"]), RUNNING, at, by=str(r.get("requested_by") or ""))
        rows.append((s, "", r))
    work = [w for w in desk.mine(m) if w.going]
    if not rows and not work:
        return
    with st.container(key="panel_rows_now"):
        panel_head("now", "Queued and running now")
        for w in work:
            with st.container(key=f"prow_work_{w.key}"):
                st.markdown(
                    f'<div class="rowq"><div><b>{e(w.says)}</b><span class="gaia-meta">For you, on '
                    f'{e(w.page or "another page")}</span></div><span class="gaia-chip mid">Running</span></div>',
                    unsafe_allow_html=True,
                )
        for i, (s, about, row) in enumerate(rows):
            _now_row(m, i, s, about, row)


def _now_row(m: AppModel, i: int, s: JobState, about: str, row: dict[str, Any] | None) -> None:
    says = job_status.sentence(m, s)
    if about:
        n = about.count(",") + 1
        says += f". For {ui._short(about)}" if n == 1 else f". For {n} tables"
    if s.busy:
        says += f". {job_status.how_long(m, s, (row or {}).get('params') or ({'asset': about} if about else None))}"
    if s.state == FAILED:
        says = f"Since {job_status.clock(s.at)}. It probably stopped; Cancel clears it"
    with st.container(
        key=f"prow_now_{i}", horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"
    ):
        st.markdown(
            f'<div class="rowq"><div><b>{e(ui.JOB_TITLES.get(s.job, s.job))}</b><span class="gaia-meta">'
            f"{e(says[:1].upper() + says[1:])}</span></div>{job_status.chip(s)}</div>",
            unsafe_allow_html=True,
            width="stretch",
        )
        if not m.can_run_jobs() or (row is None and s.state != QUEUED):
            return
        with st.container(key=f"small_now_{i}", width="content").popover("Cancel"):
            st.markdown(
                "Takes it out of the queue. Nothing has run yet."
                if row is None
                else "Stops this run. Work it already saved stays. Run it again later to finish."
            )
            rid = s.run_id if row is None else str(row["run_id"])
            if st.button("Cancel the run", key=f"cancel_{rid}", type="primary"):
                if row is None:
                    gone = ui._guard(m.cancel_queued, s.job, rid)
                    if gone is not None:
                        ui._done(
                            "Cancelled." if gone else "It has started since. Cancel it as a running job."
                        )
                    return
                n_ = ui._guard(m.cancel_job, s.job, rid)
                if n_ is not None:
                    ui._done(
                        "Cancelled."
                        if n_
                        else "Marked cancelled. If it still runs in Databricks, stop it under Jobs & Pipelines."
                        if m.g.cfg.adapter == "databricks"
                        else "Cleared: it had already stopped."
                    )


# Every job --------------------------------------------------------------------------------------------------
def _groups(m: AppModel, jobs: list[Any], want: str) -> None:
    names = {**ui.MODULE_LABEL, "core": "Meanings"}
    waiting = m.waiting_by_type()
    names["audit"] = "Audit log"
    part = {j.job: "audit" if j.job in AUDIT_JOBS else j.module for j in jobs}
    for mod in dict.fromkeys(part.values()):
        with st.container(key=f"panel_rows_jobs_{mod}"):
            panel_head(f"jobs_{mod}", names.get(mod, mod))
            for j in (j for j in jobs if part[j.job] == mod):
                _job_row(m, j, waiting, on=j.job == want)


def _needs(m: AppModel, job: str, s: JobState, waiting: dict[str, int]) -> tuple[str, str]:
    """What this job waits for from a person: (what to say, the step to open)."""
    if n := sum(waiting.get(t, 0) for t in DRAFTS.get(job, ())):
        module = next(j.module for j in m.runnable_jobs() if j.job == job)
        return f"{n:,} draft{'' if n == 1 else 's'} waiting for a decision", REVIEW_STEP.get(module, "review")
    if job in FIRST and not s.busy:
        kind, says, step = FIRST[job]
        c = m.item_counts(kind)
        if not c["approved"] + c["published"]:
            return says, step
    return "", ""


def _row_key(job: str, *, on: bool) -> str:
    return f"prow_{'on_' if on else ''}job_{job}"


def _job_row(m: AppModel, j: Any, waiting: dict[str, int], *, on: bool) -> None:
    s = job_status.state(m, j.job)
    alone, says = job_status.by_itself(m, j.job), job_status.sentence(m, s)
    needs, step = _needs(m, j.job, s, waiting)
    screen = MODULE_SCREEN[j.module]
    with st.container(key=_row_key(j.job, on=on)):
        with st.container(
            key=f"jobline_{j.job}",
            horizontal=True,
            vertical_alignment="center",
            horizontal_alignment="distribute",
        ):
            st.markdown(
                f'<div class="rowjob wide"><div><b>{e(j.label)}</b><span>{e(j.what)}</span></div>'
                f"<div><b>{'By itself' if alone not in ('', job_status.OFF) else 'Only when you press'}</b>{e(alone)}</div>"
                f"<div>{job_status.chip(s)}<br>{e(says)}"
                + (f"<br>{e(took)}" if (took := job_status.how_long(m, s)) else "")
                + (f"<br><b>{e(needs)}</b>" if needs else "")
                + "</div></div>",
                unsafe_allow_html=True,
                width="stretch",
            )
            act = st.container(
                key=f"small_job_{j.job}", width="content", horizontal=True, horizontal_alignment="right"
            )
            if needs and screen in ui._pages() and act.button("Open", key=f"needs_{j.job}"):
                ui._open_step(screen, j.module, step)
            if m.may_start(j.job) and job_status.button(m, j.job, "Run now", key=f"run_{j.job}", where=act):
                ui._start(m, j.job, j.label)
        job_status.went_wrong(m, s)
