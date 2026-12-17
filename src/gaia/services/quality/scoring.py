"""Quality scores per asset per run (spec 9.6)."""

from __future__ import annotations

from typing import Any

from gaia.services import items
from gaia.services.quality.executor import AssetEvaluation

DIMENSIONS = ("completeness", "validity", "uniqueness", "consistency", "timeliness")


def score(ev: AssetEvaluation, weights: dict[str, float]) -> dict[str, float | None]:
    """Each dimension is the row-weighted share of checks that pass (1.0 = every checked row passes).

    A dimension with no rules is ``None`` and drops out of ``overall``; the remaining weights are
    renormalized.
    """
    checked = dict.fromkeys(DIMENSIONS, 0)
    failed = dict.fromkeys(DIMENSIONS, 0)
    for r in ev.results:
        if r.error or not r.dimension or not r.rows_checked:
            continue
        checked[r.dimension] += r.rows_checked
        failed[r.dimension] += r.rows_failed
    out: dict[str, float | None] = {
        d: (round(1 - failed[d] / checked[d], 6) if checked[d] else None) for d in DIMENSIONS
    }
    present = {d: v for d, v in out.items() if v is not None and weights.get(d, 0) > 0}
    total_w = sum(weights[d] for d in present)
    out["overall"] = round(sum(weights[d] * v for d, v in present.items()) / total_w, 6) if total_w else None
    return out


def score_row(ev: AssetEvaluation, run_id: str, weights: dict[str, float]) -> dict[str, Any]:
    return {"run_id": run_id, "asset_id": ev.asset_id, "scored_at": items.now(), **score(ev, weights)}
