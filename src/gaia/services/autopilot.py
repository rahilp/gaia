"""Autopilot: what Gaia does without being asked (D-181, D-182).

Two things, both recorded in the audit log:

* **Start the next step.** A drafting or checking job whose inputs are ready is started once: tables are found
  after they are chosen (and again when the choice changes), quality rules are drafted for newly described
  tables, approved rules are checked, KPIs are looked for, code is written once every mapping is decided, and
  pipelines are drafted once the code is approved. Nothing here approves, builds, deploys or publishes.
* **Try again before asking.** A drafting or checking job that failed is run again, at most
  ``autopilot.max_retries_per_day`` times a day. A failure that running again can't fix (a missing permission,
  a table that is gone) isn't retried. Either way the cause is kept in plain words, from a short list of known
  causes or, for anything else, from the model, which sees only the scrubbed error text (D-121).

The app calls :func:`advance` when someone who may run jobs opens Home; the 15-minute publish job calls it as
the job principal, so the work goes on while nobody has the app open.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import items, job_state
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

START, RETRY, GAVE_UP = "auto_start", "auto_retry", "auto_gave_up"
WAITED = "auto_waited"  # a start that didn't happen (not deployed, refused, skipped): tried again later
SECOND_OPINION = "gaia-core-infer-meanings second opinion"  # the key of that one start
JOB_NAME = "gaia-core-autopilot"  # the name its work is recorded under in gaia_runs
PURPOSE = "job_failure"
CODEGEN_INPUTS = ("mapping", "map_join", "map_branch", "map_filter", "map_aggregation", "map_precedence")
WAITING = ("proposed", "needs_owner")
ASSET_BATCH = 40  # tables per started run: a job parameter has a size limit
RETRY_WINDOW = timedelta(hours=24)  # an older failure is left alone
RETRY_PATIENCE = timedelta(hours=1)  # how long a started retry may take to show up as a run
WAIT = timedelta(hours=6)  # how long a start that didn't happen is left alone before it is tried again
UNKNOWN_RETRIES = 1  # an error Gaia doesn't recognise gets one more run, not the daily allowance

# Recorded job -> the platform job it runs in (some are a task of another job).
PLATFORM_JOB = {
    "gaia-core-profile": "gaia-core-discover",
    "gaia-dq-monitor": "gaia-dq-run",
}
# Jobs Gaia may run again by itself: they draft or check, and running one twice changes nothing a person
# decided. Setup, teardown, purge, builds, deployments, releases and access changes are never retried.
RETRYABLE: dict[str, tuple[str, str]] = {
    "gaia-core-discover": ("core", "finds the chosen tables, reads them and drafts what each column means"),
    "gaia-core-profile": ("core", "reads the chosen tables to learn what their columns hold"),
    "gaia-core-infer-meanings": ("core", "drafts what each column means"),
    "gaia-core-drift": ("core", "looks for descriptions and KPIs changed outside Gaia"),
    "gaia-dq-draft": ("quality", "drafts data quality rules and tests each on today's data"),
    "gaia-dq-run": ("quality", "runs the approved data quality rules"),
    "gaia-dq-monitor": ("quality", "looks for sudden changes in the data quality results"),
    "gaia-kpi-discover": ("semantics", "looks for KPIs in past queries and dashboards"),
    "gaia-map-propose": ("mapping", "proposes which source columns fill a target table"),
    "gaia-map-codegen": ("mapping", "writes and checks the code that builds a target table"),
    "gaia-map-match": ("mapping", "matches the same records across systems"),
    "gaia-pipe-draft": ("pipelines", "drafts pipelines from the approved code"),
    "gaia-pipe-harvest": ("pipelines", "collects the results of pipeline runs"),
    "gaia-pipe-drift": ("pipelines", "checks deployed pipeline code against what was approved"),
    "gaia-gov-scan": ("governance", "checks who can see sensitive data"),
}
# The parameters of a failed run that are passed on when it is run again.
RETRY_PARAMS = {
    "gaia-core-infer-meanings": ("asset", "force"),
    "gaia-dq-draft": ("asset",),
    "gaia-dq-run": ("asset",),
    "gaia-map-propose": ("project",),
    "gaia-map-codegen": ("project",),
    "gaia-map-match": ("project", "force"),
    "gaia-pipe-draft": ("project",),
}


# -- Why a job failed ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Diagnosis:
    kind: str  # busy | budget | model | permission | missing | cancelled | fault | unknown
    cause: str
    next_step: str
    retry: bool  # running it again may work
    source: str = "rules"  # rules | model


_KNOWN: tuple[tuple[str, str, str, str, bool], ...] = (
    (
        "busy",
        r"\b429\b|\b503\b|\b504\b|REQUEST_LIMIT_EXCEEDED|TEMPORARILY_UNAVAILABLE|RESOURCE_EXHAUSTED|rate.?limit|"
        r"timed? ?out|Connection (reset|aborted|refused)|ConcurrentAppend|ConcurrentModification|"
        r"DELTA_CONCURRENT|Max retries exceeded|RemoteDisconnected|warehouse .{0,40}(starting|stopped)|"
        r"DEADLINE_EXCEEDED|SERVICE_UNAVAILABLE|database is locked",
        "Databricks was busy or briefly out of reach.",
        "Nothing is needed from you unless it keeps happening.",
        True,
    ),
    (
        "budget",
        r"BudgetExceeded|token budget|budget (is )?(used up|exceeded|exhausted)",
        "The AI budget is used up.",
        "An admin can raise it in Settings → Models and budget, then run the job again.",
        False,
    ),
    (
        "model",
        r"ENDPOINT_NOT_FOUND|serving endpoint .{0,60}(not found|does not exist)|chat_endpoint is not set|"
        r"rate limit of 0|models? .{0,30}not (available|enabled)",
        "The AI model Gaia is set to use can't be reached.",
        "An admin picks a model that answers in Settings → Models and budget, then runs the job again.",
        False,
    ),
    (
        "permission",
        r"PERMISSION_DENIED|INSUFFICIENT_PERMISSIONS|INSUFFICIENT_PRIVILEGES|does not have (the )?[A-Z_ ]*"
        r"(privilege|permission)|not authorized|\b403\b|Forbidden|PermissionDenied|USE (CATALOG|SCHEMA)",
        "Gaia isn't allowed to do something this job needs.",
        "An admin runs the grants in Settings → Grants, then runs the job again.",
        False,
    ),
    (
        "missing",
        r"TABLE_OR_VIEW_NOT_FOUND|SCHEMA_NOT_FOUND|CATALOG_NOT_FOUND|NO_SUCH_CATALOG|RESOURCE_DOES_NOT_EXIST|"
        r"cannot be found|doesn't exist|does not exist|UNRESOLVED_COLUMN|no such (table|column)",
        "A table or column this job reads is gone or was renamed.",
        "Check the tables in Settings → Tables. Gaia picks the change up the next time it finds tables.",
        False,
    ),
    (
        "cancelled",
        r"\bcancel+ed\b|\bCANCELED\b|\bCANCELLED\b",
        "The run was cancelled.",
        "Run it again from Jobs when you want it.",
        False,
    ),
    (  # the same input gives the same error: a second run only spends compute and model calls
        "fault",
        r"PARSE_SYNTAX_ERROR|CAST_INVALID_INPUT|DATATYPE_MISMATCH|UNRESOLVED_ROUTINE|DIVIDE_BY_ZERO|"
        r"\b(ValidationError|KeyError|TypeError|AttributeError|IndexError|AssertionError|ZeroDivisionError|"
        r"NotImplementedError)\b",
        "The job stopped on a fault that running it again won't fix.",
        "Show the full error, on the Jobs page, to an engineer.",
        False,
    ),
)
_UNKNOWN = Diagnosis(
    "unknown",
    "The job stopped on an error Gaia doesn't recognise.",
    "Run it again. If it fails again, show the full error, on the Jobs page, to an engineer.",
    True,
)
_AUDIT = re.compile(r"Audit check failed: (\d+) problem")


def _audit_found(text: str) -> Diagnosis | None:
    """The check of the audit log ends as failed when it finds something. The job worked: a person settles what it
    found on the Audit page."""
    if not (hit := _AUDIT.search(text)):
        return None
    n, rest = int(hit[1]), text[hit.end() :]
    first = (
        "Gaia started a change and has no record of how it ended."
        if "no outcome was recorded" in rest.split("See Audit")[0]
        else ""
    )
    return Diagnosis(
        "audit",
        f"The check worked, and it found {n} problem{'' if n == 1 else 's'} in the audit log."
        + (f" {'The first one: ' if n > 1 else ''}{first}" if first else ""),
        "Look at it in Audit, under “Is the log intact?”, and accept it there if it is fine."
        if n == 1
        else "Look at them in Audit, under “Is the log intact?”, and accept the ones that are fine.",
        False,
    )


def diagnose(error: str | None) -> Diagnosis:
    """A failed run's error as a cause and a next step in plain words, from the known causes. The cause named
    on the latest line wins (a traceback ends with the error that stopped the job); on one line, the more
    specific cause, which is listed first."""
    text = str(error or "")
    if (found := _audit_found(text)) is not None:
        return found
    best: tuple[int, Diagnosis] | None = None
    for kind, pattern, cause, next_step, retry in _KNOWN:
        hits = list(re.finditer(pattern, text, re.IGNORECASE))
        line = text.rfind("\n", 0, hits[-1].start()) if hits else -2
        if hits and (best is None or line > best[0]):
            best = (line, Diagnosis(kind, cause, next_step, retry))
    return best[1] if best else _UNKNOWN


def _explain(g: Gaia, job: str, error: str, tries: int, run_id: str | None) -> Diagnosis | None:
    """The model's reading of a failure the known causes don't cover. None when it can't be asked."""
    if not (g.cfg.autopilot.explain_failures and g.cfg.llm.models_approved):
        return None
    from gaia.domain.contracts import JobFailureExplanation
    from gaia.llm.gateway import AIFailed, BudgetExceeded
    from gaia.llm.templates import render

    ctx = {
        "job": job,
        "what_the_job_does": RETRYABLE.get(job, ("", "a Gaia job"))[1],
        "times_gaia_ran_it_again": tries,
        "error": scrub_error(error)[-2500:],
    }
    try:
        gateway = g.gateway(run_id=run_id, module="core")
        if not gateway.room_for_extras():  # what is left of the budget goes to drafting (D-187)
            return None
        got = gateway.complete_json(PURPOSE, render(PURPOSE, ctx), JobFailureExplanation, max_tokens=400)
    except (AIFailed, BudgetExceeded) as e:
        log.info("no explanation for the failure of %s: %s", job, scrub_error(e, 200))
        return None
    except Exception as e:  # explaining is a courtesy: it never fails the caller
        log.warning("couldn't explain the failure of %s: %s", job, scrub_error(e, 200))
        return None
    return Diagnosis("unknown", got.cause.strip(), got.next_step.strip(), bool(got.try_again), "model")


# -- What is ready to start ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Due:
    key: str  # what is remembered as started, so nothing starts twice
    job: str
    params: dict[str, str] | None
    why: str


def _when(x: Any) -> datetime | None:
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=UTC)
    try:
        d = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _last_run(g: Gaia, job: str) -> dict[str, Any] | None:
    rows = g.store.select("gaia_runs", {"job": job}, order_by="started_at DESC", limit=1)
    return rows[0] if rows else None


def _running(g: Gaia, *jobs: str) -> bool:
    """One of these jobs has a run going (a record left running by a dead process stops counting after the
    run timeout)."""
    cutoff = items.now() - timedelta(hours=g.cfg.audit.run_timeout_hours)
    for r in g.store.select("gaia_runs", {"job": list(jobs), "status": "running"}):
        started = _when(r.get("started_at"))
        if started is None or started > cutoff:
            return True
    return False


def _busy(g: Gaia, job: str, params: dict[str, str] | None = None) -> bool:
    """Queued or running, as far as anyone knows. Gaia's own record starts minutes after a run is asked for, and a
    second start in between would do the same work twice, or be refused."""
    return _running(g, job) or job_state.state(g, job, params, fresh=True).busy


def _count(g: Gaia, item_type: str, statuses: tuple[str, ...] | None = None) -> int:
    t = items.ITEM_TYPES[item_type]
    if not g.store.table_exists(t.table):
        return 0
    where: dict[str, Any] = {"is_current": True}
    if statuses:
        where["status"] = list(statuses)
    return len(g.store.select(t.table, where))


def _started(g: Gaia) -> list[dict[str, Any]]:
    return g.store.select("gaia_audit_log", {"entity_type": "job", "action": START})


def _digest(names: list[str]) -> str:
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:10]


def due(g: Gaia) -> list[Due]:
    """Drafting and checking jobs whose inputs are ready. Drafts and checks only."""
    cfg, s = g.cfg, g.store
    if not (cfg.llm.models_approved and cfg.privacy.phi_store_acknowledged and cfg.scope.include):
        return []
    mods = set(items.installed_modules(s))
    out: list[Due] = []

    def first(job: str, needed: bool, why: str) -> None:
        if needed and _last_run(g, job) is None:
            out.append(Due(job, job, None, why))

    assets = {str(a["asset_id"]) for a in s.select("gaia_assets", {"in_scope": True})}
    first("gaia-core-discover", not assets, "tables were chosen and none had been found yet")
    if not assets:
        return out
    if (v := _scope_changed(g)) is not None:
        out.append(
            Due(f"gaia-core-discover scope v{v}", "gaia-core-discover", None, "the chosen tables changed")
        )
    describing = _running(g, "gaia-core-discover", "gaia-core-profile", "gaia-core-infer-meanings")
    if cfg.review.second_opinion and not describing and _unchecked(g):
        out.append(
            Due(
                SECOND_OPINION,
                "gaia-core-infer-meanings",
                None,
                "drafts Gaia is sure about hadn't been checked by a second model",
            )
        )
    if "quality" in mods and not describing:
        described = {str(r["asset_id"]) for r in s.select("gaia_column_meanings", {"is_current": True})}
        ruled = {str(r["asset_id"]) for r in s.select("gaia_dq_rules")} if described else set()
        if not ruled:
            first("gaia-dq-draft", bool(described), "tables are described and have no quality rules yet")
        else:
            tried = _assets_tried(g, "gaia-dq-draft")
            new = sorted((described & assets) - ruled - tried)[:ASSET_BATCH]
            if new and not _running(g, "gaia-dq-draft"):
                out.append(
                    Due(
                        f"gaia-dq-draft {_digest(new)}",
                        "gaia-dq-draft",
                        {"asset": ",".join(new)},
                        f"{len(new)} newly described table{'' if len(new) == 1 else 's'} had no quality rules",
                    )
                )
        first(
            "gaia-dq-run",
            _count(g, "dq_rule", ("approved", "published")) > 0,
            "rules were approved and had never been checked",
        )
    if "semantics" in mods:
        first("gaia-kpi-discover", not _count(g, "kpi_candidate"), "no KPIs had been looked for yet")
    if "mapping" in mods:
        if s.table_exists("gaia_match_sets") and len(assets) > 1 and not describing:
            any_described = bool(s.select("gaia_column_meanings", {"is_current": True}, limit=1))
            first(
                "gaia-map-match",
                any_described,
                "tables are described and nobody had looked for shared records",
            )
        if s.table_exists("gaia_match_sets"):
            for r in s.select("gaia_match_sets", {"is_current": True, "status": "approved"}):
                out.append(
                    Due(
                        f"gaia-map-match {r['set_id']} v{r['version']}",
                        "gaia-map-match",
                        {"project": str(r["set_id"])},
                        f"the rules to match {r['name']} were approved",
                    )
                )
        for p in s.select("gaia_map_projects"):
            if p.get("status") == "archived":
                continue
            pid = str(p["project_id"])
            where = {"project_id": pid, "is_current": True}
            rows = [r for t in CODEGEN_INPUTS for r in s.select(items.ITEM_TYPES[t].table, where)]
            ready = any(r.get("mapping_id") for r in rows) and not any(r["status"] in WAITING for r in rows)
            if ready and not s.select("gaia_map_artifacts", {"project_id": pid}, limit=1):
                out.append(
                    Due(
                        f"gaia-map-codegen {pid}",
                        "gaia-map-codegen",
                        {"project": pid},
                        "every mapping is decided",
                    )
                )
    if "pipelines" in mods:
        approved = _count(g, "map_artifact", ("approved", "published")) > 0
        has = s.table_exists("gaia_pipelines") and bool(s.select("gaia_pipelines", limit=1))
        first("gaia-pipe-draft", approved and not has, "code is approved and no pipeline was drafted yet")
    if "governance" in mods:
        first("gaia-gov-scan", True, "Governance was turned on and nothing had been checked yet")
    return out


def _unchecked(g: Gaia) -> bool:
    """Drafts written before second opinions existed are checked once, by one run of the meanings job; later
    drafts are checked in the run that writes them."""
    from gaia.services import second_opinion

    if any(str(r["entity_id"]) == SECOND_OPINION for r in _started(g)):
        return False
    return bool(second_opinion.unchecked(g))


def _scope_changed(g: Gaia) -> int | None:
    """The version of the saved table choice, when it changed after tables were last looked for."""
    from gaia.services import settings as settings_svc

    try:
        row = settings_svc._latest(g.store).get("scope")
    except Exception:  # no settings table yet
        return None
    if not row or not int(row.get("version") or 0):
        return None
    saved, last = _when(row.get("updated_at")), _last_run(g, "gaia-core-discover")
    looked = _when(last.get("started_at")) if last else None
    if saved is None or (looked is not None and looked >= saved):
        return None
    return int(row["version"])


def _assets_tried(g: Gaia, job: str) -> set[str]:
    """Tables an earlier automatic run of this job was started for: never asked for twice."""
    out: set[str] = set()
    for r in _started(g):
        after = items.loads(r.get("after_json"), {}) or {}
        if after.get("job") == job:
            out.update(x for x in str((after.get("params") or {}).get("asset") or "").split(",") if x)
    return out


def _skipped(g: Gaia, run_id: str) -> bool:
    """The platform refused to start this run (another run of the job was going)."""
    try:
        status = getattr(g.runtime, "run_status", None)
        return bool(((status(str(run_id)) if callable(status) else None) or {}).get("skipped"))
    except Exception:  # can't tell: the run was accepted, so take it as started
        return False


def _waiting(g: Gaia) -> set[str]:
    """Starts that didn't happen in the last few hours: left alone for now, so a job that can't be started
    isn't asked for, and a run isn't recorded for it, every 15 minutes."""
    cutoff = items.now() - WAIT
    rows = g.store.select("gaia_audit_log", {"entity_type": "job", "action": WAITED})
    return {str(r["entity_id"]) for r in rows if (_when(r.get("event_at")) or cutoff) > cutoff}


def _wait(g: Gaia, key: str, job: str, why: str, actor: str, actor_type: ActorType) -> None:
    items.audit(
        g.store,
        actor=actor,
        actor_type=actor_type,
        entity_type="job",
        entity_id=key,
        action=WAITED,
        after={"job": job},
        reason=f"Gaia didn't start {job}: {why}. It tries again in {int(WAIT.total_seconds() // 3600)} hours.",
    )


def start_due(g: Gaia, *, actor: str, actor_type: ActorType = ActorType.USER) -> list[str]:
    """Start each due job once. Returns the jobs started. A job that isn't deployed, or that the caller may
    not start, is skipped and tried again next time."""
    if not g.cfg.autopilot.enabled:
        return []
    seen = {str(r["entity_id"]) for r in _started(g)} | _waiting(g)
    started: list[str] = []
    for d in due(g):
        # One start of a job per pass, and none while it runs: the platform skips a second run of a job
        # that takes one at a time, and a skipped start must not be remembered as done.
        if d.key in seen or d.job in started:
            continue
        with job_state.board(g).starting:  # a person may press the button of the same job right now
            if _busy(g, d.job, d.params):
                continue
            try:
                run_id = g.runtime.trigger_job(d.job, d.params) if d.params else g.runtime.trigger_job(d.job)
                why_not = None if run_id else "the job isn't deployed"
            except Exception as e:
                log.warning("couldn't start %s on its own: %s", d.job, scrub_error(e, 200))
                run_id, why_not = None, f"it couldn't be started: {scrub_error(e, 200)}"
            if run_id and _skipped(g, run_id):
                why_not = "Databricks skipped the run because another run of the job was going"
            if run_id and not why_not:
                job_state.note_start(g, d.job, run_id, d.params, actor)
        if why_not:
            _wait(g, d.key, d.job, why_not, actor, actor_type)
            seen.add(d.key)
            continue
        items.audit(
            g.store,
            actor=actor,
            actor_type=actor_type,
            entity_type="job",
            entity_id=d.key,
            action=START,
            after={"job": d.job, "run_id": run_id, **({"params": d.params} if d.params else {})},
            reason=f"Gaia started the next step: {d.why}",
        )
        seen.add(d.key)
        started.append(d.job)
    return started


# -- Failed jobs ---------------------------------------------------------------------------------------------
@dataclass
class Note:
    """What Gaia did about a job's latest failed run."""

    job: str
    run_id: str
    state: str  # new | retrying | lost | gave_up
    cause: str
    next_step: str
    kind: str = "unknown"
    tries: int = 0  # times Gaia ran the job again in the last day
    source: str = "rules"
    at: datetime | None = field(default=None, repr=False)

    @property
    def says(self) -> str:
        """One or two sentences for the person who is asked."""
        if self.state == "retrying":
            return "Gaia is running it again."
        lead = ""
        if self.state == "lost":
            lead = "Gaia started it again, but that run never reported back. "
        elif self.tries:
            lead = f"Gaia ran it again{' twice' if self.tries == 2 else ''} and it still failed. "
        return f"{lead}{self.cause} {self.next_step}".strip()


def _latest_failures(g: Gaia) -> list[dict[str, Any]]:
    """The newest run of each job, where that run failed (a job that has worked since isn't broken)."""
    newest: dict[str, dict[str, Any]] = {}
    for r in g.store.select("gaia_runs", order_by="started_at DESC"):
        newest.setdefault(str(r["job"]), r)
    return [r for r in newest.values() if r["status"] == "failed"]


def _history(g: Gaia) -> dict[str, list[dict[str, Any]]]:
    """Job -> what Gaia did about its failures (retries and give-ups), newest first."""
    out: dict[str, list[dict[str, Any]]] = {}
    rows = g.store.select("gaia_audit_log", {"entity_type": "job", "action": [RETRY, GAVE_UP]})
    for r in sorted(rows, key=lambda r: str(r["event_at"]), reverse=True):
        after = items.loads(r.get("after_json"), {}) or {}
        out.setdefault(str(r["entity_id"]), []).append(
            {**after, "action": r["action"], "at": _when(r["event_at"])}
        )
    return out


def notes(g: Gaia) -> dict[str, Note]:
    """Recorded job -> what Gaia did about its latest failed run. Reads only."""
    history = _history(g)
    now = items.now()
    out: dict[str, Note] = {}
    for run in _latest_failures(g):
        job, run_id = str(run["job"]), str(run["run_id"])
        target = PLATFORM_JOB.get(job, job)
        past = history.get(target, [])
        mine = next((h for h in past if h.get("failed_run") == run_id), None)
        tries = sum(1 for h in past if h["action"] == RETRY and h["at"] and now - h["at"] < RETRY_WINDOW)
        d = diagnose(run.get("error"))
        note = Note(job, run_id, "new", d.cause, d.next_step, d.kind, tries, at=_when(run.get("started_at")))
        if mine is not None:
            if mine.get("cause") and mine.get("source") == "model":  # Gaia's own words come from this version
                note.cause, note.next_step = str(mine["cause"]), str(mine.get("next_step") or "")
                note.kind, note.source = str(mine.get("kind") or d.kind), str(mine.get("source") or "rules")
            if mine["action"] == GAVE_UP:
                note.state = "gave_up"
            else:
                waited = now - mine["at"] if mine["at"] else RETRY_PATIENCE
                note.state = "retrying" if waited < RETRY_PATIENCE else "lost"
        out[job] = note
    return out


def retry_failed(
    g: Gaia, *, actor: str, actor_type: ActorType = ActorType.USER, run_id: str | None = None
) -> list[dict[str, Any]]:
    """Run failed drafting and checking jobs again, or record why not. Returns what was done, one entry per
    job: ``{job, did: retried|gave_up, cause, next_step}``. Each failed run is handled once."""
    cfg = g.cfg.autopilot
    if not (cfg.enabled and cfg.retry_failed_jobs):
        return []
    done: list[dict[str, Any]] = []
    handled: set[str] = set()  # platform jobs handled in this pass: two failed tasks of one job, one retry
    now = items.now()
    failed = {str(r["run_id"]): r for r in _latest_failures(g)}
    waiting = _waiting(g)
    for job, note in sorted(notes(g).items()):
        target = PLATFORM_JOB.get(job, job)
        run = failed.get(note.run_id)
        if job not in RETRYABLE or note.state != "new" or target in handled or run is None:
            continue
        if note.at is None or now - note.at > RETRY_WINDOW or _running(g, target, job):
            continue
        if f"retry {note.run_id}" in waiting:
            continue
        handled.add(target)
        d = diagnose(run.get("error"))
        allowed = (
            min(cfg.max_retries_per_day, UNKNOWN_RETRIES) if d.kind == "unknown" else cfg.max_retries_per_day
        )
        again = d.retry and note.tries < allowed
        after: dict[str, Any] = {"failed_run": note.run_id, "recorded_job": job, "kind": d.kind}
        if again:
            params = _retry_params(target, run)
            try:
                started = g.runtime.trigger_job(target, params) if params else g.runtime.trigger_job(target)
                why_not = None if started else "the job isn't deployed"
            except Exception as e:
                log.warning("couldn't run %s again: %s", target, scrub_error(e, 200))
                started, why_not = None, f"it couldn't be started: {scrub_error(e, 200)}"
            if started and _skipped(g, started):
                why_not = "Databricks skipped the run because another run of the job was going"
            if why_not:
                _wait(g, f"retry {note.run_id}", target, why_not, actor, actor_type)
                continue
            after |= {"cause": d.cause, "next_step": d.next_step, "run_id": started, "source": d.source}
            if params:
                after["params"] = params
        else:
            if d.kind in ("unknown", "fault"):
                d = _explain(g, job, str(run.get("error") or ""), note.tries, run_id) or d
            after |= {"cause": d.cause, "next_step": d.next_step, "source": d.source}
        items.audit(
            g.store,
            actor=actor,
            actor_type=actor_type,
            entity_type="job",
            entity_id=target,
            action=RETRY if again else GAVE_UP,
            after=after,
            reason=(
                "Gaia ran a failed job again before asking anyone"
                if again
                else "Gaia didn't run the failed job again: "
                + (f"it had already done so {note.tries} time(s) today" if d.retry else d.cause)
            ),
        )
        done.append(
            {"job": job, "did": "retried" if again else "gave_up", "cause": d.cause, "next_step": d.next_step}
        )
    return done


def _retry_params(job: str, run: dict[str, Any]) -> dict[str, str] | None:
    had = items.loads(run.get("parameters_json"), {}) or {}
    keep = {
        k: str(had.get(k) or had[f"{k}_flag"])
        for k in RETRY_PARAMS.get(job, ())
        if had.get(k) or had.get(f"{k}_flag")
    }
    if str(keep.get("force", "")).lower() in ("", "false", "0", "none"):
        keep.pop("force", None)  # only a forced run needs it said again: without it the retry does nothing
    return keep or None


def advance(
    g: Gaia, *, actor: str, actor_type: ActorType = ActorType.USER, run_id: str | None = None
) -> dict[str, Any]:
    """One pass: start what is ready, then deal with what failed. Never raises."""
    out: dict[str, Any] = {"started": [], "retried": [], "gave_up": []}
    if not g.cfg.autopilot.enabled:
        return out
    try:
        out["started"] = start_due(g, actor=actor, actor_type=actor_type)
    except Exception as e:
        log.warning("autopilot couldn't start the next step: %s", scrub_error(e, 300))
    try:
        for d in retry_failed(g, actor=actor, actor_type=actor_type, run_id=run_id):
            out["retried" if d["did"] == "retried" else "gave_up"].append(d["job"])
    except Exception as e:
        log.warning("autopilot couldn't look at failed jobs: %s", scrub_error(e, 300))
    try:  # no model call: what both models already agree on, once an admin turns approving on (D-187)
        from gaia.services import second_opinion

        if approved := second_opinion.auto_approve(g):
            out["approved"] = len(approved)
    except Exception as e:
        log.warning("autopilot couldn't approve what both models agree on: %s", scrub_error(e, 300))
    return out


def has_work(g: Gaia) -> bool:
    """Whether a pass would do anything: the sweep records a run only then."""
    if not g.cfg.autopilot.enabled:
        return False
    waiting = _waiting(g)
    seen = {str(r["entity_id"]) for r in _started(g)} | waiting
    if any(d.key not in seen and not _busy(g, d.job, d.params) for d in due(g)):
        return True
    from gaia.services import second_opinion

    if second_opinion.waiting_to_approve(g):
        return True
    if not g.cfg.autopilot.retry_failed_jobs:
        return False
    now = items.now()
    return any(
        n.state == "new"
        and n.job in RETRYABLE
        and n.at is not None
        and now - n.at <= RETRY_WINDOW
        and f"retry {n.run_id}" not in waiting
        and not _running(g, PLATFORM_JOB.get(n.job, n.job), n.job)
        for n in notes(g).values()
    )
