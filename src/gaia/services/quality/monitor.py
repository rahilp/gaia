"""``gaia-dq-monitor`` (spec 9.7): statistical detection (no model), then a plain-English explanation per
incident from the model, then a notification."""

from __future__ import annotations

import json
import logging
import statistics
from dataclasses import dataclass, field
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.assets import AssetRef
from gaia.domain.contracts import IncidentExplanation
from gaia.domain.enums import ActorType
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway
from gaia.llm.templates import render, versioned
from gaia.services import items
from gaia.services.container import Gaia
from gaia.services.context import APPROVED
from gaia.services.masking import Sensitivity, mask_rule_params
from gaia.services.ownership import owner_for
from gaia.services.quality.drafting import DraftStats, manual_drafts, propose
from gaia.services.quality.executor import STAT_PREFIX
from gaia.services.quality.notify import notify_incident
from gaia.services.quality.problem_words import say
from gaia.services.quality.run import CHECK_PREFIX

log = logging.getLogger(__name__)

PURPOSE = "dq_incident_explain"
RATE_METRICS = {"null_pct", "fail_rate"}
# Scale floors keep a perfectly stable history (MAD = 0) from turning tiny moves into huge z-scores.
RATE_ABS_FLOOR = 0.005  # half a percentage point
COUNT_REL_FLOOR = 0.05
COUNT_ABS_FLOOR = 1.0
METRIC_LABEL = {
    "null_pct": "share of blank (null) values",
    "distinct": "number of distinct values",
    "row_count": "row count",
    "fail_rate": "share of rows failing the rule",
}


@dataclass
class Candidate:
    asset_id: str
    column: str | None
    key: str  # rule_id or stat:<metric>[:<column>]
    metric: str
    kind: str  # anomaly | rule_flip | schema_change
    latest: float | None
    baseline: float | None
    z: float | None
    history: list[dict[str, Any]] = field(default_factory=list)
    rule: dict[str, Any] | None = None
    schema_changes: list[str] = field(default_factory=list)


@dataclass
class MonitorStats:
    assets: int = 0
    candidates: int = 0
    incidents: int = 0
    already_open: int = 0
    explained: int = 0
    explain_failed: int = 0
    rules_proposed: int = 0
    corrections: int = 0  # drafted from what a model read in values the rules alone don't settle (D-209)
    notified: int = 0
    llm_calls: int = 0
    errors: list[str] = field(default_factory=list)


def robust_z(latest: float, history: list[float], metric: str) -> tuple[float, float]:
    med = statistics.median(history)
    mad = statistics.median([abs(h - med) for h in history])
    if metric in RATE_METRICS:
        scale = max(1.4826 * mad, RATE_ABS_FLOOR)
    else:
        scale = max(1.4826 * mad, COUNT_REL_FLOOR * abs(med), COUNT_ABS_FLOOR)
    return (latest - med) / scale, med


def _runs(g: Gaia, asset_id: str) -> list[tuple[str, dict[str, dict[str, Any]]]]:
    """Runs for one asset, newest first: (run_id, {rule_id: result row}). Pipeline checks excluded."""
    by_run: dict[str, dict[str, dict[str, Any]]] = {}
    at: dict[str, str] = {}
    for r in g.store.select("gaia_dq_results", {"asset_id": asset_id}):
        rid = str(r["run_id"])
        if rid.startswith(CHECK_PREFIX):
            continue
        by_run.setdefault(rid, {})[str(r["rule_id"])] = r
        at[rid] = max(at.get(rid, ""), str(r["evaluated_at"]))
    return sorted(by_run.items(), key=lambda kv: at[kv[0]], reverse=True)


def _metric_of(key: str) -> tuple[str, str | None]:
    if key.startswith(STAT_PREFIX):
        parts = key[len(STAT_PREFIX) :].split(":", 1)
        return parts[0], parts[1] if len(parts) > 1 else None
    return "fail_rate", None


def detect(g: Gaia, asset_id: str, run_id: str) -> list[Candidate]:
    q = g.cfg.quality
    runs = _runs(g, asset_id)
    idx = next((i for i, (rid, _) in enumerate(runs) if rid == run_id), None)
    if idx is None:
        return []
    current = runs[idx][1]
    past = runs[idx + 1 : idx + 1 + q.anomaly_window_runs]
    out: list[Candidate] = []
    rules = {
        str(r["rule_id"]): r
        for r in g.store.select("gaia_dq_rules", {"asset_id": asset_id, "is_current": True})
    }
    for key, row in current.items():
        metric, column = _metric_of(key)
        if metric == "schema":
            if past and STAT_PREFIX + "schema" in past[0][1]:
                before = json.loads(past[0][1][STAT_PREFIX + "schema"]["samples_json"] or "{}")
                now = json.loads(row["samples_json"] or "{}")
                changes = [f"new column {c} ({t})" for c, t in now.items() if c not in before]
                changes += [f"dropped column {c}" for c in before if c not in now]
                changes += [
                    f"column {c} changed type {before[c]} -> {t}"
                    for c, t in now.items()
                    if c in before and before[c] != t
                ]
                if changes:
                    out.append(
                        Candidate(
                            asset_id,
                            None,
                            key,
                            "schema",
                            "schema_change",
                            None,
                            None,
                            None,
                            schema_changes=changes,
                        )
                    )
            continue
        value = row["metric_value"] if metric != "fail_rate" else row["fail_rate"]
        if value is None:
            continue
        hist = [(p[0], p[1][key]) for p in past if key in p[1]]
        hist_vals = [
            float(h["metric_value"] if metric != "fail_rate" else h["fail_rate"])
            for _, h in hist
            if (h["metric_value"] if metric != "fail_rate" else h["fail_rate"]) is not None
        ]
        rule = rules.get(key)
        if rule is not None:
            column = rule.get("column_name")
        cand = Candidate(
            asset_id,
            column,
            key,
            metric,
            "anomaly",
            float(value),
            None,
            None,
            history=[
                {
                    "run_id": rid,
                    "at": str(h["evaluated_at"]),
                    "value": h["metric_value"] if metric != "fail_rate" else h["fail_rate"],
                }
                for rid, h in hist[: q.anomaly_window_runs]
            ],
            rule=rule,
        )
        flagged = False
        if len(hist_vals) >= q.monitor_min_history:
            z, med = robust_z(float(value), hist_vals, metric)
            cand.z, cand.baseline = round(z, 2), med
            one_sided = metric in RATE_METRICS
            if (z >= q.anomaly_z) if one_sided else (abs(z) >= q.anomaly_z):
                flagged = True
        if (
            metric == "fail_rate"
            and hist
            and hist[0][1].get("passed") in (True, 1)
            and row["passed"] in (False, 0)
        ):
            cand.kind = "rule_flip" if not flagged else "anomaly"
            if cand.baseline is None:
                cand.baseline = float(hist[0][1]["fail_rate"] or 0)
            flagged = True
        if flagged:
            out.append(cand)
    return out


def group(cands: list[Candidate]) -> list[Candidate]:
    """One incident per asset and column per run: keep the strongest signal."""
    best: dict[tuple[str, str], Candidate] = {}
    for c in cands:
        k = (c.asset_id, (c.column or c.key).lower())
        strength = abs(c.z or 0) + (1000 if c.kind == "schema_change" else 0)
        if k not in best or strength > abs(best[k].z or 0):
            best[k] = c
    return list(best.values())


def _table_name(g: Gaia, asset_id: str) -> str:
    rows = g.store.select("gaia_table_meanings", {"asset_id": asset_id, "is_current": True})
    names = [str(r["business_name"]) for r in rows if r["status"] in APPROVED and r.get("business_name")]
    return names[0] if names else asset_id.rsplit(".", 1)[-1]


def _column_name(g: Gaia, c: Candidate) -> str:
    if not c.column:
        return ""
    rows = g.store.select("gaia_column_meanings", {"asset_id": c.asset_id, "is_current": True})
    names = {str(r["column_name"]).lower(): str(r.get("business_name") or "") for r in rows}
    return names.get(c.column.lower()) or c.column


def _named_owner(g: Gaia, asset_id: str) -> str | None:
    own = owner_for(g, asset_id)
    who = own.owner or own.reviewer
    return None if own.domain is None and who in ("admins", g.admin_principal()) else who


def explain_context(g: Gaia, c: Candidate) -> dict[str, Any]:
    meaning = None
    if c.column:
        rows = g.store.select("gaia_column_meanings", {"asset_id": c.asset_id, "is_current": True})
        m = next((r for r in rows if str(r["column_name"]).lower() == c.column.lower()), None)
        if m:
            meaning = {k: m[k] for k in ("business_name", "description", "semantic_type", "status")}
    try:
        lineage = g.collector.lineage(AssetRef.parse(c.asset_id), 1)
        upstream = lineage.upstream_tables
    except Exception:
        upstream = []
    rule = None
    if c.rule:
        rule = {
            "type": c.rule["rule_type"],
            "description": c.rule["description"],
            "params": mask_rule_params(  # accepted values of a sensitive column are masked (D-119)
                Sensitivity(g),
                c.asset_id,
                c.rule.get("column_name") or c.column,
                items.loads(c.rule["params_json"], {}) or {},
            ),
            "severity": c.rule["severity"],
        }
    return {
        "name": f"{c.asset_id}:{c.key}",
        "table_name": _table_name(g, c.asset_id),
        "owner": _named_owner(g, c.asset_id),
        "incident": {
            "asset": c.asset_id,
            "column": c.column,
            "kind": c.kind,
            "metric": c.metric,
            "metric_label": METRIC_LABEL.get(c.metric, c.metric),
            "latest": c.latest,
            "baseline_median": c.baseline,
            "z_score": c.z,
        },
        "history": c.history,
        "rule": rule,
        "column_meaning": meaning,
        "schema_changes": c.schema_changes,
        "upstream_tables": upstream,
    }


def _fallback(c: Candidate) -> IncidentExplanation:
    """Without the model Gaia's own words say it (``problem_words``). Only a change of columns needs its list."""
    s = f"The columns of {c.asset_id} changed: {'; '.join(c.schema_changes)}." if c.schema_changes else ""
    return IncidentExplanation(summary=s, likely_cause="", suggested_action="")


def monitor(
    g: Gaia, run_id: str | None = None, *, job_run_id: str | None = None, sender: Any = None
) -> MonitorStats:
    """Check the results of dq run ``run_id`` (default: the latest dq run) against history."""
    stats = MonitorStats()
    if run_id is None:
        runs = g.store.select("gaia_runs", {"job": "gaia-dq-run", "status": "succeeded"})
        if not runs:
            return stats
        run_id = str(max(runs, key=lambda r: str(r["started_at"]))["run_id"])
    gateway: Gateway = g.gateway(run_id=job_run_id, module="quality")
    asset_ids = sorted({str(r["asset_id"]) for r in g.store.select("gaia_dq_results", {"run_id": run_id})})
    owners = {str(a["asset_id"]): a.get("owner") for a in g.store.select("gaia_assets")}
    for aid in asset_ids:
        stats.assets += 1
        cands = detect(g, aid, run_id)
        stats.candidates += len(cands)
        for c in group(cands):
            open_ = g.store.select(
                "gaia_dq_incidents", {"asset_id": aid, "rule_id": c.key, "status": ["open", "acknowledged"]}
            )
            if open_:
                stats.already_open += 1
                continue
            call = None
            try:
                ctx = explain_context(g, c)
                expl = gateway.complete_json(PURPOSE, render(PURPOSE, ctx), IncidentExplanation)
                call = getattr(gateway, "last_call", None)
                stats.explained += 1
                stats.llm_calls += 1
            except (AIFailed, BudgetExceeded) as e:
                stats.explain_failed += 1
                stats.errors.append(f"{aid} {c.key}: {e}")
                expl = _fallback(c)
            inc = {
                "incident_id": items.new_id(),
                "run_id": run_id,
                "asset_id": aid,
                "rule_id": c.key,
                "kind": c.kind if c.kind != "anomaly" else f"anomaly:{c.metric}",
                "detected_value": c.latest,
                "baseline_value": c.baseline,
                "z_score": c.z,
                "summary": expl.summary,
                "likely_cause": expl.likely_cause,
                "suggested_action": expl.suggested_action,
                "status": "open",
                "assignee": owners.get(aid) or g.admin_principal(),
                "opened_at": items.now(),
                "closed_at": None,
            }
            words = say(
                g,
                inc,
                table=_table_name(g, aid),
                rule=c.rule,
                found=next(
                    iter(g.store.select("gaia_dq_results", {"run_id": run_id, "rule_id": c.key})), None
                ),
                column=_column_name(g, c),
            )
            inc |= {"summary": words.title.rstrip(".") + ".", "likely_cause": words.cause}
            inc["suggested_action"] = words.todo
            g.store.insert("gaia_dq_incidents", [inc])
            items.audit(
                g.store,
                actor="gaia:dq-monitor",
                actor_type=ActorType.SERVICE,
                entity_type="dq_incident",
                entity_id=str(inc["incident_id"]),
                action="open",
                after={"summary": inc["summary"]},
                lineage=ai_lineage.Lineage(call) if call else None,
            )
            stats.incidents += 1
            if expl.proposed_rule is not None:
                try:
                    asset = AssetRef.parse(aid)
                    schema = g.collector.describe(asset)
                    ds = DraftStats()
                    drafts = manual_drafts(
                        [expl.proposed_rule], "incident", f"proposed from incident: {expl.summary}", 0.7
                    )
                    with (
                        ai_lineage.drafted_by(call),
                        ai_lineage.derived_from(f"dq_incident:{inc['incident_id']}"),
                    ):
                        propose(
                            g,
                            asset,
                            schema,
                            drafts,
                            proposed_by=f"ai:{g.llm_backend.name}:{versioned(PURPOSE)}",
                            owner=str(inc["assignee"]),
                            stats=ds,
                            actor_type=ActorType.AI,
                        )
                    stats.rules_proposed += ds.proposed
                except Exception as e:
                    stats.errors.append(f"{aid}: proposed rule dropped: {e}")
            if notify_incident(g, inc, sender=sender):
                stats.notified += 1
    from gaia.services.quality.correct import ask_about

    stats.corrections = ask_about(g, gateway, job_run_id)
    return stats


def problem_counts(g: Gaia) -> dict[str, int]:
    """Problems nobody has taken yet, and problems somebody says they are looking into. Every page counts with this."""
    rows = g.store.select("gaia_dq_incidents", {"status": ["open", "acknowledged"]})
    taken = sum(r["status"] == "acknowledged" for r in rows)
    return {"open": len(rows) - taken, "taken": taken}


CLOSING = ("resolved", "dismissed")


def set_incident_status(
    g: Gaia, incident_id: str, status: str, actor: str, reason: str | None = None
) -> None:
    """Move an incident; resolving or dismissing it needs a reason, kept with who closed it (D-136)."""
    if status not in ("open", "acknowledged", *CLOSING):
        raise ValueError("status must be open, acknowledged, resolved or dismissed")
    why = (reason or "").strip()
    if status in CLOSING and not why:
        raise ValueError(f"Enter why the incident is {status}.")
    found = g.store.select("gaia_dq_incidents", {"incident_id": incident_id})
    if not found:
        raise KeyError(f"no incident {incident_id}")
    cur = found[0]
    closing = status in CLOSING
    values = items.existing(
        g.store,
        "gaia_dq_incidents",
        {
            "status": status,
            "closed_at": items.now() if closing else None,
            "close_reason": why[:1000] if closing else None,
            "closed_by": actor if closing else None,
        },
    )
    items.logged_change(
        g.store,
        lambda: g.store.update("gaia_dq_incidents", values, {"incident_id": incident_id}),
        actor=actor,
        actor_type=ActorType.USER,
        entity_type="dq_incident",
        entity_id=incident_id,
        action=f"status:{status}",
        before={k: cur.get(k) for k in values},
        after={k: v for k, v in values.items()},
        reason=why or None,
    )
