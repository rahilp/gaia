"""Per-item evidence pack (D-147): everything GAIA recorded about one review item, as a zip.

Every version, every audit event (before and after), the AI calls behind it (manifest and fingerprints, never
prompt or response text), publish fingerprints and platform-write attempt/outcome pairs, drift events, the
access and export rows for it, and a row-hash check of every evidence row included. ``manifest.json`` lists the
sha256 of every other file. No data values: rows go through ``redact.strip_values``; drift values and intended
comments appear as their sha256 and length. A section that can't be read is listed under ``omitted``.
The zip is deterministic for the same rows (sorted entries, fixed file times).
"""

from __future__ import annotations

import io
import json
import zipfile
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain import audit_context, evidence, redact
from gaia.domain.scrub import redact_code_literals, scrub_error
from gaia.services import items
from gaia.services.items import ITEM_TYPES

FORMAT = "gaia-evidence-pack/1"
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
_HASHED_TEXT = frozenset(
    {"intended", "comment", "platform_value", "gaia_value", "new_comment", "old_comment"}
)
README = """GAIA evidence pack
==================
Everything GAIA recorded about one review item. No data values, prompt text or AI response text are included:
sample values are withheld, quoted literals in code are replaced with '<value>', and drift values and intended
comments appear as their sha256 and length.

manifest.json                 the item, who built this pack and when, and the sha256 of every other file
item/versions.jsonl           every version of the item
events/audit_log.jsonl        every audit event for it (with before/after), refusals and platform writes
events/platform_writes.jsonl  each platform write attempt paired with its outcome
ai/calls.jsonl                the AI calls behind it: manifest, prompt and response fingerprints
ai/provenance.json            which AI call drafted each version
publish/fingerprints.json     what was published, its hash and any publish error
drift/events.jsonl            changes made on the platform outside GAIA
access/access_log.jsonl       who was shown its values
access/export_log.jsonl       files that included it
verify/row_hashes.json        each evidence row's stored and recomputed row_hash, and the seal covering it
verify/status.json            the latest audit check, findings about this item, unconfirmed changes

Check a file: sha256sum <file>, and compare with manifest.json (and manifest.json with the export log).
"""


@dataclass
class PackResult:
    data: bytes
    manifest: dict[str, Any]
    file_name: str
    sha256: str
    manifest_sha256: str = ""  # of manifest.json exactly as written in the zip


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "_-." else "_" for ch in s)[:80] or "item"


def _iso(v: Any) -> Any:
    return evidence.canonical_time(v) if v not in (None, "") else v


def _fp(v: Any) -> Any:
    if isinstance(v, str):
        return {"sha256": evidence.sha256(v), "length": len(v)}
    if isinstance(v, dict):
        return {k: _fp(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_fp(x) for x in v]
    return v


def _hash_texts(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: (_fp(v) if str(k).lower() in _HASHED_TEXT else _hash_texts(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_hash_texts(x) for x in obj]
    return obj


def _clean(row: Row) -> dict[str, Any]:
    """A row as it goes in the pack: storage form, values withheld, comments and drift values fingerprinted."""
    form = evidence.storage_form(row)
    out: dict[str, Any] = {}
    for k, v in form.items():
        if k in redact.JSON_KEYS and isinstance(v, str):
            out[k.removesuffix("_json")] = _hash_texts(redact.strip_values(v, key=k))
        elif k.lower() in _HASHED_TEXT:
            out[k] = _fp(v)
        else:
            out[k] = v
    return redact.strip_values(out)


def _jsonl(rows: list[dict[str, Any]]) -> bytes:
    return "".join(
        json.dumps(r, sort_keys=True, default=str, ensure_ascii=False) + "\n" for r in rows
    ).encode()


def _json(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, default=str, ensure_ascii=False, indent=2) + "\n").encode()


class _Pack:
    def __init__(self, store: StateStore) -> None:
        self.store = store
        self.files: dict[str, bytes] = {}
        self.rows: dict[str, int] = {}
        self.omitted: list[dict[str, str]] = []
        self.evidence: list[tuple[str, Row]] = []  # (table, raw row) for the row-hash check

    def read(self, section: str, fn: Any) -> Any:
        try:
            return fn()
        except Exception as e:
            self.omitted.append({"section": section, "reason": scrub_error(e, 300) or type(e).__name__})
            return None

    def add(self, path: str, data: bytes, rows: int | None = None) -> None:
        self.files[path] = data
        if rows is not None:
            self.rows[path] = rows


def _has(store: StateStore, t: str) -> bool:
    try:
        return bool(store.table_exists(t))
    except Exception:
        return False


def _versions(store: StateStore, item_type: str, item_id: str) -> list[Row]:
    t = ITEM_TYPES[item_type]
    rows = store.select(t.table, {t.id_col: item_id})
    rows.sort(key=lambda r: int(r.get("version") or 0))
    return rows


def _version_line(item_type: str, r: Row) -> dict[str, Any]:
    out = _clean(r)
    for k, v in list(out.items()):
        if isinstance(v, str) and k.lower() in ("code", "transform_expr", "expression_sql", "condition_sql"):
            out[k] = redact_code_literals(v)
    return out


def _audit_rows(store: StateStore, item_type: str, item_id: str) -> list[Row]:
    if not _has(store, "gaia_audit_log"):
        return []
    rows = store.select("gaia_audit_log", {"entity_type": item_type, "entity_id": item_id})
    ids = {str(r["event_id"]) for r in rows}
    for o in ("done", "failed"):  # outcome rows naming one of these attempts (another entity id is possible)
        for r in store.select("gaia_audit_log", {"outcome": o}):
            a = items.loads(r.get("after_json"), {}) or {}
            if isinstance(a, dict) and str(a.get("attempt")) in ids and str(r["event_id"]) not in ids:
                rows.append(r)
                ids.add(str(r["event_id"]))
    rows.sort(key=lambda r: (evidence.canonical_time(r.get("event_at")) or "", str(r["event_id"])))
    return rows


def _platform_pairs(rows: list[Row]) -> list[dict[str, Any]]:
    attempts = [
        r
        for r in rows
        if str(r.get("action") or "").startswith("platform:") and r.get("outcome") == "attempt"
    ]
    outcomes: dict[str, Row] = {}
    for r in rows:
        if r.get("outcome") in ("done", "failed"):
            a = items.loads(r.get("after_json"), {}) or {}
            if isinstance(a, dict) and a.get("attempt"):
                outcomes[str(a["attempt"])] = r
    out = []
    for at in attempts:
        a = items.loads(at.get("after_json"), {}) or {}
        o = outcomes.get(str(at["event_id"]))
        oa = (items.loads(o.get("after_json"), {}) or {}) if o else {}
        target = a.get("target") or {}
        out.append(
            {
                "attempt_id": at["event_id"],
                "attempt_at": _iso(at.get("event_at")),
                "op": str(at.get("action") or "").removeprefix("platform:"),
                "actor": at.get("actor"),
                "target": target.get("object") if isinstance(target, dict) else target,
                "intended": _hash_texts({"intended": a.get("intended")})["intended"],
                "outcome": o.get("outcome") if o else "unconfirmed",
                "outcome_id": o.get("event_id") if o else None,
                "outcome_at": _iso(o.get("event_at")) if o else None,
                "error": scrub_error(str(oa.get("error") or ""))[:500] or None,
                "reported": _hash_texts(
                    redact.strip_values(
                        {k: v for k, v in oa.items() if k not in ("attempt", "target", "error")}
                    )
                ),
            }
        )
    return out


def _calls(store: StateStore, item_type: str, item_id: str, audit_rows: list[Row]) -> list[Row]:
    from gaia.services import provenance

    if not _has(store, "gaia_llm_calls"):
        return []
    ids = {str(r["ai_call_id"]) for r in audit_rows if r.get("ai_call_id")}
    for r in provenance.chain(store, item_type, item_id):
        if r.get("ai_call_id"):
            ids.add(str(r["ai_call_id"]))
    out: dict[str, Row] = {}
    todo = list(ids)
    while todo:
        cid = todo.pop()
        if cid in out:
            continue
        rows = store.select("gaia_llm_calls", {"call_id": cid})
        if not rows:
            continue
        out[cid] = rows[0]
        if rows[0].get("retry_of"):
            todo.append(str(rows[0]["retry_of"]))
    return sorted(out.values(), key=lambda r: evidence.canonical_time(r.get("called_at")) or "")


def _call_line(r: Row) -> dict[str, Any]:
    from gaia.services.audit_view import SOURCES, _shape

    return _shape(SOURCES["ai_calls"], r)


def _seal_of(seals: list[Row], t: str) -> str:
    """The seal whose window holds time ``t`` (canonical), or "unsealed"."""
    ends = [evidence.canonical_time(s["to_at"]) or "" for s in seals]
    i = bisect_left(ends, t)
    return str(seals[i]["seal_id"]) if i < len(seals) else "unsealed"


def build(g: Any, item_type: str, item_id: str, *, actor: str, now: datetime | None = None) -> PackResult:
    """Build the pack. Raises KeyError for an unknown item type or an item GAIA doesn't have."""
    from gaia.services import audit_chain, provenance

    if item_type not in ITEM_TYPES:
        raise KeyError(f"unknown item type {item_type}")
    store: StateStore = g.store
    now = now or items.now()
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    p = _Pack(store)
    versions = p.read("item/versions.jsonl", lambda: _versions(store, item_type, item_id)) or []
    if not versions and not p.omitted:
        raise KeyError(f"no {item_type} {item_id}")
    cur: dict[str, Any] = next(
        (v for v in reversed(versions) if v.get("is_current")), versions[-1] if versions else {}
    )
    p.add("item/versions.jsonl", _jsonl([_version_line(item_type, v) for v in versions]), len(versions))

    audit_rows = p.read("events/audit_log.jsonl", lambda: _audit_rows(store, item_type, item_id)) or []
    lines = []
    for r in audit_rows:
        lines.append({**_clean(r), "row_hash": r.get("row_hash")})
        p.evidence.append(("gaia_audit_log", r))
    p.add("events/audit_log.jsonl", _jsonl(lines), len(lines))
    pairs = _platform_pairs(audit_rows)
    p.add("events/platform_writes.jsonl", _jsonl(pairs), len(pairs))

    calls = p.read("ai/calls.jsonl", lambda: _calls(store, item_type, item_id, audit_rows)) or []
    p.add("ai/calls.jsonl", _jsonl([_call_line(c) for c in calls]), len(calls))
    p.evidence.extend(("gaia_llm_calls", c) for c in calls)
    prov = {
        str(v.get("version")): p.read(
            "ai/provenance.json",
            lambda v=v: provenance.provenance(store, item_type, item_id, v.get("version")),
        )
        for v in versions
    }
    p.add("ai/provenance.json", _json(redact.strip_values(prov)))

    comments = [x for x in pairs if x.get("intended")]
    publish = [
        {
            "version": v.get("version"),
            "status": v.get("status"),
            "published_at": _iso(v.get("published_at")),
            "published_hash": v.get("published_hash"),
            "publish_error": scrub_error(str(v.get("publish_error") or "")) or None,
        }
        for v in versions
    ]
    p.add(
        "publish/fingerprints.json",
        _json(
            {
                "versions": publish,
                "platform_writes": [
                    {k: x[k] for k in ("op", "target", "intended", "outcome", "attempt_id")} for x in comments
                ],
            }
        ),
    )

    def drift() -> list[Row]:
        if not _has(store, "gaia_drift_events"):
            return []
        return store.select("gaia_drift_events", {"entity_type": item_type, "entity_id": item_id})

    drift_rows = p.read("drift/events.jsonl", drift) or []
    drift_rows.sort(key=lambda r: evidence.canonical_time(r.get("detected_at")) or "")
    p.add("drift/events.jsonl", _jsonl([_clean(r) for r in drift_rows]), len(drift_rows))

    def access() -> list[Row]:
        if not _has(store, "gaia_access_log"):
            return []
        return store.select("gaia_access_log", {"entity_type": item_type, "entity_id": item_id})

    acc = p.read("access/access_log.jsonl", access) or []
    acc.sort(key=lambda r: evidence.canonical_time(r.get("accessed_at")) or "")
    p.add("access/access_log.jsonl", _jsonl([_clean(r) for r in acc]), len(acc))
    p.evidence.extend(("gaia_access_log", r) for r in acc)

    def exports() -> list[Row]:
        if not _has(store, "gaia_export_log"):
            return []
        out = []
        for r in store.select("gaia_export_log"):
            its = items.loads(r.get("items_json"), []) or []
            if any(isinstance(x, dict) and str(x.get("id")) == item_id for x in its):
                out.append(r)
        return out

    exp = p.read("access/export_log.jsonl", exports) or []
    exp.sort(key=lambda r: evidence.canonical_time(r.get("exported_at")) or "")
    p.add("access/export_log.jsonl", _jsonl([_clean(r) for r in exp]), len(exp))
    p.evidence.extend(("gaia_export_log", r) for r in exp)

    chain, _ = p.read(
        "verify/row_hashes.json", lambda: audit_chain.chain_of(audit_chain.load_seals(store))
    ) or (
        [],
        [],
    )
    checks = []
    for table, r in p.evidence:
        col = evidence.SEALED_TABLES[table]
        stored = r.get("row_hash")
        recomputed = evidence.row_hash(table, r)
        checks.append(
            {
                "table": table,
                "id": r.get(_ID.get(table, "")) if table in _ID else None,
                "stored": stored,
                "recomputed": recomputed,
                "ok": stored == recomputed if stored else None,
                "sealed_by": _seal_of(chain, evidence.canonical_time(r.get(col)) or ""),
            }
        )
    summary = {
        "rows": len(checks),
        "ok": sum(1 for c in checks if c["ok"]),
        "mismatched": sum(1 for c in checks if c["ok"] is False),
        "unhashed": sum(1 for c in checks if c["ok"] is None),
        "unsealed": sum(1 for c in checks if c["sealed_by"] == "unsealed"),
    }
    p.add("verify/row_hashes.json", _json({"summary": summary, "rows": checks}), len(checks))

    def status() -> dict[str, Any]:
        from gaia.services.audit_view import integrity

        integ = integrity(store, g, now)
        mine = (item_id, f"{item_type} {item_id}")
        return {
            "last_verify": integ.get("last_verify"),
            "open_findings": [
                f
                for f in integ.get("open_findings", [])
                if any(m in (f.get("subject", "") + f.get("detail", "")) for m in mine)
            ],
            "unconfirmed": [f for f in integ.get("unconfirmed", []) if item_id in f.get("detail", "")],
            "seals": integ.get("seals"),
        }

    p.add("verify/status.json", _json(p.read("verify/status.json", status) or {}))
    p.add("README.txt", README.encode())

    ctx = audit_context.current()
    manifest = {
        "format": FORMAT,
        "item": {
            "type": item_type,
            "id": item_id,
            "current_version": cur.get("version"),
            "status": cur.get("status"),
        },
        "generated_at": evidence.canonical_time(now),
        "generated_by": {"actor": actor, "auth_method": ctx.auth_method, "channel": ctx.channel},
        "request_id": ctx.request_id,
        "correlation_id": ctx.correlation_id,
        "values_included": False,
        "files": [
            {
                "path": path,
                "sha256": evidence.sha256(data),
                "size_bytes": len(data),
                **({"rows": p.rows[path]} if path in p.rows else {}),
            }
            for path, data in sorted(p.files.items())
        ],
        "counts": {
            "versions": len(versions),
            "audit_events": len(audit_rows),
            "platform_writes": len(pairs),
            "ai_calls": len(calls),
            "drift_events": len(drift_rows),
            "access_rows": len(acc),
            "export_rows": len(exp),
        },
        "omitted": p.omitted,
        "row_hash_summary": summary,
    }
    root = f"gaia_evidence_{_safe(item_type)}_{_safe(item_id)}_{stamp}"
    buf = io.BytesIO()
    man_bytes = _json(manifest)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, data in sorted({**p.files, "manifest.json": man_bytes}.items()):
            info = zipfile.ZipInfo(f"{root}/{path}", date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    data = buf.getvalue()
    return PackResult(data, manifest, f"{root}.zip", evidence.sha256(data), evidence.sha256(man_bytes))


_ID = {
    "gaia_audit_log": "event_id",
    "gaia_llm_calls": "call_id",
    "gaia_access_log": "access_id",
    "gaia_export_log": "export_id",
}
