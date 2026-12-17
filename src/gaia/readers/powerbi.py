"""Power BI measures from the admin scanner API (``getInfo`` with ``datasetExpressions=true``), spec 11.3.

``parse_scan`` reads a scan result (from the API, or a file an admin exported); ``fetch_scan`` calls the API
with a bearer token for ``https://analysis.windows.net/powerbi/api`` (a service principal allowed to use
read-only admin APIs). Table to asset mapping is ``semantics.bi_table_map`` or a same-name table.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from gaia.readers.bi import BIMeasure

API = "https://api.powerbi.com/v1.0/myorg/admin/workspaces"


def parse_scan(scan: dict[str, Any]) -> list[BIMeasure]:
    out: list[BIMeasure] = []
    for ws in scan.get("workspaces") or []:
        for ds in ws.get("datasets") or []:
            owner = ds.get("configuredBy")
            for t in ds.get("tables") or []:
                for m in t.get("measures") or []:
                    if not m.get("expression"):
                        continue
                    out.append(
                        BIMeasure(
                            source_type="powerbi",
                            source_ref=f"powerbi:{ws.get('name')}/{ds.get('name')}/{m.get('name')}",
                            name=str(m["name"]),
                            formula=str(m["expression"]),
                            language="dax",
                            tables=[str(t.get("name"))],
                            owner=owner,
                        )
                    )
    return out


def fetch_scan(
    get_token: Callable[[], str],
    workspace_ids: list[str],
    *,
    http: Any = None,
    poll_s: float = 2.0,
    timeout_s: float = 300,
) -> dict[str, Any]:
    if http is None:
        import requests as http
    headers = {"Authorization": f"Bearer {get_token()}"}
    r = http.post(
        f"{API}/getInfo?datasetExpressions=true&datasetSchema=true&lineage=true",
        json={"workspaces": workspace_ids},
        headers=headers,
        timeout=60,
    )
    r.raise_for_status()
    scan_id = r.json()["id"]
    deadline = time.monotonic() + timeout_s
    while True:
        s = http.get(f"{API}/scanStatus/{scan_id}", headers=headers, timeout=60)
        s.raise_for_status()
        if s.json().get("status") == "Succeeded":
            break
        if time.monotonic() > deadline:
            raise TimeoutError(f"Power BI scan {scan_id} did not finish")
        time.sleep(poll_s)
    res = http.get(f"{API}/scanResult/{scan_id}", headers=headers, timeout=120)
    res.raise_for_status()
    return dict(res.json())
