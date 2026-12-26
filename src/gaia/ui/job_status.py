"""How a job stands, said the same way on every page, and the button that starts it (D-202).

One line says it: queued, running, finished or failed, since when, and what comes next. While a job is queued or
running its button is off and the page says why, so nobody starts it twice.
"""

from __future__ import annotations

import hashlib
import html
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import streamlit as st

from gaia.services import autopilot
from gaia.services.job_state import (
    CANCELLED,
    DONE,
    FAILED,
    NEVER,
    NEVER_BEGAN,
    QUEUED,
    RUNNING,
    JobState,
    unfinished,
)
from gaia.ui import desk, redraw
from gaia.ui import screens as ui
from gaia.ui.model import AppModel

e = html.escape
OFF = "Schedule is off"
AUDIT_FOUND = "Is the log intact?"  # the tab of the Audit page that lists what a check found
WAIT_SECONDS = 45  # how often a page with a run that waits draws itself again
WATCH_SECONDS = 8  # how often a page with a job going looks whether it is done
CHIP = {
    QUEUED: ("Queued", "mid"),
    RUNNING: ("Running", "mid"),
    DONE: ("Finished", "hi"),
    FAILED: ("Failed", "lo"),
    CANCELLED: ("Cancelled", ""),
    NEVER: ("Not run yet", ""),
}
Params = dict[str, str] | None

# What makes Gaia start a job by itself besides its schedule: the step before it is done (services/autopilot.py),
# or a person's decision. ``True``: only while "Start the next step when it's ready" is on in Settings.
STARTS_WHEN: dict[str, tuple[str, bool]] = {
    "gaia-core-infer-meanings": ("Part of Find and describe tables", False),
    "gaia-core-publish": ("Also right after an approval", False),
    "gaia-dq-corrections": ("Right after a correction is approved or taken back", False),
    "gaia-dq-draft": ("When a table is newly described", True),
    "gaia-map-propose": ("When a mapping project is created", False),
    "gaia-map-codegen": ("When every mapping in a project is decided", True),
    "gaia-map-match": ("Once your tables are described", True),
    "gaia-pipe-draft": (
        "When the first mapping code is approved, and when a table it loads has newer approved code",
        True,
    ),
    "gaia-gov-apply": ("When an access change is approved", False),
    "gaia-pipe-act": ("When a pipeline action is approved", False),
}


# Times in the reader's own time zone --------------------------------------------------------------------------
def zone() -> ZoneInfo:
    """The browser's time zone; UTC when it doesn't say."""
    try:
        return ZoneInfo(str(st.context.timezone or "UTC"))
    except Exception:
        return ZoneInfo("UTC")


def clock(at: datetime | None, now: datetime | None = None) -> str:
    """ "today, 06:00 EST", "tomorrow, 02:30 EST", "Monday, 05:00 EST", "Dec 20, 15:26 EST"."""
    if at is None:
        return ""
    z = zone()
    t, today = at.astimezone(z), (now or datetime.now(UTC)).astimezone(z).date()
    days = (t.date() - today).days
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(days)
    if day is None:
        day = (
            f"{t:%A}" if 1 < days < 7 else f"{t:%b} {t.day}" + ("" if t.year == today.year else f" {t.year}")
        )
    return f"{day}, {t:%H:%M} {t.tzname()}"


# The state, once per drawing of the page ----------------------------------------------------------------------
def state(m: AppModel, job: str, params: Params = None) -> JobState:
    kept: dict[Any, JobState] = ui._run().setdefault("job_states", {})
    key = (job, tuple(sorted((params or {}).items())))
    if key not in kept:
        kept[key] = m.job_state(job, params)
    return kept[key]


def chip(s: JobState) -> str:
    word, cls = ("Waiting", "mid") if s.state == RUNNING and s.waits else CHIP[s.state]
    if s.state == DONE and unfinished(s.row)[0]:
        word, cls = "Not all done", "lo"
    return f'<span class="gaia-chip {cls}">{word}</span>'


def sentence(m: AppModel, s: JobState) -> str:
    """What the chip leaves out: since when, and who or what started it."""
    at = clock(s.at)
    if s.state == NEVER:
        return ""
    if not s.busy:
        return at
    who = (
        "its schedule"
        if s.scheduled
        else "you"
        if s.by and s.by.lower() == m.actor.name.lower()
        else s.by
        if "@" in s.by
        else ""
    )
    out = f"since {at.removeprefix('today, ')}" if at else ""
    if s.through:
        out += f", as part of {ui.JOB_TITLES.get(s.through, s.through)}"
    elif who:
        out += f", started by {who}"
    if s.state == RUNNING and s.waits:
        out += ". It waits for a free place in Databricks and starts by itself"
    return out


def lasts(seconds: float) -> str:
    """ "less than a minute", "about 5 minutes", "about 2 hours"."""
    if seconds < 50:
        return "less than a minute"
    minutes = max(1, round(seconds / 60))
    if minutes < 90:
        return f"about {minutes} minute{'' if minutes == 1 else 's'}"
    return f"about {round(minutes / 60)} hours"


def how_long(m: AppModel, s: JobState, params: Params = None, now: datetime | None = None) -> str:
    """How long the job usually takes and, while it runs, when it is probably done. "" when nothing says so."""
    job = s.through or s.job
    if params is None and s.busy:  # what the run going now covers decides which runs it is like
        params = next((r.get("params") for r in m.active_jobs() or [] if r["job"] == job), None)
    took = m.usual_run(job, params)
    if took is None:
        return "No run like this has finished yet, so Gaia can't say how long it takes." if s.busy else ""
    if not s.busy:
        return f"Usually takes {lasts(took)}."
    if s.waits:
        return f"Once it starts, it usually takes {lasts(took)}."
    if s.at is None:
        return f"It usually takes {lasts(took)}."
    done, t = (s.began or s.at) + timedelta(seconds=took), now or datetime.now(UTC)
    going = (t - (s.began or s.at)).total_seconds()
    if going > max(5 * took, took + 20 * 60):  # more work doesn't explain this any more
        return (
            f"It usually takes {lasts(took)}, and this run has been going for {lasts(going)}. It may have stopped "
            "without saying so. If nothing moves, cancel it under Jobs and start it again."
        )
    if done <= t:
        return f"It usually takes {lasts(took)}. This run is taking longer, which happens when there is more to do."
    return f"It usually takes {lasts(took)}, so it should be done around {done.astimezone(zone()):%H:%M}."


def why_off(s: JobState) -> str:
    """Why the button can't be pressed."""
    if s.through:
        name = ui.JOB_TITLES.get(s.through, s.through)
        return f"{name} is {'waiting to start' if s.waits else 'running'}, and it does this too."
    if s.state == QUEUED:
        return "It's already queued and starts by itself. Pressing again would only run it twice."
    if s.waits:
        return "It's waiting for a free place and starts by itself. Pressing again would only run it twice."
    return "It's already running. You can start it again when it's done."


def line(m: AppModel, job: str, where: Any = None, params: Params = None) -> JobState:
    s = state(m, job, params)
    if s.state == NEVER:  # the step bar above says so (D-203)
        return s
    says = sentence(m, s)
    (where or st).markdown(
        f'<div class="gaia-meta">{chip(s)} {e(says)}</div>', unsafe_allow_html=True, width="content"
    )
    return s


def busy_note(s: JobState, params: Params = None) -> None:
    """Under the button while the job is queued or running: why it is off, how long it takes, and that the page may
    be left."""
    if s.busy:
        st.markdown(
            f'<div class="gaia-meta"><span class="cc-spin"></span> {e(why_off(s))} {e(how_long(ui._model(), s, params))} '
            "You can leave this page. Gaia keeps going.</div>",
            unsafe_allow_html=True,
        )


def went_wrong(m: AppModel, s: JobState) -> None:
    """A failed run in plain words, with the full error folded; and what a finished one couldn't do."""
    if s.state == DONE and (left := unfinished(s.row)[1]):
        said = " ".join(f"{x.rstrip('.')}." for x in left[:3])
        more = f" And {len(left) - 3} more." if len(left) > 3 else ""
        st.markdown(
            f'<div class="gaia-meta">It couldn\'t do all of its work. {e(ui._err(said))}{more}</div>',
            unsafe_allow_html=True,
        )
    if s.state != FAILED:
        return
    if s.row is not None and s.row.get("error"):
        st.markdown(f'<div class="gaia-meta">{e(ui.why_failed(s.row, m))}</div>', unsafe_allow_html=True)
        full = str(s.row["error"])
        if autopilot.diagnose(full).kind == "audit":
            if m.can_audit() and st.button("Open Audit", key=f"wrong_audit_{s.job}", type="primary"):
                st.session_state["logtab"] = AUDIT_FOUND
                st.switch_page(ui._pages()["Audit"])
            if (at := full.find("Audit check failed")) >= 0:  # not a fault, so no traceback
                full = full[at:]
    else:
        st.markdown(
            f'<div class="gaia-meta">{e(s.detail) if s.detail == NEVER_BEGAN else "It stopped before Gaia could record why. You can start it again."}</div>',
            unsafe_allow_html=True,
        )
        full = "" if s.detail == NEVER_BEGAN else s.detail
    if full:
        with st.expander("What the check wrote" if full.startswith("Audit check") else "The full error"):
            st.code(ui._err(full)[-1500:], language=None, wrap_lines=True)


def button(
    m: AppModel,
    job: str,
    label: str,
    *,
    key: str,
    where: Any = None,
    params: Params = None,
    disabled: bool = False,
    help: str | None = None,
    **kw: Any,
) -> bool:
    """A button that starts ``job``; off while it is queued or running."""
    s = state(m, job, params)
    return bool(
        (where or st).button(
            label, key=key, disabled=disabled or s.busy, help=why_off(s) if s.busy else help, **kw
        )
    )


def started(run_id: str | None, label: str) -> None:
    """After a press: say it, and draw the page again so its button is off."""
    if not run_id:
        st.warning(f"Couldn't start {label}: the job isn't deployed, or the app isn't allowed to run it.")
        return
    ui._run().pop("job_states", None)
    ui._done(f"Started: {label}. It runs in the background, so you can leave this page.")


def watch(m: AppModel, jobs: Mapping[str, Params]) -> None:
    """Draw the page again when one of these jobs starts or ends. Draws nothing itself."""
    jobs = dict(jobs)
    was = m.job_signature(jobs)
    waits = any(s.state == RUNNING and s.waits for s in ui._run().get("job_states", {}).values())
    drawn = time.monotonic()
    key = "job_" + hashlib.md5(repr(sorted(jobs.items())).encode(), usedforsecurity=False).hexdigest()[:8]
    redraw.listen()

    @st.fragment(run_every=WATCH_SECONDS)
    def look() -> None:
        # the platform doesn't say when a run that waits begins, so the page looks at Gaia's own record now and then
        news = m.job_signature(jobs) != was or (waits and time.monotonic() - drawn > WAIT_SECONDS)
        if news and redraw.when_free(key, "There is news on this page.", wait=desk.asked(m)):
            ui._run().clear()
            st.rerun()

    look()


def said(s: dict[str, Any]) -> str:
    """``schedules.words`` with the time in the reader's zone: "Every day, 01:00 EST"."""
    from gaia.services import schedules

    words, at = schedules.words(s), schedules.next_run(s)
    kind = schedules.describe(s.get("cron"))["kind"]
    if at is None or kind not in ("daily", "weekly"):
        return words
    t = at.astimezone(zone())
    return f"{'Every day' if kind == 'daily' else f'Every {t:%A}'}, {t:%H:%M} {t.tzname()}"


def by_itself(m: AppModel, job: str) -> str:
    """When Gaia starts the job without being asked: its schedule, its next run, and what else sets it off.
    Empty when only a person does."""
    from gaia.services import schedules
    from gaia.ui.browse import _plans

    plans, out = _plans(m), []
    if job in plans:
        s = plans[job]
        if s is None:
            out.append("On a schedule")
        elif s.get("paused"):
            out.append(OFF)
        elif (at := schedules.next_run(s)) is not None:
            often = schedules.words({**s, "timezone": ""}).split(",")[0]
            out.append(f"{often}. Next {clock(at)}")
        else:
            out.append(schedules.words(s))
    if job in STARTS_WHEN:
        when, auto = STARTS_WHEN[job]
        if not auto or m.g.cfg.autopilot.enabled:
            out.append(when)
    return ". ".join(out)
