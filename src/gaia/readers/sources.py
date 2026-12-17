"""BI sources for KPI discovery: each is a callable returning SQL statements and/or BI measures.

File sources (an exported Power BI scan, a saved Tableau Metadata API response) work on any platform; the
Databricks adapter adds AI/BI dashboards and the API-backed Power BI and Tableau readers.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from gaia.adapters.base import QueryRecord
from gaia.domain.config import GaiaConfig
from gaia.readers.bi import BIMeasure
from gaia.readers.powerbi import parse_scan
from gaia.readers.tableau import parse_metadata

BIResult = tuple[list[QueryRecord], list[BIMeasure]]
BISource = tuple[str, Callable[[], BIResult]]  # (source_type, fetch)


def file_sources(cfg: GaiaConfig, base: Path | None = None) -> list[BISource]:
    out: list[BISource] = []
    sem = cfg.semantics

    def path(p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() or base is None else base / q

    if sem.powerbi.enabled and sem.powerbi.scan_file:
        f = path(sem.powerbi.scan_file)
        out.append(("powerbi", lambda: ([], parse_scan(json.loads(f.read_text())))))
    if sem.tableau.enabled and sem.tableau.metadata_file:
        t = path(sem.tableau.metadata_file)
        out.append(("tableau", lambda: ([], parse_metadata(json.loads(t.read_text())))))
    return out
