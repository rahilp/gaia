"""Cross-check GAIA's evidence with Databricks' own records (D-117).

Two sources, both best effort:
- Delta table history of the evidence tables: commits by principals other than GAIA's (needs no system tables).
- ``system.access.audit`` when readable: GAIA job runs with no run record (and run records with no platform run),
  and Unity Catalog changes to the evidence tables by unknown principals. Credential events that carry only a
  table id are missed. Free Edition and workspaces without the system schema are recorded as skipped.
"""

from __future__ import annotations

import contextlib
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from gaia.domain import audit_context
from gaia.domain.evidence import RETAINED_TABLES, canonical_time
from gaia.services import items
from gaia.services.audit_chain import AUDITOR, CheckOutcome, Finding, _finding
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

NAME = "platform"
SETTLE = timedelta(hours=2)  # runs younger than this may not be in the system tables yet
_UC_ACTIONS = (
    "createTable",
    "deleteTable",
    "updateTables",
    "updateTable",
    "updatePermissions",
    "updateSchema",
    "generateTemporaryTableCredential",
)
_TARGET = (
    "lower(coalesce(request_params['full_name_arg'], request_params['table_full_name'], "
    "request_params['securable_full_name'], request_params['name']))"
)


def _ts(v: Any) -> str:
    return canonical_time(v) or ""


APP_NAME = "gaia-review"
# Besides the retained evidence: gaia_roles decides access, so a direct write there is reported too.
WATCHED_TABLES: tuple[str, ...] = (*RETAINED_TABLES, "gaia_roles")


def known_principals(g: Gaia) -> set[str]:
    """GAIA's own principals, from trusted sources only: ``audit.known_principals``, the app principal the core
    bundle passes (``app_principal``), the review app's service principal (the app named exactly gaia-review),
    and this process's identity only while it runs as a job (the job principal). Never the run_as of jobs found
    by name, and never a person running verify from the CLI: either would let anyone whitelist themselves."""
    out: set[str] = {p.strip().lower() for p in g.cfg.audit.known_principals if p.strip()}
    for key in ("app_principal", "job_principal"):
        v = str(g.extras.get(key) or "").strip()
        if v:
            out.add(v.lower())
    if audit_context.current().channel == "job":
        with contextlib.suppress(Exception):
            out.add(str(g.runtime.current_principal()).lower())
    w: Any = g.extras.get("workspace")
    if w is not None:
        try:
            for app in w.apps.list():
                if str(getattr(app, "name", "") or "") == APP_NAME:
                    for attr in ("service_principal_client_id", "service_principal_name"):
                        sp = getattr(app, attr, None)
                        if sp:
                            out.add(str(sp).lower())
        except Exception as e:
            log.warning("couldn't list apps: %s", e)
    return out


def gaia_jobs(g: Gaia) -> dict[str, str]:
    jobs_of = getattr(g.runtime, "gaia_jobs", None)
    try:
        return dict(jobs_of()) if callable(jobs_of) else {}
    except Exception as e:
        log.warning("couldn't list GAIA jobs: %s", e)
        return {}


def _baseline(g: Gaia) -> str | None:
    """When the platform check first ran (the first verify row that recorded it); None if never."""
    rows = g.store.select("gaia_audit_log", {"entity_type": "audit_chain", "entity_id": "verify"})
    times = [
        _ts(r.get("event_at"))
        for r in rows
        if NAME in (items.loads(r.get("after_json"), {}) or {}).get("checks", {})
    ]
    return min(times) if times else None


def _history(g: Gaia, known: set[str], since: str) -> list[Finding]:
    history = getattr(g.store, "table_history", None)
    if not callable(history):
        return []
    out: list[Finding] = []
    for t in WATCHED_TABLES:
        if not g.store.table_exists(t):
            continue
        try:
            rows = history(t)
        except Exception as e:  # audit_chain.verify reports unreadable history already
            log.warning("couldn't read the history of %s: %s", t, e)
            continue
        for h in rows:
            who = str(h.get("userName") or "")
            if not who or who.lower() in known or _ts(h.get("timestamp")) <= since:
                continue
            out.append(
                _finding(
                    "unknown_writer",
                    t,
                    f"{t}@v{h.get('version')}",
                    who,
                    f"{t} version {h.get('version')} ({h.get('operation')}) was written by {who} at "
                    f"{h.get('timestamp')}, who isn't one of Gaia's principals. If that's an admin who may write "
                    "here, add them to audit.known_principals.",
                )
            )
    return out


def _err(e: Exception) -> str:
    m = re.search(r"\b([A-Z][A-Z_]{5,})\b", str(e))
    return m.group(1) if m else type(e).__name__


def check(g: Gaia, *, now: datetime | None = None) -> CheckOutcome:
    """The platform cross-check. Never raises: what can't be read is recorded as skipped."""
    if g.cfg.adapter != "databricks":
        return CheckOutcome(NAME, "skipped: not Databricks")
    if not g.cfg.audit.platform_check:
        return CheckOutcome(NAME, "skipped: audit.platform_check is off")
    now = now or items.now()
    known = known_principals(g)
    findings: list[Finding] = []
    base = _baseline(g)
    notes: list[str] = []
    if base is None:
        notes.append("ok (baseline)")
    else:
        findings += _history(g, known, base)
    runner = g.extras.get("runner")
    if runner is None:
        status = "; ".join([*notes, "skipped: system.access.audit (no SQL runner)"])
        return CheckOutcome(NAME, status, findings + _downgraded(g, status))
    since = (now - timedelta(days=g.cfg.audit.platform_lookback_days)).date()
    parts = (
        ("runs", lambda: _runs(g, runner, now, since)),
        ("writes", lambda: _writes(g, runner, known, since, base)),
    )
    for label, part in parts:
        try:
            findings += part()
        except _Skip as e:
            notes.append(f"{label} skipped: {e}")
        except Exception as e:  # each part on its own: one failing doesn't silence the other
            notes.append(f"{label} skipped: system.access.audit not readable ({_err(e)})")
    status = "; ".join(notes) or "ok"
    findings += _downgraded(g, status)
    return CheckOutcome(NAME, status, findings)


def _queried(status: str) -> bool:
    """Whether a recorded platform status shows system.access.audit was read."""
    s = status.strip()
    return bool(s) and not s.startswith(("skipped", "error")) and "skipped" not in s


def _downgraded(g: Gaia, status: str) -> list[Finding]:
    """system.access.audit was read by an earlier verify but not now: lost access fails safe (D-117)."""
    if "system.access.audit" not in status:
        return []
    rows = g.store.select("gaia_audit_log", {"entity_type": "audit_chain", "entity_id": "verify"})
    before = [
        str(((items.loads(r.get("after_json"), {}) or {}).get("checks") or {}).get(NAME) or "") for r in rows
    ]
    if not any(_queried(b) for b in before):
        return []
    return [
        _finding(
            "platform_check_unavailable",
            "system.access.audit",
            "system.access.audit",
            status[:200],
            "An earlier check read system.access.audit, but this one couldn't: Gaia's job may have lost SELECT on "
            f"it ({status[:200]}). Restore the grant, or accept this finding if the change was intended.",
        )
    ]


class _Skip(Exception):
    pass


def _runs(g: Gaia, runner: Any, now: datetime, since: Any) -> list[Finding]:
    recorded = [r for r in g.store.select("gaia_runs") if r.get("platform_run_id")]
    if not recorded:
        raise _Skip("no recorded platform runs yet")
    first = min(_ts(r.get("started_at")) for r in recorded)
    start = max(str(since), first[:10])
    jobs = gaia_jobs(g)
    if not jobs:
        raise _Skip("no GAIA jobs found")
    ids = sorted(jobs)
    params: dict[str, Any] = {"since": start, **{f"j{i}": j for i, j in enumerate(ids)}}
    rows = runner.query(
        "SELECT CAST(coalesce(request_params['multitaskParentRunId'], request_params['jobRunId'], "
        "request_params['runId']) AS STRING) AS run_id, CAST(request_params['jobId'] AS STRING) AS job_id, "
        "action_name AS action, max(event_time) AS at FROM system.access.audit WHERE event_date >= :since "
        "AND service_name = 'jobs' AND action_name IN ('runSucceeded', 'runFailed') "
        "AND request_params['jobId'] IN ("
        + ", ".join(f":j{i}" for i in range(len(ids)))
        + ") GROUP BY 1, 2, 3",
        params,
    )
    settled = _ts(now - SETTLE)
    have = {str(r["platform_run_id"]) for r in recorded}
    seen = {str(r.get("run_id")) for r in rows if r.get("run_id")}
    out: list[Finding] = []
    flagged: set[str] = set()
    for r in rows:
        rid = str(r.get("run_id") or "")
        if not rid or rid in have or rid in flagged or _ts(r.get("at")) >= settled:
            continue
        flagged.add(rid)
        job = jobs.get(str(r.get("job_id")), str(r.get("job_id")))
        failed = str(r.get("action") or "runSucceeded") == "runFailed"
        out.append(
            _finding(
                "platform_run_unrecorded",
                "gaia_runs",
                f"{job}:{rid}",
                rid,
                f"Databricks ran {job} (run {rid}, {'failed' if failed else 'finished'} {r.get('at')}) but Gaia "
                "has no run record for it."
                + (
                    " A run that failed before Gaia started recording may have changed nothing."
                    if failed
                    else ""
                ),
            )
        )
    for r in recorded:
        rid = str(r["platform_run_id"])
        at = _ts(r.get("started_at"))
        # cancelled runs are left out: Databricks logs a cancel request, not always an outcome
        if r.get("status") in ("succeeded", "failed") and start <= at < settled and rid not in seen:
            out.append(
                _finding(
                    "run_not_on_platform",
                    "gaia_runs",
                    str(r["run_id"]),
                    rid,
                    f"Gaia's run record {r['run_id']} ({r.get('job')}) names Databricks run {rid}, which "
                    "Databricks has no record of finishing: the record may be forged or misattributed.",
                )
            )
    return out


def _writes(g: Gaia, runner: Any, known: set[str], since: Any, base: str | None) -> list[Finding]:
    if base is None:  # baseline run: past writes (installs, demo resets) aren't flagged
        return []
    targets: set[str] = set()
    for t in WATCHED_TABLES:
        targets.add(g.store.qualified(t).replace("`", "").lower())
    audit_schema = g.cfg.audit.audit_schema.strip().lower()
    if audit_schema:
        targets.add(audit_schema)
    ts = sorted(targets)
    params: dict[str, Any] = {"since": str(since), **{f"t{i}": t for i, t in enumerate(ts)}}
    acts = ", ".join(f"'{a}'" for a in _UC_ACTIONS)
    rows = runner.query(
        f"SELECT event_time, action_name, user_identity.email AS principal, {_TARGET} AS target "
        f"FROM system.access.audit WHERE event_date >= :since AND service_name = 'unityCatalog' "
        f"AND action_name IN ({acts}) "
        f"AND (action_name <> 'generateTemporaryTableCredential' OR request_params['operation'] = 'READ_WRITE') "
        f"AND {_TARGET} IN (" + ", ".join(f":t{i}" for i in range(len(ts))) + ")",
        params,
    )
    out: list[Finding] = []
    for r in rows:
        who = str(r.get("principal") or "")
        if who.lower() in known or who.lower() == AUDITOR or _ts(r.get("event_time")) <= base:
            continue
        out.append(
            _finding(
                "platform_unknown_writer",
                str(r.get("target")),
                f"{r.get('target')}@{_ts(r.get('event_time'))}",
                who,
                f"{who} ran {r.get('action_name')} on {r.get('target')} at {r.get('event_time')}; they aren't "
                "one of Gaia's principals. If that's expected, add them to audit.known_principals.",
            )
        )
    return out
