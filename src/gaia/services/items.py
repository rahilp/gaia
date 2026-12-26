"""Versioned reviewable items: one registry and a few helpers every module uses (spec 8.4)."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

from gaia.adapters.base import ById, Row, StateStore
from gaia.domain import ai_lineage, audit_context, evidence
from gaia.domain.enums import ActorType, Module, Status
from gaia.domain.review import Approval, check_transition
from gaia.domain.scrub import scrub_error

log = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass(frozen=True)
class ItemType:
    name: str
    module: Module
    table: str
    id_col: str
    asset_sql: str  # SQL expression for the queue's `asset` column
    title_sql: str
    summary_sql: str
    editable: tuple[str, ...]


ITEM_TYPES: dict[str, ItemType] = {
    t.name: t
    for t in [
        ItemType(
            "column_meaning",
            Module.CORE,
            "gaia_column_meanings",
            "meaning_id",
            "asset_id",
            "column_name",
            "COALESCE(business_name, '') || ': ' || COALESCE(description, '')",
            ("business_name", "description", "semantic_type", "unit", "pii"),
        ),
        ItemType(
            "table_meaning",
            Module.CORE,
            "gaia_table_meanings",
            "table_meaning_id",
            "asset_id",
            "COALESCE(business_name, '')",
            "COALESCE(description, '')",
            ("business_name", "description"),
        ),
        ItemType(
            "table_description",
            Module.CORE,
            "gaia_table_descriptions",
            "description_id",
            "asset_id",
            "'Description of ' || asset_id",
            "COALESCE(description, '')",
            ("description",),
        ),
        ItemType(
            "table_key",
            Module.CORE,
            "gaia_table_keys",
            "key_id",
            "asset_id",
            "CASE WHEN kind = 'primary' THEN 'Primary key of ' || asset_id "
            "ELSE asset_id || ' -> ' || ref_asset END",
            "COALESCE(columns_json, '')",
            ("columns_json",),
        ),
        ItemType(
            "dq_rule",
            Module.QUALITY,
            "gaia_dq_rules",
            "rule_id",
            "asset_id",
            "rule_type || COALESCE(' on ' || column_name, '')",
            "COALESCE(description, '')",
            ("rule_type", "column_name", "params_json", "severity", "description"),
        ),
        ItemType(
            "dq_correction",
            Module.QUALITY,
            "gaia_dq_corrections",
            "correction_id",
            "asset_id",
            "title",
            "COALESCE(summary, '')",
            (),  # what was tested is what is approved; a different correction is a new proposal (D-209)
        ),
        ItemType(
            "map_join",
            Module.MAPPING,
            "gaia_map_joins",
            "join_id",
            "left_asset",
            "left_asset || ' -> ' || right_asset",
            "COALESCE(condition_sql, '')",
            ("join_type", "condition_sql"),
        ),
        ItemType(
            "mapping",
            Module.MAPPING,
            "gaia_mappings",
            "mapping_id",
            "target_entity",
            "target_entity || '.' || target_column",
            "COALESCE(transform_expr, transform_type)",
            ("source_refs_json", "transform_type", "transform_expr"),
        ),
        ItemType(
            "map_artifact",
            Module.MAPPING,
            "gaia_map_artifacts",
            "artifact_id",
            "target_object",
            "target_entity",
            "COALESCE(validation_status, '')",
            # Nothing: the checks ran on exactly this SQL, mode and target. Another target or mode is a change
            # to the mappings or the target model, which generates the code again (and its checks).
            (),
        ),
        ItemType(
            "map_branch",
            Module.MAPPING,
            "gaia_map_branches",
            "branch_id",
            "driving_asset",
            "target_entity || ' from ' || source_system",
            "COALESCE(grain, '')",
            ("source_system", "key_prefix", "grain"),
        ),
        ItemType(
            "map_filter",
            Module.MAPPING,
            "gaia_map_filters",
            "filter_id",
            "asset_id",
            "target_entity || ': ' || COALESCE(description, filter_sql)",
            "COALESCE(filter_sql, '')",
            ("filter_sql", "description", "rule_id"),
        ),
        ItemType(
            "map_precedence",
            Module.MAPPING,
            "gaia_map_precedence",
            "precedence_id",
            "target_entity",
            "target_entity || '.' || target_column",
            "strategy",
            ("strategy", "system_order_json", "recency_column", "rule_id"),
        ),
        ItemType(
            "map_aggregation",
            Module.MAPPING,
            "gaia_map_aggregations",
            "aggregation_id",
            "target_entity",
            "target_entity || ': ' || COALESCE(source_grain, '') || ' -> ' || COALESCE(target_grain, '')",
            "COALESCE(group_by_json, '')",
            ("group_by_json", "aggregates_json", "target_grain"),
        ),
        ItemType(
            "ref_table",
            Module.MAPPING,
            "gaia_ref_tables",
            "ref_table_id",
            "source_asset",
            "name",
            "COALESCE(description, '')",
            ("name", "description", "default_value"),
        ),
        ItemType(
            "match_set",
            Module.MAPPING,
            "gaia_match_sets",
            "set_id",
            "asset_id",
            "'Match ' || name",
            "COALESCE(description, '')",
            (),  # rules are changed on the Match records page, which counts them again before anyone approves
        ),
        ItemType(
            "kpi_candidate",
            Module.SEMANTICS,
            "gaia_kpi_candidates",
            "candidate_id",
            "source_asset",
            "kpi_name",
            "COALESCE(diff_summary, '')",
            ("proposed_definition", "proposed_sql", "proposed_dimensions_json", "recommended_variant"),
        ),
        ItemType(
            "kpi",
            Module.SEMANTICS,
            "gaia_kpis",
            "kpi_id",
            "source_asset",
            "name",
            "COALESCE(business_definition, '')",
            ("name", "business_definition", "expression_sql", "unit", "dimensions_json"),
        ),
        ItemType(
            "business_rule",
            Module.CORE,
            "gaia_business_rules",
            "rule_id",
            "asset_id",
            "name",
            "COALESCE(statement, '')",
            ("name", "statement", "rule_type", "expression_sql", "effective_from", "effective_to"),
        ),
        ItemType(
            "pipeline",
            Module.PIPELINES,
            "gaia_pipelines",
            "pipeline_id",
            "subject_area",
            "name",
            "COALESCE(style, '') || ' · ' || COALESCE(schedule, '')",
            ("schedule", "timezone", "monthly_cost_alert", "run_as_json"),
        ),
        ItemType(
            "pipeline_source",
            Module.PIPELINES,
            "gaia_pipeline_sources",
            "source_id",
            "asset_id",
            "asset_id || ': ' || ingestion_path",
            "COALESCE(landing_table, '')",
            ("ingestion_path", "landing_table"),
        ),
        ItemType(
            "pipeline_expectation",
            Module.PIPELINES,
            "gaia_pipeline_expectations",
            "expectation_id",
            "dataset",
            "expectation_name || ' (' || action || ')'",
            "COALESCE(description, '')",
            ("action",),
        ),
        ItemType(
            "pipeline_artifact",
            Module.PIPELINES,
            "gaia_pipeline_artifacts",
            "artifact_id",
            "pipeline_id",
            "'Pipeline code v' || CAST(pipeline_version AS STRING)",
            "COALESCE(change_class, '')",
            (),
        ),
        ItemType(
            "source_system",
            Module.PIPELINES,
            "gaia_source_systems",
            "system_id",
            "lands_in",
            "name",
            "COALESCE(rationale, '')",
            (),  # a different setup is a new draft from the same form (D-208)
        ),
        ItemType(
            "gov_control",
            Module.GOVERNANCE,
            "gaia_gov_controls",
            "control_id",
            "asset_id",
            "title",
            "COALESCE(summary, '')",
            (),  # the approver decides on exact statements; a different change is a new proposal (D-171)
        ),
    ]
}

QUEUE_VIEW = "gaia_v_review_queue"


def queue_view_sql(store: StateStore, modules: list[str]) -> str:
    parts = []
    for t in ITEM_TYPES.values():
        # A module upgrade adds tables only when its own setup runs; skip ones not there yet.
        if t.module.value not in modules or not store.table_exists(t.table):
            continue
        parts.append(
            f"SELECT '{t.module.value}' AS module, '{t.name}' AS item_type, {t.id_col} AS item_id, "
            f"version, {t.asset_sql} AS asset, {t.title_sql} AS title, {t.summary_sql} AS summary, "
            f"confidence, status, assigned_role, assigned_to, proposed_at "
            f"FROM {store.qualified(t.table)} WHERE is_current = true AND status IN ('proposed', 'needs_owner')"
        )
    if not parts:
        raise ValueError("no installed modules with reviewable items")
    return " UNION ALL ".join(parts)


def refresh_queue_view(store: StateStore, modules: list[str]) -> None:
    store.create_or_replace_view(QUEUE_VIEW, queue_view_sql(store, modules))


# What describes one table only, so it has nobody to ask once Gaia no longer reads that table
ON_ONE_TABLE = (
    "column_meaning",
    "table_meaning",
    "table_description",
    "table_key",
    "dq_rule",
    "dq_correction",
    "gov_control",
)
PAUSE = {
    Status.PROPOSED.value: Status.PAUSED.value,
    Status.NEEDS_OWNER.value: Status.PAUSED_OWNER.value,
}


def follow_scope(store: StateStore, inside: Collection[str], *, actor: str = "gaia:discover") -> None:
    """Drafts on tables that left what Gaia reads stop waiting for a person, and wait again when the table is
    back. Nothing is decided and nothing is lost: an approved item stays approved.

    Each move is a change of the draft's status like any other, with its audit rows (D-298). It is made only
    from the status that was read, so a draft somebody decided meanwhile keeps that decision. Written past
    the log, every draft on hold read to the nightly check as changed behind it (``item_changed``), and more
    than ``audit_chain.MAX_ITEM_CHANGES`` of them pushed a real one off its list."""
    again = {v: k for k, v in PAUSE.items()}
    for name in ON_ONE_TABLE:
        t = ITEM_TYPES[name]
        if not store.table_exists(t.table):
            continue
        move: dict[str, list[Row]] = {}
        for r in store.select(t.table, {"is_current": True, "status": [*PAUSE, *again]}):
            old = str(r["status"])
            if name == "gov_control" and (loads(r.get("params_json"), {}) or {}).get("pipeline"):
                continue  # Governance looks after what the pipelines build, also outside the scope
            if (old in PAUSE) != (str(r["asset_id"]) in inside):
                move.setdefault(old, []).append(r)
        for old, rows in move.items():
            to = Status((PAUSE | again)[old])
            if transactional(store):  # one at a time, so one that was just decided doesn't stop the rest
                for r in rows:
                    with decision_stands(f"{name} {r[t.id_col]}"):
                        set_status(store, name, r, to, actor=actor, actor_type=ActorType.SERVICE)
                continue
            for start in range(0, len(rows), TOGETHER):
                part = [(r, None) for r in rows[start : start + TOGETHER]]
                set_status_many(store, name, part, to, actor=actor, actor_type=ActorType.SERVICE)


def installed_modules(store: StateStore) -> list[str]:
    if not store.table_exists("gaia_install"):
        return []
    return sorted({r["module"] for r in store.select("gaia_install", {"status": "installed"})})


def now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


def dumps(value: Any) -> str:
    return json.dumps(value, default=str)


def loads(value: Any, default: Any = None) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, list | dict):
        return value
    return json.loads(value)


def existing(store: StateStore, table: str, row: Row) -> Row:
    """Drop keys the table lacks: an app or job running before a migration still writes its rows."""
    return evidence.known_columns(store, table, row)


def transactional(store: StateStore) -> bool:
    return callable(getattr(store, "transaction", None))


# Set inside ``atomic``: a platform write there would lose its attempt row on rollback (D-128).
_IN_TX: ContextVar[bool] = ContextVar("gaia_in_tx", default=False)


def in_transaction() -> bool:
    return _IN_TX.get()


@contextmanager
def atomic(store: StateStore) -> Iterator[None]:
    """One transaction where the store has them (SQLite); Delta SQL statements commit one by one."""
    tx = getattr(store, "transaction", None)
    token = _IN_TX.set(True)
    try:
        if callable(tx):
            with tx():
                yield
        else:
            yield
    finally:
        _IN_TX.reset(token)


# Item columns kept out of audit rows: long evidence, and customer values (samples, examples; D-122).
_NOT_AUDITED = frozenset(
    {
        "evidence_json",
        "alternatives_json",
        "dryrun_samples_json",
        "samples_json",
        "variants_json",
        "preview_json",
    }
)
_SAMPLE_KEYS = frozenset(
    {
        "samples",
        "top_values",
        "examples",
        "dryrun_samples_json",
        "samples_json",
        "failing_rows",
        "variants_json",
    }
)


def _without_samples(v: Any) -> Any:
    """Drop sample-bearing keys at any depth: audit rows record decisions, not customer values (D-122)."""
    if isinstance(v, dict):
        return {k: _without_samples(x) for k, x in v.items() if str(k).lower() not in _SAMPLE_KEYS}
    if isinstance(v, list | tuple):
        return [_without_samples(x) for x in v]
    return v


_BASE = frozenset({"event_id", "event_at", "actor", "actor_type", "entity_type", "entity_id", "action"})


def audit(
    store: StateStore,
    *,
    actor: str,
    actor_type: ActorType | str,
    entity_type: str,
    entity_id: str,
    action: str,
    before: Any = None,
    after: Any = None,
    reason: str | None = None,
    outcome: str | None = None,
    approval: Approval | None = None,
    lineage: ai_lineage.Lineage | None = None,
) -> str:
    """Append one audit row with the current context (D-111), how it was approved (D-134) and its AI lineage
    (D-132). Returns its event id."""
    row = _audit_row(
        store,
        actor=actor,
        actor_type=actor_type,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        before=before,
        after=after,
        reason=reason,
        outcome=outcome,
        approval=approval,
        lineage=lineage,
    )
    store.insert("gaia_audit_log", [row])
    return str(row["event_id"])


def _audit_row(
    store: StateStore,
    *,
    actor: str,
    actor_type: ActorType | str,
    entity_type: str,
    entity_id: str,
    action: str,
    before: Any = None,
    after: Any = None,
    reason: str | None = None,
    outcome: str | None = None,
    approval: Approval | None = None,
    lineage: ai_lineage.Lineage | None = None,
) -> Row:
    ctx = audit_context.current()
    why = reason if reason is not None else ctx.reason
    row: Row = {
        "event_id": new_id(),
        "event_at": now(),
        "actor": actor,
        "actor_type": ActorType(actor_type).value,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "action": action,
        "before_json": dumps(_without_samples(before)) if before is not None else None,
        "after_json": dumps(_without_samples(after)) if after is not None else None,
        **audit_context.audit_fields(actor),
        "reason": str(why) if why else None,
        "outcome": outcome,
        **(approval.audit_fields() if approval is not None else {}),
        **(lineage.audit_fields() if lineage is not None else {}),
    }
    row = existing(store, "gaia_audit_log", {k: v for k, v in row.items() if v is not None or k in _BASE})
    return evidence.stamp(store, "gaia_audit_log", row)


def log_end(store: StateStore, rows: list[Row], what: str) -> None:
    """The rows that say a change is done. The change landed already, so where the store can, the next step goes on
    while they are written, and whoever reads the audit log waits for them. One that can't be written is reported
    by verify as an attempt that nobody confirmed."""

    def failed(e: Exception) -> None:
        log.warning("couldn't record the done %s: %s", what, e)

    try:
        if callable(meanwhile := getattr(store, "insert_meanwhile", None)):
            meanwhile("gaia_audit_log", rows, failed)
        else:
            store.insert("gaia_audit_log", rows)
    except Exception as e:
        failed(e)


def audit_rows(store: StateStore, events: list[dict[str, Any]]) -> list[Row]:
    """Audit rows ready to insert together, each with what ``audit`` takes."""
    return [_audit_row(store, **e) for e in events]


# The note on a draft whose approval was taken back; publishing withdraws what that approval had written (D-177)
UNDONE = "Approval undone, back for review"


def logged_change(
    store: StateStore,
    apply: Callable[[], T],
    *,
    actor: str,
    actor_type: ActorType | str,
    entity_type: str,
    entity_id: str,
    action: str,
    before: Any = None,
    after: Any = None,
    reason: str | None = None,
    undo: Callable[[], object] | None = None,
    approval: Approval | None = None,
    lineage: ai_lineage.Lineage | None = None,
) -> T:
    """A change and its audit row, kept consistent (D-116).

    SQLite: one transaction. Delta (no multi-statement transactions): the audit row first with outcome
    ``attempt``, then the change, then a ``done`` row naming the attempt (``log_end``); if it fails, a best-effort ``undo``
    and a ``failed`` row naming the attempt. An attempt with neither is reported by verify."""
    kw: dict[str, Any] = dict(
        actor=actor,
        actor_type=actor_type,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        before=before,
        reason=reason,
    )
    if transactional(store):
        with atomic(store):
            result = apply()
            audit(store, after=after, approval=approval, lineage=lineage, **kw)
        return result
    attempt = audit(store, after=after, outcome="attempt", approval=approval, lineage=lineage, **kw)
    try:
        result = apply()
    except Exception as e:
        if undo is not None:
            try:
                undo()
            except Exception as ue:  # the failed row still records the attempt
                log.warning("couldn't undo %s on %s %s: %s", action, entity_type, entity_id, ue)
        try:
            audit(store, after={"attempt": attempt, "error": scrub_error(e, 500)}, outcome="failed", **kw)
        except Exception as le:
            log.warning("couldn't record the failed %s on %s %s: %s", action, entity_type, entity_id, le)
        raise
    try:
        end = _audit_row(store, after={"attempt": attempt}, outcome="done", **kw)
    except Exception as le:  # the change landed; verify reports the attempt as unconfirmed
        log.warning("couldn't record the done %s on %s %s: %s", action, entity_type, entity_id, le)
    else:
        log_end(store, [end], f"{action} on {entity_type} {entity_id}")
    return result


def run_event(
    store: StateStore,
    run_id: str,
    module: str,
    job: str,
    status: str,
    *,
    actor: str,
    detail: Any = None,
) -> None:
    """Append-only history of a run's status (D-102); ``gaia_runs`` keeps only the latest."""
    if not store.table_exists("gaia_run_events"):  # before migration core/0008
        return
    row: Row = {
        "event_id": new_id(),
        "event_at": now(),
        "run_id": run_id,
        "module": module,
        "job": job,
        "status": status,
        "actor": actor,
        "detail_json": dumps(detail) if detail is not None else None,
        **audit_context.run_event_fields(),
    }
    row = existing(store, "gaia_run_events", row)
    store.insert("gaia_run_events", [evidence.stamp(store, "gaia_run_events", row)])


def get_current(store: StateStore, item_type: str, item_id: str) -> Row | None:
    t = ITEM_TYPES[item_type]
    rows = store.select(t.table, {t.id_col: item_id, "is_current": True})
    return rows[0] if rows else None


def get_current_many(store: StateStore, item_type: str, item_ids: Sequence[str]) -> dict[str, Row]:
    """The current version of each item that has one, by its id, in one read."""
    t = ITEM_TYPES[item_type]
    if not item_ids:
        return {}
    rows = store.select(t.table, {t.id_col: list(dict.fromkeys(item_ids)), "is_current": True})
    return {str(r[t.id_col]): r for r in rows}


def history(store: StateStore, item_type: str, item_id: str) -> list[Row]:
    t = ITEM_TYPES[item_type]
    return store.select(t.table, {t.id_col: item_id}, order_by="version")


WAITING = (Status.PROPOSED.value, Status.NEEDS_OWNER.value)


def standing_version(store: StateStore, item_type: str, row: Row) -> Row | None:
    """The approved or published version a waiting ``row`` was put on top of, with nothing but waiting
    versions in between; None when there is none. For a KPI it is the certified formula, which stays in use
    until the waiting change is decided (D-198)."""
    if row.get("status") not in WAITING:
        return None
    hist = {int(h["version"]): h for h in history(store, item_type, str(row[ITEM_TYPES[item_type].id_col]))}
    v = int(row["version"]) - 1
    while v in hist:
        status = hist[v]["status"]
        if status in (Status.APPROVED.value, Status.PUBLISHED.value):
            return hist[v]
        if status not in WAITING:
            return None
        v -= 1
    return None


_MINE = ("status", "reviewer", "reviewed_at")


class ChangedMeanwhile(ValueError):
    """Someone else decided the item between reading it and changing it (D-227), or saved the version this
    change was about to save (D-242)."""

    def __init__(self) -> None:
        super().__init__(
            "Someone else just changed this, so nothing was saved. Open it again to see the current version."
        )


@contextmanager
def decision_stands(what: str) -> Iterator[None]:
    """Around a job's own new version of an item: when a person decided the item while the job was working, that
    decision stays and the job goes on with the rest."""
    try:
        yield
    except ChangedMeanwhile:
        log.info("%s was decided or changed while Gaia worked on it, so Gaia's version wasn't saved", what)


_BY_JOBS = (Status.SUPERSEDED.value, Status.DRIFTED.value)


def _decided_since(store: StateStore, t: ItemType, previous: Row) -> bool:
    """Whether the version that was read has been decided since. A job that replaces an item may first
    mark it as replaced or as changed outside Gaia, which is no decision."""
    there = store.select(t.table, {t.id_col: previous[t.id_col], "version": previous["version"]}, limit=1)
    return bool(there) and there[0]["status"] not in (previous["status"], *_BY_JOBS)


def set_status(
    store: StateStore,
    item_type: str,
    row: Row,
    status: Status,
    *,
    actor: str,
    actor_type: ActorType | str = ActorType.USER,
    extra: Row | None = None,
    check: bool = True,
    approval: Approval | None = None,
    action: str | None = None,
) -> Row:
    t = ITEM_TYPES[item_type]
    if check:
        check_transition(row["status"], status)
    values: Row = {"status": status.value, **(extra or {})}
    after = {**row, **values}
    key = {t.id_col: row[t.id_col], "version": row["version"]}
    keys = ("status", "version", *values.keys())

    # a version that was replaced a moment ago is history: a decision written on it would be lost without a word
    still = {"is_current": True} if row.get("is_current") else {}

    def change() -> None:
        # only from the status that was read, so a decision made in between is never written over
        n = store.update(t.table, values, {**key, **still, "status": row["status"]})
        if n == 0 or (n < 0 and not store.select(t.table, {**key, **mine}, limit=1)):  # -1: it can't say
            lost.append(True)
            raise ChangedMeanwhile

    before = {k: row.get(k) for k in values}

    def undo() -> None:
        if not lost:  # nothing was changed, so what is there now is somebody's decision
            store.update(t.table, before, {**key, **mine})

    lost: list[bool] = []
    # what this change alone leaves behind, down to its time: the same person can decide in two windows
    mine = {k: v for k, v in values.items() if k in _MINE and v is not None}
    logged_change(
        store,
        change,
        actor=actor,
        actor_type=actor_type,
        entity_type=item_type,
        entity_id=row[t.id_col],
        action=action or f"status:{status.value}",
        before={k: row.get(k) for k in keys},  # every field the change overwrites (D-136)
        after={k: after[k] for k in keys if k in after},
        undo=undo,
        approval=approval,
    )
    return after


def set_status_many(
    store: StateStore,
    item_type: str,
    changes: Sequence[tuple[Row, Approval | None]],
    status: Status,
    *,
    actor: str,
    actor_type: ActorType = ActorType.USER,
    extra: Row | None = None,
    each: dict[str, Row] | None = None,
) -> list[Row]:
    """``set_status`` for many items that change the same way, in a handful of statements instead of three per
    item: on a SQL warehouse each one takes about a second, so approving 150 items took a quarter of an hour
    (D-227). The audit log says the same as for one at a time: an ``attempt`` and a ``done`` row per item.
    ``each``: fields that differ per item, by its id; every item has the same ones."""
    t = ITEM_TYPES[item_type]
    own = {str(r[t.id_col]): (each or {}).get(str(r[t.id_col]), {}) for r, _ in changes}
    if transactional(store):
        return [
            set_status(
                store,
                item_type,
                r,
                status,
                actor=actor,
                actor_type=actor_type,
                extra={**(extra or {}), **own[str(r[t.id_col])]},
                approval=a,
            )
            for r, a in changes
        ]
    values: Row = {"status": status.value, **(extra or {})}
    differ = list(dict.fromkeys(k for x in own.values() for k in x))
    keys = ("status", "version", *values.keys(), *differ)
    for r, _ in changes:
        check_transition(r["status"], status)

    def log_rows(outcome: str, after: Callable[[int, Row], Row]) -> list[Row]:
        return [
            _audit_row(
                store,
                actor=actor,
                actor_type=actor_type,
                entity_type=item_type,
                entity_id=str(r[t.id_col]),
                action=f"status:{status.value}",
                before={k: r.get(k) for k in keys},
                after=after(i, r),
                outcome=outcome,
                approval=a if outcome == "attempt" else None,
            )
            for i, (r, a) in enumerate(changes)
        ]

    groups: dict[tuple[int, str], list[Any]] = {}
    for r, _ in changes:
        groups.setdefault((int(r["version"]), str(r["status"])), []).append(r[t.id_col])
    done = [{**r, **values, **own[str(r[t.id_col])]} for r, _ in changes]
    attempts = log_rows("attempt", lambda i, r: {k: done[i][k] for k in keys if k in done[i]})
    store.insert("gaia_audit_log", attempts)
    mine = {k: v for k, v in values.items() if k in _MINE and v is not None}
    sure = True
    try:
        for (version, was), ids in groups.items():  # only from the status that was read, as set_status does
            per_item = {k: ById(t.id_col, {i: own[str(i)].get(k) for i in ids}) for k in differ}
            still = {"is_current": True} if all(r.get("is_current") for r, _ in changes) else {}
            n = store.update(
                t.table, {**values, **per_item}, {t.id_col: ids, "version": version, "status": was, **still}
            )
            sure = sure and n == len(ids)
    except Exception as e:
        said = scrub_error(e, 500)
        try:  # each back to what it was, and only the ones this call changed
            for r, _ in changes:
                store.update(
                    t.table,
                    {k: r.get(k) for k in (*values, *differ)},
                    {t.id_col: r[t.id_col], "version": r["version"], **mine},
                )
        except Exception as ue:  # the failed rows still record the attempts
            log.warning("couldn't undo status:%s on %s %ss: %s", status.value, len(changes), item_type, ue)
        try:
            store.insert(
                "gaia_audit_log",
                log_rows("failed", lambda i, r: {"attempt": attempts[i]["event_id"], "error": said}),
            )
        except Exception as le:
            log.warning("couldn't record the failed status:%s: %s", status.value, le)
        raise
    landed = set(range(len(changes)))
    if not sure:  # someone decided some of them in between: those keep that decision
        there = {
            (r[t.id_col], int(r["version"]))
            for r in store.select(t.table, {t.id_col: [r[t.id_col] for r, _ in changes], **mine})
        }
        landed = {i for i, (r, _) in enumerate(changes) if (r[t.id_col], int(r["version"])) in there}
    try:
        ends = log_rows("done", lambda i, r: {"attempt": attempts[i]["event_id"]})
        if len(landed) < len(changes):
            lost = log_rows(
                "failed", lambda i, r: {"attempt": attempts[i]["event_id"], "error": str(ChangedMeanwhile())}
            )
            ends = [x if i in landed else lost[i] for i, x in enumerate(ends)]
        log_end(store, ends, f"status:{status.value}")
    except Exception as le:  # the changes landed; verify reports the attempts as unconfirmed
        log.warning("couldn't record the done status:%s: %s", status.value, le)
    return [x for i, x in enumerate(done) if i in landed]


def reassign_many(
    store: StateStore, item_type: str, changes: Sequence[tuple[Row, str]], *, role: str, actor: str
) -> int:
    """Hand many items to other people (Delta): one read-back at most, and an ``attempt`` and a ``done`` row per item
    like one at a time. An item whose version or status changed since it was read stays as it is now."""
    if not changes:
        return 0
    t = ITEM_TYPES[item_type]
    ids = [str(r[t.id_col]) for r, _ in changes]

    def log_rows(outcome: str, after: Callable[[int], Row]) -> list[Row]:
        return [
            _audit_row(
                store,
                actor=actor,
                actor_type=ActorType.USER,
                entity_type=item_type,
                entity_id=ids[i],
                action="reassign",
                before={"assigned_to": r["assigned_to"], "assigned_role": r["assigned_role"]},
                after=after(i),
                outcome=outcome,
            )
            for i, (r, _) in enumerate(changes)
        ]

    notes = {
        i: asked_note(r.get("review_note"), actor, to, None) for i, (r, to) in zip(ids, changes, strict=True)
    }
    attempts = log_rows("attempt", lambda i: {"assigned_to": changes[i][1], "assigned_role": role})
    store.insert("gaia_audit_log", attempts)

    def ended(i: int, error: str | None = None) -> Row:
        return {"attempt": attempts[i]["event_id"], **({"error": error} if error else {})}

    groups: dict[tuple[int, str, str], list[str]] = {}
    for i, (r, to) in zip(ids, changes, strict=True):
        groups.setdefault((int(r["version"]), str(r["status"]), to), []).append(i)
    sure = True
    try:
        for (version, was, to), some in groups.items():
            n = store.update(
                t.table,
                {
                    "assigned_to": to,
                    "assigned_role": role,
                    "review_note": ById(t.id_col, {i: notes[i] for i in some}),
                },
                {t.id_col: some, "version": version, "status": was},
            )
            sure = sure and n == len(some)
    except Exception as e:
        said = scrub_error(e, 500)
        try:
            store.insert("gaia_audit_log", log_rows("failed", lambda i: ended(i, said)))
        except Exception as le:
            log.warning("couldn't record the failed reassign of %s %ss: %s", len(changes), item_type, le)
        raise
    landed = set(range(len(changes)))
    if not sure:  # someone decided some of them in between
        there = get_current_many(store, item_type, ids)
        landed = {i for i, x in enumerate(ids) if (there.get(x) or {}).get("review_note") == notes[x]}
    done = log_rows("done", ended)
    lost = (
        log_rows("failed", lambda i: ended(i, str(ChangedMeanwhile())))
        if len(landed) < len(changes)
        else done
    )
    log_end(store, [x if i in landed else lost[i] for i, x in enumerate(done)], "reassign")
    return len(landed)


def set_fields(
    store: StateStore,
    item_type: str,
    row: Row,
    values: Row,
    *,
    actor: str,
    actor_type: ActorType | str = ActorType.SERVICE,
    action: str,
) -> Row:
    """Change fields of one item version in place, with their before values (D-136). No-op when unchanged."""
    t = ITEM_TYPES[item_type]
    changed = {k: v for k, v in values.items() if row.get(k) != v}
    if not changed:
        return row
    key = {t.id_col: row[t.id_col], "version": row["version"]}
    logged_change(
        store,
        lambda: store.update(t.table, changed, key),
        actor=actor,
        actor_type=actor_type,
        entity_type=item_type,
        entity_id=str(row[t.id_col]),
        action=action,
        before={"version": row["version"], **{k: row.get(k) for k in changed}},
        after={"version": row["version"], **changed},
    )
    return {**row, **changed}


def unchanged(store: StateStore, item_type: str, row: Row) -> bool:
    """Whether the item is still as ``row`` was read: that version is the current one, with that status.

    A job looks again with this right before it writes an approved item to the platform (D-283). It reads its
    list once and may reach an item minutes later, after someone retired it or took the approval back."""
    return bool(unchanged_many(store, item_type, [row]))


def unchanged_many(store: StateStore, item_type: str, rows: Sequence[Row]) -> list[Row]:
    """The ones of ``rows`` that are still as they were read (``unchanged``), found in one read."""
    if not rows:
        return []
    t = ITEM_TYPES[item_type]
    ids = [r[t.id_col] for r in rows]
    there = store.select(t.table, {t.id_col: ids if len(ids) > 1 else ids[0], "is_current": True})
    now = {(str(r[t.id_col]), int(r["version"])): r["status"] for r in there}
    return [r for r in rows if now.get((str(r[t.id_col]), int(r["version"]))) == r["status"]]


WRITTEN_BEFORE = (
    "Gaia had already written this version when the item was changed, so it is recorded as written."
)


def set_published(store: StateStore, item_type: str, row: Row, *, actor: str, extra: Row) -> Row:
    """Mark the version a job has just written to the platform as published, with what it wrote (``extra``).

    The write is done, so its record is always kept (D-283). Someone may have decided or replaced the item
    while the job wrote. That stands: the item stays as they left it, and the version that was written says
    that it was, as history, the way it would if the write had ended a moment earlier. Without the record
    Gaia took its own write for someone else's the next time it looked: it reported a change made outside
    Gaia, kept "a comment Gaia didn't write", and left in the catalog what an undone approval takes away."""
    try:
        return set_status(
            store, item_type, row, Status.PUBLISHED, actor=actor, actor_type=ActorType.SERVICE, extra=extra
        )
    except ChangedMeanwhile:
        return _written_before(store, item_type, row, actor, extra)


def set_published_many(
    store: StateStore,
    item_type: str,
    rows: Sequence[Row],
    *,
    actor: str,
    extra: Row,
    each: dict[str, Row] | None = None,
) -> list[Row]:
    """``set_published`` for many items written together, in the few statements of ``set_status_many``."""
    t = ITEM_TYPES[item_type]
    own = {str(r[t.id_col]): {**extra, **(each or {}).get(str(r[t.id_col]), {})} for r in rows}
    if transactional(store):
        return [set_published(store, item_type, r, actor=actor, extra=own[str(r[t.id_col])]) for r in rows]
    done = set_status_many(
        store,
        item_type,
        [(r, None) for r in rows],
        Status.PUBLISHED,
        actor=actor,
        actor_type=ActorType.SERVICE,
        extra=extra,
        each=each,
    )
    landed = {str(d[t.id_col]) for d in done}
    for r in rows:
        if str(r[t.id_col]) not in landed:
            done.append(_written_before(store, item_type, r, actor, own[str(r[t.id_col])]))
    return done


def _written_before(store: StateStore, item_type: str, row: Row, actor: str, extra: Row) -> Row:
    """The record of a write whose item was decided or replaced while the job wrote (``set_published``)."""
    t = ITEM_TYPES[item_type]
    key = {t.id_col: row[t.id_col], "version": row["version"]}
    with audit_context.bind(reason=WRITTEN_BEFORE):
        for _ in range(3):
            there = store.select(t.table, key, limit=1)
            if not there:  # no such version: nothing can hold the record
                raise ChangedMeanwhile
            now = there[0]
            if now["status"] == Status.PUBLISHED.value:
                return now  # another run wrote the same version and recorded it
            if now["status"] != row["status"]:
                # A job marked this version as replaced: the status says so, and the fields what was written.
                return set_fields(store, item_type, now, extra, actor=actor, action="written_before_change")
            try:  # a newer version replaced it, and nobody decided on this one: published, as history
                return set_status(
                    store,
                    item_type,
                    now,
                    Status.PUBLISHED,
                    actor=actor,
                    actor_type=ActorType.SERVICE,
                    extra=extra,
                )
            except ChangedMeanwhile:
                continue  # changed again between the read and the write: look once more
    raise ChangedMeanwhile


def _lineage_of(t: ItemType, previous: Row | None) -> ai_lineage.Lineage:
    return ai_lineage.Lineage(
        ai_lineage.current(),
        ai_lineage.ref(t.name, previous[t.id_col], previous["version"])
        if previous
        else ai_lineage.derived_source(),
    )


def _number(t: ItemType, previous: Row | None, new_row: Row) -> None:
    """Make ``new_row`` the version after ``previous``, or the first one of its item."""
    if previous is not None:
        new_row[t.id_col] = previous[t.id_col]
        new_row["version"] = int(previous["version"]) + 1
    else:
        if new_row.get(t.id_col) is None:  # not given, or given as nothing
            new_row[t.id_col] = new_id()
        new_row["version"] = 1
    new_row["is_current"] = True


def add_version(
    store: StateStore,
    item_type: str,
    previous: Row | None,
    new_row: Row,
    *,
    actor: str,
    actor_type: ActorType | str,
    action: str,
    approval: Approval | None = None,
    lineage: ai_lineage.Lineage | None = None,
) -> Row:
    """Insert ``new_row`` as the current version; the previous current version stays as history.

    One version of an item is one row (D-242). Whoever read the item before someone else saved this version
    (two jobs that draft the same rule, two people who change one item) gets ``ChangedMeanwhile``, and
    nothing of theirs is saved: the insert is one statement that looks and inserts, and of two at the same
    moment the store lets one in. The audit log keeps the attempt and that it failed.

    Lineage (D-132): by default the AI call of the enclosing ``drafted_by`` block, and the previous version
    this one was derived from."""
    t = ITEM_TYPES[item_type]
    lineage = lineage or _lineage_of(t, previous)
    _number(t, previous, new_row)
    item = {t.id_col: new_row[t.id_col]}
    ended = [-1]  # how many rows this call stopped being the current one; -1: the store didn't say

    def apply() -> None:
        if previous is not None:
            # Only the version that was read, as it was read: a newer one that someone else saved meanwhile stays
            # current, and so does a decision made on this one.
            key = {**item, "version": previous["version"], "is_current": True}
            ended[0] = store.update(t.table, {"is_current": False}, {**key, "status": previous["status"]})
            if ended[0] != 1:  # -1: the store can't say
                if _decided_since(store, t, previous):
                    ended[0] = 0
                    raise ChangedMeanwhile
                if ended[0] == 0:
                    ended[0] = store.update(t.table, {"is_current": False}, key)
        if not store.insert_if_absent(t.table, new_row, (t.id_col, "version")):
            raise ChangedMeanwhile

    def undo() -> None:
        # Back to what it was, but only what this call itself ended, and only while the item has no current
        # version: beside someone else's, the old one would be a second.
        if previous is None or ended[0] == 0:
            return
        if store.select(t.table, {**item, "is_current": True}, limit=1):
            return
        store.update(t.table, {"is_current": True}, {**item, "version": previous["version"]})

    logged_change(
        store,
        apply,
        actor=actor,
        actor_type=actor_type,
        entity_type=item_type,
        entity_id=new_row[t.id_col],
        action=action,
        before={"version": previous["version"], "status": previous["status"]} if previous else None,
        after={k: v for k, v in new_row.items() if k not in _NOT_AUDITED},
        undo=undo,
        approval=approval,
        lineage=lineage,
    )
    return new_row


# Versions saved as one: at most what a store writes in one statement, so a batch goes in whole or not at all.
TOGETHER = 100


def add_versions(
    store: StateStore,
    item_type: str,
    changes: Sequence[tuple[Row | None, Row]],
    *,
    actor: str,
    actor_type: ActorType | str,
    action: str,
) -> list[bool]:
    """``add_version`` for many items, each (previous version or None, new row), in a handful of statements
    instead of three or four per item: a warehouse takes about a second for each, so saving the first drafts of
    14 tables took most of 40 minutes (D-246).

    Returns, for each, whether it was saved. Where ``add_version`` raises ``ChangedMeanwhile`` this says False:
    that item keeps what the other one saved, and the rest go in. The audit log says the same as for one at a
    time: an ``attempt`` and a ``done`` or ``failed`` row per item."""
    t = ITEM_TYPES[item_type]
    if not changes:
        return []
    if transactional(store):
        saved = []
        for previous, row in changes:
            try:
                add_version(
                    store, item_type, previous, row, actor=actor, actor_type=actor_type, action=action
                )
                saved.append(True)
            except ChangedMeanwhile:
                saved.append(False)
        return saved
    if len(changes) > TOGETHER:
        done = []
        for start in range(0, len(changes), TOGETHER):
            part = changes[start : start + TOGETHER]
            done += add_versions(store, item_type, part, actor=actor, actor_type=actor_type, action=action)
        return done
    for previous, row in changes:
        _number(t, previous, row)
    ids = [str(row[t.id_col]) for _, row in changes]
    if len(set(ids)) < len(ids):
        raise ValueError(f"{item_type}: the same item is in one batch twice")

    def log_row(i: int, outcome: str, after: Row) -> Row:
        previous = changes[i][0]
        return _audit_row(
            store,
            actor=actor,
            actor_type=actor_type,
            entity_type=item_type,
            entity_id=ids[i],
            action=action,
            before={"version": previous["version"], "status": previous["status"]} if previous else None,
            after=after,
            outcome=outcome,
            lineage=_lineage_of(t, previous) if outcome == "attempt" else None,
        )

    attempts = [
        log_row(i, "attempt", {k: v for k, v in row.items() if k not in _NOT_AUDITED})
        for i, (_, row) in enumerate(changes)
    ]
    store.insert("gaia_audit_log", attempts)

    def put_back(which: Sequence[int]) -> None:
        """The version each of these ended is current again, unless someone else's is by now."""
        ended = {ids[i]: p["version"] for i in which if (p := changes[i][0]) is not None}
        if not ended:
            return
        there = get_current_many(store, item_type, list(ended))
        for iid, version in ended.items():
            if iid not in there and iid not in not_ours:
                store.update(t.table, {"is_current": True}, {t.id_col: iid, "version": version})

    not_ours: set[str] = set()  # items whose version that was read wasn't the current one any more
    try:
        by_version: dict[tuple[int, str], list[str]] = {}
        for i, (previous, _) in enumerate(changes):
            if previous is not None:
                by_version.setdefault((int(previous["version"]), str(previous["status"])), []).append(ids[i])
        decided: set[str] = set()  # a person decided it since it was read: that stands
        for (version, was), some in by_version.items():  # only the version that was read, as add_version does
            at = {t.id_col: some, "version": version}
            there = {str(r[t.id_col]): r for r in store.select(t.table, {**at, "is_current": True})}
            not_ours |= set(some) - set(there)
            free = [was, *_BY_JOBS]  # see _decided_since
            ours = [i for i in there if there[i]["status"] in free]
            if ours:
                key = {**at, t.id_col: sorted(ours), "is_current": True, "status": free}
                store.update(t.table, {"is_current": False}, key)
            left = store.select(
                t.table, {**at, "is_current": True}
            )  # decided before or during that statement
            decided |= {str(r[t.id_col]) for r in left}
            not_ours |= decided
        going = [i for i in range(len(changes)) if ids[i] not in decided]
        went = (
            store.insert_absent(t.table, [changes[i][1] for i in going], (t.id_col, "version"))
            if going
            else []
        )
        ok_ = dict(zip(going, went, strict=True))
        saved = [bool(ok_.get(i)) for i in range(len(changes))]
    except Exception as e:
        said = scrub_error(e, 500)
        try:
            put_back(range(len(changes)))
        except Exception as ue:  # the failed rows still record the attempts
            log.warning("couldn't undo %s on %s %ss: %s", action, len(changes), item_type, ue)
        try:
            failed = [
                log_row(i, "failed", {"attempt": a["event_id"], "error": said})
                for i, a in enumerate(attempts)
            ]
            store.insert("gaia_audit_log", failed)
        except Exception as le:
            log.warning("couldn't record the failed %s: %s", action, le)
        raise
    lost = [i for i, ok in enumerate(saved) if not ok]
    if lost:
        try:
            put_back(lost)
        except Exception as ue:
            log.warning("couldn't undo %s on %s %ss: %s", action, len(lost), item_type, ue)
    try:
        ends = [
            log_row(i, "done", {"attempt": a["event_id"]})
            if saved[i]
            else log_row(i, "failed", {"attempt": a["event_id"], "error": str(ChangedMeanwhile())})
            for i, a in enumerate(attempts)
        ]
        log_end(store, ends, action)
    except Exception as le:  # the changes landed; verify reports the attempts as unconfirmed
        log.warning("couldn't record the done %s: %s", action, le)
    return saved


def asked_note(before: Any, by: str, to: str, question: str | None) -> str:
    """The review note after ``by`` asks ``to`` to decide: who asked, whom, and what they want to know (D-258)."""
    line = f"[{now():%Y-%m-%d %H:%M} {by}] To {to}: {(question or '').strip() or 'Can you decide this one?'}"
    return f"{before}\n{line}" if before else line


def answered_note(before: Any, by: str, to: str, answer: str) -> str:
    """The review note after ``by`` answered ``to`` in words (D-261)."""
    line = f"[{now():%Y-%m-%d %H:%M} {by}] Answer to {to}: {answer.strip()}"
    return f"{before}\n{line}" if before else line


def handed_on(row: Mapping[str, Any], me: Collection[str]) -> bool:
    """Whether one of ``me`` asked the person it is assigned to now, so it waits for that person and not for them."""
    note, to = str(row.get("review_note") or "").lower(), str(row.get("assigned_to") or "").lower()
    return bool(to) and to not in me and any(f" {who}] to {to}: " in note for who in me)
