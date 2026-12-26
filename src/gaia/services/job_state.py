"""Where each of GAIA's jobs stands: queued, running, finished, failed, or not run yet (D-202).

The platform's list of active runs comes first. One call covers every job, uses no compute, and knows a run
from the moment it is asked for, whoever or whatever asked. GAIA's own record of a run (``gaia_runs``) only
starts once the run has its machine, minutes later; it says how the last one ended. A run started here that
the platform's list doesn't show yet is remembered by the app itself.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from gaia.services import items
from gaia.services.container import Gaia

QUEUED, RUNNING, DONE, FAILED, CANCELLED, NEVER = "queued", "running", "done", "failed", "cancelled", "never"
FRESH = 4.0  # seconds one answer of the platform serves every page
ASKED_FOR = timedelta(minutes=10)  # how long a run nobody can look up is taken to be waiting
LOOK = 10.0  # seconds between two looks at Gaia's own record of a run the platform still lists
LOOK_FOR = timedelta(minutes=10)  # how old such a run may be, so a long one lets the warehouse sleep
RECENT = 20  # recorded runs looked through for one project's or pipeline's

# A job that takes one project or pipeline at a time: another one's run doesn't get in its way.
SCOPE = {
    "gaia-map-propose": "project",
    "gaia-map-codegen": "project",
    "gaia-map-match": "project",
    "gaia-pipe-validate": "pipeline",
    "gaia-pipe-deploy": "pipeline",
    "gaia-pipe-release": "pipeline",
    "gaia-pipe-act": "pipeline",
}
# The platform jobs that do this job's work as one of their own steps.
PART_OF = {
    "gaia-core-infer-meanings": ("gaia-core-discover",),
    "gaia-core-profile": ("gaia-core-discover",),
    "gaia-dq-monitor": ("gaia-dq-run",),
}
# Jobs whose platform run goes on with another job's step: their own record ends before the run does.
MORE_STEPS = ("gaia-core-discover", "gaia-core-profile", "gaia-dq-run")
NARROWS = ("asset", "project", "pipeline")  # parameters that make a run cover less than everything
NEVER_BEGAN = "It was asked for, but it never started. Start it again, or look at the job in Databricks."
STOPPED = "The run stopped before it could say how it went."


COUNTS_DATA = (
    "gaia-dq-run",
    "gaia-pipe-checks",
)  # their "failed" are rules that rows break, not work left undone


def unfinished(row: Mapping[str, Any] | None) -> tuple[int, list[str]]:
    """What a run that ended well couldn't do: (how many things, the reasons it wrote down). (0, []) when nothing."""
    if not row or str(row.get("status") or "").lower() != "succeeded":
        return 0, []
    got = items.loads(row.get("stats_json"), {})
    if not isinstance(got, dict):
        return 0, []
    failed = None if str(row.get("job")) in COUNTS_DATA else got.get("failed")
    errors = got.get("errors") if isinstance(got.get("errors"), list) else []
    said = [*(failed.values() if isinstance(failed, dict) else []), *(errors or [])]
    n = failed if isinstance(failed, int) else len(failed) if isinstance(failed, list | dict) else 0
    return max(n, len(said)), [str(x) for x in said]


class AlreadyGoing(ValueError):
    """The job is queued or running, so it wasn't started a second time."""


@dataclass(frozen=True)
class JobState:
    job: str
    state: str = NEVER
    at: datetime | None = None  # when it was asked for or started; when it ended, once it has
    by: str = ""  # who asked; empty when it isn't known
    scheduled: bool = False  # its own schedule started it
    run_id: str = ""  # the platform's id
    through: str = ""  # the job whose run this is, when it runs as part of another
    detail: str = ""  # why it failed, when GAIA has no record of the run itself
    row: dict[str, Any] | None = field(default=None, compare=False)  # GAIA's own record
    # The platform calls a run running from the moment it has it, also while it waits for a free place or a machine.
    begun: bool = field(default=True, compare=False)  # False: Gaia's own work hasn't started yet
    began: datetime | None = field(default=None, compare=False)  # when it did, where that is known

    @property
    def waits(self) -> bool:
        return self.state == QUEUED or (self.state == RUNNING and not self.begun)

    @property
    def busy(self) -> bool:
        return self.state in (QUEUED, RUNNING)


@dataclass
class _Asked:
    job: str
    run_id: str
    at: datetime
    by: str
    params: dict[str, str]
    failed: str | None = None  # how it ended, when the platform says it failed


class _Board:
    """What this app process knows, shared by everyone who has it open."""

    def __init__(self) -> None:
        self.lock = threading.Lock()  # the list below
        self.starting = threading.RLock()  # look, then start: one at a time, so two presses can't both start
        self.runs: list[dict[str, Any]] | None = None
        self.read_at = -1e9
        self.asked: list[_Asked] = []
        self.ids: dict[str, tuple[float, int | None]] = {}
        self.took: dict[bool, tuple[float, list[tuple[str, bool, float]]]] = {}
        self.looked: dict[
            str, float
        ] = {}  # when Gaia's own record of a run was last read, by the platform's id
        self.over: set[str] = set()  # runs it says have ended


_MAKING = threading.Lock()


def board(g: Gaia) -> _Board:
    with _MAKING:
        return cast(_Board, g.extras.setdefault("job_board", _Board()))


def when(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _params(p: Mapping[str, Any] | None) -> dict[str, str]:
    """What a run covers. A job's own parameter may be stored under its command-line name."""
    p = p or {}
    return {k: str(v) for k in NARROWS if (v := p.get(k) or p.get(f"{k}_flag"))}


def covers(run: Mapping[str, Any] | None, wanted: Mapping[str, Any] | None) -> bool:
    """Everything ``wanted`` asks for is in what ``run`` covers."""
    had, want = _params(run), _params(wanted)
    return all(want.get(k) == v for k, v in had.items())


def _meets(job: str, a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    """Two runs of the job are about the same thing: always, unless each names another project or pipeline."""
    key = SCOPE.get(job)
    if key is None:
        return True
    x, y = _params(a).get(key), _params(b).get(key)
    return not (x and y and x != y)


def _job_id(g: Gaia, job: str) -> int | None:
    b, find = board(g), getattr(g.runtime, "job_id", None)
    if not callable(find):
        return None
    at, got = b.ids.get(job, (-1e9, None))
    if time.monotonic() - at > 600:
        try:
            got = find(job, strict=False)
        except Exception:  # taken by its name
            got = None
        b.ids[job] = (time.monotonic(), got)
    return got


def active(g: Gaia, *, fresh: bool = False) -> list[dict[str, Any]] | None:
    """Queued and running runs of GAIA's jobs, newest first; None when the platform can't say."""
    b, read = board(g), getattr(g.runtime, "active_runs", None)
    if not callable(read):
        return None
    with b.lock:
        if fresh or time.monotonic() - b.read_at > FRESH:
            try:
                got = read()
            except Exception:
                got = None
            b.runs = (
                None
                if got is None
                else [
                    {**r, "job": r["name"]}
                    for r in got
                    if str(r.get("name") or "").startswith("gaia-") and _ours(g, r)
                ]
            )
            b.read_at = time.monotonic()
        return b.runs


def _ours(g: Gaia, run: Mapping[str, Any]) -> bool:
    """Not another copy of the job with the same name (a colleague's development deploy)."""
    if run.get("job_id") is None:
        return True
    mine = _job_id(g, str(run["name"]))
    return mine is None or int(mine) == int(run["job_id"])


def note_start(g: Gaia, job: str, run_id: str, params: Mapping[str, Any] | None, by: str) -> None:
    b = board(g)
    with b.lock:
        b.asked = [a for a in b.asked if not (a.job == job and _meets(job, a.params, params))]
        b.asked.append(_Asked(job, str(run_id), items.now(), by, _params(params)))
        b.read_at = -1e9


def forget(g: Gaia) -> None:
    """Ask the platform again next time: something was cancelled."""
    b = board(g)
    with b.lock:
        b.read_at = -1e9


def ended_ids(rows: Iterable[Mapping[str, Any] | None]) -> set[str]:
    """The platform's ids of runs whose last step Gaia has recorded as ended. The platform goes on listing such a
    run as active for a while, and a page then said that a finished job was running."""
    return {
        str(r["platform_run_id"])
        for r in rows
        if r
        and r.get("platform_run_id")
        and str(r["job"]) not in MORE_STEPS
        and str(r.get("status") or "").lower() in ("succeeded", "failed", "cancelled")
    }


def over(g: Gaia, run_ids: Iterable[str]) -> set[str]:
    """Which of these runs have ended by Gaia's own record, looked up every ten seconds at most. The platform can
    list a run for a minute after it is done, and the page that waits for it would stand still that long."""
    b, now, ids = board(g), time.monotonic(), {str(i) for i in run_ids if i}
    with b.lock:
        ask = [i for i in ids - b.over if now - b.looked.get(i, -1e9) >= LOOK]
        b.looked = {i: at for i, at in b.looked.items() if now - at < LOOK} | dict.fromkeys(ask, now)
    if ask:
        try:
            rows = g.store.select(
                "gaia_runs", {"platform_run_id": ask}, order_by="started_at DESC", limit=RECENT
            )
        except Exception:  # the platform's own word comes a little later
            rows = []
        newest = {str(r["platform_run_id"]): r for r in reversed(rows)}
        with b.lock:
            b.over |= ended_ids(newest.values())
    return ids & b.over


def _going(
    g: Gaia,
    job: str,
    params: Mapping[str, Any] | None,
    *,
    fresh: bool = False,
    over: Collection[str] = (),
) -> JobState | None:
    """The run in the way, from the platform: one that runs before one that waits. ``over``: see ``ended_ids``."""
    found = [
        r
        for r in active(g, fresh=fresh) or []
        if str(r["run_id"]) not in over
        if (r["job"] == job and _meets(job, r.get("params"), params)) or r["job"] in PART_OF.get(job, ())
    ]
    if not found:
        return None
    r = min(found, key=lambda r: r["state"] != RUNNING)
    return JobState(
        job,
        str(r["state"]),
        when(r.get("started_at")),
        by=str((r.get("params") or {}).get("requested_by") or ""),
        scheduled=bool(r.get("scheduled")),
        run_id=str(r["run_id"]),
        through="" if r["job"] == job else str(r["job"]),
    )


def _started_here(
    g: Gaia, job: str, params: Mapping[str, Any] | None, last: datetime | None
) -> JobState | None:
    """A run this app asked for that the platform's list doesn't show: too new for it, over, or unreadable."""
    b = board(g)
    with b.lock:
        mine = [a for a in b.asked if a.job == job and _meets(job, a.params, params)]
    if not mine:
        return None
    a = mine[-1]

    def drop() -> None:
        with b.lock:
            b.asked = [x for x in b.asked if x is not a]

    if last is not None and last >= a.at - timedelta(seconds=1):  # GAIA's own record has taken over
        drop()
        return None
    if a.failed is None:
        look = getattr(g.runtime, "run_status", None)
        try:
            now = (look(a.run_id) if callable(look) else None) or {}
        except Exception:
            now = {}
        state = now.get("state")
        if state in (QUEUED, RUNNING) or (state is None and items.now() - a.at < ASKED_FOR):
            return JobState(job, str(state or QUEUED), a.at, by=a.by, run_id=a.run_id)
        if state not in (FAILED, None):
            drop()
            return None
        # asked for, and after ten minutes neither the platform nor Gaia's own records know it (D-227)
        a.failed = str(now.get("detail") or (STOPPED if state else NEVER_BEGAN))
    return JobState(job, FAILED, a.at, by=a.by, run_id=a.run_id, detail=a.failed)


def last_rows(g: Gaia, jobs: list[str], *, look: int = 200) -> dict[str, dict[str, Any] | None]:
    """The newest record of each job in a read or two, for a page that shows them all."""
    out: dict[str, dict[str, Any] | None] = {}
    # the publish sweep runs so often that its records would crowd out everyone else's
    for some in ([j for j in jobs if j != "gaia-core-publish"], ["gaia-core-publish"]):
        some = [j for j in some if j in jobs]
        if not some:
            continue
        n = look if len(some) > 1 else 1
        rows = g.store.select("gaia_runs", {"job": some}, order_by="started_at DESC", limit=n)
        for r in rows:
            out.setdefault(str(r["job"]), r)
        for j in some:
            if j not in out:  # a full page says nothing about a job that isn't on it
                out[j] = _recorded(g, j, None) if len(rows) == n and n > 1 else None
    return out


def _recorded(g: Gaia, job: str, params: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """GAIA's own newest record of the job, or of its run for one project or pipeline."""
    narrow = _params(params).get(SCOPE.get(job, "")) is not None
    rows = g.store.select(
        "gaia_runs", {"job": job}, order_by="started_at DESC", limit=RECENT if narrow else 1
    )
    return next(
        (r for r in rows if not narrow or _meets(job, items.loads(r.get("parameters_json"), {}), params)),
        None,
    )


USUAL_RUNS = 5  # the last runs that worked, which say how long the next one takes
USUAL_LOOK = 300
USUAL_KEPT = 600.0  # seconds what past runs took is kept


def usual(g: Gaia, job: str, jobs: list[str], params: Mapping[str, Any] | None = None) -> float | None:
    """Seconds this job usually takes: the middle one of its last runs that worked and covered as much. None when
    there is none to go by. ``jobs``: every job there is, as one read serves them all."""
    b = board(g)
    # the publish sweep runs so often that it would crowd out the others
    sweep = job == "gaia-core-publish"
    at, runs = b.took.get(sweep, (-1e9, []))
    if time.monotonic() - at > USUAL_KEPT:
        try:
            rows = g.store.select(
                "gaia_runs",
                {
                    "status": "succeeded",
                    "job": job if sweep else [j for j in jobs if j != "gaia-core-publish"],
                },
                order_by="started_at DESC",
                limit=USUAL_RUNS if sweep else USUAL_LOOK,
            )
        except Exception:  # how long it takes is only a help
            rows = []
        runs = []
        for r in rows:
            began, ended = when(r.get("started_at")), when(r.get("ended_at"))
            if began and ended and ended >= began:
                part = _params(items.loads(r.get("parameters_json"), {}))
                runs.append((str(r["job"]), bool(part), (ended - began).total_seconds()))
        b.took[sweep] = (time.monotonic(), runs)
    narrow = bool(_params(params))
    took = sorted([s for j, p, s in runs if j == job and p == narrow][:USUAL_RUNS])
    return took[len(took) // 2] if took else None


def _begun(s: JobState, row: Mapping[str, Any] | None) -> JobState:
    """Whether a run the platform calls running has started its work. Its first step writes GAIA's own record."""
    if (  # the platform's list is behind the record
        row
        and s.state == QUEUED
        and s.run_id
        and not s.through
        and str(row.get("platform_run_id") or "") == s.run_id
        and str(row["status"]).lower() == RUNNING
    ):
        at = when(row.get("started_at")) or s.at
        return replace(s, state=RUNNING, at=at, began=at)
    if s.state != RUNNING or s.through or s.at is None or not s.run_id:
        return s
    at = when(row.get("started_at")) if row else None
    if (
        row
        and at
        and (str(row.get("platform_run_id") or "") == s.run_id or at >= s.at - timedelta(seconds=5))
    ):
        return replace(s, began=at)
    return replace(s, begun=False)


def states(g: Gaia, jobs: list[str]) -> dict[str, JobState]:
    """``state`` of many jobs."""
    rows = last_rows(g, jobs)
    over = ended_ids(rows.values())
    return {j: state(g, j, last=(rows.get(j),), over=over) for j in jobs}


def state(
    g: Gaia,
    job: str,
    params: Mapping[str, Any] | None = None,
    *,
    fresh: bool = False,
    last: tuple[dict[str, Any] | None] | None = None,
    over: Collection[str] = (),
) -> JobState:
    """Where the job stands now, for everything or for one project or pipeline. ``last``: GAIA's newest record
    of it, when the caller has read that already."""
    going = _going(g, job, params, fresh=fresh, over=over)
    if going is not None and going.through:
        return going
    row = last[0] if last is not None else _recorded(g, job, params)
    if going is not None and (last is not None or job in MORE_STEPS):
        return _begun(going, row)
    if going is not None and (going := _going(g, job, params, over=ended_ids([row]))) is not None:
        return _begun(going, row)
    began = when(row.get("started_at")) if row else None
    if (here := _started_here(g, job, params, began)) is not None:
        return here
    if row is None:
        return JobState(job)
    ended = when(row.get("ended_at")) or began
    by = str(row.get("requested_by") or "")
    pid = str(row.get("platform_run_id") or "")
    word = {"succeeded": DONE, "failed": FAILED, "cancelled": CANCELLED, "running": RUNNING}.get(
        str(row["status"]).lower(), DONE
    )
    if word != RUNNING:
        return JobState(job, word, ended, by=by, run_id=pid, row=row)
    if began is not None and items.now() - began > timedelta(hours=g.cfg.audit.run_timeout_hours):
        return JobState(job, FAILED, began, by=by, run_id=pid, detail=STOPPED, row=row)
    if pid.isdigit() and active(g) is not None:  # recorded as running, and the platform doesn't list it
        look = getattr(g.runtime, "run_status", None)
        over = (look(pid) if callable(look) else None) or {}
        if over.get("state") == FAILED:
            return JobState(
                job, FAILED, began, by=by, run_id=pid, detail=str(over.get("detail") or STOPPED), row=row
            )
        if over.get("state") == DONE:
            return JobState(job, DONE, began, by=by, run_id=pid, row=row)
    return JobState(job, RUNNING, began, by=by, run_id=pid, row=row)


def signature(g: Gaia, jobs: Mapping[str, Mapping[str, Any] | None]) -> tuple[tuple[str, str, str], ...]:
    """What a page that waits looks at every few seconds. The platform is asked, and Gaia's own record only about
    a run that started a short while ago, so an open page doesn't keep the warehouse awake."""
    if active(g) is None:
        got = [state(g, j, p) for j, p in jobs.items()]
        return tuple((s.job, s.state, s.run_id) for s in got)
    seen = {j: _going(g, j, p) or _started_here(g, j, p, None) for j, p in jobs.items()}
    since = items.now() - LOOK_FOR
    done = over(g, [s.run_id for s in seen.values() if s and s.busy and s.at and s.at >= since])
    out: list[tuple[str, str, str]] = []
    for j, p in jobs.items():
        s = seen[j]
        if s and s.run_id in done:  # another one can be waiting behind it
            s = _going(g, j, p, over=done)
        out.append((j, s.state, s.run_id) if s else (j, "", ""))
    return tuple(out)
