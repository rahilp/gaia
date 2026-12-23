"""A stand-in for Genie in local runs and tests (D-188): keeps the spaces it is given and marks every
benchmark question right, except the ones named in ``wrong``."""

from __future__ import annotations

import copy
from typing import Any


class LocalGenieOps:
    def __init__(self) -> None:
        self.spaces: dict[str, dict[str, Any]] = {}
        self.runs: dict[str, str] = {}
        self.trashed: set[str] = set()
        self.wrong: set[str] = set()  # questions Genie gets wrong
        self.writes = 0
        self.shared: dict[str, set[str]] = {}
        self.unknown: set[str] = set()  # names the workspace doesn't have
        self.pending = False  # True: a check stays running until this is cleared

    def create(self, *, title: str, description: str, space: dict[str, Any], parent_path: str = "") -> str:
        sid = f"local{len(self.spaces) + 1:027d}"
        self.spaces[sid] = {
            "title": title,
            "description": description,
            "space": copy.deepcopy(space),
            "parent_path": parent_path,
        }
        self.writes += 1
        return sid

    def update(self, space_id: str, *, title: str, description: str, space: dict[str, Any]) -> bool:
        if space_id not in self.spaces or space_id in self.trashed:
            return False
        self.spaces[space_id].update(title=title, description=description, space=copy.deepcopy(space))
        self.writes += 1
        return True

    def url(self, space_id: str) -> str:
        return f"https://local.example/genie/rooms/{space_id}"

    def share(self, space_id: str, groups: list[str], users: list[str] | None = None) -> None:
        for name in [*groups, *(users or [])]:
            if name in self.unknown:
                kind = "UserName" if "@" in name else "GroupName"
                raise RuntimeError(f"Principal: {kind}({name}) does not exist")
        self.shared.setdefault(space_id, set()).update([*groups, *(users or [])])

    def start_check(self, space_id: str) -> str:
        run = f"run{len(self.runs) + 1}"
        self.runs[run] = space_id
        return run

    def check(self, space_id: str, run_id: str) -> dict[str, Any]:
        asked = (self.spaces[space_id]["space"].get("benchmarks") or {}).get("questions") or []
        results = []
        for b in asked:
            q = "".join(b["question"])
            sql = "".join(b["answer"][0]["content"])
            results.append({"question": q, "verdict": "BAD" if q in self.wrong else "GOOD", "sql": sql})
        good = sum(1 for r in results if r["verdict"] == "GOOD")
        if self.pending:
            return {
                "done": False,
                "status": "RUNNING",
                "questions": len(results),
                "correct": 0,
                "needs_review": 0,
                "results": [],
            }
        return {
            "done": True,
            "status": "DONE",
            "questions": len(results),
            "correct": good,
            "needs_review": 0,
            "results": results,
        }

    def find_written(self, written_by: str) -> list[dict[str, Any]]:
        return [
            {
                "space_id": sid,
                "title": s["title"],
                "tables": [
                    str(x["identifier"]) for kind in s["space"].get("data_sources", {}).values() for x in kind
                ],
            }
            for sid, s in self.spaces.items()
            if sid not in self.trashed and str(s["description"]).startswith(written_by)
        ]

    def trash(self, space_id: str, *, written_by: str) -> str:
        if space_id not in self.spaces or space_id in self.trashed:
            return "gone"
        if written_by not in str(self.spaces[space_id]["description"]):
            return "not_ours"
        self.trashed.add(space_id)
        return "trashed"
