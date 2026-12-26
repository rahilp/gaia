"""Where an item version came from (D-132): its AI call and data manifest, following ``derived_from``.

Reads the creation audit row of each version (the one ``add_version`` writes), so no extra table is needed.
Returns names, counts and fingerprints only: the prompt and answer text are never stored.
"""

from __future__ import annotations

import json
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.domain.ai_lineage import AICall
from gaia.services import items

_MAX_HOPS = 20


def _creation_row(store: StateStore, item_type: str, item_id: str, version: Any) -> Row | None:
    best: Row | None = None
    failed = set()
    rows = store.select("gaia_audit_log", {"entity_type": item_type, "entity_id": item_id})
    for r in rows:
        if r.get("outcome") == "failed":
            failed.add(str((items.loads(r.get("after_json"), {}) or {}).get("attempt")))
    for r in rows:
        if str(r.get("event_id")) in failed:
            continue
        a = items.loads(r.get("after_json"), {}) or {}
        newer = best is None or str(r.get("event_at")) > str(best.get("event_at"))
        if isinstance(a, dict) and "is_current" in a and str(a.get("version")) == str(version) and newer:
            best = r
    return best


def _parse(ref: str) -> tuple[str, str, str] | None:
    head, _, ver = str(ref).rpartition(":v")
    kind, _, iid = head.partition(":")
    return (kind, iid, ver) if kind and iid and ver else None


def chain(store: StateStore, item_type: str, item_id: str, version: Any | None = None) -> list[Row]:
    """Creation rows from this version back along ``derived_from``, stopping at the first with an AI call."""
    if version is None:
        cur = items.get_current(store, item_type, item_id)
        if cur is None:
            return []
        version = cur["version"]
    out: list[Row] = []
    kind, iid, ver = item_type, item_id, str(version)
    for _ in range(_MAX_HOPS):
        if kind not in items.ITEM_TYPES:
            break
        r = _creation_row(store, kind, iid, ver)
        if r is None:
            break
        out.append(r)
        if r.get("ai_call_id") or not r.get("derived_from"):
            break
        nxt = _parse(str(r["derived_from"]))
        if nxt is None:
            break
        kind, iid, ver = nxt
    return out


def drafting_call(store: StateStore, item_type: str, item_id: str, version: Any) -> str | None:
    """The id of the AI call ``provenance`` will look up, when this version names it itself."""
    try:
        r = _creation_row(store, item_type, item_id, version)
    except Exception:  # said by ``provenance``
        return None
    return str(r["ai_call_id"]) if r and r.get("ai_call_id") else None


def _call_row(store: StateStore, call_id: str) -> Row | None:
    rows = store.select("gaia_llm_calls", {"call_id": call_id}, limit=1)
    return rows[0] if rows else None


def call_by_id(store: StateStore, call_id: Any) -> AICall | None:
    """A logged AI call, to link a version written later (when a person accepts what it proposed)."""
    c = _call_row(store, str(call_id)) if call_id else None
    if c is None:
        return None
    names = ("run_id", "backend", "model", "endpoint", "prompt_template", "prompt_version", "prompt_hash")
    return AICall(
        call_id=str(call_id),
        **{n: c.get(n) for n in names},
        response_hash=c.get("response_hash"),
        called_at=c.get("called_at"),
        manifest=items.loads(c.get("manifest_json"), {}) or {},
    )


def call_of(store: StateStore, item_type: str, item_id: str, version: Any | None = None) -> AICall | None:
    """The AI call behind this item (directly or through what it was derived from)."""
    for r in chain(store, item_type, item_id, version):
        cid = r.get("ai_call_id")
        if cid:
            c = _call_row(store, str(cid)) or {}
            return AICall(
                call_id=str(cid),
                run_id=r.get("ai_run_id") or c.get("run_id"),
                backend=c.get("backend"),
                model=r.get("ai_model") or c.get("model"),
                endpoint=r.get("ai_endpoint") or c.get("endpoint"),
                prompt_template=r.get("prompt_template") or c.get("prompt_template"),
                prompt_version=r.get("prompt_version") or c.get("prompt_version"),
                prompt_hash=r.get("prompt_hash") or c.get("prompt_hash"),
                response_hash=c.get("response_hash"),
                called_at=c.get("called_at"),
                manifest=items.loads(c.get("manifest_json"), {}) or {},
            )
    return None


def _list(v: Any) -> list[Any]:
    if v in (None, ""):
        return []
    try:
        out = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return []
    return list(out) if isinstance(out, list) else []


def provenance(
    store: StateStore, item_type: str, item_id: str, version: Any | None = None
) -> dict[str, Any] | None:
    """What the review screen shows under "Drafted by AI call": None when no AI call or derivation is known."""
    if not store.table_exists("gaia_audit_log"):
        return None
    rows = chain(store, item_type, item_id, version)
    if not rows:
        return None
    derived = rows[0].get("derived_from")
    cid = next((r.get("ai_call_id") for r in rows if r.get("ai_call_id")), None)
    if not cid:
        return {"derived_from": derived} if derived else None
    c = _call_row(store, str(cid)) or {}
    man = items.loads(c.get("manifest_json"), {}) or {}
    return {
        "call_id": str(cid),
        "called_at": c.get("called_at"),
        "prompt_template": c.get("prompt_template"),
        "prompt_version": c.get("prompt_version"),
        "model": c.get("model"),
        "endpoint": c.get("endpoint"),
        "run_id": c.get("run_id"),
        "prompt_hash": c.get("prompt_hash"),
        "response_hash": c.get("response_hash"),
        "tables": _list(c.get("tables_json")) or man.get("tables", []),
        "columns": _list(c.get("columns_json")) or man.get("columns", []),
        "sample_values_sent": c.get("sample_values_sent"),
        "masked_columns": _list(c.get("masked_columns_json")) or man.get("masked_columns", []),
        "withheld_columns": man.get("withheld_columns", []),
        "privacy_fingerprint": c.get("privacy_fingerprint"),
        "privacy_version": c.get("privacy_version"),
        "evidence": {k: man[k] for k in ("profiles", "kpi_observations") if k in man},
        "derived_from": derived,
    }
