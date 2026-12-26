"""A local stand-in for the customer's Git host: branches are folders, pull requests are JSON files."""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Collection
from pathlib import Path


class LocalGitOps:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "branches").mkdir(parents=True, exist_ok=True)
        (root / "prs").mkdir(parents=True, exist_ok=True)

    def open_pull_request(
        self,
        branch: str,
        base: str,
        files: dict[str, str],
        title: str,
        body: str,
        *,
        delete: Collection[str] = (),
    ) -> str:
        if branch == base:
            raise ValueError("GAIA never pushes to the release branch")
        d = self.root / "branches" / branch.replace("/", "__")
        shutil.rmtree(d, ignore_errors=True)
        for path, text in files.items():
            p = d / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        for path in delete:
            (d / path).unlink(missing_ok=True)
        n = len(list((self.root / "prs").glob("*.json"))) + 1
        pr = {"number": n, "branch": branch, "base": base, "title": title, "body": body, "state": "open"}
        (self.root / "prs" / f"{n}.json").write_text(json.dumps(pr))
        return f"local://pr/{n}"

    def _pr(self, url: str) -> tuple[Path, dict]:
        p = self.root / "prs" / f"{url.rsplit('/', 1)[1]}.json"
        return p, json.loads(p.read_text())

    def pull_request_state(self, url: str) -> tuple[str, str | None]:
        _, pr = self._pr(url)
        return pr["state"], pr.get("merge_sha")

    def merge(self, url: str, edit: dict[str, str] | None = None) -> str:
        """Test helper: the customer's review merges the PR (optionally with an edit of their own)."""
        p, pr = self._pr(url)
        src = self.root / "branches" / pr["branch"].replace("/", "__")
        sha = uuid.uuid4().hex[:12]
        dst = self.root / "commits" / sha
        shutil.copytree(src, dst)
        for path, text in (edit or {}).items():
            (dst / path).write_text(text)
        pr.update(state="merged", merge_sha=sha)
        p.write_text(json.dumps(pr))
        return sha

    def files_at(self, ref: str, folder: str) -> dict[str, str]:
        d = self.root / "commits" / ref / folder
        return {str(f.relative_to(d)): f.read_text() for f in sorted(d.rglob("*")) if f.is_file()}
