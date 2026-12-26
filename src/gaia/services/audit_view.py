"""The audit log as auditors read it (D-145): one query for the Audit screen, its downloads and ``gaia audit export``.

Each source is one evidence table (or the approval-exception list) with the same filters: a UTC day range,
person, action, item, channel, module and outcome. The time range is read through the store; the other filters,
sorting and paging run here. Every row goes through ``redact.strip_values``: the audit views never show data
values, for any viewer.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import evidence, redact
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.items import ITEM_TYPES

CAP = 100_000
FINISHED = "finished"  # every change once: its start is left out when the row that says how it ended is there
_CSV_LEAD = ("=", "+", "-", "@", "\t", "\r")


@dataclass
class AuditFilters:
    since: date | None = None  # UTC days, inclusive
    until: date | None = None
    actor: str = ""  # contains, any case
    action: str = ""  # exact, or a prefix ending in *; several with commas
    item_type: str = ""
    item_id: str = ""
    channel: str = ""
    module: str = ""
    outcome: str = ""

    def bounds(self) -> tuple[datetime | None, datetime | None]:
        lo = datetime.combine(self.since, time(), UTC) if self.since else None
        hi = datetime.combine(self.until + timedelta(days=1), time(), UTC) if self.until else None
        return lo, hi

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["since"] = self.since.isoformat() if self.since else None
        out["until"] = self.until.isoformat() if self.until else None
        return {k: v for k, v in out.items() if v not in (None, "")}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> AuditFilters:
        d = dict(d or {})

        def day(v: Any) -> date | None:
            if v in (None, ""):
                return None
            if isinstance(v, datetime):
                return v.astimezone(UTC).date() if v.tzinfo else v.date()
            if isinstance(v, date):
                return v
            s = str(v).strip()
            try:
                return date.fromisoformat(s[:10])
            except ValueError as e:
                raise ValueError(f"{s!r} isn't a date: use YYYY-MM-DD (UTC)") from e

        return cls(
            since=day(d.get("since")),
            until=day(d.get("until")),
            **{
                k: str(d.get(k) or "").strip()
                for k in ("actor", "action", "item_type", "item_id", "channel", "module", "outcome")
            },
        )


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    table: str
    time_col: str
    columns: tuple[str, ...]
    person: str = "actor"
    action: str = "action"
    outcome: str = "outcome"
    channel: bool = True
    sortable: tuple[str, ...] = ()


# How a row's actor was identified, in words; unlisted methods show as stored.
AUTH_LABELS = {"demo_prep": "Demo prep stand-in (unverified)"}

_CHANGE_COLS = (
    "event_at",
    "actor",
    "actor_type",
    "channel",
    "auth_method",
    "entity_type",
    "entity_id",
    "action",
    "outcome",
    "reason",
    "approval_kind",
    "sod_exception",
    "acting_for",
    "ai_call_id",
    "derived_from",
    "correlation_id",
    "request_id",
    "session_id",
    "run_id",
    "before",
    "after",
    "event_id",
    "row_hash",
)
_AI_COLS = (
    "called_at",
    "call_id",
    "actor",
    "requested_by",
    "channel",
    "module",
    "purpose",
    "prompt_template",
    "prompt_version",
    "prompt_hash",
    "response_hash",
    "model",
    "endpoint",
    "status",
    "attempt",
    "retry_of",
    "tables_json",
    "columns_json",
    "sample_values_sent",
    "masked_columns_json",
    "manifest",
    "privacy_version",
    "privacy_fingerprint",
    "run_id",
    "correlation_id",
    "input_tokens",
    "output_tokens",
    "est_cost",
    "error",
    "row_hash",
)
SOURCES: dict[str, Source] = {
    s.key: s
    for s in (
        Source(
            "changes",
            "Changes",
            "gaia_audit_log",
            "event_at",
            _CHANGE_COLS,
            sortable=("event_at", "actor", "action", "entity_type", "outcome", "channel"),
        ),
        Source(
            "access",
            "Data views",
            "gaia_access_log",
            "accessed_at",
            (
                "accessed_at",
                "actor",
                "channel",
                "auth_method",
                "purpose",
                "entity_type",
                "entity_id",
                "entity_version",
                "asset_id",
                "columns",
                "masked",
                "masking_on",
                "masking_off_id",
                "row_count",
                "detail",
                "session_id",
                "request_id",
                "row_hash",
            ),
            action="purpose",
            outcome="",
            sortable=("accessed_at", "actor", "purpose", "entity_type"),
        ),
        Source(
            "exports",
            "Exports",
            "gaia_export_log",
            "exported_at",
            (
                "exported_at",
                "actor",
                "channel",
                "auth_method",
                "what",
                "format",
                "file_name",
                "destination",
                "items_json",
                "sha256",
                "size_bytes",
                "includes_values",
                "request_id",
                "row_hash",
            ),
            action="what",
            outcome="",
            sortable=("exported_at", "actor", "what", "format"),
        ),
        Source(
            "ai_calls",
            "AI calls",
            "gaia_llm_calls",
            "called_at",
            _AI_COLS,
            action="prompt_template",
            outcome="status",
            sortable=("called_at", "actor", "purpose", "status", "model"),
        ),
        Source(
            "runs",
            "Runs",
            "gaia_runs",
            "started_at",
            (
                "started_at",
                "ended_at",
                "run_id",
                "module",
                "job",
                "status",
                "requested_by",
                "channel",
                "correlation_id",
                "platform_run_id",
                "config_hash",
                "settings_version",
                "parameters_json",
                "error",
            ),
            person="requested_by",
            action="job",
            outcome="status",
            sortable=("started_at", "job", "status", "requested_by"),
        ),
        Source(
            "denials",
            "Refusals",
            "gaia_audit_log",
            "event_at",
            (
                "event_at",
                "actor",
                "channel",
                "auth_method",
                "action",
                "entity_type",
                "entity_id",
                "required",
                "message",
                "request_id",
                "event_id",
                "row_hash",
            ),
            outcome="",
            sortable=("event_at", "actor", "action"),
        ),
        Source(
            "exceptions",
            "Approval exceptions",
            "gaia_audit_log",
            "event_at",
            (),
            outcome="",
            sortable=("event_at", "actor", "action", "sod_exception"),
        ),
        Source(
            "app_logs",
            "App logs",
            "gaia_app_logs",
            "logged_at",
            (
                "logged_at",
                "level",
                "logger",
                "message",
                "process",
                "actor",
                "channel",
                "session_id",
                "request_id",
                "run_id",
                "correlation_id",
                "row_hash",
            ),
            action="logger",
            outcome="level",
            sortable=("logged_at", "level", "logger", "actor"),
        ),
    )
}
LABELS = {s.label: s.key for s in SOURCES.values()}


@dataclass
class Page:
    rows: list[dict[str, Any]]
    total: int
    page: int
    pages: int
    columns: list[str] = field(default_factory=list)
    first_at: str | None = None
    last_at: str | None = None


def _iso(v: Any) -> str | None:
    t = evidence.canonical_time(v)
    if not t:
        return None
    return t[:-8] + "Z" if t.endswith(".000000Z") else t  # whole seconds without the zero fraction


def _has(store: StateStore, table: str) -> bool:
    try:
        return bool(store.table_exists(table))
    except Exception:
        return False


def _module_of(row: Row) -> str | None:
    if row.get("module"):
        return str(row["module"])
    et = str(row.get("entity_type") or "")
    if et == "module":
        return str(row.get("entity_id") or "") or None
    t = ITEM_TYPES.get(et)
    return str(getattr(t.module, "value", t.module)) if t else None


Names = Callable[[list[Row]], dict[tuple[str, str], str]]  # (item type, id) -> what the page calls the item


def _of_item(rows: list[Row], f: AuditFilters, names: Names | None) -> list[Row]:
    """The rows about the item someone asked for (D-227). A link names one item by its kind and id. Typed text
    finds every item whose id or whose name on the page holds it, so nothing that is listed can't be found."""
    if f.item_type:
        rows = [r for r in rows if str(r.get("entity_type") or "") == f.item_type]
        if exact := [r for r in rows if str(r.get("entity_id") or "") == f.item_id]:
            return exact
    part = f.item_id.lower()
    left = [r for r in rows if part not in str(r.get("entity_id") or "").lower()]
    named = names(left) if names is not None and left else {}
    hit = {k for k, v in named.items() if part in v.lower()}
    return [
        r
        for r in rows
        if part in str(r.get("entity_id") or "").lower()
        or (str(r.get("entity_type")), str(r.get("entity_id"))) in hit
    ]


def _item_links(store: StateStore, f: AuditFilters, names: Names | None) -> tuple[set[str], set[str]]:
    """(AI call ids, run ids) on the filtered item's audit rows and its provenance chain."""
    rows = _of_item(store.select("gaia_audit_log"), f, names) if _has(store, "gaia_audit_log") else []
    calls = {str(r["ai_call_id"]) for r in rows if r.get("ai_call_id")}
    runs = {str(r["run_id"]) for r in rows if r.get("run_id")}
    if f.item_type in ITEM_TYPES:
        from gaia.services import provenance

        try:
            for r in provenance.chain(store, f.item_type, f.item_id):
                if r.get("ai_call_id"):
                    calls.add(str(r["ai_call_id"]))
        except Exception:
            pass
    return calls, runs


def _action_ok(value: Any, want: str) -> bool:
    """``want``: an action, the start of one followed by ``*``, or several of these separated by commas."""
    v = str(value or "").lower()
    each = [w.strip().lower() for w in want.split(",") if w.strip()]
    return any(v.startswith(w[:-1]) if w.endswith("*") else v == w for w in each)


def _raw(store: StateStore, src: Source, f: AuditFilters, names: Names | None = None) -> list[Row]:
    if src.key == "exceptions":
        from gaia.services import separation

        lo, hi = f.bounds()
        return separation.exceptions(store, since=lo, until=hi, limit=CAP)
    if not _has(store, src.table):
        return []
    where: dict[str, Any] = {}
    if f.channel and src.channel:
        where["channel"] = f.channel
    lo, hi = f.bounds()
    try:
        rows = evidence.select_window(
            store, src.table, where or None, column=src.time_col, since=lo, until=hi
        )
    except KeyError:  # a column the table lacks before a migration: filter here instead
        rows = evidence.select_window(store, src.table, None, column=src.time_col, since=lo, until=hi)
        rows = [r for r in rows if all(str(r.get(k)) == str(v) for k, v in where.items())]
    if f.item_id and src.key in ("changes", "denials", "access"):
        rows = _of_item(rows, f, names)
    return rows


def _filter(
    store: StateStore, src: Source, f: AuditFilters, rows: list[Row], names: Names | None = None
) -> list[Row]:
    if src.key == "changes":
        rows = [r for r in rows if not str(r.get("action") or "").startswith("denied:")]
    elif src.key == "denials":
        rows = [r for r in rows if str(r.get("action") or "").startswith("denied:")]
    if f.actor:
        want = f.actor.lower()
        rows = [r for r in rows if want in str(r.get(src.person) or r.get("actor") or "").lower()]
    if f.action:
        rows = [r for r in rows if _action_ok(r.get(src.action), f.action)]
    if f.channel and (src.key == "exceptions" or not src.channel):
        rows = [r for r in rows if str(r.get("channel") or "") == f.channel]
    if f.item_id:
        if src.key == "exports":
            rows = [r for r in rows if f.item_id in str(r.get("items_json") or "")]
        elif src.key in ("ai_calls", "runs"):
            calls, runs = _item_links(store, f, names)
            ids = calls if src.key == "ai_calls" else runs
            col = "call_id" if src.key == "ai_calls" else "run_id"
            rows = [r for r in rows if str(r.get(col)) in ids]
        elif src.key == "app_logs":
            _, runs = _item_links(store, f, names)
            rows = [r for r in rows if str(r.get("run_id")) in runs]
        elif src.key == "exceptions":
            rows = _of_item(rows, f, names)
    elif f.item_type and src.key in ("changes", "denials", "access", "exceptions"):
        rows = [r for r in rows if str(r.get("entity_type") or "") == f.item_type]
    if f.module:
        rows = [r for r in rows if _module_of(r) == f.module]
    if f.outcome:
        col = src.outcome or "outcome"
        if f.outcome == FINISHED:
            rows = _once(rows, col)
        else:
            rows = [r for r in rows if str(r.get(col) or "").lower() == f.outcome.lower()]
    return rows


def _once(rows: list[Row], col: str) -> list[Row]:
    """Each change once, with how it ended. On Delta its first row says what changed and a second one, naming the
    first, says how that went. Both stay in the log and in every download."""
    ends: dict[str, Row] = {}
    for r in rows:
        if r.get(col) in ("done", "failed"):
            first = str((items.loads(r.get("after_json"), {}) or {}).get("attempt") or "")
            if first:
                ends[first] = r
    starts = {str(r.get("event_id")) for r in rows if r.get(col) == "attempt"}
    ended = {str(r.get("event_id")) for first, r in ends.items() if first in starts}
    out = []
    for r in rows:
        if str(r.get("event_id")) in ended:
            continue
        end = ends.get(str(r.get("event_id"))) if r.get(col) == "attempt" else None
        why = {"error": end["error"]} if end and end.get("error") else {}
        out.append({**r, col: end[col], **why} if end else r)
    return out


def _shape(src: Source, r: Row) -> dict[str, Any]:
    """The row as shown and exported: chosen columns, times in UTC, values withheld."""
    if src.key == "exceptions":
        out = {k: v for k, v in r.items()}
    elif src.key == "changes":
        out = {c: r.get(c) for c in _CHANGE_COLS if c not in ("before", "after")}
        out["before"] = redact.strip_values(r.get("before_json"), key="before_json")
        out["after"] = redact.strip_values(r.get("after_json"), key="after_json")
    elif src.key == "denials":
        after = items.loads(r.get("after_json"), {}) or {}
        after = after if isinstance(after, dict) else {}
        out = {c: r.get(c) for c in src.columns if c not in ("required", "message")}
        out["required"] = after.get("required")
        out["message"] = scrub_error(str(after.get("message") or ""))
    elif src.key == "access":
        out = {c: r.get(c) for c in src.columns if c not in ("columns", "detail")}
        out["columns"] = items.loads(r.get("columns_json"), []) or []
        out["detail"] = redact.strip_values(r.get("detail_json"), key="detail_json")
    elif src.key == "ai_calls":
        out = {c: r.get(c) for c in src.columns if c != "manifest"}
        out["manifest"] = redact.strip_values(r.get("manifest_json"), key="manifest_json")
        out["error"] = scrub_error(str(r.get("error") or "")) or None
    elif src.key == "runs":
        out = {c: r.get(c) for c in src.columns}
        out["error"] = scrub_error(str(r.get("error") or ""))[-2000:] or None
    elif src.key == "app_logs":
        out = {c: r.get(c) for c in src.columns}
        out["message"] = scrub_error(str(r.get("message") or ""))
    else:
        out = {c: r.get(c) for c in src.columns}
    out = redact.strip_values(out)
    for k, v in list(out.items()):
        if k.endswith("_at") and v not in (None, ""):
            out[k] = _iso(v)
        elif isinstance(v, bool):
            out[k] = v
        elif isinstance(v, float) and not math.isfinite(v):
            out[k] = None
    return out


def _sort_key(v: Any) -> tuple[int, Any]:
    if v is None or v == "":
        return (0, "")
    if isinstance(v, int | float) and not isinstance(v, bool):
        return (1, float(v))
    return (2, str(v).lower())


def _rows(
    store: StateStore,
    source: str,
    f: AuditFilters,
    sort: str | None,
    desc: bool,
    names: Names | None = None,
) -> list[dict[str, Any]]:
    if source not in SOURCES:
        raise ValueError(f"unknown audit source {source}: one of {', '.join(SOURCES)}")
    src = SOURCES[source]
    rows = _filter(store, src, f, _raw(store, src, f, names), names)
    shaped = [_shape(src, r) for r in rows]
    col = sort or src.time_col
    shaped.sort(key=lambda r: _sort_key(r.get(col)), reverse=desc)
    return shaped


def query(
    store: StateStore,
    source: str,
    f: AuditFilters,
    *,
    page: int = 1,
    page_size: int = 50,
    sort: str | None = None,
    desc: bool = True,
    names: Names | None = None,
) -> Page:
    rows = _rows(store, source, f, sort, desc, names)
    size = max(1, min(int(page_size or 50), 500))
    pages = max(1, math.ceil(len(rows) / size))
    page = max(1, min(int(page or 1), pages))
    chunk = rows[(page - 1) * size : page * size]
    tcol = SOURCES[source].time_col
    times = sorted(t for r in rows if (t := r.get(tcol)))
    cols = list(chunk[0]) if chunk else list(SOURCES[source].columns)
    return Page(
        chunk, len(rows), page, pages, cols, times[0] if times else None, times[-1] if times else None
    )


def rows_all(
    store: StateStore, source: str, f: AuditFilters, cap: int = CAP, names: Names | None = None
) -> list[dict[str, Any]]:
    return _rows(store, source, f, None, False, names)[:cap]


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, dict | list):
        s = json.dumps(v, sort_keys=True, default=str, ensure_ascii=False)
    elif isinstance(v, bool):
        s = "true" if v else "false"
    else:
        s = str(v)
    return "'" + s if s.startswith(_CSV_LEAD) else s


def to_csv(rows: list[dict[str, Any]], cols: list[str] | None = None) -> bytes:
    """Nested values as JSON text; a cell starting with = + - @ gets a leading ' (spreadsheet formulas)."""
    cols = cols or (list(rows[0]) if rows else [])
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    for r in rows:
        w.writerow([_cell(r.get(c)) for c in cols])
    return buf.getvalue().encode("utf-8")


def to_json(rows: Any) -> bytes:
    return json.dumps(rows, sort_keys=True, default=str, ensure_ascii=False, indent=1).encode("utf-8")


def to_jsonl(rows: list[dict[str, Any]]) -> bytes:
    return "".join(
        json.dumps(r, sort_keys=True, default=str, ensure_ascii=False) + "\n" for r in rows
    ).encode()


SERIALIZERS: dict[str, Callable[[list[dict[str, Any]]], bytes]] = {
    "csv": to_csv,
    "json": to_json,
    "jsonl": to_jsonl,
}


_FINDING_ID = re.compile(r"[0-9a-f]{16}")  # audit_chain.finding_id


def _finding_text(key: str, value: Any) -> str:
    """A recorded finding's field as shown: scrubbed, except Gaia's own finding id. That's a hash, and one with
    ten digits in a row reads as a phone number; masked, the finding could never be accepted."""
    text = str(value or "")
    if key == "finding_id" and _FINDING_ID.fullmatch(text):
        return text
    return scrub_error(text)


def integrity(store: StateStore, g: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Verify and seal status, open and accepted findings, unconfirmed changes, archive and masking state."""
    from gaia.services import audit_chain, masking_window

    now = now or items.now()
    out: dict[str, Any] = {}
    last = (
        store.select(
            "gaia_audit_log",
            {"entity_type": "audit_chain", "entity_id": "verify"},
            order_by="event_at DESC",
            limit=1,
        )
        if _has(store, "gaia_audit_log")
        else []
    )
    if last:
        r = last[0]
        a = items.loads(r.get("after_json"), {}) or {}
        findings = a.get("findings") or []
        # Accepted after that check: no longer open, though the check's own record can't say so (D-225). And open
        # again if the acceptance no longer counts, because the next check will say the same.
        since = 0
        if findings:
            group = g.cfg.audit.admin_group if g is not None else ""
            acks = audit_chain.accepted_now(store, group)
            for i, x in enumerate(findings):
                ack = acks.get(str(x.get("finding_id")))
                if not ack:
                    findings[i] = {**x, "acknowledged": False}
                elif not x.get("acknowledged"):
                    since += 1
                    by = {"acked_by": str(ack.get("actor") or ""), "acked_at": _iso(ack.get("event_at"))}
                    findings[i] = {**x, "acknowledged": True, **by}
        out["last_verify"] = {
            "at": _iso(r.get("event_at")),
            "passed": r.get("action") == "verify_passed",
            "problems": a.get("problems", 0),
            "accepted_since": since,
            "last_seal_hash": a.get("last_seal_hash"),
            "rows_checked": a.get("rows_checked"),
            "unsealed_rows": a.get("unsealed_rows"),
            "checks": a.get("checks") or {},
        }
        keep = ("finding_id", "kind", "table", "subject", "detail", "acked_by", "acked_at")
        out["open_findings"] = [
            {k: _finding_text(k, x.get(k)) for k in keep} for x in findings if not x.get("acknowledged")
        ]
        out["accepted"] = [
            {k: _finding_text(k, x.get(k)) for k in keep} for x in findings if x.get("acknowledged")
        ]
        out["notices"] = [
            {k: _finding_text(k, x.get(k)) for k in ("finding_id", "kind", "subject", "detail")}
            for x in a.get("notices") or []
        ]
    else:
        out["last_verify"] = None
        out["open_findings"] = out["accepted"] = out["notices"] = []
    seals = audit_chain.load_seals(store)
    chain, _ = audit_chain.chain_of(seals)
    tip = chain[-1] if chain else None
    out["seals"] = {
        "count": len(chain),
        # the first one often covers nothing: no entry was old enough yet
        "empty": sum(1 for s in chain if not int(s.get("row_count") or 0)),
        "seq": int(tip["seq"]) if tip else None,
        "to_at": _iso(tip.get("to_at")) if tip else None,
        "seal_hash": tip.get("seal_hash") if tip else None,
        "sealed_at": _iso(tip.get("sealed_at")) if tip else None,
    }
    try:
        out["unconfirmed"] = [
            {
                "finding_id": x.finding_id,
                "kind": x.kind,
                "subject": x.subject,
                "detail": scrub_error(x.detail),
            }
            for x in audit_chain.unresolved_attempts(store, now=now)
        ]
    except Exception:
        out["unconfirmed"] = []
    from gaia.services import archive

    out["archive"] = archive.status(store)
    st = masking_window.current(g if g is not None else _Holder(store), now)
    out["masking"] = {
        **st.as_dict(),
        "windows": [
            {
                k: (_iso(w.get(k)) if k.endswith("_at") else w.get(k))
                for k in (
                    "recorded_at",
                    "state",
                    "masking_off_id",
                    "actor",
                    "reason",
                    "starts_at",
                    "expires_at",
                    "ended_reason",
                )
            }
            for w in masking_window.windows(store, limit=20)
        ],
    }
    if g is not None:
        from gaia.services.retention import legal_hold_on

        try:
            out["legal_hold"] = bool(legal_hold_on(g))
        except Exception:
            out["legal_hold"] = None
    return out


@dataclass
class _Holder:
    store: StateStore


# -- the whole export (CLI `gaia audit export` and the app's zip, D-146, D-155) ---------------------------

EXPORT_FORMAT = "gaia-audit-export/1"


def export_files(g: Any, f: AuditFilters, fmt: str, sources: list[str] | None = None) -> list[dict[str, Any]]:
    """Each source (and integrity) as one file: {file, source, table, format, rows, data}. Values withheld."""
    out: list[dict[str, Any]] = []
    for src in sources or [*SOURCES, "integrity"]:
        sfmt = "json" if src == "integrity" else fmt
        if src == "integrity":
            data, n, table = to_json(integrity(g.store, g)), 1, "(several)"
        else:
            rows = rows_all(g.store, src, f)
            data, n, table = SERIALIZERS[sfmt](rows), len(rows), SOURCES[src].table
        out.append(
            {
                "file": f"gaia_audit_{src}.{sfmt}",
                "source": src,
                "table": table,
                "format": sfmt,
                "rows": n,
                "data": data,
            }
        )
    return out


def export_manifest(
    g: Any, files: list[dict[str, Any]], f: AuditFilters, *, actor: str, channel: str, ctx: Any
) -> dict[str, Any]:
    """The manifest of an export: each file's sha256 and size, who made it and with which filters."""
    principal = ""
    try:
        principal = str(g.runtime.current_principal())
    except Exception:
        principal = ""
    return {
        "format": EXPORT_FORMAT,
        "generated_at": evidence.canonical_time(datetime.now(UTC)),
        "generated_by": {
            "actor": actor,
            "auth_method": ctx.auth_method,
            "channel": channel,
            "principal": principal,
        },
        "request_id": ctx.request_id,
        "correlation_id": ctx.correlation_id,
        "store": f"{g.cfg.state.catalog}.{g.cfg.state.schema_}",
        "filters": f.to_dict(),
        "values_included": False,
        "files": [
            {
                **{k: x[k] for k in ("file", "source", "table", "format", "rows")},
                "sha256": evidence.sha256(x["data"]),
                "size_bytes": len(x["data"]),
            }
            for x in files
        ],
    }


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return json.dumps(manifest, sort_keys=True, indent=2, default=str).encode("utf-8")
