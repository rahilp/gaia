"""Tamper evidence for GAIA's audit tables (D-103, D-104): seal rows into a hash chain, verify it later.

Rows are ordered by (canonical time, table, row hash): content only, never commit or arrival order, so app and
job writers can interleave freely. Only rows older than ``now - lag`` are sealed; a sealed window is complete
when sealed, so a row that later appears inside one is a back-dated insert. A changed row changes its hash and
breaks the chain; a deleted row changes the counts and the chain.

Seals are anchored three ways: each seal's own audit row (itself sealed next time), every verify's audit row,
and optionally an anchor file outside GAIA's tables (``audit.anchor_path``). A dropped or shortened seals table
breaks the first two; a consistent rewrite of log and seals from GENESIS is caught only by the anchor file.
"""

from __future__ import annotations

import bisect
import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import evidence
from gaia.domain.enums import ActorType, Status
from gaia.domain.evidence import (
    APPEND_ONLY_TABLES,
    ARCHIVE_INFIX,
    GENESIS,
    MUTABLE_EVIDENCE_TABLES,
    RETAINED_TABLES,
    RETENTION_DAYS,
    SEALED_TABLES,
    canonical_time,
    content_fingerprint,
    row_hash,
    sha256,
)
from gaia.domain.review import Actor
from gaia.services import access, items
from gaia.services.access import PermissionDenied

log = logging.getLogger(__name__)

SEALS = "gaia_audit_seals"
AUDITOR = "gaia:audit-verify"
_ID_COLS = {
    "gaia_audit_log": "event_id",
    "gaia_llm_calls": "call_id",
    "gaia_run_events": "event_id",
    "gaia_role_history": "event_id",
    "gaia_access_log": "access_id",
    "gaia_export_log": "export_id",
}
# Tables whose rows had no name in a finding ("?"). Kept apart from _ID_COLS, which finding ids are made from.
_NAME_COLS = {
    "gaia_app_logs": "log_id",
    "gaia_archive_log": "archive_id",
    "gaia_masking_windows": "window_id",
}
# DESCRIBE HISTORY operations that leave append-only data as it was (D-104). Platform maintenance
# (predictive optimization) is allowed: on append-only tables it removes nothing logical.
_MAINTENANCE = {"OPTIMIZE", "VACUUM START", "VACUUM END", "UPGRADE PROTOCOL"}
_CREATES = {"CREATE TABLE", "CREATE TABLE AS SELECT", "CLONE"}  # only as version 0: the table's creation
_APPEND_ONLY = "delta.appendonly"
_RETENTION_PROPS = ("delta.logretentionduration", "delta.deletedfileretentionduration")
_UNIT_DAYS = {"second": 1 / 86400, "minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7}


@dataclass
class Finding:
    finding_id: str
    kind: str
    table: str
    subject: str
    detail: str
    acknowledged: bool = False
    acked_by: str = ""  # who acknowledged it (an admin), and when
    acked_at: str = ""


@dataclass
class VerifyResult:
    seals_checked: int
    rows_checked: int
    unsealed_rows: int
    findings: list[Finding] = field(default_factory=list)
    last_seal_hash: str = GENESIS
    notices: list[Finding] = field(default_factory=list)  # reported, never fail the check (stuck runs)
    checks: dict[str, str] = field(
        default_factory=dict
    )  # extra check -> "ok" / "skipped: why" / "error: why"

    @property
    def failures(self) -> list[Finding]:
        return [f for f in self.findings if not f.acknowledged]

    @property
    def acknowledged(self) -> list[Finding]:
        return [f for f in self.findings if f.acknowledged]

    @property
    def ok(self) -> bool:
        return not self.failures

    def summary(self) -> str:
        bad = self.failures
        if not bad:
            n = len(self.acknowledged)
            return (
                f"Audit check passed, with {n} accepted finding(s) still listed."
                if n
                else "Audit check passed."
            )
        return (
            f"Audit check failed: {len(bad)} problem(s). {bad[0].detail} See Audit → Integrity in the app for "
            "the list; an admin can accept each there."
        )


@dataclass
class CheckOutcome:
    """An extra verify check (D-116, D-117): its status, findings (fail the check) and notices (don't)."""

    name: str
    status: str
    findings: list[Finding] = field(default_factory=list)
    notices: list[Finding] = field(default_factory=list)


class AuditVerifyFailed(RuntimeError):
    def __init__(self, result: VerifyResult) -> None:
        super().__init__(result.summary())
        self.result = result


def finding_id(kind: str, table: str, subject: str, observed: str) -> str:
    return sha256(f"{kind}|{table}|{subject}|{observed}")[:16]


def _finding(kind: str, table: str, subject: str, observed: str, detail: str) -> Finding:
    return Finding(finding_id(kind, table, subject, observed), kind, table, subject, detail)


def _row_finding(kind: str, table: str, row: Row, observed: str, says: str) -> Finding:
    """A finding about one row, shown under a name a person can tell apart. The id is made from ``_subject``, as
    it always was: an acceptance holds for the id, so a better name mustn't change it (D-225)."""
    name = _row_name(table, row)
    fid = finding_id(kind, table, _subject(table, row), observed)
    return Finding(fid, kind, table, name, f"A row in {table} ({name}) {says}")


def _floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def _subject(table: str, row: Row) -> str:
    if table == "gaia_settings":
        return f"{row.get('section')}:v{row.get('version')}"
    return str(row.get(_ID_COLS.get(table, "")) or "?")


def _row_name(table: str, row: Row) -> str:
    """The row as shown to a person. Only for reading: finding ids are made from ``_subject``."""
    if table == "gaia_archive_log" and row.get("table_name"):
        at = (
            canonical_time(row.get("archived_at")) or ""
        )  # to the minute: a table can be archived twice a day
        when = f" on {at[:10]} at {at[11:16]} UTC" if at else ""
        if row["table_name"] == "*":  # a run that failed before it reached a table
            return f"the failed archive run{when}"
        return f"the archive of {row['table_name']}{when}"
    return str(row.get(_NAME_COLS.get(table, "")) or _subject(table, row))


def _seal_hash(seal: Row) -> str:
    return evidence.sha256(
        evidence.canonical(
            None,
            {
                "seq": int(seal["seq"]),
                "seal_id": seal["seal_id"],
                "from_at": canonical_time(seal.get("from_at")),
                "to_at": canonical_time(seal.get("to_at")),
                "row_count": int(seal["row_count"] or 0),
                "counts_json": seal["counts_json"],
                "chain_hash": seal["chain_hash"],
                "prev_seal_hash": seal["prev_seal_hash"],
            },
        )
    )


def load_seals(store: StateStore) -> list[Row]:
    """Every seal by seq; exact duplicates (two sealers in the same hour) count once. See ``chain_of``."""
    if not store.table_exists(SEALS):
        return []
    out: list[Row] = []
    seen: set[tuple[str, str]] = set()
    rows = sorted(store.select(SEALS), key=lambda r: (int(r["seq"] or 0), str(r.get("sealed_at") or "")))
    for r in rows:
        key = (str(r["seal_id"]), str(r["seal_hash"]))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _seal_order(s: Row) -> tuple[str, str]:
    return canonical_time(s.get("sealed_at")) or "", str(s["seal_hash"])


def chain_of(seals: list[Row]) -> tuple[list[Row], list[Row]]:
    """(the chain, seals off it). The chain follows prev_seal_hash links from GENESIS; where two seals claim the
    same predecessor (a sealing race, or a forgery) the earliest sealed wins and the other is reported."""
    by_prev: dict[str, list[Row]] = {}
    for s in seals:
        by_prev.setdefault(str(s["prev_seal_hash"]), []).append(s)
    chain: list[Row] = []
    on: set[int] = set()
    seen = {GENESIS}
    h = GENESIS
    while by_prev.get(h):
        nxt = min(by_prev[h], key=_seal_order)
        chain.append(nxt)
        on.add(id(nxt))
        h = str(nxt["seal_hash"])
        if h in seen:  # a seal linking to itself or a loop: stop
            break
        seen.add(h)
    return chain, [s for s in seals if id(s) not in on]


@dataclass
class _Entry:
    t: str  # canonical time, "" for NULL (earliest)
    table: str
    rh: str
    row: Row


def _entries(store: StateStore) -> list[_Entry]:
    out: list[_Entry] = []
    for table, col in SEALED_TABLES.items():
        if not store.table_exists(table):
            continue
        for r in store.select(table):
            out.append(_Entry(canonical_time(r.get(col)) or "", table, row_hash(table, r), r))
    out.sort(key=lambda e: (e.t, e.table, e.rh))
    return out


def _chain(prev_hash: str, entries: Iterable[_Entry]) -> tuple[str, dict[str, int]]:
    h = prev_hash
    counts = dict.fromkeys(SEALED_TABLES, 0)
    for e in entries:
        h = sha256(f"{h}|{e.table}|{e.rh}")
        counts[e.table] += 1
    return h, counts


def seal(
    store: StateStore,
    *,
    actor: str,
    lag: timedelta,
    now: datetime | None = None,
    anchor_path: str = "",
) -> Row | None:
    """Seal every row older than ``now - lag`` (to the hour) since the last seal. None if nothing is due, or if
    another sealer got there first (then this run's seal, if written, is recorded as having lost the race)."""
    now = now or items.now()
    chain, _ = chain_of(load_seals(store))
    prev = chain[-1] if chain else None
    to_at = canonical_time(_floor_hour(now - lag)) or ""
    from_at = canonical_time(prev["to_at"]) if prev else None
    if from_at is not None and to_at <= from_at:
        return None
    prev_hash = str(prev["seal_hash"]) if prev else GENESIS
    window = [e for e in _entries(store) if (from_at is None or e.t > from_at) and e.t <= to_at]
    chain_hash, counts = _chain(prev_hash, window)
    row: Row = {
        "seal_id": sha256(f"{prev_hash}|{to_at}")[:32],  # same for two sealers in the same hour
        "seq": int(prev["seq"]) + 1 if prev else 1,
        "sealed_at": items.now(),
        "sealed_by": actor,
        "from_at": from_at,
        "to_at": to_at,
        "row_count": sum(counts.values()),
        "counts_json": json.dumps(counts, sort_keys=True),
        "chain_hash": chain_hash,
        "prev_seal_hash": prev_hash,
    }
    row["seal_hash"] = _seal_hash(row)
    # Single writer: if another sealer extended the chain while this one scanned, back off and seal nothing.
    latest, _ = chain_of(load_seals(store))
    if (str(latest[-1]["seal_hash"]) if latest else GENESIS) != prev_hash:
        log.info("another sealer sealed first; nothing sealed")
        return None
    store.insert(SEALS, [row])
    after, _ = chain_of(load_seals(store))
    won = any(str(s["seal_hash"]) == row["seal_hash"] for s in after)
    anchored = bool(anchor_path) and won and _anchor(anchor_path, after, row)
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="audit_chain",
        entity_id=row["seal_id"],
        action="seal" if won else "seal_lost_race",
        after={
            **{k: row[k] for k in ("seq", "to_at", "row_count", "chain_hash", "seal_hash")},
            "anchored": anchored,
        },
    )
    return row if won else None


def _anchor_line(s: Row) -> str:
    keep = {"seq": int(s["seq"]), "seal_id": s["seal_id"], "seal_hash": s["seal_hash"]}
    return json.dumps({**keep, "to_at": canonical_time(s["to_at"])}, sort_keys=True)


def _anchor(path: str, chain: list[Row], new: Row) -> bool:
    """Append the new seal to the anchor file; a new file gets the whole chain. False (logged) on failure: the
    seal stands and verify reports the gap."""
    from pathlib import Path

    try:
        p = Path(path)
        todo = chain if not p.exists() else [new]
        with p.open("a", encoding="utf-8") as f:
            f.writelines(_anchor_line(s) + "\n" for s in todo)
        return True
    except OSError as e:
        log.warning("couldn't write the seal anchor %s: %s", path, e)
        return False


def anchor_findings(path: str, seals: list[Row], recorded: list[Row]) -> list[Finding]:
    """Every seal hash in the anchor file must still be in gaia_audit_seals."""
    from pathlib import Path

    if not path:
        return []
    p = Path(path)
    if not p.exists():
        if any(items.loads(r.get("after_json"), {}).get("anchored") for r in recorded):
            return [
                _finding("anchor_missing", SEALS, path, "missing", f"The seal anchor file {path} is gone.")
            ]
        return []
    try:
        lines = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, ValueError) as e:
        return [
            _finding(
                "anchor_unreadable",
                SEALS,
                path,
                type(e).__name__,
                f"Couldn't read the seal anchor {path}: {e}",
            )
        ]
    have = {str(s["seal_hash"]) for s in seals}
    return [
        _finding(
            "seal_missing",
            SEALS,
            str(a.get("seal_id")),
            str(a.get("seal_hash")),
            f"Seal {a.get('seq')} (to {a.get('to_at')}), kept in the anchor file, is missing from {SEALS} "
            "or was rewritten.",
        )
        for a in lines
        if str(a.get("seal_hash")) not in have
    ]


def _check_seals(chain: list[Row], others: list[Row]) -> list[Finding]:
    out: list[Finding] = []
    prev: Row | None = None
    for i, s in enumerate(chain, start=1):
        sid, sh = str(s["seal_id"]), str(s["seal_hash"])
        problems = []
        if int(s["seq"] or 0) != i:
            problems.append(f"sequence {s['seq']} where {i} was expected")
        recomputed = _seal_hash(s)
        if recomputed != sh:
            problems.append("its contents don't match its seal hash")
        want_from = canonical_time(prev["to_at"]) if prev else None
        if canonical_time(s.get("from_at")) != want_from:
            problems.append("its window doesn't start where the one before ended")
        if problems:
            out.append(
                _finding(
                    "seal_broken",
                    SEALS,
                    sid,
                    f"{recomputed}|{'; '.join(problems)}",
                    f"Seal {s['seq']} ({sid}) is broken: {'; '.join(problems)}.",
                )
            )
        prev = s
    on_chain = {str(s["seal_hash"]) for s in chain}
    for s in others:
        sid, sh = str(s["seal_id"]), str(s["seal_hash"])
        if str(s["prev_seal_hash"]) in on_chain | {GENESIS} and _seal_hash(s) == sh:
            # Two sealers raced, or someone added a competing seal: one finding, the chain carries on.
            out.append(
                _finding(
                    "seal_race",
                    SEALS,
                    sid,
                    sh,
                    f"Seal {s['seq']} ({sid}) competes with the chained seal {s['seq']}; it was ignored. Two "
                    "sealers ran at once, or a seal was added by hand.",
                )
            )
        else:
            out.append(
                _finding(
                    "seal_broken",
                    SEALS,
                    sid,
                    f"{_seal_hash(s)}|off-chain",
                    f"Seal {s['seq']} ({sid}) is broken: it doesn't link to the chain of seals.",
                )
            )
    return out


def _recorded_seals(entries: list[_Entry]) -> list[Row]:
    return [
        e.row
        for e in entries
        if e.table == "gaia_audit_log"
        and e.row.get("entity_type") == "audit_chain"
        and e.row.get("action") in ("seal", "verify_passed", "verify_failed")
    ]


def recorded_findings(recorded: list[Row], seals: list[Row]) -> list[Finding]:
    """Every seal the audit log says was written, or that a verify ended on, must still be in the seals table:
    catches a dropped, emptied or shortened gaia_audit_seals."""
    hashes = {str(s["seal_hash"]) for s in seals}
    by_id = {(str(s["seal_id"]), str(s["chain_hash"])) for s in seals}
    out: list[Finding] = []
    for r in recorded:
        a = items.loads(r.get("after_json"), {})
        if r.get("action") == "seal":
            sh = a.get("seal_hash")
            present = (
                str(sh) in hashes if sh else (str(r.get("entity_id")), str(a.get("chain_hash"))) in by_id
            )
            what = f"Seal {a.get('seq')} (to {a.get('to_at')})"
            key = str(sh or a.get("chain_hash"))
        else:
            key = str(a.get("last_seal_hash") or GENESIS)
            present = key == GENESIS or key in hashes
            what = f"The seal a check on {canonical_time(r.get('event_at'))} ended on"
        if not present:
            out.append(
                _finding(
                    "seal_missing",
                    SEALS,
                    key[:32],
                    key,
                    f"{what} is recorded in the audit log but missing from {SEALS}: seals were deleted or "
                    "rewritten.",
                )
            )
    return out


def _count_note(table: str, sealed: int, now: int) -> str:
    diff = now - sealed
    word = "more" if diff > 0 else "fewer"
    return f"{table} has {abs(diff)} {word} row{'s' if abs(diff) != 1 else ''} than when sealed ({sealed} -> {now})"


def verify(
    store: StateStore,
    *,
    lag: timedelta = timedelta(hours=6),
    now: datetime | None = None,
    admin_group: str = "",
    anchor_path: str = "",
    checks: Sequence[Callable[[], CheckOutcome]] = (),
    run_timeout: timedelta = timedelta(hours=24),
    reconcile_since: str = "",
) -> VerifyResult:
    """Recompute every seal from the rows as they are now, cross-check the seals against the audit log and the
    anchor file, and check platform history, table properties and archives; reconcile item versions with their
    audit rows; list stuck runs; then run the extra ``checks`` (platform cross-check)."""
    now = now or items.now()
    every = load_seals(store)
    seals, others = chain_of(every)
    findings = _check_seals(seals, others)
    entries = _entries(store)
    recorded = _recorded_seals(entries)
    findings += recorded_findings(recorded, every)
    findings += anchor_findings(anchor_path, every, recorded)

    changed_in: dict[str, set[str]] = {}  # seal index or "tail" -> tables with a changed row
    to_list = [canonical_time(s["to_at"]) or "" for s in seals]
    buckets: list[list[_Entry]] = [[] for _ in seals]
    tail: list[_Entry] = []
    future = canonical_time(now + lag) or ""
    for e in entries:
        i = bisect.bisect_left(to_list, e.t)
        if i < len(seals):
            buckets[i].append(e)
        else:
            tail.append(e)
        stored = e.row.get("row_hash")
        if stored and stored != e.rh:
            changed_in.setdefault(str(i), set()).add(e.table)
            findings.append(
                _row_finding("row_changed", e.table, e.row, e.rh, "was changed after it was written.")
            )
    for i, s in enumerate(seals):
        chain, counts = _chain(str(s["prev_seal_hash"]), buckets[i])
        sealed = {k: int(v) for k, v in json.loads(s["counts_json"] or "{}").items()}
        moved = [t for t in SEALED_TABLES if counts.get(t, 0) != sealed.get(t, 0)]
        if chain == s["chain_hash"] and not moved:
            continue
        tables = moved or sorted(changed_in.get(str(i), set()))
        notes = [_count_note(t, sealed.get(t, 0), counts.get(t, 0)) for t in moved] or [
            f"rows in {', '.join(tables) or 'the sealed tables'} were changed"
        ]
        window = f"{canonical_time(s.get('from_at')) or 'the start'} to {canonical_time(s['to_at'])}"
        findings.append(
            _finding(
                "seal_mismatch",
                ",".join(tables),
                str(s["seal_id"]),
                f"{chain}|{json.dumps(counts, sort_keys=True)}",
                f"Seal {s['seq']} ({window}) no longer matches: {'; '.join(notes)}.",
            )
        )
    for e in tail:
        if e.t > future:
            findings.append(
                _row_finding("future_dated", e.table, e.row, e.t, f"is dated {e.t}, in the future.")
            )

    since = canonical_time(seals[0].get("sealed_at")) if seals else None
    history = getattr(store, "table_history", None)
    if callable(history):
        for table in (*APPEND_ONLY_TABLES, *MUTABLE_EVIDENCE_TABLES):
            if not store.table_exists(table):
                continue
            try:
                rows = history(table)
            except Exception as ex:
                findings.append(
                    _finding(
                        "history_unreadable",
                        table,
                        table,
                        type(ex).__name__,
                        f"Couldn't read the platform history of {table}: {str(ex)[:200]}",
                    )
                )
                continue
            findings += history_findings(table, rows, append_only=table in APPEND_ONLY_TABLES, since=since)
    findings += property_findings(store)
    findings += archive_findings(store)
    status: dict[str, str] = {}
    logs: list[ItemLog] | None = None
    settled: list[Finding] = []
    try:
        logs = item_logs(store)
        findings += reconcile_items(store, now=now, since=reconcile_since, logs=logs)
        still_open, settled = attempts_without_outcome(store, now=now, logs=logs)
        findings += still_open
        findings += protection_findings(store)
        status["reconcile"] = "ok"
    except Exception as ex:  # a check that can't run is reported, not fatal
        log.warning("item reconciliation failed: %s", ex)
        status["reconcile"] = f"error: {str(ex)[:200]}"
    try:
        findings += confirm_run_requesters(store, now=now)
        status["requesters"] = "ok"
    except Exception as ex:
        log.warning("run requester check failed: %s", ex)
        status["requesters"] = f"error: {str(ex)[:200]}"
    try:
        findings += reconcile_roles(store)
        status["roles"] = "ok"
    except Exception as ex:
        log.warning("role reconciliation failed: %s", ex)
        status["roles"] = f"error: {str(ex)[:200]}"
    notices = stuck_runs(store, now=now, timeout=run_timeout) + settled
    try:
        notices += sensitive_setting_notices(store)
    except Exception as ex:  # a notice that can't be built never fails the check
        log.warning("settings notices failed: %s", ex)
    try:
        notices += item_changes(store, now=now, since=reconcile_since, logs=logs)
        status["item_values"] = "ok"
    except Exception as ex:
        log.warning("comparing items with the audit log failed: %s", ex)
        status["item_values"] = f"error: {str(ex)[:200]}"
    for check in checks:
        try:
            out = check()
        except Exception as ex:
            name = getattr(check, "__name__", "check")
            status[name] = f"error: {type(ex).__name__}: {str(ex)[:200]}"
            continue
        status[out.name] = out.status
        findings += out.findings
        notices += out.notices

    acks, forged = _acknowledgements(store, entries, admin_group)
    findings += forged
    for f in findings:
        a = acks.get(f.finding_id)
        if a:
            f.acknowledged, f.acked_by, f.acked_at = (
                True,
                str(a.get("actor")),
                canonical_time(a.get("event_at")) or "",
            )
    return VerifyResult(
        seals_checked=len(seals),
        rows_checked=len(entries),
        unsealed_rows=len(tail),
        findings=findings,
        last_seal_hash=str(seals[-1]["seal_hash"]) if seals else GENESIS,
        notices=notices,
        checks=status,
    )


def _ts(v: Any) -> str:
    return canonical_time(v) or ""


ItemLog = tuple[items.ItemType, list[Row], list[Row]]  # an item type, its versions and its audit rows


def item_logs(store: StateStore) -> list[ItemLog]:
    """Every installed item type with all its versions and all its audit rows, read once for both checks."""
    if not store.table_exists("gaia_audit_log"):
        return []
    return [
        (t, store.select(t.table), store.select("gaia_audit_log", {"entity_type": t.name}))
        for t in items.ITEM_TYPES.values()
        if store.table_exists(t.table)
    ]


def _attempts(rows: list[Row], outcome: str) -> set[str]:
    """The attempts that rows with this ``outcome`` (``done`` or ``failed``) name."""
    return {
        str((items.loads(r.get("after_json"), {}) or {}).get("attempt"))
        for r in rows
        if r.get("outcome") == outcome
    }


def reconcile_items(
    store: StateStore,
    *,
    now: datetime,
    grace: timedelta = timedelta(hours=1),
    since: str = "",
    logs: list[ItemLog] | None = None,
) -> list[Finding]:
    """Every item version has its creation audit row, and every creation row its item version (D-116).

    A creation row is an audit row whose after has ``is_current`` and ``version`` (what ``add_version`` writes).
    Attempts that failed (outcome ``failed`` naming them) don't count, and neither does an attempt with no
    outcome that the item shows never landed (``_settled``, D-292): the log never said that version was saved,
    and the check says what became of the attempt in its notices. Audit rows newer than ``now - grace`` (a
    change may still be landing), older than the module's install (purged and installed again) or older than
    ``since`` aren't checked for a missing item."""
    if not store.table_exists("gaia_audit_log"):
        return []
    installed = {
        str(r["module"]): _ts(r.get("installed_at"))
        for r in (store.select("gaia_install") if store.table_exists("gaia_install") else [])
    }
    cutoff = _ts(now - grace)
    since_t = _ts(since) if since else ""
    out: list[Finding] = []
    for t, versions_rows, rows in item_logs(store) if logs is None else logs:
        versions = {(str(r[t.id_col]), str(r["version"])) for r in versions_rows}
        failed = _attempts(rows, "failed")
        created: dict[tuple[str, str], Row] = {}
        for r in rows:
            if r.get("outcome") == "attempt" and str(r.get("event_id")) in failed:
                continue
            a = items.loads(r.get("after_json"), {})
            if isinstance(a, dict) and "is_current" in a and "version" in a:
                k = (str(r.get("entity_id")), str(a["version"]))
                if k not in created or _ts(r.get("event_at")) > _ts(created[k].get("event_at")):
                    created[k] = r  # the latest creation row decides
        for iid, v in sorted(versions - set(created)):
            out.append(
                _finding(
                    "item_unaudited",
                    t.table,
                    f"{t.name}:{iid}:v{v}",
                    "missing",
                    f"{t.name} {iid} version {v} has no audit row recording its creation: it was written "
                    "outside Gaia, or its audit row was lost.",
                )
            )
        floor = max(installed.get(t.module.value, ""), since_t)
        shown: dict[str, _Shown] | None = None
        for (iid, v), r in sorted(created.items()):
            if (iid, v) in versions:
                continue
            at = _ts(r.get("event_at"))
            if at > cutoff or (floor and at < floor):
                continue
            if r.get("outcome") == "attempt":
                shown = _settled(t, versions_rows, rows, cutoff) if shown is None else shown
                if (s := shown.get(str(r.get("event_id")))) is not None and s.landed is False:
                    continue
            out.append(
                _finding(
                    "audit_without_item",
                    t.table,
                    f"{t.name}:{iid}:v{v}",
                    str(r.get("event_id")),
                    f"The audit log records {r.get('action')} of {t.name} {iid} version {v} by {r.get('actor')} "
                    f"at {at}, but that version isn't in {t.table}: the change didn't land, or the row was "
                    "removed.",
                )
            )
    return out


# Columns Gaia itself rewrites on an item version without an audit row that holds the new value: a note is
# logged as the words added, a pipeline's deployed ids under another key, and a pipeline's check results in
# the row of the check. Nothing is decided by them, so they aren't compared.
_NOT_REPLAYED = frozenset({"review_note", "deployed_json", "validation_report_json", "cost_estimate_json"})
MAX_ITEM_CHANGES = 50


def _truth(v: Any) -> Any:
    if isinstance(v, bool):
        return v
    return {"1": True, "0": False, "true": True, "false": False}.get(str(v).strip().lower(), v)


def _number(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _instant(v: Any) -> datetime | None:
    try:
        t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).strip())
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _same_value(logged: Any, stored: Any) -> bool:
    """Whether a value read from an item table is the one an audit row recorded. A store hands back a flag
    as 0/1 or true/false, a number as an int, a float or text, and a time in its own spelling (a rule's
    ``effective_from`` typed as 2026-01-01 comes back from a TIMESTAMP column as 2026-01-01T00:00:00Z).
    Anything else is compared as text."""
    if logged is None or stored is None:
        return logged is None and stored is None
    if isinstance(logged, bool) or isinstance(stored, bool):
        return bool(_truth(logged) == _truth(stored))
    if str(logged) == str(stored):
        return True
    if isinstance(logged, int | float) or isinstance(stored, int | float):
        a, b = _number(logged), _number(stored)
        return a is not None and a == b
    x, y = _instant(logged), _instant(stored)
    return x is not None and x == y


def _compared(column: str, logged: Any) -> bool:
    """Times Gaia stamps and scores are left out (stores round them their own way), and so is a value the log
    holds as a list or an object, which a table holds as text."""
    return not (column in _NOT_REPLAYED or column.endswith("_at") or isinstance(logged, float | list | dict))


@dataclass
class _Played:
    values: dict[str, Any]  # what the audit rows leave in the version, by column
    last: Row  # the last audit row that changed it
    made_at: str  # when the row of its creation was written
    newest: str = ""  # when the last audit row of the item was written
    unsure: set[str] = field(default_factory=set)  # columns last written by an attempt with no outcome
    saves: list[Row] = field(default_factory=list)  # every row of its creation: more than one on a reinstall


# Besides the version it names, a row that changes a version holds only columns of the item's table, and
# these: the rule versions a formula was written out with (``business_rules.expand``).
_BESIDE_COLUMNS = frozenset({"version", "rule_versions"})


def _applies(r: Row, a: dict[str, Any], change_keys: AbstractSet[str]) -> str | None:
    """How an audit row changes an item version, by what the writers in ``items`` leave (``played`` says which):
    ``made`` for the row of its creation, ``changed`` for a row that names the version and, besides it, only
    columns of the table, ``handed`` for a ``reassign``. None for every other row, which changes no version."""
    if "is_current" in a and "version" in a:
        return "made"
    if a.get("version") is not None and set(a) <= change_keys:
        return "changed"
    if a.get("version") is None and r.get("action") == "reassign":
        return "handed"
    return None


def played(audit_rows: list[Row], columns: Collection[str]) -> dict[tuple[str, str], _Played]:
    """What the audit rows of one item type leave in each item version, by ``(item id, version)``.
    ``columns`` are the columns of the item's table.

    Three kinds of row change a version, and they are the rows the writers in ``items`` leave:

    - the row of its creation, which holds ``is_current`` and every audited column (``add_version``). It also
      takes ``is_current`` from every earlier version;
    - a row that names the version and, besides it, only columns of the table (``set_status``, ``set_fields``,
      a formula written out with its business rules);
    - a ``reassign``, which names no version and changes the one that was current when it was written.

    Every other row records something else that happened to the item: a promotion, a refusal, a note, a
    check, a suggestion that was dismissed. It changes nothing here, whatever its keys are called (a
    promotion names the pipeline's version and the code's hash, a dismissed suggestion a ``status``). Neither
    do rows of a write on the platform, outcomes (``done``, ``failed``) and failed attempts. An attempt with
    no outcome may or may not have landed (``attempts_without_outcome`` says which, or reports it), so the
    columns it wrote are ``unsure`` until a later row writes them."""
    failed, done = _attempts(audit_rows, "failed"), _attempts(audit_rows, "done")
    change_keys = _BESIDE_COLUMNS | set(columns)
    by_item: dict[str, list[tuple[str, int, Row, dict[str, Any]]]] = {}
    newest: dict[str, str] = {}
    for n, r in enumerate(audit_rows):
        iid, at = str(r.get("entity_id")), _ts(r.get("event_at"))
        newest[iid] = max(newest.get(iid, ""), at)  # any row at all: something may still be landing
        if r.get("outcome") in ("done", "failed") or str(r.get("action") or "").startswith("platform:"):
            continue
        if r.get("outcome") == "attempt" and str(r.get("event_id")) in failed:
            continue
        a = items.loads(r.get("after_json"), None)
        if isinstance(a, dict):
            by_item.setdefault(iid, []).append((at, n, r, a))
    out: dict[tuple[str, str], _Played] = {}
    for iid, events in by_item.items():
        events.sort(key=lambda e: e[:2])
        state: dict[str, _Played] = {}
        current: str | None = None
        v: str | None
        for at, _, r, a in events:
            landed = r.get("outcome") != "attempt" or str(r.get("event_id")) in done
            how = _applies(r, a, change_keys)
            if how == "made":
                for earlier in state.values():
                    earlier.values["is_current"] = False
                    earlier.unsure = (
                        (earlier.unsure - {"is_current"}) if landed else (earlier.unsure | {"is_current"})
                    )
                current = str(a["version"])
                before = state[current].saves if current in state else []
                state[current] = _Played(dict(a), r, at, saves=[*before, r])
                continue
            if how is None:
                continue
            v = str(a["version"]) if how == "changed" else current
            if v is None or v not in state:
                continue
            wrote = {k: x for k, x in a.items() if k not in _BESIDE_COLUMNS}
            state[v].values.update(wrote)
            state[v].unsure = (state[v].unsure - set(wrote)) if landed else (state[v].unsure | set(wrote))
            state[v].last = r
        for version, p in state.items():
            p.newest = newest[iid]
            out[(iid, version)] = p
    return out


# The statuses of a version that is in use: what an approval behind the log would leave.
_IN_FORCE = (Status.APPROVED.value, Status.PUBLISHED.value)


def _twice(t: Any, key: tuple[str, str], n: int, p: _Played) -> Finding:
    """One version of an item in ``n`` rows, with what the audit log knows about how it got there."""
    saves = "; ".join(
        f"{r.get('action')} by {r.get('actor')} at {_ts(r.get('event_at'))}" for r in p.saves[-3:]
    )
    if len(p.saves) > 1:
        why = (
            f"The audit log records {len(p.saves)} saves of it: {saves}. Two writers that saved a version in "
            "the same moment both got it in, before Gaia refused the second."
        )
    else:
        why = f"The audit log records one save of it ({saves}), so the other row has no record."
    return _finding(
        "item_changed",
        t.table,
        f"{t.name}:{key[0]}:v{key[1]}",
        f"rows:{n}",
        f"{t.name} {key[0]} version {key[1]} is in {t.table} {n} times, and one version is one row. {why}",
    )


def item_changes(
    store: StateStore,
    *,
    now: datetime,
    grace: timedelta = timedelta(hours=1),
    since: str = "",
    logs: list[ItemLog] | None = None,
) -> list[Finding]:
    """Every item version still holds what its audit rows say it was given (D-196).

    ``reconcile_items`` finds a version without an audit row. This finds a version whose audit rows are all
    there and whose row was changed without one: a status set to approved, or an approved formula rewritten,
    by a statement on the item table. The version's audit rows are played in the order they were written
    (``played``) and what they leave is compared with the row, column by column (``_compared``). A column no
    audit row ever wrote isn't compared: a later migration may have added and filled it. An item with an audit
    row newer than ``now - grace`` (a change may still be landing) and a version made before ``since`` aren't
    compared. Reported as notices, which never fail the check: two changes written in the same instant by two
    processes can be played in the other order.

    A version that is in its table more than once is said to be that, once (D-242): before Gaia refused the
    second of two saves at the same moment, the rows read as one that "no longer holds" what the other's
    audit row recorded.

    The list stops at ``MAX_ITEM_CHANGES``, and what matters most is on it first (D-298): a version whose row
    says approved or published where the log doesn't, then any other version that is in force, then drafts.
    Many small differences can't push an approval made behind the log off the list."""
    cutoff = _ts(now - grace)
    since_t = _ts(since) if since else ""
    found: list[tuple[int, Finding]] = []
    for t, versions, rows in item_logs(store) if logs is None else logs:
        expected = played(rows, versions[0].keys() if versions else ())
        held: dict[tuple[str, str], int] = {}
        for row in versions:
            key = (str(row[t.id_col]), str(row["version"]))
            held[key] = held.get(key, 0) + 1
        for row in versions:
            key = (str(row[t.id_col]), str(row["version"]))
            p = expected.get(key)
            if p is None:  # no row of its creation: reconcile_items reports it
                continue
            if p.newest > cutoff or (since_t and p.made_at < since_t):
                continue
            in_force = str(row.get("status")) in _IN_FORCE
            if (n := held.get(key, 1)) != 1:
                if n > 1:
                    found.append((1 if in_force else 2, _twice(t, key, n, p)))
                    held[key] = 0  # said once, whichever of its rows comes next
                continue
            differ = sorted(
                k
                for k, v in p.values.items()
                if k in row and k not in p.unsure and _compared(k, v) and not _same_value(v, row[k])
            )
            if not differ:
                continue
            found.append(
                (
                    (0 if "status" in differ else 1) if in_force else 2,
                    _finding(
                        "item_changed",
                        t.table,
                        f"{t.name}:{key[0]}:v{key[1]}",
                        ",".join(differ),
                        f"{t.name} {key[0]} version {key[1]} no longer holds what the audit log recorded for "
                        f"{', '.join(differ)}. The last recorded change is {p.last.get('action')} by "
                        f"{p.last.get('actor')} at {_ts(p.last.get('event_at'))}. The row was changed outside "
                        "Gaia, or a change didn't leave its audit row.",
                    ),
                )
            )
    if len(found) <= MAX_ITEM_CHANGES:
        return [f for _, f in found]
    found.sort(key=lambda x: x[0])  # the order they were found in stays within each kind
    left = found[MAX_ITEM_CHANGES:]
    more = f"{len(left)} more item versions differ from the audit log and aren't listed."
    if n := sum(1 for rank, _ in left if rank < 2):
        more += f" {n} of them {'is' if n == 1 else 'are'} approved or published in their table."
    return [
        *(f for _, f in found[:MAX_ITEM_CHANGES]),
        _finding("item_changed", "gaia_audit_log", "more", str(len(left)), more),
    ]


# How long an attempt the check has settled stays in its notices.
SETTLED_SHOWN = timedelta(days=7)
# Above this many items the whole item type is read instead of the items by id.
_BY_ID = 200
# Platform writes that put one value in place whole. A later recorded write of the same text leaves the object
# as the earlier one would have, whichever of the two went in last.
_WHOLE_VALUE = frozenset({"column_comment", "table_comment"})


@dataclass
class _Shown:
    """What became of an attempt that got no outcome row, as the item and the log's later rows show it."""

    landed: bool | None  # None: a platform write that was made again, so it doesn't matter
    rule: str  # the evidence it rests on: attempts of one click or run settled the same way are said together
    one: str  # said of one attempt
    many: str  # said of several


@dataclass
class _Step:
    """One audit row that changes an item version, in the order the log is played."""

    at: str
    row: Row
    after: dict[str, Any]
    how: str  # ``_applies``
    version: str | None  # None: a hand-over before the log says which version is current
    landed: bool  # False: an attempt with no outcome


def _wrote(after: dict[str, Any]) -> dict[str, Any]:
    return {k: x for k, x in after.items() if k not in _BESIDE_COLUMNS}


def _by(r: Row) -> str:
    return f"{r.get('action')} by {r.get('actor')} at {_ts(r.get('event_at'))}"


def _on_platform(r: Row) -> bool:
    return str(r.get("action") or "").startswith("platform:")  # D-128


def _settled(t: items.ItemType, versions: list[Row], rows: list[Row], cutoff: str) -> dict[str, _Shown]:
    """What became of the attempts on items of one type that got no outcome row, by the attempt's event id,
    wherever the item and the log show it (D-292). An attempt that isn't in the answer is still open.

    A process that is cut off between a change and its ``done`` row (a cancelled job, a warehouse that stops
    answering) leaves the change in place and the log without its outcome. Cut off one statement earlier, it
    leaves the attempt and no change. Which of the two it was shows afterwards:

    - a change to one version (``set_status``, ``set_fields``, a hand-over) is one statement, so it wrote all
      of its columns or none. In the columns no later recorded change has written, the version holds what
      the attempt wrote, or still what it held before. Where later changes have written all of them, the next
      recorded change of the status says what it found: a status is only changed from the one that was read;
    - a new version is in its table once and holds what was saved, and the one before it is no longer current.
      Or it isn't there and the one before it still is. Or a later save of the same version is recorded: the
      store lets one of two in (D-242), and that one says it went in.

    Anything else stays open: a version that holds neither or some of each, a status the next change found
    that no record explains, two open attempts on one version, a new version that is missing while the one
    before it is no longer current (half of the change landed), a version saved again after a reinstall, and
    a row that changes no item version. Attempts newer than ``cutoff`` may still be landing: they aren't
    looked at, and one of them on the same version keeps an older one open."""
    failed, done = _attempts(rows, "failed"), _attempts(rows, "done")
    ended = failed | done
    about = {
        str(r.get("entity_id"))
        for r in rows
        if r.get("outcome") == "attempt" and str(r.get("event_id")) not in ended and not _on_platform(r)
    }
    if not about:
        return {}
    change_keys = _BESIDE_COLUMNS | set(versions[0].keys() if versions else ())
    held: dict[tuple[str, str], list[Row]] = {}
    for row in versions:
        if str(row[t.id_col]) in about:
            held.setdefault((str(row[t.id_col]), str(row["version"])), []).append(row)
    by_item: dict[str, list[tuple[str, int, Row, dict[str, Any]]]] = {}
    for n, r in enumerate(rows):
        iid = str(r.get("entity_id"))
        if iid not in about or r.get("outcome") in ("done", "failed") or _on_platform(r):
            continue
        if str(r.get("event_id")) in failed:
            continue
        a = items.loads(r.get("after_json"), None)
        if isinstance(a, dict):
            by_item.setdefault(iid, []).append((_ts(r.get("event_at")), n, r, a))
    out: dict[str, _Shown] = {}
    for iid, events in by_item.items():
        events.sort(key=lambda e: e[:2])
        steps: list[_Step] = []
        current: str | None = None
        for at, _, r, a in events:
            how = _applies(r, a, change_keys)
            if how is None:
                continue
            if how == "made":
                current = str(a["version"])
            v = str(a["version"]) if how == "changed" else current
            steps.append(
                _Step(at, r, a, how, v, r.get("outcome") != "attempt" or str(r.get("event_id")) in done)
            )
        for i, s in enumerate(steps):
            if s.landed or s.at >= cutoff or s.version is None:
                continue
            if any(o is not s and not o.landed and o.version in (s.version, None) for o in steps):
                continue  # two open attempts on one version: what one left can't be told from the other
            shown = (_saved if s.how == "made" else _changed)(t, iid, steps, i, held)
            if shown is not None:
                out[str(s.row.get("event_id"))] = shown
    return out


def _changed(
    t: items.ItemType, iid: str, steps: list[_Step], i: int, held: dict[tuple[str, str], list[Row]]
) -> _Shown | None:
    """An open change to one version (``_settled``)."""
    s, v = steps[i], str(steps[i].version)
    there = held.get((iid, v), [])
    saves = [n for n, x in enumerate(steps) if x.how == "made" and x.version == v]
    if len(there) != 1 or len(saves) > 1 or any(n > i for n in saves):
        return None
    row = there[0]
    logged: dict[str, Any] = {}  # what the recorded changes before it left in the version
    for x in steps[:i]:
        if x.version == v and x.landed:
            logged = dict(x.after) if x.how == "made" else {**logged, **_wrote(x.after)}
    later = [x for x in steps[i + 1 :] if x.version == v and x.landed]
    rewritten = {k for x in later for k in _wrote(x.after)}
    read = items.loads(s.row.get("before_json"), None)
    read = read if isinstance(read, dict) else {}
    wrote = _wrote(s.after)
    was: dict[str, Any] = {}  # the columns it changed, with what each held before
    for k, x in wrote.items():
        if k not in read and k not in logged:
            continue
        before = read[k] if k in read else logged[k]
        if not (_compared(k, x) and _compared(k, before)):
            continue
        if k in read and k in logged and _compared(k, logged[k]) and not _same_value(logged[k], read[k]):
            return None  # it started from something the log doesn't hold
        if not _same_value(before, x):
            was[k] = before
    see = [k for k in was if k not in rewritten and k in row]
    by_row: bool | None = None
    if see:
        if all(_same_value(wrote[k], row[k]) for k in see):
            by_row = True
        elif all(_same_value(was[k], row[k]) for k in see):
            by_row = False
        else:
            return None  # neither, or some of each: one statement writes all or nothing
    by_next: bool | None = None
    nxt = next((x for x in later if "status" in x.after), None)
    if "status" in was and nxt is not None:
        found = items.loads(nxt.row.get("before_json"), None)
        if isinstance(found, dict) and "status" in found:
            if _same_value(wrote["status"], found["status"]):
                by_next = True
            elif _same_value(was["status"], found["status"]):
                by_next = False
            else:
                return None  # a status no record explains
    if by_row is None and by_next is None:
        return None
    if by_row is not None and by_next is not None and by_row != by_next:
        return None
    if by_row is True:
        return _Shown(
            True,
            "holds",
            f"It landed: version {v} holds what it wrote.",
            "They landed: each item holds what was written.",
        )
    if by_row is False:
        return _Shown(
            False,
            "holds_before",
            f"It didn't land: version {v} still holds what it held before.",
            "They didn't land: each item still holds what it held before.",
        )
    assert nxt is not None
    if by_next:
        return _Shown(
            True,
            "next_found",
            f"It landed: the next recorded change of version {v} ({_by(nxt.row)}) started from what it wrote.",
            "They landed: the next recorded change of each item started from what was written.",
        )
    return _Shown(
        False,
        "next_found_before",
        f"It didn't land: the next recorded change of version {v} ({_by(nxt.row)}) started from what was "
        "there before.",
        "They didn't land: the next recorded change of each item started from what was there before.",
    )


def _saved(
    t: items.ItemType, iid: str, steps: list[_Step], i: int, held: dict[tuple[str, str], list[Row]]
) -> _Shown | None:
    """An open save of a new version (``_settled``)."""
    s, v = steps[i], str(steps[i].version)
    there = held.get((iid, v), [])
    if any(x.how == "made" and x.version == v for x in steps[:i]) or len(there) > 1:
        return None  # made again after a reinstall, or in its table twice: which row is whose can't be told
    again = [x for x in steps[i + 1 :] if x.how == "made" and x.version == v]
    if again:
        if len(again) != 1 or not again[0].landed or len(there) != 1:
            return None
        return _Shown(
            False,
            "saved_again",
            f"It didn't land: version {v} was saved again ({_by(again[0].row)}), and that save is recorded.",
            "They didn't land: each version was saved again, and those saves are recorded.",
        )
    read = items.loads(s.row.get("before_json"), None)
    prev = str(read["version"]) if isinstance(read, dict) and read.get("version") is not None else None
    before = held.get((iid, prev), []) if prev is not None else []
    if not there:
        if prev is None:
            if any(k[0] == iid for k in held):
                return None
            return _Shown(
                False,
                "not_there",
                f"It didn't land: the item isn't in {t.table}.",
                f"They didn't land: the items aren't in {t.table}.",
            )
        if len(before) != 1 or _truth(before[0].get("is_current")) is not True:
            return None  # the version before it is no longer the current one: half of the change landed
        return _Shown(
            False,
            "not_saved",
            f"It didn't land: version {v} isn't in {t.table}, and version {prev} is still the current one.",
            f"They didn't land: the new versions aren't in {t.table}, and the ones before them are still "
            "current.",
        )
    if prev is not None and (len(before) != 1 or _truth(before[0].get("is_current")) is not False):
        return None
    expect = dict(s.after)  # what the save and the recorded changes after it leave in the version
    for x in steps[i + 1 :]:
        if x.how == "made":  # a newer version takes over, if its save landed
            if x.landed:
                expect["is_current"] = False
            else:
                expect.pop("is_current", None)
        elif x.version == v and x.landed:
            expect.update(_wrote(x.after))
    row = there[0]
    if any(k in row and _compared(k, x) and not _same_value(x, row[k]) for k, x in expect.items()):
        return None
    return _Shown(
        True,
        "saved",
        f"It landed: version {v} is in {t.table} and holds what was saved.",
        f"They landed: each version is in {t.table} and holds what was saved.",
    )


def _comment(target: Any, text_hash: Any) -> tuple[str, str, str] | None:
    """The comment a platform write puts in place, as (object, kind, hash of the text). None for any other
    write."""
    if isinstance(target, dict) and target.get("kind") in _WHOLE_VALUE and target.get("object") and text_hash:
        return str(target["object"]).lower(), str(target["kind"]), str(text_hash)
    return None


def _logs_of(store: StateStore, attempts: list[Row]) -> list[ItemLog]:
    """The versions and the audit rows of the items these attempts are about, read by id."""
    ids: dict[str, set[str]] = {}
    for r in attempts:
        if str(r.get("entity_type")) in items.ITEM_TYPES and not _on_platform(r):
            ids.setdefault(str(r["entity_type"]), set()).add(str(r.get("entity_id")))
    out: list[ItemLog] = []
    for name, some in ids.items():
        t = items.ITEM_TYPES[name]
        if not store.table_exists(t.table):
            continue
        which: Any = sorted(some) if len(some) > 1 else next(iter(some))
        one = {} if len(some) > _BY_ID else {t.id_col: which}
        log_ = {"entity_type": name} if len(some) > _BY_ID else {"entity_type": name, "entity_id": which}
        out.append((t, store.select(t.table, one or None), store.select("gaia_audit_log", log_)))
    return out


def _settled_notice(rs: list[Row], said: dict[str, _Shown]) -> Finding:
    """One notice for the attempts of one click or run that were settled the same way."""
    rs = sorted(rs, key=lambda r: (_ts(r.get("event_at")), str(r["event_id"])))
    first = rs[0]
    s = said[str(first["event_id"])]
    kind = "platform_write_settled" if _on_platform(first) else "change_settled"
    start = f"{first.get('actor')} started {first.get('action')} on"
    if len(rs) == 1:
        return _finding(
            kind,
            "gaia_audit_log",
            str(first["event_id"]),
            "attempt",
            f"{start} {first.get('entity_type')} {first.get('entity_id')} at {_ts(first.get('event_at'))}, and "
            f"no outcome was recorded. {s.one}",
        )
    ids = [str(r.get("entity_id")) for r in rs]
    names = ", ".join(ids[:3]) + (f" and {len(ids) - 3} more" if len(ids) > 3 else "")
    return _finding(
        kind,
        "gaia_audit_log",
        str(first["event_id"]),
        f"attempts:{len(rs)}",
        f"{start} {len(rs)} {first.get('entity_type')} items between {_ts(first.get('event_at'))} and "
        f"{_ts(rs[-1].get('event_at'))}, and no outcome was recorded. {s.many} They are {names}.",
    )


def attempts_without_outcome(
    store: StateStore,
    *,
    now: datetime,
    grace: timedelta = timedelta(hours=1),
    logs: list[ItemLog] | None = None,
    shown: timedelta = SETTLED_SHOWN,
) -> tuple[list[Finding], list[Finding]]:
    """On a store without transactions every change logs ``attempt`` first, then ``done`` or ``failed`` (D-116).
    An attempt older than ``grace`` with neither: the process stopped between the audit row and the change, or
    between the change and its outcome row.

    Returns the attempts that are still open, which fail the check until an admin accepts each, and notices
    for the ones that are settled (D-292). What became of a change to an item shows in the item and in the
    log's later rows (``_settled``). A comment on a column or a table is as a recorded write left it once the
    same text was written there again: the next run does that when a write was cut off. Every other write to
    the platform stays open: only the platform shows whether it landed. A settled attempt is in the notices
    of every check for ``shown`` after it was made, the attempts of one click or run that were settled the
    same way in one notice."""
    if not store.table_exists("gaia_audit_log"):
        return [], []
    rows = store.select("gaia_audit_log", {"outcome": "attempt"})
    if not rows:
        return [], []
    closed: set[str] = set()
    rewrites: dict[tuple[str, str, str], list[str]] = {}  # a comment -> the attempts of its recorded writes
    for o in ("done", "failed"):
        for r in store.select("gaia_audit_log", {"outcome": o}):
            a = items.loads(r.get("after_json"), {}) or {}
            closed.add(str(a.get("attempt")))
            if o == "done" and _on_platform(r) and (c := _comment(a.get("target"), a.get("comment_sha256"))):
                rewrites.setdefault(c, []).append(str(a.get("attempt")))
    cutoff = _ts(now - grace)
    open_ = [r for r in rows if str(r["event_id"]) not in closed and _ts(r.get("event_at")) < cutoff]
    if not open_:
        return [], []
    said: dict[str, _Shown] = {}
    kinds = {str(r.get("entity_type")) for r in open_ if not _on_platform(r)}
    try:
        for t, versions, audit_rows in _logs_of(store, open_) if logs is None else logs:
            if t.name in kinds:
                said.update(_settled(t, versions, audit_rows, cutoff))
    except Exception as ex:  # what can't be worked out stays open
        log.warning("couldn't settle open attempts from the items: %s", ex)
    by_id = {str(r["event_id"]): r for r in rows}
    for r in open_:
        if not _on_platform(r):
            continue
        a = items.loads(r.get("after_json"), {}) or {}
        intended = a.get("intended")
        c = _comment(a.get("target"), intended.get("comment_sha256") if isinstance(intended, dict) else None)
        at = _ts(r.get("event_at"))
        again = sorted(
            (_ts(by_id[x].get("event_at")), x)
            for x in (rewrites.get(c, []) if c else [])
            if x in by_id and _ts(by_id[x].get("event_at")) > at
        )
        if again:
            said[str(r["event_id"])] = _Shown(
                None,
                "written_again",
                f"The same text was written to {a['target']['object']} again afterwards "
                f"({_by(by_id[again[0][1]])}), and that write is recorded.",
                "The same text was written to each again afterwards, and those writes are recorded.",
            )
    since = _ts(now - shown)
    out: list[Finding] = []
    groups: dict[tuple[str, ...], list[Row]] = {}
    for r in open_:
        s = said.get(str(r["event_id"]))
        at = _ts(r.get("event_at"))
        if s is not None:
            if at >= since:
                # one click or one run; where the row names neither, the ones started in the same minute
                one = str(r.get("correlation_id") or r.get("run_id") or at[:16])
                key = (one, str(r.get("entity_type")), str(r.get("action")), str(r.get("actor")), s.rule)
                groups.setdefault(key, []).append(r)
            continue
        if _on_platform(r):
            target = (items.loads(r.get("after_json"), {}) or {}).get("target") or {}
            obj = target.get("object") if isinstance(target, dict) else None
            out.append(
                _finding(
                    "platform_write_unconfirmed",
                    "gaia_audit_log",
                    str(r["event_id"]),
                    "attempt",
                    f"{r.get('actor')} started {r.get('action')} on {r.get('entity_type')} {r.get('entity_id')} "
                    f"at {at}, but no outcome was recorded: check {obj or 'the object'} on the platform.",
                )
            )
            continue
        out.append(
            _finding(
                "change_unconfirmed",
                "gaia_audit_log",
                str(r["event_id"]),
                "attempt",
                f"{r.get('actor')} started {r.get('action')} on {r.get('entity_type')} {r.get('entity_id')} at "
                f"{at}, but no outcome was recorded: check whether the change landed.",
            )
        )
    return out, [_settled_notice(rs, said) for rs in groups.values()]


def unresolved_attempts(
    store: StateStore,
    *,
    now: datetime,
    grace: timedelta = timedelta(hours=1),
    logs: list[ItemLog] | None = None,
) -> list[Finding]:
    """The attempts older than ``grace`` with no outcome that are still open (``attempts_without_outcome``)."""
    return attempts_without_outcome(store, now=now, grace=grace, logs=logs)[0]


def protection_findings(store: StateStore) -> list[Finding]:
    """A full refresh whose re-protect failed and was never redone (D-131): history tables are unprotected. A
    later successful deploy of the approved code to the same pipeline and env (Deploy, promote, drift restore)
    turns protection back on and clears it."""
    if not store.table_exists("gaia_audit_log"):
        return []
    rows = sorted(
        [
            *store.select("gaia_audit_log", {"action": "platform:reprotect_pipeline"}),
            *store.select("gaia_audit_log", {"action": "platform:deploy_pipeline", "outcome": "done"}),
        ],
        key=lambda r: _ts(r.get("event_at")),
    )
    state: dict[tuple[str, str], Row] = {}
    for r in rows:
        if r.get("outcome") not in ("done", "failed"):
            continue
        env = str(((items.loads(r.get("after_json"), {}) or {}).get("target") or {}).get("env") or "")
        state[(str(r.get("entity_id")), env)] = r
    out: list[Finding] = []
    for (pid, env), r in sorted(state.items()):
        if r.get("outcome") != "failed":
            continue
        out.append(
            _finding(
                "history_protection_off",
                "gaia_audit_log",
                f"pipeline:{pid}:{env}",
                str(r.get("event_id")),
                f"A full refresh of pipeline {pid} couldn't turn history protection back on at "
                f"{_ts(r.get('event_at'))}: its history tables can be reset. Redeploy the approved code now.",
            )
        )
    return out


def _run_started(a: Row) -> str:
    """The platform run an audit row says it started (``after.run_id``), or ''."""
    after = items.loads(a.get("after_json"), {})
    return str(after.get("run_id") or "") if isinstance(after, dict) else ""


def confirm_run_requesters(
    store: StateStore, *, now: datetime, grace: timedelta = timedelta(hours=1)
) -> list[Finding]:
    """A job run's requested_by and correlation_id come from job parameters, which anyone who may run the job
    can set. Each claim must match an app or CLI audit row with that correlation id by that person and, where
    that row recorded the run it started, the same platform run (D-112).

    A run that one of Gaia's own jobs started (autopilot, a retry, the pipeline precheck) has no such row. Its
    record is the starting job's own audit row, which names the platform run it started and carries the same
    correlation id. Such a run only passes on the starting run's claim, so it is confirmed when that row names
    this very platform run, it names the starting run's requester (or nobody), and the starting run is itself
    confirmed (D-200). A rerun with copied parameters has a platform run no such row names."""
    if not store.table_exists("gaia_runs") or not store.table_exists("gaia_audit_log"):
        return []
    cutoff = _ts(now - grace)
    runs = store.select("gaia_runs", {"channel": "job"})
    by_id = {str(r["run_id"]): r for r in runs}
    logs: dict[str, list[Row]] = {}
    verdicts: dict[str, str] = {}  # run id -> why its claim isn't confirmed; "" when it is

    def claim(r: Row) -> tuple[str, str]:
        return str(r.get("requested_by") or "").strip().lower(), str(r.get("correlation_id") or "")

    def plain(r: Row) -> bool:  # scheduled or plain run: nothing claimed
        who, corr = claim(r)
        return not who and (not corr or corr == str(r["run_id"]))

    def ran_as(run_id: str) -> set[str]:
        """Who ran a run, from its own events: runs from before D-200 named that principal as the requester
        of what they started."""
        if not store.table_exists("gaia_run_events"):
            return set()
        events = store.select("gaia_run_events", {"run_id": run_id, "status": "running"})
        return {str(e.get("actor") or "").lower() for e in events}

    def why_not(r: Row, above: frozenset[str] = frozenset()) -> str:
        rid = str(r["run_id"])
        if rid in verdicts:
            return verdicts[rid]
        who, corr = claim(r)
        pid = str(r.get("platform_run_id") or "")
        if corr and corr not in logs:
            logs[corr] = store.select("gaia_audit_log", {"correlation_id": corr})
        log_rows = logs.get(corr, [])
        rows = [
            a
            for a in log_rows
            if a.get("channel") in ("app", "cli") and (not who or str(a.get("actor") or "").lower() == who)
        ]
        started = {_run_started(a) for a in rows} - {""}
        if rows and not (pid and started and pid not in started):
            verdicts[rid] = ""
            return ""
        why = f"no app or CLI action{' by them' if who else ''} " + (
            "started that platform run" if rows else "carries that correlation id"
        )
        via = ""
        for a in log_rows:
            if not pid or a.get("channel") != "job" or _run_started(a) != pid:
                continue
            sid = str(a.get("run_id") or "")
            src = by_id.get(sid)
            if src is None or sid == rid or sid in above:  # a run can't vouch for itself
                continue
            named = f"Gaia's {src.get('job')} run {sid} started it"
            theirs = (claim(src)[0], str(a.get("actor") or "").lower())
            if who and who not in theirs and who not in ran_as(sid):
                via = via or f" {named}, but for someone else."
            elif plain(src) or not why_not(src, above | {rid}):
                verdicts[rid] = ""
                return ""
            else:
                via = via or f" {named}, and that run's own request isn't confirmed."
        verdicts[rid] = why + (f".{via}" if via else ", and no Gaia job recorded starting it.")
        return verdicts[rid]

    out: list[Finding] = []
    for r in runs:
        if plain(r) or _ts(r.get("started_at")) > cutoff:
            continue
        why = why_not(r)
        if not why:
            continue
        who, corr = claim(r)
        out.append(
            _finding(
                "run_requester_unconfirmed",
                "gaia_runs",
                str(r["run_id"]),
                f"{who}|{corr}|{r.get('platform_run_id') or ''}",
                f"{r.get('job')} run {r['run_id']} says it was asked for by {who or 'nobody named'} "
                f"(correlation {corr or 'none'}), but {why} Someone may have started the job with copied "
                "parameters.",
            )
        )
    return out


def reconcile_roles(store: StateStore) -> list[Finding]:
    """Roles in force (gaia_roles, which decides access) match the open intervals in gaia_role_history (D-115).

    Per (principal, role, scope): grants, config adds and baseline rows open an interval, revokes and config
    removes close one; the difference must equal the rows held. Skipped until the history has its baseline."""
    from collections import Counter

    from gaia.services import roles

    if not store.table_exists("gaia_roles") or not store.table_exists(roles.HISTORY):
        return []
    hist = store.select(roles.HISTORY)
    if not hist:
        return []
    held = Counter(roles._row_key(r) for r in store.select("gaia_roles"))
    open_: Counter[tuple[str, str, str]] = Counter()
    for h in hist:
        k = roles._row_key(h)
        if h.get("change_kind") in roles.START:
            open_[k] += 1
        elif h.get("change_kind") in roles.END:
            open_[k] -= 1
    out: list[Finding] = []
    for k in sorted(set(held) | set(open_)):
        have, want = held.get(k, 0), max(open_.get(k, 0), 0)
        if have == want:
            continue
        who, role, scope = k
        out.append(
            _finding(
                "role_unaudited" if have > want else "history_without_role",
                "gaia_roles",
                f"{who}:{role}:{scope}",
                f"{have}/{want}",
                f"{who} holds the {role} role on {scope} with no grant in the role history: it was written to "
                "gaia_roles outside Gaia."
                if have > want
                else f"The role history says {who} holds the {role} role on {scope}, but gaia_roles doesn't: it "
                "was removed outside Gaia.",
            )
        )
    return out


def stuck_runs(store: StateStore, *, now: datetime, timeout: timedelta) -> list[Finding]:
    """Runs still ``running`` after ``timeout``: notices (the process probably died; Cancel clears them)."""
    if not store.table_exists("gaia_runs"):
        return []
    cutoff = _ts(now - timeout)
    return [
        _finding(
            "run_stuck",
            "gaia_runs",
            str(r["run_id"]),
            "running",
            f"{r.get('job')} run {r['run_id']} has been running since {_ts(r.get('started_at'))}: it probably "
            "stopped. Cancel it on the Jobs screen.",
        )
        for r in store.select("gaia_runs", {"status": "running"})
        if _ts(r.get("started_at")) and _ts(r.get("started_at")) < cutoff
    ]


def sensitive_setting_notices(store: StateStore) -> list[Finding]:
    """App changes to audit.known_principals or audit.reconcile_since since the last check (D-155): notices,
    so each one shows in Integrity and the job output."""
    from gaia.domain.config import SENSITIVE_AUDIT_KEYS

    if not store.table_exists("gaia_audit_log"):
        return []
    prev = [
        canonical_time(r.get("event_at")) or ""
        for r in store.select("gaia_audit_log", {"entity_type": "audit_chain", "entity_id": "verify"})
    ]
    since = max(prev, default="")
    out: list[Finding] = []
    for r in store.select("gaia_audit_log", {"entity_type": "settings", "entity_id": "audit"}):
        at = canonical_time(r.get("event_at")) or ""
        if at <= since:
            continue
        before = items.loads(r.get("before_json"), {}) or {}
        after = items.loads(r.get("after_json"), {}) or {}
        keys = [k for k in SENSITIVE_AUDIT_KEYS if before.get(k) != after.get(k)]
        if keys:
            out.append(
                _finding(
                    "audit_setting_changed",
                    "gaia_settings",
                    str(r.get("event_id")),
                    ",".join(keys),
                    f"{r.get('actor')} changed {', '.join(k.replace('_', ' ') for k in keys)} in the app on "
                    f"{at[:16]} (UTC): {r.get('reason') or 'no note'}.",
                )
            )
    return out


def admin_principals(store: StateStore, admin_group: str = "") -> set[str]:
    """Lower-cased users and groups that hold the admin role on every table (gaia_roles), plus
    ``audit.admin_group``. An admin of some tables only can't accept a finding about the whole log."""
    from gaia.services.roles import everywhere

    out = {admin_group.strip().lower()} if admin_group.strip() else set()
    if store.table_exists("gaia_roles"):
        out |= {
            str(r["principal"]).lower()
            for r in store.select("gaia_roles", {"role": "admin"})
            if everywhere(r.get("scope_pattern"))
        }
    return out


def _acknowledgements(
    store: StateStore, entries: list[_Entry], admin_group: str
) -> tuple[dict[str, Row], list[Finding]]:
    """(finding id -> its acknowledging audit row, findings for acknowledgements by non-admins).

    Only an acknowledgement by an admin, checked now against gaia_roles and audit.admin_group, counts. Anyone
    who can add audit rows can still write one under an admin's name, so every acknowledgement is reported with
    its author in each check, and new ones go to the webhook (D-104)."""
    admins = admin_principals(store, admin_group)
    good: dict[str, Row] = {}
    bad: list[Finding] = []
    for e in entries:
        r = e.row
        if (
            e.table != "gaia_audit_log"
            or r.get("entity_type") != "audit_finding"
            or r.get("action") != "acknowledge"
        ):
            continue
        groups = items.loads(r.get("after_json"), {}).get("groups") or []
        who = {str(r.get("actor") or "").lower(), *(str(x).lower() for x in groups)}
        if who & admins:
            good.setdefault(str(r.get("entity_id")), r)
        else:
            bad.append(
                _finding(
                    "ack_not_admin",
                    "gaia_audit_log",
                    str(r.get("event_id")),
                    str(r.get("actor")),
                    f"{r.get('actor')} acknowledged audit finding {r.get('entity_id')} but isn't an admin; "
                    "the acknowledgement is ignored.",
                )
            )
    return good, bad


def accepted_now(store: StateStore, admin_group: str = "") -> dict[str, Row]:
    """Finding id -> the audit row of its first acceptance by an admin, as the next check will count it."""
    rows = store.select(
        "gaia_audit_log", {"entity_type": "audit_finding", "action": "acknowledge"}, order_by="event_at"
    )
    return _acknowledgements(store, [_Entry("", "gaia_audit_log", "", r) for r in rows], admin_group)[0]


def _params(v: Any) -> dict[str, Any]:
    """operationParameters as a dict: it comes as a dict, a list of pairs or a JSON string."""
    if v is None or v == "":
        return {}
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            return _params(json.loads(v))
        except ValueError:
            return {}
    if isinstance(v, list | tuple):
        out: dict[str, Any] = {}
        for p in v:
            if isinstance(p, dict) and "key" in p:
                out[str(p["key"])] = p.get("value")
            elif isinstance(p, list | tuple) and len(p) == 2:
                out[str(p[0])] = p[1]
        return out
    as_dict = getattr(v, "asDict", None)
    return dict(as_dict()) if callable(as_dict) else {}


def interval_days(v: Any) -> float | None:
    """'interval 2190 days' (or weeks, hours, ...) in days; None if it can't be read."""
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+?)s?\b", str(v or "").lower().replace("interval", " "))
    if not parts or any(u not in _UNIT_DAYS for _, u in parts):
        return None
    return sum(float(n) * _UNIT_DAYS[u] for n, u in parts)


def _weakening(props: dict[str, Any]) -> list[str]:
    """Protective properties this setting turns off or shortens."""
    out = []
    for k, v in props.items():
        k = k.lower()
        if k == _APPEND_ONLY and str(v).lower() != "true":
            out.append("turns delta.appendOnly off")
        elif k in _RETENTION_PROPS and (interval_days(v) or 0) < RETENTION_DAYS:
            out.append(f"sets {k} to {v}, under {RETENTION_DAYS} days")
    return out


def _set_props(params: dict[str, Any]) -> dict[str, Any] | str:
    props = params.get("properties", params)
    if isinstance(props, str):
        try:
            props = json.loads(props)
        except ValueError:
            return props
    return props if isinstance(props, dict) else {}


def _weakens(params: dict[str, Any]) -> bool:
    props = _set_props(params)
    if isinstance(props, str):  # unreadable: fail closed if it names a protected property
        low = props.lower()
        return _APPEND_ONLY in low or any(p in low for p in _RETENTION_PROPS)
    return bool(_weakening(props))


def history_findings(
    table: str, history: list[Row], *, append_only: bool, since: str | None = None
) -> list[Finding]:
    """Delta history entries that could have changed or removed evidence. Unknown operations fail closed.

    ``since``: when the first seal was written. History must reach back past it; a table whose history starts
    later was re-created (version 0) or had its log cleaned up, either of which can hide a rewrite."""
    out: list[Finding] = []
    if since and history:
        first = min(history, key=lambda h: int(h.get("version") or 0))
        at = canonical_time(first.get("timestamp"))
        if at and at > since:
            v0 = str(first.get("version")) == "0"
            out.append(
                _finding(
                    "table_recreated" if v0 else "history_truncated",
                    table,
                    f"v{first.get('version')}",
                    at,
                    f"{table} was created again on {at}, after sealing began: it may have been dropped and "
                    "rebuilt."
                    if v0
                    else f"{table}'s history now starts at version {first.get('version')} ({at}), after sealing "
                    "began: older history entries were removed.",
                )
            )
    for h in history:
        op = str(h.get("operation") or "").strip().upper()
        version = h.get("version")
        params = _params(h.get("operationParameters"))
        if op == "WRITE":
            ok = str(params.get("mode") or "").lower() == "append"
        elif op == "SET TBLPROPERTIES":
            ok = not _weakens(params)
        elif op in _CREATES:
            ok = str(version) == "0"
        else:
            ok = op == "ADD COLUMNS" or op in _MAINTENANCE or (not append_only and op == "UPDATE")
        if ok:
            continue
        mode = f" (mode {params.get('mode')})" if op == "WRITE" else ""
        out.append(
            _finding(
                "history_operation",
                table,
                f"v{version}",
                op,
                f"{table} version {version}: {op or 'an unnamed operation'}{mode} by "
                f"{h.get('userName') or 'unknown'} at {h.get('timestamp')}. "
                f"{'This table only takes appends.' if append_only else 'Rows must never be removed.'}",
            )
        )
    return out


def property_findings(store: StateStore) -> list[Finding]:
    """Databricks: evidence tables and live archives must still be append-only and keep 6 years of history."""
    props_of = getattr(store, "table_properties", None)
    if not callable(props_of):
        return []
    out: list[Finding] = []
    for table in (*RETAINED_TABLES, *_live_archives(store)):
        if not store.table_exists(table):
            continue
        try:
            props = {str(k).lower(): v for k, v in props_of(table).items()}
        except Exception as ex:
            out.append(
                _finding(
                    "properties_unreadable",
                    table,
                    table,
                    type(ex).__name__,
                    f"Couldn't read the table properties of {table}: {str(ex)[:200]}",
                )
            )
            continue
        want = {k: f"interval {RETENTION_DAYS} days" for k in _RETENTION_PROPS}
        if table in APPEND_ONLY_TABLES or ARCHIVE_INFIX in table:
            want[_APPEND_ONLY] = "true"
        # A missing property counts as the platform default (no append-only, 30 / 7 days).
        have = {k: props.get(k, "false" if k == _APPEND_ONLY else "interval 0 days") for k in want}
        weak = _weakening(have)
        if weak:
            out.append(
                _finding(
                    "properties_weakened",
                    table,
                    table,
                    json.dumps(have, sort_keys=True),
                    f"{table}'s protection was lowered: it {'; '.join(weak)}.",
                )
            )
    return out


def _live_archives(store: StateStore) -> list[str]:
    if not store.table_exists("gaia_audit_log"):
        return []
    dropped = {
        str(r["entity_id"])
        for r in store.select("gaia_audit_log", {"entity_type": "archive", "action": "drop"})
    }
    return [
        str(a.get("archived_as"))
        for r in store.select("gaia_audit_log", {"entity_type": "module", "action": "archive"})
        for a in items.loads(r.get("after_json"), {}).get("tables", [])
        if a.get("archived_as") and str(a.get("archived_as")) not in dropped
    ]


def archive_findings(store: StateStore) -> list[Finding]:
    """Every archive a purge recorded must still exist, unchanged, unless its deletion was recorded."""
    if not store.table_exists("gaia_audit_log"):
        return []
    dropped = {
        str(r["entity_id"])
        for r in store.select("gaia_audit_log", {"entity_type": "archive", "action": "drop"})
    }
    out: list[Finding] = []
    for r in store.select("gaia_audit_log", {"entity_type": "module", "action": "archive"}):
        for a in items.loads(r.get("after_json"), {}).get("tables", []):
            name = str(a.get("archived_as") or "")
            if not name or name in dropped:
                continue
            if not store.table_exists(name):
                out.append(
                    _finding(
                        "archive_missing",
                        name,
                        name,
                        "missing",
                        f"The archive {name} of {a.get('table')} is gone, but no deletion was recorded.",
                    )
                )
                continue
            n, fp = content_fingerprint(store.select(name))
            if (n, fp) != (int(a.get("rows") or 0), str(a.get("fingerprint"))):
                out.append(
                    _finding(
                        "archive_changed",
                        name,
                        name,
                        f"{n}:{fp}",
                        f"The archive {name} changed: {a.get('rows')} rows when archived, {n} now.",
                    )
                )
    return out


class NotAdmin(PermissionDenied):
    pass


def acknowledge(
    store: StateStore,
    fid: str,
    *,
    actor: Actor,
    reason: str,
    lag: timedelta = timedelta(hours=6),
    admin_group: str = "",
    anchor_path: str = "",
    checks: Sequence[Callable[[], CheckOutcome]] = (),
    run_timeout: timedelta = timedelta(hours=24),
    reconcile_since: str = "",
) -> Finding:
    """An admin accepts a current finding (cause found and explained). It stays accepted only while unchanged,
    and every later check still lists it with who accepted it."""
    if not {p.lower() for p in actor.principals} & admin_principals(store, admin_group):
        raise access.deny(
            store,
            actor,
            action="audit_ack",
            required="admin",
            message=f"Only a Gaia admin can accept an audit finding; {actor.name} isn't one.",
            entity_type="audit_finding",
            entity_id=fid,
            exc=NotAdmin,
        )
    if not reason.strip():
        raise ValueError("Say why this finding is accepted. It goes in the audit log.")
    res = verify(
        store,
        lag=lag,
        admin_group=admin_group,
        anchor_path=anchor_path,
        checks=checks,
        run_timeout=run_timeout,
        reconcile_since=reconcile_since,
    )
    f = {x.finding_id: x for x in res.findings}.get(fid)
    if f is None:
        raise ValueError(
            f"Finding {fid} didn't show up when Gaia checked again. Run 'Check audit log now', then try again."
        )
    if f.acknowledged:  # accepted before, by this person or another: one acceptance is enough
        return f
    items.audit(
        store,
        actor=actor.name,
        actor_type=ActorType.USER,
        entity_type="audit_finding",
        entity_id=fid,
        action="acknowledge",
        after={
            "kind": f.kind,
            "table": f.table,
            "subject": f.subject,
            "detail": f.detail,
            "reason": reason,
            "groups": actor.groups,
            "last_seal_hash": res.last_seal_hash,  # the chain as it stood when accepted
        },
        reason=reason,
    )
    f.acknowledged, f.acked_by = True, actor.name
    return f


def new_acknowledgements(store: StateStore, result: VerifyResult) -> list[Finding]:
    """Accepted findings whose acknowledgement came after the previous check: the webhook hears about each."""
    prev = [
        canonical_time(r.get("event_at")) or ""
        for r in store.select("gaia_audit_log", {"entity_type": "audit_chain", "entity_id": "verify"})
    ]
    since = max(prev, default="")
    return [f for f in result.acknowledged if f.acked_at > since]


MAX_RECORDED_FINDINGS = 200


def record(store: StateStore, result: VerifyResult, *, actor: str) -> None:
    items.audit(
        store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="audit_chain",
        entity_id="verify",
        action="verify_passed" if result.ok else "verify_failed",
        after={
            "seals_checked": result.seals_checked,
            "rows_checked": result.rows_checked,
            "unsealed_rows": result.unsealed_rows,
            "last_seal_hash": result.last_seal_hash,
            "problems": len(result.failures),
            "acknowledged": [
                {"finding_id": f.finding_id, "kind": f.kind, "by": f.acked_by, "at": f.acked_at}
                for f in result.acknowledged[:MAX_RECORDED_FINDINGS]
            ],
            # The open ones first: past the limit, one that is left out couldn't be accepted.
            "findings": [asdict(f) for f in [*result.failures, *result.acknowledged][:MAX_RECORDED_FINDINGS]],
            "notices": [asdict(f) for f in result.notices[:MAX_RECORDED_FINDINGS]],
            "checks": result.checks,
        },
    )
