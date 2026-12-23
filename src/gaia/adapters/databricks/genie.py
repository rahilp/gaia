"""Genie spaces through the workspace REST API (D-188).

The request and response shapes were read from a workspace, not from memory: ``POST /api/2.0/genie/spaces``
with ``serialized_space`` (a JSON string, version 2), ``PATCH`` to replace it, and the Beta benchmark runs
under ``/eval-runs``. A benchmark result carries the rows Genie's SQL returned; this adapter drops them and
keeps the verdict and the SQL text only.
"""

from __future__ import annotations

import json
import re
from typing import Any

# What the workspace says when the space itself is gone. Kept narrow: "table ... does not exist" is a refused
# write, not a deleted space.
GONE = re.compile(r"Space \S+ has been trashed|Space with id \S+ not found", re.IGNORECASE)
TERMINAL = ("DONE", "EVALUATION_CANCELLED", "EVALUATION_TIMEOUT", "EVALUATION_FAILED")
MAX_RESULTS = 100


class DatabricksGenieOps:
    def __init__(self, workspace: Any, warehouse_id: str) -> None:
        self.w = workspace
        self.warehouse_id = warehouse_id

    def _do(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return dict(self.w.api_client.do(method, f"/api/2.0/genie/spaces{path}", body=body) or {})

    def create(self, *, title: str, description: str, space: dict[str, Any], parent_path: str = "") -> str:
        if not self.warehouse_id:
            raise RuntimeError("databricks.warehouse_id is not set: a Genie space needs a SQL warehouse")
        body = {
            "warehouse_id": self.warehouse_id,
            "title": title,
            "description": description,
            "serialized_space": json.dumps(space),
        }
        if parent_path:
            body["parent_path"] = parent_path
        return str(self._do("POST", "", body)["space_id"])

    def update(self, space_id: str, *, title: str, description: str, space: dict[str, Any]) -> bool:
        body = {"title": title, "description": description, "serialized_space": json.dumps(space)}
        try:
            self._do("PATCH", f"/{space_id}", body)
        except Exception as e:
            if GONE.search(str(e)):
                return False
            raise
        return True

    def url(self, space_id: str) -> str:
        host = str(getattr(self.w.config, "host", "") or "").rstrip("/")
        return f"{host}/genie/rooms/{space_id}"

    def share(self, space_id: str, groups: list[str], users: list[str] | None = None) -> None:
        acl = [{"group_name": g, "permission_level": "CAN_RUN"} for g in groups]
        acl += [{"user_name": u, "permission_level": "CAN_RUN"} for u in users or []]
        if acl:  # PATCH adds these to the space's permissions and keeps the rest
            self.w.api_client.do(
                "PATCH", f"/api/2.0/permissions/genie/{space_id}", body={"access_control_list": acl}
            )

    def start_check(self, space_id: str) -> str:
        return str(self._do("POST", f"/{space_id}/eval-runs", {})["eval_run_id"])

    def check(self, space_id: str, run_id: str) -> dict[str, Any]:
        run = self._do("GET", f"/{space_id}/eval-runs/{run_id}")
        status = str(run.get("eval_run_status") or "")
        out: dict[str, Any] = {
            "done": status in TERMINAL,
            "status": status,
            "questions": int(run.get("num_questions") or 0),
            "correct": int(run.get("num_correct") or 0),
            "needs_review": int(run.get("num_needs_review") or 0),
            "results": [],
        }
        if not out["done"]:
            return out
        listed = self._do("GET", f"/{space_id}/eval-runs/{run_id}/results").get("eval_results") or []
        for r in listed[:MAX_RESULTS]:
            detail = self._do("GET", f"/{space_id}/eval-runs/{run_id}/results/{r['result_id']}")
            actual = detail.get("actual_response") or [{}]
            out["results"].append(
                {
                    "question": str(r.get("question") or ""),
                    "verdict": str(detail.get("assessment") or r.get("status") or ""),
                    # the SQL text only: the rows it returned stay in Databricks
                    "sql": str(actual[0].get("response") or "")
                    if actual[0].get("response_type") == "SQL"
                    else "",
                }
            )
        return out

    def find_written(self, written_by: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        query: dict[str, Any] = {"page_size": 100}
        while True:
            page = self.w.api_client.do("GET", "/api/2.0/genie/spaces", query=query) or {}
            found += [
                s
                for s in page.get("spaces") or []
                if str(s.get("description") or "").strip().startswith(written_by)
            ]
            if not page.get("next_page_token"):
                break
            query = {**query, "page_token": page["next_page_token"]}
        out = []
        for s in found:
            full = self.w.api_client.do(
                "GET", f"/api/2.0/genie/spaces/{s['space_id']}", query={"include_serialized_space": True}
            )
            sources = json.loads((full or {}).get("serialized_space") or "{}").get("data_sources") or {}
            tables = [str(x.get("identifier") or "") for kind in sources.values() for x in kind or []]
            out.append({"space_id": str(s["space_id"]), "title": str(s.get("title") or ""), "tables": tables})
        return out

    def trash(self, space_id: str, *, written_by: str) -> str:
        try:
            space = self._do("GET", f"/{space_id}")
            if written_by not in str(space.get("description") or ""):
                return "not_ours"
            self._do("DELETE", f"/{space_id}")
        except Exception as e:
            if GONE.search(str(e)):
                return "gone"
            raise
        return "trashed"
