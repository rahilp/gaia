"""Retention and legal hold (D-106), archive before purge (D-107), and audit-table ownership (D-105)."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from gaia.domain.enums import ActorType
from gaia.domain.evidence import APPEND_ONLY_TABLES, ARCHIVE_INFIX, RETENTION_DAYS, content_fingerprint
from gaia.services import items
from gaia.services import settings as settings_svc
from gaia.services.container import Gaia

log = logging.getLogger(__name__)

_RETAIN = (
    f"'delta.logRetentionDuration' = 'interval {RETENTION_DAYS} days', "
    f"'delta.deletedFileRetentionDuration' = 'interval {RETENTION_DAYS} days'"
)
_STAMP = "%Y%m%dT%H%M%SZ"


class LegalHoldError(ValueError):
    """Refused because a legal hold is on (a ValueError, so the app shows the message)."""


class ArchiveError(RuntimeError):
    """An archive copy didn't match its table; nothing was deleted."""


@dataclass
class ArchivedTable:
    table: str
    archived_as: str
    rows: int
    fingerprint: str


class LegalHoldUnknown(LegalHoldError):
    """The saved settings couldn't be read, so the hold is treated as on (fail closed)."""


def _app_hold(g: Gaia) -> bool | None:
    """The app's latest saved legal_hold; None if the settings couldn't be read."""
    try:
        return bool(settings_svc.saved(g.store).get("audit", {}).get("legal_hold", False))
    except Exception as e:
        log.warning("couldn't read the saved legal hold: %s", e)
        return None


def legal_hold_on(g: Gaia) -> bool:
    """gaia.yaml or the app's latest saved setting, read fresh. A hold in gaia.yaml can't be lifted in the app.

    Unreadable settings count as a hold: a transient error must never let a purge through."""
    file_cfg: Any = g.extras.get("file_cfg") or g.cfg
    if file_cfg.audit.legal_hold:
        return True
    return _app_hold(g) is not False


def require_no_legal_hold(g: Gaia, what: str) -> None:
    file_cfg: Any = g.extras.get("file_cfg") or g.cfg
    if file_cfg.audit.legal_hold:
        raise LegalHoldError(
            f"A legal hold is on in gaia.yaml, so Gaia won't {what}. An admin must remove it from the "
            "config file."
        )
    app = _app_hold(g)
    if app is None:
        raise LegalHoldUnknown(
            f"The legal hold couldn't be checked, so Gaia won't {what}. Try again once Gaia's tables "
            "can be read."
        )
    if app:
        raise LegalHoldError(
            f"A legal hold is on, so Gaia won't {what}. An admin can turn it off in Settings → Audit and logs, "
            "with a reason."
        )


def principal(g: Gaia) -> str:
    try:
        return str(g.runtime.current_principal())
    except Exception:  # tests and local runs may have no runtime
        return "gaia-job"


def archive_name(table: str, at: datetime) -> str:
    return f"{table}{ARCHIVE_INFIX}{at.astimezone(UTC):{_STAMP}}"


def archived_at(name: str) -> datetime:
    if ARCHIVE_INFIX not in name:
        raise ValueError(f"{name} isn't an archive table.")
    return datetime.strptime(name.rsplit(ARCHIVE_INFIX, 1)[1], _STAMP).replace(tzinfo=UTC)


def archive_table(g: Gaia, table: str, *, at: datetime) -> ArchivedTable:
    """Copy ``table`` to an append-only archive and check the copy row for row."""
    s = g.store
    src_n, src_fp = content_fingerprint(s.select(table))
    name = archive_name(table, at)
    src, dst = s.qualified(table), s.qualified(name)
    if s.dialect == "databricks":
        try:
            s.execute_script(f"CREATE TABLE {dst} DEEP CLONE {src}")
        except Exception as e:  # DEEP CLONE isn't everywhere (open-source Delta)
            log.info("DEEP CLONE of %s failed (%s); copying with CTAS", table, e)
            s.execute_script(f"CREATE TABLE {dst} AS SELECT * FROM {src}")
        s.execute_script(f"ALTER TABLE {dst} SET TBLPROPERTIES ('delta.appendOnly' = 'true', {_RETAIN})")
        group = g.cfg.audit.admin_group.strip()
        if group:
            s.execute_script(f"ALTER TABLE {dst} OWNER TO `{group}`")
    else:
        s.execute_script(
            f"CREATE TABLE {dst} AS SELECT * FROM {src};\n"
            f"CREATE TRIGGER {name}_no_update BEFORE UPDATE ON {dst} "
            f"BEGIN SELECT RAISE(ABORT, '{name} is an archive: rows cannot be changed'); END;\n"
            f"CREATE TRIGGER {name}_no_delete BEFORE DELETE ON {dst} "
            f"BEGIN SELECT RAISE(ABORT, '{name} is an archive: rows cannot be deleted'); END;"
        )
    dst_n, dst_fp = content_fingerprint(s.select(name))
    if (dst_n, dst_fp) != (src_n, src_fp):
        raise ArchiveError(
            f"The archive copy of {table} doesn't match it ({src_n} rows, copy has {dst_n}). Nothing was deleted."
        )
    return ArchivedTable(table, name, src_n, src_fp)


def _audit(g: Gaia, actor: str, module: str, action: str, after: dict[str, Any]) -> None:
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="module",
        entity_id=module,
        action=action,
        after=after,
    )


def purge_module(g: Gaia, module: str, *, actor: str, reason: str, tables: list[str]) -> list[ArchivedTable]:
    """Archive every table, record the archive, then drop the tables and the module's migration record."""
    at = items.now()
    who = {"reason": reason, "requested_by": actor, "principal": principal(g)}
    archived: list[ArchivedTable] = []
    try:
        for t in tables:
            archived.append(archive_table(g, t, at=at))
    except Exception as e:
        _audit(
            g,
            actor,
            module,
            "purge_failed",
            {**who, "stage": "archive", "error": str(e)[:1000], "archived": [asdict(a) for a in archived]},
        )
        raise
    _audit(g, actor, module, "archive", {**who, "tables": [asdict(a) for a in archived]})
    dropped: list[str] = []
    try:
        for t in tables:
            g.store.execute_script(f"DROP TABLE IF EXISTS {g.store.qualified(t)}")
            dropped.append(t)
        # forget the module's migrations so a later setup recreates its tables
        g.store.delete("gaia_install", {"module": module})
    except Exception as e:
        _audit(
            g,
            actor,
            module,
            "purge_failed",
            {**who, "stage": "drop", "error": str(e)[:1000], "dropped_so_far": dropped},
        )
        raise
    _audit(
        g,
        actor,
        module,
        "purge",
        {**who, "dropped": dropped, "archived_as": [a.archived_as for a in archived]},
    )
    return archived


def drop_archive(g: Gaia, name: str, *, actor: str, reason: str, now: datetime | None = None) -> None:
    """Delete an archive: only after the retention period and without a legal hold."""
    stamp = archived_at(name)
    if not reason.strip():
        raise ValueError("Enter why the archive is being deleted. It is saved in the audit log.")
    require_no_legal_hold(g, f"delete the archive {name}")
    keep_until = stamp + timedelta(days=RETENTION_DAYS)
    if (now or items.now()) < keep_until:
        raise ValueError(
            f"{name} is kept until {keep_until:%Y-%m-%d} (6 years). It can't be deleted before then."
        )
    if not g.store.table_exists(name):
        raise ValueError(f"There's no archive called {name}.")
    rows, fp = content_fingerprint(g.store.select(name))
    after = {
        "reason": reason,
        "requested_by": actor,
        "principal": principal(g),
        "rows": rows,
        "fingerprint": fp,
    }
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="archive",
        entity_id=name,
        action="drop_requested",
        after=after,
    )
    g.store.execute_script(f"DROP TABLE IF EXISTS {g.store.qualified(name)}")
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="archive",
        entity_id=name,
        action="drop",
        after=after,
    )


def secure_audit_tables(g: Gaia) -> list[str]:
    """Databricks with audit.audit_schema: hand each append-only table to the admin group (D-105).

    Never fails setup: a table that can't be handed over is audited and logged for the admin."""
    a = g.cfg.audit
    if g.store.dialect != "databricks" or not (a.audit_schema and a.admin_group):
        return []
    owner_of = getattr(g.store, "table_owner", None)
    moved: list[str] = []
    for t in APPEND_ONLY_TABLES:
        try:
            if not g.store.table_exists(t) or (callable(owner_of) and owner_of(t) == a.admin_group):
                continue
            g.store.execute_script(f"ALTER TABLE {g.store.qualified(t)} OWNER TO `{a.admin_group}`")
            moved.append(t)
        except Exception as e:
            log.warning("couldn't hand %s to %s: %s", t, a.admin_group, e)
            items.audit(
                g.store,
                actor="gaia-setup",
                actor_type=ActorType.SERVICE,
                entity_type="audit_table",
                entity_id=t,
                action="secure_failed",
                after={"owner": a.admin_group, "error": str(e)[:500]},
            )
    if moved:
        items.audit(
            g.store,
            actor="gaia-setup",
            actor_type=ActorType.SERVICE,
            entity_type="audit_table",
            entity_id=",".join(moved),
            action="secured",
            after={"owner": a.admin_group},
        )
    return moved
