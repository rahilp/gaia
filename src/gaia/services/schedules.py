"""GAIA's own job schedules (D-155): saved in the app as settings, applied by the job principal.

The app never gets CAN_MANAGE on a job (it could then change code that runs as the job principal). Instead the
saved ``schedules`` section is applied by a job: at the end of core and module setup, at module teardown, and by
``gaia-core-schedules``, which the app starts after a save. Jobs of a module that isn't installed are paused;
without a saved schedule a job keeps its deployed pause state (dev-mode deploys stay paused).
Each change is a platform write (attempt and outcome rows); a job that can't be changed is recorded as failed and
never fails the caller.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.platform_writes import platform_write

log = logging.getLogger(__name__)

# job -> (module, kind): "cron" (Quartz schedule) or "periodic" (every N minutes)
SCHEDULED: dict[str, tuple[str, str]] = {
    "gaia-core-discover": ("core", "cron"),
    "gaia-core-drift": ("core", "cron"),
    "gaia-core-audit-verify": ("core", "cron"),
    "gaia-core-audit-archive": ("core", "cron"),
    "gaia-core-publish": ("core", "periodic"),
    "gaia-dq-run": ("quality", "cron"),
    "gaia-map-match": ("mapping", "cron"),
    "gaia-kpi-discover": ("semantics", "cron"),
    "gaia-pipe-harvest": ("pipelines", "cron"),
    "gaia-pipe-drift": ("pipelines", "cron"),
    "gaia-gov-scan": ("governance", "cron"),
}
LABELS = {
    "gaia-core-discover": "Find and describe tables",
    "gaia-core-drift": "Check for outside changes",
    "gaia-core-audit-verify": "Check the audit log",
    "gaia-core-audit-archive": "Archive the audit evidence",
    "gaia-core-publish": "Publish approved items",
    "gaia-dq-run": "Run approved quality rules",
    "gaia-map-match": "Match records",
    "gaia-kpi-discover": "Find KPIs",
    "gaia-pipe-harvest": "Collect pipeline runs",
    "gaia-pipe-drift": "Check deployed pipeline code",
    "gaia-gov-scan": "Check who can see sensitive data",
}
# Every GAIA job: failure emails are set on these too (notifications.failure_emails).
SETUP_JOB = "gaia-core-schedules"


def hourly(every: int, mm: int = 0) -> str:
    return f"0 {int(mm)} {'*' if int(every) == 1 else f'*/{int(every)}'} * * ?"


def daily(hh: int, mm: int) -> str:
    return f"0 {int(mm)} {int(hh)} * * ?"


def weekly(day: str, hh: int, mm: int) -> str:
    return f"0 {int(mm)} {int(hh)} ? * {day.upper()[:3]}"


_DAILY = re.compile(r"^0 (\d{1,2}) (\d{1,2}) \* \* \?$")
_HOURLY = re.compile(r"^0 (\d{1,2}) (?:\*|\*/(\d{1,2})) \* \* \?$")
_WEEKLY = re.compile(r"^0 (\d{1,2}) (\d{1,2}) \? \* ([A-Z]{3})$")


def describe(cron: str | None) -> dict[str, Any]:
    """A Quartz expression as {kind: daily|weekly|hourly|custom, hh, mm, day} for the form."""
    c = (cron or "").strip()
    m = _DAILY.match(c)
    if m:
        return {"kind": "daily", "hh": int(m.group(2)), "mm": int(m.group(1)), "day": "MON"}
    m = _HOURLY.match(c)
    if m:
        return {"kind": "hourly", "hh": 0, "mm": int(m.group(1)), "day": "MON", "every": int(m.group(2) or 1)}
    m = _WEEKLY.match(c)
    if m:
        return {"kind": "weekly", "hh": int(m.group(2)), "mm": int(m.group(1)), "day": m.group(3)}
    return {"kind": "custom", "hh": 0, "mm": 0, "day": "MON"}


def plain(s: dict[str, Any] | None) -> str:
    """A schedule in words."""
    if not s:
        return "not deployed"
    if s.get("every_minutes"):
        text = f"every {s['every_minutes']} minutes"
    elif s.get("cron"):
        d = describe(s["cron"])
        tz = s.get("timezone") or "UTC"
        if d["kind"] == "daily":
            text = f"daily at {d['hh']:02d}:{d['mm']:02d} {tz}"
        elif d["kind"] == "hourly":
            text = "every hour" if d["every"] == 1 else f"every {d['every']} hours"
        elif d["kind"] == "weekly":
            text = f"weekly on {d['day'].capitalize()} at {d['hh']:02d}:{d['mm']:02d} {tz}"
        else:
            text = f"{s['cron']} ({tz})"
    else:
        text = "on demand"
    return text + (" · paused" if s.get("paused") else "")


def words(s: dict[str, Any]) -> str:
    """A schedule as the Jobs screen says it: "Every day, 02:30 UTC"."""
    if s.get("paused"):
        return "Paused"
    if s.get("every_minutes"):
        return f"Every {s['every_minutes']} minutes"
    d = describe(s.get("cron"))
    if d["kind"] == "custom":
        return "On its own schedule" if s.get("cron") else "By hand"
    if d["kind"] == "hourly":
        return "Every hour" if d["every"] == 1 else f"Every {d['every']} hours"
    days = {"MON": "Monday", "TUE": "Tuesday", "WED": "Wednesday", "THU": "Thursday", "FRI": "Friday"}
    days |= {"SAT": "Saturday", "SUN": "Sunday"}
    every = "Every day" if d["kind"] == "daily" else f"Every {days.get(d['day'], d['day'])}"
    return f"{every}, {d['hh']:02d}:{d['mm']:02d} {s.get('timezone') or 'UTC'}"


_DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def next_run(s: dict[str, Any] | None, now: datetime | None = None) -> datetime | None:
    """When a schedule next starts its job. None when it is paused, runs every few minutes (nobody waits for
    those) or is a custom expression GAIA doesn't work out."""
    if not s or s.get("paused") or not s.get("cron"):
        return None
    d = describe(s["cron"])
    try:
        zone = ZoneInfo(str(s.get("timezone") or "UTC"))
    except (KeyError, ValueError, OSError):  # a zone this machine doesn't know
        return None
    here = (now or datetime.now(UTC)).astimezone(zone)
    if d["kind"] == "hourly":  # Quartz counts */n from midnight
        hours = range(0, 24, d["every"])
    elif d["kind"] in ("daily", "weekly"):
        hours = range(d["hh"], d["hh"] + 1)
    else:
        return None
    for ahead in range(8):
        day = here.date() + timedelta(days=ahead)
        if d["kind"] == "weekly" and _DAYS[day.weekday()] != d["day"]:
            continue
        for hh in hours:
            at = datetime(day.year, day.month, day.day, hh, d["mm"], tzinfo=zone)
            if at > here:
                return at.astimezone(UTC)
    return None


def times(g: Gaia) -> dict[str, str]:
    """Scheduled job -> when it runs, from what's deployed and saved. A job that can't be read says only that
    it has a schedule."""
    return {job: words(s) if s else "On its own schedule" for job, s in plans(g).items()}


def plans(g: Gaia) -> dict[str, dict[str, Any] | None]:
    """Scheduled job of an installed module -> its schedule; None when it can't be read."""
    get = getattr(g.runtime, "job_schedule", None)
    out: dict[str, dict[str, Any] | None] = {}
    installed = _installed(g)
    for job, (module, _kind) in SCHEDULED.items():
        if module not in installed:
            continue
        deployed: dict[str, Any] | None = None
        if callable(get):
            try:
                deployed = get(job)
            except Exception as e:  # the app may not be allowed to read the job
                log.info("couldn't read the schedule of %s: %s", job, scrub_error(e, 200))
        out[job] = wanted(g, job, deployed, installed) if deployed else None
    return out


def _installed(g: Gaia) -> set[str]:
    try:
        return {"core", *items.installed_modules(g.store)}
    except Exception:
        return {"core"}


def wanted(g: Gaia, job: str, deployed: dict[str, Any], installed: set[str]) -> dict[str, Any]:
    """What ``job``'s schedule should be: saved values over the deployed ones; paused while its module is off."""
    module, kind = SCHEDULED[job]
    out = {k: deployed.get(k) for k in ("cron", "timezone", "every_minutes", "paused")}
    saved = g.cfg.schedules.get(job)
    out["paused"] = bool(deployed.get("paused"))  # kept: dev-mode deploys and operator pauses stay paused
    if saved is None and module in installed and out["paused"] and _paused_while_off(g, job):
        out["paused"] = False  # GAIA paused it while its module was off; the module is on again
    if saved is not None:
        out["paused"] = bool(saved.paused)
        if kind == "cron" and saved.cron:
            out["cron"], out["timezone"] = saved.cron, saved.timezone or "UTC"
        if kind == "periodic" and saved.every_minutes:
            out["every_minutes"] = int(saved.every_minutes)
    if module not in installed:
        out["paused"] = True
    emails = list(g.cfg.notifications.failure_emails)
    if emails or deployed.get("failure_emails"):
        out["failure_emails"] = emails
    return out


MODULE_OFF = "module off"


def _paused_while_off(g: Gaia, job: str) -> bool:
    """GAIA's latest applied change to ``job`` was the pause for its module being off."""
    try:
        rs = g.store.select(
            "gaia_audit_log",
            {"action": "platform:job_schedule", "entity_id": job, "outcome": "done"},
            order_by="event_at DESC",
            limit=1,
        )
        return bool(rs) and json.loads(rs[0].get("after_json") or "{}").get("reason") == MODULE_OFF
    except Exception:
        return False


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    keys = ("cron", "timezone", "every_minutes", "paused", "failure_emails")
    return all((a.get(k) or None) == (b.get(k) or None) for k in keys if k in b)


def apply(g: Gaia, modules: list[str] | None = None, *, actor: str = "") -> dict[str, str]:
    """Bring each scheduled job (of ``modules``; default all) in line with the saved schedules. Job -> result:
    unchanged, changed, failed: why, or not deployed. Never raises."""
    rt = g.runtime
    get = getattr(rt, "job_schedule", None)
    put = getattr(rt, "set_job_schedule", None)
    if not callable(get) or not callable(put):
        return {}
    who = actor
    if not who:
        try:
            who = str(rt.current_principal())
        except Exception:
            who = "gaia-job"
    installed = _installed(g)
    out: dict[str, str] = {}
    for job, (module, _kind) in SCHEDULED.items():
        if modules is not None and module not in modules:
            continue
        try:
            deployed = get(job)
        except Exception as e:
            out[job] = f"failed: {scrub_error(e, 200)}"
            continue
        if deployed is None:
            out[job] = "not deployed"
            continue
        new = wanted(g, job, deployed, installed)
        if _same(deployed, new):
            out[job] = "unchanged"
            continue
        try:
            with platform_write(
                g.store,
                actor=who,
                actor_type=ActorType.SERVICE,
                entity_type="job",
                entity_id=job,
                op="job_schedule",
                target={"job": job, "job_id": deployed.get("job_id")},
                before={k: deployed.get(k) for k in new},
                intended=new,
            ) as w:
                if module not in installed and new["paused"] and not deployed.get("paused"):
                    w.note(reason=MODULE_OFF)
                put(job, **new)
            out[job] = "changed"
        except Exception as e:  # e.g. no CAN_MANAGE on the job: recorded as failed, never fatal
            log.warning("couldn't change the schedule of %s: %s", job, scrub_error(e, 300))
            out[job] = f"failed: {scrub_error(e, 200)}"
    return out


def drift(g: Gaia) -> list[dict[str, Any]]:
    """Jobs whose deployed schedule differs from the saved or expected one (read only)."""
    get = getattr(g.runtime, "job_schedule", None)
    if not callable(get):
        return []
    installed = _installed(g)
    out = []
    for job in SCHEDULED:
        try:
            deployed = get(job)
        except Exception:
            continue
        if deployed is None:
            continue
        new = wanted(g, job, deployed, installed)
        if not _same(deployed, new):
            out.append({"job": job, "deployed": plain(deployed), "expected": plain(new)})
    return out


def rows(g: Gaia) -> list[dict[str, Any]]:
    """One row per scheduled job for the Schedules tab: deployed, saved, whether its module is on, last run."""
    get = getattr(g.runtime, "job_schedule", None)
    installed = _installed(g)
    out = []
    for job, (module, kind) in SCHEDULED.items():
        deployed = None
        if callable(get):
            try:
                deployed = get(job)
            except Exception:
                deployed = None
        saved = g.cfg.schedules.get(job)
        last = None
        try:
            r = g.store.select("gaia_runs", {"job": job}, order_by="started_at DESC", limit=1)
            last = r[0] if r else None
        except Exception:
            last = None
        out.append(
            {
                "job": job,
                "module": module,
                "kind": kind,
                "label": LABELS.get(job, job),
                "module_on": module in installed,
                "deployed": deployed,
                "saved": saved.model_dump() if saved is not None else None,
                "last_run": last,
            }
        )
    return out


def last_applied(g: Gaia, limit: int = 20) -> list[dict[str, Any]]:
    """The latest schedule changes (platform:job_schedule outcome rows), newest first."""
    if not g.store.table_exists("gaia_audit_log"):
        return []
    rs = g.store.select(
        "gaia_audit_log", {"action": "platform:job_schedule"}, order_by="event_at DESC", limit=limit * 2
    )
    return [r for r in rs if r.get("outcome") in ("done", "failed")][:limit]
