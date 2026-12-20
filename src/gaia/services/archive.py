"""Daily archive of the evidence tables (D-151, closes D-109 item 2).

Each day the rows added since the last archive are written to the archive volume as JSONL, one file per table,
in their hashed storage form (each line re-hashes to its ``row_hash``), with a manifest holding every file's
sha256, the row counts and the seal the batch was cut at. The manifest's sha256 is written next to it, appended
to ``audit.anchor_path`` when set, and recorded in ``gaia_archive_log`` and one audit row, which the next seal
seals into the chain. Sealed tables are archived up to the latest seal, so every archived row is sealed and the
counts must equal the seals'; history tables up to now minus ``audit.archive_grace_hours``. Quarantine tables
(PHI copies, not evidence) are never archived.

Layout: ``<root>/<table>/date=YYYY-MM-DD/<batch>.jsonl``, ``<root>/_manifests/<batch>.json`` (+ ``.sha256``).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import posixpath
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from gaia.adapters.base import Row, StateStore
from gaia.domain import audit_context, evidence
from gaia.domain.enums import ActorType
from gaia.domain.scrub import scrub_error
from gaia.services import items

log = logging.getLogger(__name__)

LOG = "gaia_archive_log"
SEALS = "gaia_audit_seals"
HISTORY_TABLES = {"gaia_profile_history": "recorded_at", "gaia_kpi_observation_history": "recorded_at"}
VOLUME = "gaia_archive"
FORMAT = "gaia-archive/1"
_STAMP = "%Y%m%dT%H%M%SZ"


class ArchiveFailed(RuntimeError):
    pass


@dataclass
class ArchiveResult:
    batch_id: str
    root: str
    manifest_path: str | None = None
    manifest_sha256: str | None = None
    archived: dict[str, int] = field(default_factory=dict)
    seal_hash: str | None = None
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "root": self.root,
            "manifest": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "archived": self.archived,
            "seal_hash": self.seal_hash,
            **({"note": self.note} if self.note else {}),
        }


def _has(store: StateStore, table: str) -> bool:
    try:
        return bool(store.table_exists(table))
    except Exception:
        return False


def _home(g: Any) -> tuple[str, str]:
    a = g.cfg.audit
    if a.audit_schema:
        cat, sch = a.audit_schema.split(".", 1)
        return cat, sch
    return g.cfg.state.catalog, g.cfg.state.schema_


def archive_root(g: Any) -> str:
    """``audit.archive_path``, else the gaia_archive volume (Databricks) or ``.gaia/archive`` by the state file."""
    if g.cfg.audit.archive_path.strip():
        return g.cfg.audit.archive_path.strip().rstrip("/")
    if getattr(g.store, "dialect", "") == "databricks":
        cat, sch = _home(g)
        return f"/Volumes/{cat}/{sch}/{VOLUME}"
    path = str(getattr(g.store, "path", "") or "")
    base = Path(path).parent if path and path != ":memory:" else Path(".gaia")
    return str(base / "archive")


def watermark(store: StateStore, table: str) -> str | None:
    """The latest ``to_at`` archived for ``table`` (canonical UTC), or None."""
    if not _has(store, LOG):
        return None
    done = [r for r in store.select(LOG, {"table_name": table}) if r.get("status") == "done"]
    marks = [evidence.canonical_time(r.get("to_at")) for r in done]
    return max((m for m in marks if m), default=None)


def status(store: StateStore) -> list[dict[str, Any]]:
    """Per table: the last archived ``to_at``, the last status and the last manifest's sha256."""
    if not _has(store, LOG):
        return []
    by: dict[str, dict[str, Any]] = {}
    rows = sorted(store.select(LOG), key=lambda r: evidence.canonical_time(r.get("archived_at")) or "")
    for r in rows:
        t = str(r.get("table_name") or "")
        s = by.setdefault(t, {"table": t, "archived_to": None, "rows": 0})
        s["last_status"] = r.get("status")
        s["last_at"] = evidence.canonical_time(r.get("archived_at"))
        if r.get("status") == "done":
            s["archived_to"] = max(
                filter(None, [s["archived_to"], evidence.canonical_time(r.get("to_at"))]), default=None
            )
            s["rows"] += int(r.get("row_count") or 0)
            s["manifest_sha256"] = r.get("manifest_sha256")
        else:
            s["error"] = scrub_error(str(r.get("error") or ""))[:300]
    return sorted(by.values(), key=lambda s: s["table"])


def _rows_after(store: StateStore, table: str, col: str, after: str | None, upto: str) -> list[Row]:
    """Rows with ``after < t <= upto``; with no ``after``, NULL times too (sealing puts them first)."""
    if after is None:
        rows = store.select(table)
    else:
        rows = evidence.select_window(store, table, column=col, since=after)
    out = []
    for r in rows:
        t = evidence.canonical_time(r.get(col)) or ""
        if (after is None or t > after) and t <= upto:
            out.append(r)
    out.sort(key=lambda r: (evidence.canonical_time(r.get(col)) or "", str(r.get("row_hash") or "")))
    return out


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _line(r: Row) -> str:
    return json.dumps(evidence.storage_form(r), sort_keys=True, ensure_ascii=False, default=str)


def _mismatches(table: str, lines: list[dict[str, Any]]) -> int:
    if table not in evidence.SEALED_TABLES:
        return 0
    return sum(1 for x in lines if x.get("row_hash") and evidence.row_hash(table, x) != x["row_hash"])


def _tables(store: StateStore) -> dict[str, str]:
    out = dict(evidence.SEALED_TABLES)
    out[SEALS] = "sealed_at"
    out.update(HISTORY_TABLES)
    return {t: c for t, c in out.items() if _has(store, t)}


def _prev_manifest(store: StateStore) -> str | None:
    if not _has(store, LOG):
        return None
    done = [r for r in store.select(LOG) if r.get("status") == "done" and r.get("manifest_sha256")]
    done.sort(key=lambda r: evidence.canonical_time(r.get("archived_at")) or "")
    return str(done[-1]["manifest_sha256"]) if done else None


def run(g: Any, *, actor: str, now: datetime | None = None, root: str | Path | None = None) -> ArchiveResult:
    """Archive every table's new rows. Raises ``ArchiveFailed`` (after a failed log row and audit row) when a
    sealed table's rows don't match its seals' counts or a file can't be written."""
    from gaia.services import audit_chain

    store: StateStore = g.store
    now = now or items.now()
    batch = now.astimezone(UTC).strftime(_STAMP)
    base = Path(str(root) if root else archive_root(g))
    res = ArchiveResult(batch_id=batch, root=str(base))
    if not _has(store, LOG):
        res.note = "finish setup first (core migration 0013)"
        return res
    ctx = audit_context.current()
    try:
        chain, _ = audit_chain.chain_of(audit_chain.load_seals(store))
        tip = chain[-1] if chain else None
        sealed_upto = evidence.canonical_time(tip["to_at"]) if tip else None
        grace = timedelta(hours=g.cfg.audit.archive_grace_hours)
        hist_upto = evidence.canonical_time(now - grace) or ""
        now_s = evidence.canonical_time(now) or ""
        entries: list[dict[str, Any]] = []
        problems: list[str] = []
        for table, col in _tables(store).items():
            sealed = table in evidence.SEALED_TABLES
            if sealed and sealed_upto is None:
                continue
            upto = sealed_upto if sealed else (now_s if table == SEALS else hist_upto)
            assert upto is not None
            after = watermark(store, table)
            if after is not None and upto <= after:
                continue
            rows = _rows_after(store, table, col, after, upto)
            lines = [_line(r) for r in rows]
            parsed = [json.loads(x) for x in lines]
            if sealed:
                want = sum(
                    int((items.loads(s.get("counts_json"), {}) or {}).get(table, 0))
                    for s in chain
                    if (after is None or (evidence.canonical_time(s["to_at"]) or "") > after)
                    and (evidence.canonical_time(s["to_at"]) or "") <= upto
                )
                if want != len(rows):
                    problems.append(f"{table}: {len(rows)} row(s) found, the seals count {want}")
            data = "".join(x + "\n" for x in lines).encode("utf-8")
            rel = f"{table}/date={batch[:4]}-{batch[4:6]}-{batch[6:8]}/{batch}.jsonl" if rows else None
            entries.append(
                {
                    "table": table,
                    "from_at": after,
                    "to_at": upto,
                    "rows": len(rows),
                    "file": rel,
                    "sha256": evidence.sha256(data) if rows else None,
                    "size_bytes": len(data),
                    "row_hash_mismatches": _mismatches(table, parsed),
                    "_data": data,
                }
            )
        if problems:
            raise ArchiveFailed("count_mismatch: " + "; ".join(problems))
        if not entries:
            res.note = "nothing new to archive" if sealed_upto else "nothing sealed yet"
            return res
        for e in entries:
            if e["file"]:
                _write(base / e["file"], e["_data"])
        manifest = {
            "format": FORMAT,
            "batch_id": batch,
            "created_at": now_s,
            "created_by": actor,
            "run_id": ctx.run_id,
            "store": _store_name(g),
            "seal": (
                {k: tip.get(k) for k in ("seal_id", "seq", "seal_hash", "chain_hash")}
                | {"to_at": sealed_upto}
                if tip
                else None
            ),
            "previous_manifest_sha256": _prev_manifest(store),
            "tables": [{k: v for k, v in e.items() if k != "_data"} for e in entries],
        }
        mdata = json.dumps(manifest, sort_keys=True, indent=2, default=str).encode("utf-8")
        msha = evidence.sha256(mdata)
        mpath = base / "_manifests" / f"{batch}.json"
        _write(mpath, mdata)
        _write(mpath.with_name(mpath.name + ".sha256"), f"{msha}  {mpath.name}\n".encode())
        anchor = g.cfg.audit.anchor_path
        if anchor:
            try:
                with open(anchor, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"archive_batch": batch, "manifest_sha256": msha}) + "\n")
            except OSError as e:
                log.warning("couldn't append the archive manifest to the anchor file: %s", scrub_error(e))
        log_rows = [
            evidence.stamp(
                store,
                LOG,
                items.existing(
                    store,
                    LOG,
                    {
                        k: v
                        for k, v in {
                            "archive_id": items.new_id(),
                            "archived_at": items.now(),
                            "batch_id": batch,
                            "table_name": e["table"],
                            "from_at": e["from_at"],
                            "to_at": e["to_at"],
                            "row_count": e["rows"],
                            "file_path": str(base / e["file"]) if e["file"] else None,
                            "file_sha256": e["sha256"],
                            "size_bytes": e["size_bytes"],
                            "manifest_path": str(mpath),
                            "manifest_sha256": msha,
                            "seal_id": tip.get("seal_id") if tip else None,
                            "seal_hash": tip.get("seal_hash") if tip else None,
                            "status": "done",
                            "actor": actor,
                            "run_id": ctx.run_id,
                            "correlation_id": ctx.correlation_id,
                        }.items()
                        if v is not None
                    },
                ),
            )
            for e in entries
        ]
        store.insert(LOG, log_rows)
        items.audit(
            store,
            actor=actor,
            actor_type=ActorType.SERVICE,
            entity_type="archive",
            entity_id=batch,
            action="daily_archive",
            after={
                "tables": {e["table"]: e["rows"] for e in entries},
                "manifest_sha256": msha,
                "manifest": str(mpath),
                "seal_hash": tip.get("seal_hash") if tip else None,
            },
        )
        res.manifest_path, res.manifest_sha256 = str(mpath), msha
        res.archived = {e["table"]: e["rows"] for e in entries}
        res.seal_hash = tip.get("seal_hash") if tip else None
        if sealed_upto is None:
            res.note = "nothing sealed yet: history tables only"
        return res
    except Exception as e:
        err = scrub_error(e, 1000)
        try:
            store.insert(
                LOG,
                [
                    evidence.stamp(
                        store,
                        LOG,
                        items.existing(
                            store,
                            LOG,
                            {
                                "archive_id": items.new_id(),
                                "archived_at": items.now(),
                                "batch_id": batch,
                                "table_name": "*",
                                "status": "failed",
                                "error": err,
                                "actor": actor,
                                **({"run_id": ctx.run_id} if ctx.run_id else {}),
                            },
                        ),
                    )
                ],
            )
            items.audit(
                store,
                actor=actor,
                actor_type=ActorType.SERVICE,
                entity_type="archive",
                entity_id=batch,
                action="daily_archive_failed",
                after={"error": err},
                outcome="failed",
            )
        except Exception as e2:
            log.warning("couldn't record the failed archive: %s", scrub_error(e2))
        raise


def _store_name(g: Any) -> str:
    return f"{g.cfg.state.catalog}.{g.cfg.state.schema_}"


class LocalFS:
    """Archive files on the local filesystem (the CLI, local installs)."""

    def read_bytes(self, path: str) -> bytes:
        return Path(path).read_bytes()

    def exists(self, path: str) -> bool:
        return Path(path).exists()

    def is_dir(self, path: str) -> bool:
        return Path(path).is_dir()

    def list(self, path: str) -> list[str]:
        p = Path(path)
        return sorted(x.name for x in p.iterdir()) if p.is_dir() else []


class ArchiveFS(Protocol):
    def read_bytes(self, path: str) -> bytes: ...

    def exists(self, path: str) -> bool: ...

    def is_dir(self, path: str) -> bool: ...

    def list(self, path: str) -> list[str]: ...


def _manifests(fs: ArchiveFS, path: str) -> list[str]:
    if not fs.is_dir(path):
        return [path] if fs.exists(path) else []
    d = posixpath.join(path, "_manifests") if fs.is_dir(posixpath.join(path, "_manifests")) else path
    return [posixpath.join(d, n) for n in sorted(fs.list(d)) if n.endswith(".json")]


def manifests(path: str | Path, fs: ArchiveFS | None = None) -> list[str]:
    """Manifest file names under an archive root, oldest first."""
    return [posixpath.basename(m) for m in _manifests(fs or LocalFS(), str(path))]


def verify_archive(
    path: str | Path,
    store: StateStore | None = None,
    *,
    fs: ArchiveFS | None = None,
    manifest: str | None = None,
) -> dict[str, Any]:
    """Re-hash every file against its manifest and the manifest against its ``.sha256``; recompute each line's
    ``row_hash``; check the manifest chain, and (with ``store``) the archive log and the seal it names.

    ``fs`` reads the files (default: the local filesystem; the app passes a volume reader). ``manifest`` checks
    one manifest (a file name under ``_manifests``) instead of all of them."""
    fs = fs or LocalFS()
    p = str(path)
    found = _manifests(fs, p)
    if manifest:
        found = [m for m in found if posixpath.basename(m) == manifest]
    problems: list[str] = []
    checked: list[dict[str, Any]] = []
    shas: dict[str, str] = {}
    prevs: dict[str, str | None] = {}
    for mpath in found:
        name = posixpath.basename(mpath)
        mdata = fs.read_bytes(mpath)
        msha = evidence.sha256(mdata)
        side = mpath + ".sha256"
        if fs.exists(side):
            if fs.read_bytes(side).decode("utf-8", "replace").split()[0:1] != [msha]:
                problems.append(f"{name}: manifest sha256 differs from {posixpath.basename(side)}")
        else:
            problems.append(f"{name}: no {posixpath.basename(side)}")
        try:
            m = json.loads(mdata)
        except ValueError:
            problems.append(f"{name}: not JSON")
            continue
        shas[msha] = m.get("batch_id", name.removesuffix(".json"))
        prevs[msha] = m.get("previous_manifest_sha256")
        root = posixpath.dirname(posixpath.dirname(mpath))
        rows = 0
        for t in m.get("tables") or []:
            if not t.get("file"):
                continue
            f = posixpath.join(root, t["file"])
            if not fs.exists(f):
                problems.append(f"{t['table']}: {t['file']} is missing")
                continue
            data = fs.read_bytes(f)
            if evidence.sha256(data) != t.get("sha256"):
                problems.append(f"{t['table']}: {t['file']} sha256 differs from the manifest")
            try:
                lines = [json.loads(x) for x in data.decode("utf-8").splitlines() if x.strip()]
            except ValueError:
                problems.append(f"{t['table']}: {t['file']} isn't JSON lines")
                continue
            if len(lines) != int(t.get("rows") or 0):
                problems.append(f"{t['table']}: {len(lines)} line(s), the manifest says {t.get('rows')}")
            bad = _mismatches(t["table"], lines)
            if bad:
                problems.append(f"{t['table']}: {bad} line(s) don't match their row_hash")
            rows += len(lines)
        if store is not None:
            logged = {
                str(r.get("manifest_sha256"))
                for r in (store.select(LOG, {"batch_id": m.get("batch_id")}) if _has(store, LOG) else [])
            }
            if msha not in logged:
                problems.append(f"{name}: its sha256 isn't in gaia_archive_log")
            seal = m.get("seal") or {}
            if (
                seal.get("seal_hash")
                and _has(store, SEALS)
                and not store.select(SEALS, {"seal_hash": seal["seal_hash"]})
            ):
                problems.append(f"{name}: seal {seal.get('seal_id')} isn't in gaia_audit_seals")
        checked.append({"manifest": mpath, "sha256": msha, "rows": rows})
    for msha, prev in prevs.items():
        if prev and prev not in shas and len(prevs) > 1:
            problems.append(f"batch {shas[msha]}: previous manifest {prev[:12]} isn't in this archive")
    if not checked and not problems:
        problems.append(f"no manifest found at {p}" + (f" named {manifest}" if manifest else ""))
    return {"ok": not problems, "problems": problems, "manifests": checked}


def ensure_volume(g: Any, *, actor: str = "gaia-setup") -> bool:
    """Databricks: create the gaia_archive volume in the audit (or GAIA's) schema. Best effort: a failure is
    audited (``secure_failed``) and logged, never fails setup."""
    if getattr(g.store, "dialect", "") != "databricks" or g.cfg.audit.archive_path.strip():
        return False
    cat, sch = _home(g)
    if any(not x or "`" in x for x in (cat, sch)):
        return False
    name = f"`{cat}`.`{sch}`.`{VOLUME}`"
    try:
        g.store.runner.execute(
            f"CREATE VOLUME IF NOT EXISTS {name} COMMENT 'GAIA evidence archive (6 years)'"
        )
        if g.cfg.audit.admin_group:
            g.store.runner.execute(f"ALTER VOLUME {name} OWNER TO `{g.cfg.audit.admin_group}`")
        return True
    except Exception as e:
        log.warning("couldn't create the archive volume %s: %s", name, scrub_error(e))
        with contextlib.suppress(Exception):
            items.audit(
                g.store,
                actor=actor,
                actor_type=ActorType.SERVICE,
                entity_type="archive",
                entity_id=VOLUME,
                action="secure_failed",
                after={"volume": f"{cat}.{sch}.{VOLUME}", "error": scrub_error(e, 500)},
            )
        return False
