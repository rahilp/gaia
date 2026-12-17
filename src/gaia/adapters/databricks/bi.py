"""BI sources on Databricks: AI/BI dashboards through the workspace API; Power BI and Tableau through their
APIs with credentials kept in a Databricks secret scope (never in gaia.yaml)."""

from __future__ import annotations

import base64
from typing import Any

from gaia.domain.config import GaiaConfig
from gaia.readers.aibi import fetch_dashboards
from gaia.readers.powerbi import fetch_scan, parse_scan
from gaia.readers.sources import BISource, file_sources
from gaia.readers.tableau import fetch_metadata, parse_metadata

POWERBI_SCOPE = "https://analysis.windows.net/powerbi/api/.default"


def secret(workspace: Any, scope: str, key: str) -> str:
    value = workspace.secrets.get_secret(scope=scope, key=key).value or ""
    return base64.b64decode(value).decode()


def powerbi_token(workspace: Any, cfg: GaiaConfig, http: Any = None) -> str:
    if http is None:
        import requests as http
    p = cfg.semantics.powerbi
    r = http.post(
        f"https://login.microsoftonline.com/{p.tenant_id}/oauth2/v2.0/token",
        data={
            "grant_type": "client_credentials",
            "client_id": p.client_id,
            "client_secret": secret(workspace, p.secret_scope, p.secret_key),
            "scope": POWERBI_SCOPE,
        },
        timeout=60,
    )
    r.raise_for_status()
    return str(r.json()["access_token"])


def databricks_bi_sources(cfg: GaiaConfig, workspace: Any) -> list[BISource]:
    out = file_sources(cfg)
    have = {k for k, _ in out}
    sem = cfg.semantics
    if sem.aibi_dashboards:
        out.append(("dashboard", lambda: (fetch_dashboards(workspace), [])))
    p = sem.powerbi
    if p.enabled and "powerbi" not in have and p.workspace_ids:
        out.append(
            (
                "powerbi",
                lambda: ([], parse_scan(fetch_scan(lambda: powerbi_token(workspace, cfg), p.workspace_ids))),
            )
        )
    t = sem.tableau
    if t.enabled and "tableau" not in have and t.server:
        out.append(
            (
                "tableau",
                lambda: (
                    [],
                    parse_metadata(
                        fetch_metadata(
                            t.server, t.site, t.pat_name, secret(workspace, t.secret_scope, t.secret_key)
                        )
                    ),
                ),
            )
        )
    return out
