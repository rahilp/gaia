"""Tableau calculated fields from the Metadata API (GraphQL), spec 11.3.

``parse_metadata`` reads the GraphQL response (or an exported file); ``fetch_metadata`` signs in with a
personal access token and runs ``QUERY``. Upstream tables give the Databricks table each field reads.
"""

from __future__ import annotations

from typing import Any

from gaia.readers.bi import BIMeasure

QUERY = """
query gaiaCalculatedFields {
  calculatedFields {
    name
    formula
    datasource {
      name
      ... on PublishedDatasource { owner { username } }
      upstreamTables { name fullName schema database { name } }
    }
  }
}
"""


def parse_metadata(doc: dict[str, Any]) -> list[BIMeasure]:
    out: list[BIMeasure] = []
    for f in ((doc.get("data") or {}).get("calculatedFields")) or []:
        formula = str(f.get("formula") or "")
        if not formula:
            continue
        ds = f.get("datasource") or {}
        tables = []
        for t in ds.get("upstreamTables") or []:
            db = (t.get("database") or {}).get("name")
            parts = [p for p in (db, t.get("schema"), t.get("name")) if p]
            tables.append(".".join(str(p).strip("[]`") for p in parts))
        out.append(
            BIMeasure(
                source_type="tableau",
                source_ref=f"tableau:{ds.get('name')}/{f.get('name')}",
                name=str(f.get("name")),
                formula=formula,
                language="tableau",
                tables=tables,
                owner=((ds.get("owner") or {}).get("username")),
            )
        )
    return out


def fetch_metadata(
    server: str, site: str, pat_name: str, pat_secret: str, *, http: Any = None
) -> dict[str, Any]:
    if http is None:
        import requests as http
    base = server.rstrip("/")
    r = http.post(
        f"{base}/api/3.21/auth/signin",
        json={
            "credentials": {
                "personalAccessTokenName": pat_name,
                "personalAccessTokenSecret": pat_secret,
                "site": {"contentUrl": site},
            }
        },
        headers={"Accept": "application/json"},
        timeout=60,
    )
    r.raise_for_status()
    token = r.json()["credentials"]["token"]
    try:
        q = http.post(
            f"{base}/api/metadata/graphql",
            json={"query": QUERY},
            headers={"X-Tableau-Auth": token},
            timeout=120,
        )
        q.raise_for_status()
        return dict(q.json())
    finally:
        http.post(f"{base}/api/3.21/auth/signout", headers={"X-Tableau-Auth": token}, timeout=30)
