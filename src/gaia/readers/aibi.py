"""AI/BI (Lakeview) dashboards: each dataset's SQL is a statement for the KPI parser (spec 11.3)."""

from __future__ import annotations

import json
import logging
from typing import Any

from gaia.adapters.base import QueryRecord

log = logging.getLogger(__name__)


def dataset_statements(serialized_dashboard: str, ref: str) -> list[QueryRecord]:
    """``serialized_dashboard`` is the JSON string the Lakeview API returns for a dashboard."""
    try:
        doc = json.loads(serialized_dashboard or "{}")
    except json.JSONDecodeError:
        return []
    out = []
    for ds in doc.get("datasets") or []:
        sql = ds.get("query")
        if not sql and ds.get("queryLines"):
            sql = "".join(ds["queryLines"])
        if sql:
            out.append(
                QueryRecord(
                    str(sql), executed_by=f"dashboard:{ref}/{ds.get('displayName') or ds.get('name')}"
                )
            )
    return out


def fetch_dashboards(workspace: Any, limit: int = 500) -> list[QueryRecord]:
    """Every dashboard the principal can read (published or draft)."""
    out: list[QueryRecord] = []
    for i, d in enumerate(workspace.lakeview.list()):
        if i >= limit:
            break
        try:
            full = workspace.lakeview.get(d.dashboard_id)
        except Exception as e:  # no permission on one dashboard: skip it
            log.debug("skip dashboard %s: %s", d.dashboard_id, e)
            continue
        out.extend(dataset_statements(full.serialized_dashboard or "", d.display_name or d.dashboard_id))
    return out
