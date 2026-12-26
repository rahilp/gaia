"""Cross-check GAIA's evidence with Databricks' own records (D-117).

Two sources, both best effort:
- Delta table history of the evidence tables: commits by principals other than GAIA's (needs no system tables).
- ``system.access.audit`` when readable: GAIA job runs with no run record (and run records with no platform run),
  and Unity Catalog changes to the evidence tables by unknown principals. Credential events that carry only a
  table id are missed. Free Edition and workspaces without the system schema are recorded as skipped.

Runs are compared from where GAIA's records begin: its first run record or audit row, or the close of a demo
reset that Databricks itself confirms. What Databricks ran before that is a notice, not a finding (D-223).

Databricks maintains managed tables itself (predictive optimization: ANALYZE, OPTIMIZE, VACUUM), as a service
principal that Databricks creates in each account, so no install can name it in advance. Its own record of that
work, ``system.storage.predictive_optimization_operations_history``, is the evidence: a write of the kind
maintenance makes, by a principal that isn't a person, inside an operation that record lists for that table, is
not a finding (D-200). The record arrives hours late, so a write it doesn't cover yet is a notice until
``MAINTENANCE_SETTLE`` has passed, then a finding. The same holds for what maintenance leaves in a table's own
history, an OPTIMIZE or VACUUM commit, on the days the check reads (D-224).
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.adapters.base import Row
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
# Databricks' record of the table maintenance it runs itself (predictive optimization).
MAINTENANCE_LOG = "system.storage.predictive_optimization_operations_history"
# The operations in it that leave every row as it was. DELETE and PURGE remove rows and the rest isn't table
# maintenance, so those never explain a write.
_ROW_KEEPING = (
    "ANALYZE",
    "COMPACTION",
    "VACUUM",
    "CLUSTERING",
    "AUTO_CLUSTERING_COLUMN_SELECTION",
    "DATA_SKIPPING_COLUMN_SELECTION",
)
# What such an operation leaves in system.access.audit: it asks for write credentials and updates the table's
# entry. Dropping or creating a table, permissions and schema changes are never maintenance.
_MAINTENANCE_ACTIONS = frozenset({"generateTemporaryTableCredential", "updateTables"})
# The commits table maintenance writes to a table's history, and the operations in Databricks' record that
# write each. They change no row. Seen on a live workspace: a vacuum is two commits about a second apart,
# between the first and the last thing the same pass leaves in system.access.audit for that table, and both
# inside the operation the record lists (the first 3 to 10 seconds after its start, the second under half a
# second before its end).
_COMMIT_KINDS: dict[str, tuple[str, ...]] = {
    "OPTIMIZE": ("COMPACTION", "CLUSTERING"),
    "VACUUM START": ("VACUUM",),
    "VACUUM END": ("VACUUM",),
}
_MAINTENANCE_COMMITS = frozenset(_COMMIT_KINDS)
# Measured on a live workspace: all 618 such events sat within 2.1 seconds of the operation the record lists.
MAINTENANCE_SLACK = timedelta(seconds=30)
# Databricks says the record is typically there within 12 hours. Until this long after a write, a write the
# record doesn't cover is a notice; after it, a finding.
MAINTENANCE_SETTLE = timedelta(hours=36)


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


_ADMIN = "If that's an admin who may write here, add them to audit.known_principals."
_EXPECTED = "If that's expected, add them to audit.known_principals."
_NONE_LISTED = ", and Databricks' record of its own table maintenance lists none on that table then"


def _cant_tell(why: str) -> str:
    return (
        f"If this is Databricks' own table maintenance, Gaia couldn't tell: it can't read {MAINTENANCE_LOG} "
        f"({why}). Let Gaia's job read that table, or add the principal to audit.known_principals."
    )


def _stranger(c: Row, advice: str = _ADMIN, also: str = "") -> Finding:
    """A commit in the history of one of GAIA's tables by a principal that isn't one of GAIA's."""
    t = str(c["table"])
    return _finding(
        "unknown_writer",
        t,
        f"{t}@v{c.get('version')}",
        str(c["who"]),
        f"{t} version {c.get('version')} ({c.get('operation')}) was written by {c['who']} at "
        f"{c.get('timestamp')}, who isn't an account Gaia uses{also}. {advice}",
    )


def _history(g: Gaia, known: set[str], since: str) -> tuple[list[Finding], list[Row]]:
    """Commits to GAIA's tables by principals that aren't GAIA's, from the tables' own histories. Returns the
    findings and, apart from them, the commits of the kind Databricks' own maintenance leaves, by a principal
    that isn't a person: those are for its record of that maintenance to explain (``_commits``, D-224)."""
    history = getattr(g.store, "table_history", None)
    if not callable(history):
        return [], []
    out: list[Finding] = []
    upkeep: list[Row] = []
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
            c: Row = {"table": t, "who": who, **{k: h.get(k) for k in ("version", "operation", "timestamp")}}
            op = str(h.get("operation") or "").strip().upper()
            if "@" not in who and op in _MAINTENANCE_COMMITS:
                target = g.store.qualified(t).replace("`", "").lower()
                upkeep.append({**c, "target": target, "at": _ts(h.get("timestamp")), "op": op})
            else:
                out.append(_stranger(c))
    return out, upkeep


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
    since = (now - timedelta(days=g.cfg.audit.platform_lookback_days)).date()
    known = known_principals(g)
    findings: list[Finding] = []
    base = _baseline(g)
    notes: list[str] = []
    commits: list[Row] = []
    if base is None:
        notes.append("ok (baseline)")
    else:
        found, commits = _history(g, known, base)
        findings += found
    runner = g.extras.get("runner")
    # Databricks maintains managed tables itself, as a service principal no install can name in advance. Its
    # own record of that work says which writes and commits were that maintenance (D-200, D-224).
    record = _Record(runner, since)
    waiting: dict[str, dict[str, list[str]]] = {}  # principal -> table -> when: in system.access.audit
    held: dict[str, dict[str, list[tuple[str, str]]]] = {}  # the same for commits, with the operation
    matched = {"write": 0, "commit": 0}
    try:
        found, matched["commit"] = _commits(commits, record, since, now, held)
    except Exception as e:  # a fault here must not lose a commit: each stays what it was, an unknown writer
        log.warning("couldn't judge the maintenance commits: %s", e)
        held.clear()
        found = [_stranger(c) for c in commits]
    findings += found
    if runner is None:
        status = "; ".join([*notes, "skipped: system.access.audit (no SQL runner)"])
        return CheckOutcome(NAME, status, findings + _downgraded(g, status))
    notices: list[Finding] = []

    def writes() -> list[Finding]:
        found, matched["write"] = _writes(g, runner, known, since, base, now, record, waiting)
        return found

    def runs() -> list[Finding]:
        found, earlier = _runs(g, runner, now, since)
        notices.extend(earlier)
        return found

    parts = (("runs", runs), ("writes", writes))
    for label, part in parts:
        try:
            findings += part()
        except _Skip as e:
            notes.append(f"{label} skipped: {e}")
        except Exception as e:  # each part on its own: one failing doesn't silence the other
            notes.append(f"{label} skipped: system.access.audit not readable ({_err(e)})")
    counted = [f"{n} {what}{'' if n == 1 else 's'}" for what, n in matched.items() if n]
    if counted:
        notes.append(f"{' and '.join(counted)} matched Databricks' own table maintenance")
    if record.error:
        notes.append(f"maintenance record not readable ({record.error})")
    notices += [_waiting(who, waiting.get(who, {}), held.get(who, {})) for who in sorted({*waiting, *held})]
    status = "; ".join(notes) or "ok"
    findings += _downgraded(g, status)
    return CheckOutcome(NAME, status, findings, notices)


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


def _started_over(g: Gaia, recorded: list[Row], rows: list[Row], jobs: dict[str, str], first: str) -> str:
    """When the newest demo reset closed (D-195), or "" when there is none this check may count.

    A reset clears GAIA's records and stops its other jobs, so a run that ended before the reset closed has no
    record to be compared with. The reset's closing row in the audit log isn't enough by itself: a forged one
    would hide every run before it. It counts only when it names a run record of the reset job that succeeded,
    Databricks itself lists that run as finished, and GAIA's schema is marked dev, which is the only place a
    reset runs. If any of that is missing, the comparison starts where the records begin, as without a reset.
    And it counts no later than Databricks says that run ended, so a row written afterwards that names a real
    reset can't move the start forward.

    Last, the records must really begin with that reset. A reset leaves nothing older than its request, which is
    good for ``REQUEST_VALID`` before a run of at most ``TIMEOUT``. Records from before that (``first``) mean
    that nothing was cleared, whatever the rows say, and rows can only be added to make them older."""
    from gaia.demo import reset

    closed = [
        r
        for r in g.store.select(
            "gaia_audit_log",
            {"entity_type": reset.ENTITY, "entity_id": reset.ENTITY_ID, "action": reset.CLOSED},
        )
        if r.get("outcome") == "done" and r.get("run_id")
    ]
    if not closed:
        return ""
    finished = {  # the reset job's runs that Databricks lists as succeeded, and when each ended
        str(r.get("run_id")): _ts(r.get("at"))
        for r in rows
        if str(r.get("action") or "") == "runSucceeded" and jobs.get(str(r.get("job_id"))) == reset.JOB
    }
    resets = {  # GAIA's run id of each such run it recorded as succeeded
        str(r["run_id"]): finished[str(r["platform_run_id"])]
        for r in recorded
        if r.get("job") == reset.JOB
        and r.get("status") == "succeeded"
        and str(r["platform_run_id"]) in finished
    }
    span = reset.REQUEST_VALID + reset.TIMEOUT

    def cleared(ended: str) -> bool:
        at = _when(ended)
        return at is not None and first >= _ts(at - span)

    times = [
        min(_ts(r.get("event_at")), resets[str(r["run_id"])])
        for r in closed
        if str(r["run_id"]) in resets and cleared(resets[str(r["run_id"])])
    ]
    if not times:
        return ""
    try:
        from gaia.demo.prep import DatabricksMarkers

        dev = DatabricksMarkers(g).dev_marked()
    except Exception as e:  # can't tell: the reset doesn't count
        log.warning("couldn't read whether GAIA's schema is marked dev: %s", e)
        dev = False
    return max(times) if dev else ""


def _earlier(begin: str, ended: dict[str, tuple[str, str]], reset: bool) -> Finding:
    """One notice for every run Databricks ended before GAIA's records begin: said, not hidden."""
    times = sorted(at for at, _ in ended.values())
    names = sorted({job for _, job in ended.values()})
    n = len(times)
    what = f"{n:,} run{'s' if n != 1 else ''}"
    what += f" ({', '.join(names)})" if len(names) <= 3 else f" of {len(names)} of Gaia's jobs"
    when = f"at {_brief(times[0])}" if n == 1 else f"between {_brief(times[0])} and {_brief(times[-1])}"
    it = "It isn't" if n == 1 else "They aren't"
    return _finding(
        "platform_runs_before_records",
        "gaia_runs",
        "gaia_runs",
        begin,
        f"Databricks ended {what} {when}, before Gaia's records begin ({_brief(begin)}). {it} compared with "
        "Gaia's run records. "
        + (
            "The demo was started over then, which clears Gaia's records, and the record Databricks keeps shows the "
            "reset's run."
            if reset
            else "Gaia has no records from before then. That is expected when setup failed before a first "
            "install, or when Gaia was installed again on purpose. If neither happened, find out who replaced "
            "Gaia's own tables."
        ),
    )


def _runs(g: Gaia, runner: Any, now: datetime, since: Any) -> tuple[list[Finding], list[Finding]]:
    """Findings and notices."""
    recorded = [r for r in g.store.select("gaia_runs") if r.get("platform_run_id")]
    if not recorded:
        raise _Skip("no recorded platform runs yet")
    # The audit log's first row counts too: deleting the oldest run records mustn't hide those runs. The demo
    # reset opens both anew.
    opened = g.store.select("gaia_audit_log", order_by="event_at", limit=1)
    first = min(_ts(r) for r in [*(r.get("started_at") for r in recorded), *(r["event_at"] for r in opened)])
    start = str(since)  # every day the check covers: what ran before the records begin is said in a notice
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
    closed = _started_over(g, recorded, rows, jobs, first)
    begin = max(first, closed)
    ended: dict[str, str] = {}  # a run that was tried again has a row for each outcome: the last one counts
    for r in rows:
        rid = str(r.get("run_id") or "")
        ended[rid] = max(ended.get(rid, ""), _ts(r.get("at")))
    out: list[Finding] = []
    flagged: set[str] = set()
    before: dict[str, tuple[str, str]] = {}
    for r in rows:
        rid = str(r.get("run_id") or "")
        if not rid or rid in have or rid in flagged or rid in before or _ts(r.get("at")) >= settled:
            continue
        job = jobs.get(str(r.get("job_id")), str(r.get("job_id")))
        if ended[rid] < begin:  # over before these records were opened: nothing to compare it with
            before[rid] = (ended[rid], job)
            continue
        flagged.add(rid)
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
    return out, [_earlier(begin, before, reset=bool(closed) and begin == closed)] if before else []


def _when(v: Any) -> datetime | None:
    try:
        return datetime.strptime(_ts(v), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _brief(t: str) -> str:
    return f"{t[:10]} {t[11:19]} UTC"


def _maintenance(runner: Any, targets: list[str], since: Any) -> dict[str, list[tuple[str, str, str]]]:
    """When Databricks ran its own maintenance on each table, from its record: per table, each operation's
    (from, to, kind) with ``MAINTENANCE_SLACK`` on both sides. Raises when the record can't be read."""
    name = "lower(concat_ws('.', catalog_name, schema_name, table_name))"
    kinds = ", ".join(f"'{k}'" for k in _ROW_KEEPING)
    params: dict[str, Any] = {
        "since": str(since - timedelta(days=1)),  # an operation that began the evening before
        **{f"t{i}": t for i, t in enumerate(targets)},
    }
    rows = runner.query(
        f"SELECT {name} AS target, operation_type, start_time, end_time FROM {MAINTENANCE_LOG} "
        f"WHERE start_time >= CAST(:since AS TIMESTAMP) AND operation_type IN ({kinds}) "
        f"AND {name} IN (" + ", ".join(f":t{i}" for i in range(len(targets))) + ")",
        params,
    )
    out: dict[str, list[tuple[str, str, str]]] = {}
    for r in rows:
        start = _when(r.get("start_time"))
        end = _when(r.get("end_time")) or start
        if start is None or end is None:
            continue
        kind = str(r.get("operation_type") or "").strip().upper()
        span = (_ts(start - MAINTENANCE_SLACK), _ts(end + MAINTENANCE_SLACK), kind)
        out.setdefault(str(r.get("target")), []).append(span)
    return out


class _Record:
    """Databricks' record of the table maintenance it ran itself: read once a check for each table asked
    about, and only when there is something for it to explain."""

    def __init__(self, runner: Any, since: Any) -> None:
        self.runner, self.since = runner, since
        self.spans: dict[str, list[tuple[str, str, str]]] = {}
        self.read: set[str] = set()
        self.error = ""  # why it couldn't be read

    def ask(self, targets: Iterable[str]) -> bool:
        """Read the record for these tables. False when it can't be read: then it explains nothing."""
        new = sorted(set(targets) - self.read)
        if new and not self.error:
            if self.runner is None:
                self.error = "no SQL runner"
                return False
            try:
                self.spans.update(_maintenance(self.runner, new, self.since))
                self.read.update(new)
            except Exception as e:  # the record is extra evidence: without it each such write stays a finding
                log.warning("couldn't read %s: %s", MAINTENANCE_LOG, e)
                self.error = _err(e)
        return not self.error

    def covers(self, target: str, at: str, kinds: tuple[str, ...] = ()) -> bool:
        """Whether Databricks lists maintenance on that table at that time: of any kind that keeps the rows,
        or only of ``kinds``."""
        return any(a <= at <= b and (not kinds or k in kinds) for a, b, k in self.spans.get(target, ()))


def _commits(
    commits: list[Row],
    record: _Record,
    since: Any,
    now: datetime,
    held: dict[str, dict[str, list[tuple[str, str]]]],
) -> tuple[list[Finding], int]:
    """Judge the commits of the kind Databricks' own maintenance leaves in a table's history with its record
    of that maintenance, as ``_writes`` does for what it leaves in system.access.audit (D-224). Returns the
    findings and how many commits the record explained; one it doesn't cover yet goes into ``held``.

    A commit is explained only by an operation that writes that commit: a vacuum by a vacuum. An ANALYZE
    writes no commit and is by far what Databricks lists most often, so it must not explain a vacuum that
    happens to fall beside one.

    Only commits from the days this check reads. The record is asked no further back, so an older commit it
    once explained would turn into a finding; each was judged on the nights before, the last time without
    waiting."""
    read_from, seen_again = str(since), str(since + timedelta(days=1))
    commits = [c for c in commits if str(c["at"])[:10] >= read_from]
    if not commits:
        return [], 0
    readable = record.ask(str(c["target"]) for c in commits)
    young = _ts(now - MAINTENANCE_SETTLE)
    out: list[Finding] = []
    explained = 0
    for c in commits:
        at, target, op = str(c["at"]), str(c["target"]), str(c["op"])
        if not readable:
            out.append(_stranger(c, _cant_tell(record.error)))
        elif record.covers(target, at, _COMMIT_KINDS[op]):
            explained += 1
        elif at > young and at[:10] >= seen_again:  # as for a write: it waits only if a later check judges it
            held.setdefault(str(c["who"]), {}).setdefault(target, []).append((at, op))
        else:
            out.append(_stranger(c, _EXPECTED, _NONE_LISTED))
    return out, explained


def _upkeep(r: dict[str, Any]) -> bool:
    """The kind of event table maintenance leaves, by a principal that isn't a person (people sign in with an
    email address; Databricks' maintenance runs as a service principal)."""
    return str(r.get("action_name")) in _MAINTENANCE_ACTIONS and "@" not in str(r.get("principal") or "")


def _waiting(who: str, by_table: dict[str, list[str]], commits: dict[str, list[tuple[str, str]]]) -> Finding:
    """One notice per principal, however many tables: maintenance visits every table every few hours, and a
    line per table every night would bury the notices worth reading. ``by_table`` is what the principal left
    in system.access.audit and ``commits`` what it left in the tables' own histories: one pass leaves both."""
    made = sorted(c for cs in commits.values() for c in cs)
    times = sorted([t for ts in by_table.values() for t in ts] + [t for t, _ in made])
    tables = sorted({*by_table, *commits})
    n, c = sum(len(ts) for ts in by_table.values()), len(made)
    one, alone = n + c == 1, len(tables) == 1
    where = tables[0] if alone else f"{len(tables)} of Gaia's tables"
    between = f"between {_brief(times[0])} and {_brief(times[-1])}"
    names = "" if alone else " (" + ", ".join(t.rsplit(".", 1)[-1] for t in tables) + ")"
    ops = ", ".join(dict.fromkeys(op for _, op in made))  # in the order they were made
    name = who if "@" in who else f"The account {who}" if who else "An account without a name"
    stranger = "and isn't an account Gaia uses"
    if not c:
        when = f"at {_brief(times[0])}" if one else f"{n} times {between}"
        lead = f"{name} wrote to {where} {when}{names} {stranger}. "
    elif not n:
        lead = (
            f"{name} left a commit ({ops}) in the history of {where} at {_brief(times[0])} {stranger}. "
            if one
            else f"{name} left {c} commits ({ops}) in the {'history' if alone else 'histories'} of {where} "
            f"{between}{names} {stranger}. "
        )
    else:
        # no apostrophe after a plural here: the page takes what stands between two of them for a value and hides it
        shows = "The table's own history shows" if alone else "The histories of these tables show"
        count = "once" if n == 1 else f"{n} times"
        lead = (
            f"{name} wrote to {where} {count} {between}{names} {stranger}. "
            f"{shows} {c} commit{'' if c == 1 else 's'} by them over that time ({ops}). "
        )
    hours = int(MAINTENANCE_SETTLE.total_seconds() // 3600)
    return _finding(
        "platform_writer_pending",
        "system.access.audit" if n else "table history",
        who or "unknown",
        f"{times[0]}|{times[-1]}|{n}|{','.join(tables)}" + (f"|{c}" if c else ""),
        lead
        + (
            "This is the kind of write Databricks makes itself to maintain a table, and its record of that "
            "maintenance doesn't list it yet; the record can take a day to arrive. A later check clears it, or "
            f"reports it as a problem once {hours} hours have passed since the write."
            if one
            else "These are the kind of writes Databricks makes itself to maintain a table, and its record "
            "of that maintenance doesn't list them yet; the record can take a day to arrive. A later check "
            f"clears them, or reports each as a problem once {hours} hours have passed since it was made."
        ),
    )


def _writes(
    g: Gaia,
    runner: Any,
    known: set[str],
    since: Any,
    base: str | None,
    now: datetime,
    record: _Record,
    waiting: dict[str, dict[str, list[str]]],
) -> tuple[list[Finding], int]:
    """Findings, and how many writes Databricks' record of its own maintenance explained. A write that record
    doesn't cover yet goes into ``waiting``."""
    if base is None:  # baseline run: past writes (installs, demo resets) aren't flagged
        return [], 0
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
    unknown = []
    for r in rows:
        who = str(r.get("principal") or "")
        if who.lower() in known or who.lower() == AUDITOR or _ts(r.get("event_time")) <= base:
            continue
        unknown.append(r)
    # Databricks' own record of its maintenance says which of these writes were that maintenance (D-200).
    readable = record.ask(str(r.get("target")) for r in unknown if _upkeep(r))
    young = _ts(now - MAINTENANCE_SETTLE)
    # A write waits only if a check a day from now still reads it. One on the oldest day this check reads
    # (audit.platform_lookback_days set to a day or two) would never be judged, so it is judged now.
    seen_again = str(since + timedelta(days=1))
    out: list[Finding] = []
    explained = 0
    for r in unknown:
        who, target, at = str(r.get("principal") or ""), str(r.get("target")), _ts(r.get("event_time"))
        text = (
            f"{who} ran {r.get('action_name')} on {target} at {r.get('event_time')}; they aren't one of Gaia's "
            "principals"
        )
        fix = _EXPECTED
        if _upkeep(r):
            if not readable:
                fix = _cant_tell(record.error)
            elif record.covers(target, at):
                explained += 1
                continue
            elif at > young and at[:10] >= seen_again:
                waiting.setdefault(who, {}).setdefault(target, []).append(at)
                continue
            else:
                text += _NONE_LISTED
        out.append(_finding("platform_unknown_writer", target, f"{target}@{at}", who, f"{text}. {fix}"))
    return out, explained
