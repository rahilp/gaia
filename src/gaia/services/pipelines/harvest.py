"""Harvest (spec 12.10): each finished pipeline update becomes a ``gaia_pipeline_runs`` row, its expectation
metrics become Quality results with run id ``pipe:<update_id>``, and failures and cost become incidents.

Idempotent by update id; updates still running are picked up next time. Never stops or changes a pipeline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from gaia.domain.enums import ActorType
from gaia.domain.pipelines import DeployedRef, PipelineEvent, PipelineSpec, UpdateStatus
from gaia.domain.scrub import scrub_error
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.pipelines import cost
from gaia.services.pipelines.checks import PIPE_PREFIX
from gaia.services.pipelines.draft import load_spec, running_spec
from gaia.services.pipelines.release import TERMINAL, deployed

INCIDENTS = "gaia_dq_incidents"  # Quality's table; without Quality, incidents go to the audit log only
CAP_LEVELS = (0.8, 1.0)


@dataclass
class HarvestStats:
    runs: int = 0
    results: int = 0
    incidents: list[str] = field(default_factory=list)  # kinds raised
    skipped_running: int = 0
    errors: list[str] = field(default_factory=list)


def run_id(env: str, update_id: str) -> str:
    return f"{env}:{update_id}"


def harvest(g: Gaia, pid: str, *, actor: str = "gaia:pipe-harvest") -> HarvestStats:
    stats = HarvestStats()
    if g.pipeline_ops is None:
        stats.errors.append("no pipeline operations adapter")
        return stats
    spec = load_spec(g, pid)
    done = {str(r["run_id"]) for r in g.store.select("gaia_pipeline_runs", {"pipeline_id": pid})}
    for env, ref in deployed(g, pid).items():
        try:
            events = g.pipeline_ops.events(ref)
        except Exception as err:  # event log not readable: "not measured", never zero (12.16)
            stats.errors.append(f"{env}: event log not readable ({str(err)[:160]})")
            continue
        runs = running_spec(g, pid, env)  # a newer version that waits can have other tables
        by: dict[str, list[PipelineEvent]] = {}
        for e in events:
            if e.update_id:
                by.setdefault(e.update_id, []).append(e)
        fine = _last_fine(by)
        for uid, evs in by.items():
            if run_id(env, uid) in done:
                continue
            if not ref.platform_id.startswith("job:") and _validate_only(evs):
                continue
            try:
                st = g.pipeline_ops.update_status(ref, uid)
            except Exception as err:  # Databricks forgets updates that its event log still has
                known = _from_events(uid, evs)
                if known is None:
                    stats.errors.append(f"{env}: update {uid} can't be read ({str(err)[:160]})")
                    continue
                st = known
            if st.state not in TERMINAL:
                stats.skipped_running += 1
                continue
            if not _is_run(evs) and not ref.platform_id.startswith("job:"):
                continue  # nothing ran
            over = fine is not None and evs[0].timestamp < fine  # a later run went well: nothing to fix
            _record(g, runs, ref, st, evs, stats, actor=actor, over=over)
    _cost_cap(g, spec, stats, actor=actor)
    return stats


def _validate_only(evs: list[PipelineEvent]) -> bool:
    return any(e.event_type == "create_update" and e.details.get("validate_only") for e in evs)


def _last_fine(by: dict[str, list[PipelineEvent]]) -> datetime | None:
    """When the last update that finished well began."""
    began = [
        evs[0].timestamp
        for uid, evs in by.items()
        if _is_run(evs)
        and not _validate_only(evs)
        and (st := _from_events(uid, evs))
        and st.state == "COMPLETED"
    ]
    return max(began, default=None)


def _from_events(uid: str, evs: list[PipelineEvent]) -> UpdateStatus | None:
    """How an update ended, by the event log alone; None when the log doesn't say."""
    for e in reversed(evs):
        if e.event_type == "update_progress" and e.details.get("state") in TERMINAL:
            return UpdateStatus(
                update_id=uid, state=e.details["state"], started_at=evs[0].timestamp, ended_at=e.timestamp
            )
    return None


def _is_run(evs: list[PipelineEvent]) -> bool:
    return any(e.event_type == "flow_progress" for e in evs) or any(
        e.event_type == "update_progress" and e.details.get("state") == "FAILED" for e in evs
    )


def _record(
    g: Gaia,
    spec: PipelineSpec,
    ref: DeployedRef,
    st: UpdateStatus,
    evs: list[PipelineEvent],
    stats: HarvestStats,
    *,
    actor: str,
    over: bool = False,
) -> None:
    quarantine = {d.quarantine_name() for d in spec.datasets if d.quarantine}
    aside = {d.name: d.quarantine_name() for d in spec.datasets if d.quarantine}
    writes = {f.name: d.name for d in spec.datasets for f in d.flows}  # a flow's own name -> its table
    datasets: dict[str, dict[str, Any]] = {}
    exp_stats: list[dict[str, Any]] = []
    for e in evs:
        fp = e.details.get("flow_progress") if e.event_type == "flow_progress" else None
        if not fp or not e.dataset:
            continue
        name = writes.get(e.dataset, e.dataset)
        m = fp.get("metrics") or {}
        dq = fp.get("data_quality") or {}
        cur = datasets.setdefault(name, {"rows": 0, "upserted": 0, "deleted": 0, "dropped": 0})
        cur["rows"] += int(m.get("num_output_rows") or 0)
        cur["upserted"] += int(m.get("num_upserted_rows") or m.get("num_output_rows") or 0)
        cur["deleted"] += int(m.get("num_deleted_rows") or 0)
        cur["dropped"] += int(dq.get("dropped_records") or 0)
        exp_stats += [{**x, "dataset": x.get("dataset") or name} for x in dq.get("expectations") or []]
    published = {d.name for d in spec.published() if d.layer not in ("validation", "quarantine")}
    started = st.started_at or min((e.timestamp for e in evs), default=None)
    ended = st.ended_at or max((e.timestamp for e in evs), default=None)
    errors = [e.message for e in evs if e.level == "ERROR"]
    est = cost.estimate(g, spec)
    row = {
        "run_id": run_id(ref.env, st.update_id),
        "pipeline_id": spec.pipeline_id,
        "env": ref.env,
        "update_id": st.update_id,
        "state": st.state,
        "started_at": started,
        "ended_at": ended,
        "duration_s": (ended - started).total_seconds() if started and ended else None,
        "full_refresh_json": items.dumps(st.full_refresh),
        "datasets_json": items.dumps(datasets),
        "rows_upserted": sum(v["upserted"] for k, v in datasets.items() if k in published),
        "rows_deleted": sum(v["deleted"] for k, v in datasets.items() if k in published),
        # Databricks counts a row as dropped that Gaia keeps in the table beside it: it is said once, as kept aside
        "rows_dropped": sum(
            max(0, v["dropped"] - datasets.get(aside.get(k, ""), {}).get("rows", 0))
            for k, v in datasets.items()
        ),
        "rows_quarantined": sum(v["rows"] for k, v in datasets.items() if k in quarantine),
        "cost_estimate": round(est["dbu_per_update"] * est["dbu_price"], 4),
        "cost_measured": 0,
        "error": scrub_error(st.error or (errors[0] if errors else None)) or None,  # D-121
        "harvested_at": items.now(),
    }
    g.store.insert("gaia_pipeline_runs", [row])
    stats.runs += 1
    stats.results += _results(g, spec, st.update_id, exp_stats)
    if st.state == "FAILED" and not over:
        target = next((d.target for d in spec.published() if d.target), spec.pipeline_id)
        _incident(
            g,
            stats,
            actor=actor,
            run=row["run_id"],
            asset=str(target),
            kind="pipeline_failed",
            key=spec.pipeline_id,
            summary=f"Pipeline {spec.name} ({ref.env}) failed: {row['error'] or 'see the event log'}",
            cause="An expectation set to fail, a source change, or a platform error stopped the update.",
            action="Open the pipeline's event log, fix the cause, then run it again from GAIA.",
        )


def _results(g: Gaia, spec: PipelineSpec, uid: str, exp_stats: list[dict[str, Any]]) -> int:
    """Expectations that carry a Quality rule id become results, so scores and monitoring work unchanged."""
    if not g.store.table_exists("gaia_dq_results"):
        return 0
    from gaia.services.quality.compiler import DIMENSION
    from gaia.services.quality.rules import spec_from_row

    by_name = {(d.name, e.name): (d, e) for d in spec.datasets for e in d.expectations if e.rule_id}
    rules = {str(r["rule_id"]): r for r in g.store.select("gaia_dq_rules", {"is_current": True})}
    now = items.now()
    rows: list[dict[str, Any]] = []
    per_asset: dict[str, dict[str, tuple[int, int]]] = {}
    for x in exp_stats:
        hit = by_name.get((x["dataset"], x["name"]))
        if not hit:
            continue
        d, e = hit
        rule = rules.get(str(e.rule_id))
        asset = str(rule["asset_id"]) if rule else str(d.target or "")
        checked = int(x.get("passed_records", 0)) + int(x.get("failed_records", 0))
        failed = int(x.get("failed_records", 0))
        if not checked:
            continue  # no new rows this update: nothing was checked
        rows.append(
            {
                "run_id": PIPE_PREFIX + uid,
                "rule_id": e.rule_id,
                "rule_version": e.rule_version or (rule or {}).get("version") or 0,
                "asset_id": asset,
                "evaluated_at": now,
                "rows_checked": checked,
                "rows_failed": failed,
                "fail_rate": round(failed / checked, 6) if checked else 0.0,
                "passed": failed == 0,
                "metric_value": None,
                "samples_json": json.dumps({"source": f"pipeline expectation {d.name}.{e.name}"}),
            }
        )
        if rule:
            dim = DIMENSION.get(spec_from_row(rule).type) or "validity"
            acc = per_asset.setdefault(asset, {})
            c, f = acc.get(dim, (0, 0))
            acc[dim] = (c + checked, f + failed)
    if rows:
        g.store.insert("gaia_dq_results", rows)
    weights = g.cfg.quality.score_weights
    for asset, dims in per_asset.items():
        scores: dict[str, Any] = {d: round(1 - f / c, 6) if c else None for d, (c, f) in dims.items()}
        present = {d: v for d, v in scores.items() if v is not None and weights.get(d, 0) > 0}
        total = sum(weights[d] for d in present)
        scores["overall"] = (
            round(sum(weights[d] * v for d, v in present.items()) / total, 6) if total else None
        )
        g.store.insert(
            "gaia_dq_scores", [{"run_id": PIPE_PREFIX + uid, "asset_id": asset, "scored_at": now, **scores}]
        )
    return len(rows)


def _month(ts: Any) -> str:
    return (ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))).strftime("%Y-%m")


def _cost_cap(g: Gaia, spec: PipelineSpec, stats: HarvestStats, *, actor: str) -> None:
    """Soft cap (decision 6): incidents at 80% and 100% of the month's cap; the pipeline keeps running."""
    cur = items.get_current(g.store, "pipeline", spec.pipeline_id)
    cap = float((cur or {}).get("monthly_cost_alert") or g.cfg.pipelines.monthly_cost_alert)
    if cap <= 0:
        return
    month = items.now().strftime("%Y-%m")
    runs = [
        r
        for r in g.store.select("gaia_pipeline_runs", {"pipeline_id": spec.pipeline_id})
        if r.get("started_at") and _month(r["started_at"]) == month
    ]
    spent = sum(float(r.get("cost_estimate") or 0) for r in runs)
    raised = {
        str(a["action"])
        for a in g.store.select(
            "gaia_audit_log", {"entity_type": "pipeline_cost", "entity_id": spec.pipeline_id}
        )
    }
    for level in CAP_LEVELS:
        key = f"cost_cap:{month}:{int(level * 100)}"
        if spent < cap * level or key in raised:
            continue
        refreshes = sum(1 for r in runs if items.loads(r.get("full_refresh_json"), []))
        heavy = _heavy(runs)
        _incident(
            g,
            stats,
            actor=actor,
            run=f"cost:{spec.pipeline_id}:{month}",
            asset=spec.pipeline_id,
            kind="cost_cap",
            key=key,
            summary=(
                f"{spec.name} has used an estimated ${spent:,.2f} of its ${cap:,.0f} monthly cap "
                f"({spent / cap:.0%}) in {month}. It keeps running."
            ),
            cause=(
                f"{len(runs)} updates this month on schedule {spec.schedule}"
                + (f", {refreshes} with a full refresh" if refreshes else "")
                + (f"; heaviest dataset: {heavy}" if heavy else "")
                + "."
            ),
            action="Run it less often, avoid full refreshes, or raise the cap in Settings → Modules → Pipelines.",
            detected=spent,
            baseline=cap,
        )
        items.audit(
            g.store,
            actor=actor,
            actor_type=ActorType.SERVICE,
            entity_type="pipeline_cost",
            entity_id=spec.pipeline_id,
            action=key,
            after={"spent": spent, "cap": cap},
        )


def _heavy(runs: list[dict[str, Any]]) -> str | None:
    tot: dict[str, int] = {}
    for r in runs:
        for k, v in (items.loads(r.get("datasets_json"), {}) or {}).items():
            tot[k] = tot.get(k, 0) + int(v.get("rows") or 0)
    return max(tot, key=lambda k: tot[k]) if tot else None


def _incident(
    g: Gaia,
    stats: HarvestStats,
    *,
    actor: str,
    run: str,
    asset: str,
    kind: str,
    key: str,
    summary: str,
    cause: str,
    action: str,
    detected: float | None = None,
    baseline: float | None = None,
) -> None:
    inc = {
        "incident_id": items.new_id(),
        "run_id": run,
        "asset_id": asset,
        "rule_id": key,
        "kind": kind,
        "detected_value": detected,
        "baseline_value": baseline,
        "z_score": None,
        "summary": summary,
        "likely_cause": cause,
        "suggested_action": action,
        "status": "open",
        "assignee": g.admin_principal(),
        "opened_at": items.now(),
        "closed_at": None,
    }
    if g.store.table_exists(INCIDENTS):
        g.store.insert(INCIDENTS, [inc])
        from gaia.services.quality.notify import notify_incident

        try:
            notify_incident(g, inc)
        except Exception as e:  # a webhook problem never fails the harvest
            stats.errors.append(f"notify: {str(e)[:120]}")
    items.audit(
        g.store,
        actor=actor,
        actor_type=ActorType.SERVICE,
        entity_type="pipeline_incident",
        entity_id=str(inc["incident_id"]),
        action=f"open:{kind}",
        after=inc,
    )
    stats.incidents.append(kind)
