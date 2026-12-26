"""``gaia-dq-run`` (spec 9.5) and the pipeline hook ``check`` (no model calls)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from gaia.domain.assets import AssetRef
from gaia.domain.scrub import scrub_error
from gaia.services.container import Gaia
from gaia.services.quality.executor import (
    STAT_PREFIX,
    AssetEvaluation,
    RuleResult,
    RuleToRun,
    evaluate_asset,
    result_rows,
)
from gaia.services.quality.rules import runnable_rules, spec_from_row
from gaia.services.quality.scoring import score_row

log = logging.getLogger(__name__)
CHECK_PREFIX = "check:"  # pipeline-hook runs; kept out of monitor history and row-count baselines


@dataclass
class RunStats:
    assets: int = 0
    rules: int = 0
    failed: int = 0
    failed_error: int = 0
    queries: int = 0
    row_pass_queries: int = 0
    suggested: int = 0  # tested suggestions for failing rules (D-189)
    corrections: int = 0  # corrections drafted for the bad values (D-209)
    taken_back: int = 0  # waiting drafts that Gaia would not make today
    tried_again: int = 0  # waiting rules that find something else since their table was loaded again
    errors: list[str] = field(default_factory=list)


def previous_row_count(g: Gaia, asset_id: str, before_run: str | None = None) -> int | None:
    rows = [
        r
        for r in g.store.select(
            "gaia_dq_results", {"asset_id": asset_id, "rule_id": STAT_PREFIX + "row_count"}
        )
        if r["run_id"] != before_run and not str(r["run_id"]).startswith(CHECK_PREFIX)
    ]
    if not rows:
        return None
    last = max(rows, key=lambda r: str(r["evaluated_at"]))
    return int(last["metric_value"] or 0)


def _to_run(rows: list[dict[str, Any]]) -> list[RuleToRun]:
    return [RuleToRun(str(r["rule_id"]), int(r["version"]), spec_from_row(r)) for r in rows]


def evaluate_and_record(
    g: Gaia,
    asset: AssetRef,
    run_id: str,
    *,
    table: str | None = None,
    record: bool = True,
    only: set[str] | None = None,
) -> AssetEvaluation:
    rules = _to_run(runnable_rules(g.store, asset.asset_id))
    if only is not None:
        rules = [r for r in rules if r.rule_id in only]
    ev = evaluate_asset(
        g, asset, rules, table=table, previous_row_count=previous_row_count(g, asset.asset_id, run_id)
    )
    if record:
        g.store.insert("gaia_dq_results", result_rows(ev, run_id))
        g.store.insert("gaia_dq_scores", [score_row(ev, run_id, g.cfg.quality.score_weights)])
        if table is None:  # the table itself, not a pipeline's staged copy
            from gaia.services.quality import correct, fix

            ev.fixes = fix.record(g, asset, ev.results, run_id)
            ev.corrections = correct.record(g, asset, ev.results, run_id, stats=ev.stats)
    return ev


def run_quality(g: Gaia, asset_ids: list[str] | None = None, *, run_id: str | None = None) -> RunStats:
    """Every in-scope asset that has approved rules (or the given ones)."""
    run_id = run_id or str(uuid.uuid4())
    stats = RunStats()
    from gaia.services.quality.tried import retry_waiting

    try:  # first: whether a draft still makes sense is judged by what it finds now
        stats.tried_again = retry_waiting(g, asset_ids)
    except Exception as e:  # the checks matter more than the list of drafts
        log.warning("waiting rules were not tried again: %s", scrub_error(e, 300))
    if not asset_ids:
        from gaia.services.quality.drafting import tidy_waiting

        try:
            stats.taken_back = tidy_waiting(g)
        except Exception as e:  # the checks matter more than the list of drafts
            log.warning("waiting drafts were not looked at: %s", scrub_error(e, 300))
    with_rules = sorted({str(r["asset_id"]) for r in runnable_rules(g.store)})
    targets = [a for a in with_rules if not asset_ids or a in asset_ids]
    for aid in targets:
        try:
            ev = evaluate_and_record(g, AssetRef.parse(aid), run_id)
        except Exception as e:
            log.exception("dq run failed for %s", aid)
            stats.errors.append(f"{aid}: {e}")
            continue
        stats.assets += 1
        stats.rules += len(ev.results)
        stats.queries += ev.queries
        stats.row_pass_queries += ev.row_pass_queries
        stats.suggested += ev.fixes
        stats.corrections += ev.corrections
        for r in ev.results:
            if not r.passed:
                stats.failed += 1
                stats.failed_error += r.spec.severity == "error"
    return stats


# --- pipeline hook ------------------------------------------------------------------------------------
@dataclass
class DQReport:
    asset_id: str
    run_id: str
    row_count: int
    results: list[RuleResult]
    scores: dict[str, Any]

    @property
    def failed(self) -> list[RuleResult]:
        return [r for r in self.results if not r.passed]

    @property
    def failed_errors(self) -> list[RuleResult]:
        return [r for r in self.failed if r.spec.severity == "error"]

    @property
    def passed(self) -> bool:
        return not self.failed

    def summary(self) -> str:
        lines = [f"{self.asset_id}: {len(self.results) - len(self.failed)}/{len(self.results)} rules passed"]
        for r in self.failed:
            lines.append(
                f"  [{r.spec.severity}] {r.spec.id}: {r.spec.description or r.spec.type} - {r.describe()}"
            )
        return "\n".join(lines)


class DQCheckFailed(RuntimeError):
    def __init__(self, report: DQReport) -> None:
        super().__init__(report.summary())
        self.report = report


def check(
    g: Gaia,
    target: Any,
    *,
    asset_id: str | None = None,
    fail_on: str | None = "error",
    record: bool = True,
    run_id: str | None = None,
) -> DQReport:
    """Run an asset's approved rules on a table or a DataFrame about to be written.

    ``target`` is an asset id (``catalog.schema.table``) or a Spark DataFrame; a DataFrame needs
    ``asset_id`` to find its rules and is checked as a temporary view. ``fail_on``: ``"error"`` raises
    ``DQCheckFailed`` when an error-severity rule fails, ``"warn"`` when any rule fails, ``None`` never.
    """
    if fail_on not in ("error", "warn", None):
        raise ValueError("fail_on must be 'error', 'warn' or None")
    table = None
    if isinstance(target, str):
        asset_id = asset_id or target
    else:
        if not asset_id:
            raise ValueError("checking a DataFrame needs asset_id= to find its rules")
        view = f"gaia_check_{uuid.uuid4().hex[:12]}"
        target.createOrReplaceTempView(view)
        table = f"`{view}`"
    asset = AssetRef.parse(asset_id)
    run_id = run_id or f"{CHECK_PREFIX}{uuid.uuid4()}"
    from gaia.services.quality.scoring import score

    try:
        ev = evaluate_and_record(g, asset, run_id, table=table, record=record)
    finally:
        if table is not None:
            g.engine.sql(f"DROP VIEW IF EXISTS {table}")
    report = DQReport(
        asset.asset_id, run_id, ev.row_count, ev.results, score(ev, g.cfg.quality.score_weights)
    )
    if (fail_on == "error" and report.failed_errors) or (fail_on == "warn" and report.failed):
        raise DQCheckFailed(report)
    return report
