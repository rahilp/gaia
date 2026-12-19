"""Cost estimate for a pipeline schedule (spec 12.10b). An estimate only: billing data wins once harvest
can read ``system.billing.usage``."""

from __future__ import annotations

from typing import Any

from gaia.domain.pipelines import PipelineSpec
from gaia.services.container import Gaia
from gaia.services.items import loads

BASE_DBU = 0.25  # serverless start-up and bookkeeping per update
PER_DATASET_DBU = 0.1
PER_10M_ROWS_DBU = 0.5


def _field(text: str, lo: int, hi: int) -> int:
    """How many values a Quartz cron field takes."""
    if text in ("*", "?"):
        return hi - lo + 1
    n = 0
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = max(int(s), 1)
        if part in ("*", ""):
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part) if part.isdigit() else lo
            if "/" in text:
                b = hi
        n += len(range(a, b + 1, step))
    return max(n, 1)


def runs_per_month(quartz: str) -> float:
    """``sec min hour day-of-month month day-of-week [year]``; names (MON-FRI) count as a range."""
    f = quartz.split()
    if len(f) < 6:
        raise ValueError(f"{quartz!r} isn't a Quartz cron expression (6 or 7 fields)")
    per_day = _field(f[1], 0, 59) * _field(f[2], 0, 23)
    dom, dow = f[3], f[5].upper()
    if dow not in ("*", "?"):
        names = {"MON-FRI": 5, "SAT-SUN": 2}
        days = names.get(dow, len(dow.split(",")) if not dow[0].isdigit() else _field(dow, 1, 7)) * 30 / 7
    elif dom in ("*", "?"):
        days = 30.0
    else:
        days = float(_field(dom, 1, 31))
    months = _field(f[4], 1, 12) / 12 if f[4] not in ("*", "?") else 1.0
    return round(per_day * days * months, 1)


def source_rows(g: Gaia, spec: PipelineSpec) -> int:
    rows = 0
    projects = set(spec.project_ids)
    for p in g.store.select("gaia_map_projects") if g.store.table_exists("gaia_map_projects") else []:
        if p["project_id"] not in projects:
            continue
        for aid in loads(p.get("sources_json"), []):
            a = g.store.select("gaia_assets", {"asset_id": aid})
            rows += int((a[0].get("row_count_est") if a else 0) or 0)
    return rows


def estimate(
    g: Gaia, spec: PipelineSpec, *, schedule: str | None = None, cap: float | None = None
) -> dict[str, Any]:
    schedule = schedule or spec.schedule
    runs = runs_per_month(schedule)
    rows = source_rows(g, spec)
    dbu = BASE_DBU + PER_DATASET_DBU * len(spec.published()) + PER_10M_ROWS_DBU * rows / 10_000_000
    price = g.cfg.pipelines.dbu_price
    monthly = round(runs * dbu * price, 2)
    cap = g.cfg.pipelines.monthly_cost_alert if cap is None else cap
    return {
        "schedule": schedule,
        "timezone": spec.timezone,
        "runs_per_month": runs,
        "dbu_per_update": round(dbu, 3),
        "dbu_price": price,
        "monthly_estimate": monthly,
        "monthly_cap": cap,
        "share_of_cap": round(monthly / cap, 3) if cap else None,
        "source_rows": rows,
        "basis": "estimate: serverless DBUs per update from datasets and source rows; billing data replaces it",
    }
