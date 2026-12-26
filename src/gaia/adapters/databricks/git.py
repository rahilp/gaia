"""GitHub pull requests for pipeline promotion (spec 12.8, ``prod_deploy: git``).

The token comes from the customer's secret scope at run time (``pipelines.git_token_secret``); GAIA
stores only the reference. Writes go to a new ``gaia/...`` branch, never to the release branch."""

from __future__ import annotations

import base64
import re
from collections.abc import Collection
from typing import Any

API = "https://api.github.com"


class GitHubGitOps:
    def __init__(self, remote: str, token: str, session: Any = None) -> None:
        m = re.match(r"https://github\.com/([^/]+)/([^/.]+)", remote)
        if not m:
            raise ValueError(f"{remote} isn't a GitHub repository URL (other hosts aren't supported in v1)")
        self.repo = f"{m.group(1)}/{m.group(2)}"
        if session is None:
            import requests

            session = requests.Session()
        self.s = session
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        r = self.s.request(method, f"{API}/repos/{self.repo}{path}", timeout=30, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"GitHub {method} {path}: {r.status_code} {r.text[:200]}")
        return r.json() if r.text else {}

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
        sha = self._call("GET", f"/git/ref/heads/{base}")["object"]["sha"]
        self._call("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})
        for path, text in sorted(files.items()):
            cur = self.s.get(f"{API}/repos/{self.repo}/contents/{path}", params={"ref": branch}, timeout=30)
            payload = {
                "message": f"GAIA: {path}",
                "content": base64.b64encode(text.encode()).decode(),
                "branch": branch,
            }
            if cur.status_code == 200:
                payload["sha"] = cur.json()["sha"]
            self._call("PUT", f"/contents/{path}", json=payload)
        for path in sorted(delete):
            old = self._call("GET", f"/contents/{path}", params={"ref": branch})
            self._call(
                "DELETE",
                f"/contents/{path}",
                json={"message": f"GAIA: remove {path}", "sha": old["sha"], "branch": branch},
            )
        pr = self._call("POST", "/pulls", json={"title": title, "head": branch, "base": base, "body": body})
        return str(pr["html_url"])

    def pull_request_state(self, url: str) -> tuple[str, str | None]:
        pr = self._call("GET", f"/pulls/{url.rstrip('/').rsplit('/', 1)[1]}")
        if pr.get("merged"):
            return "merged", pr.get("merge_commit_sha")
        return str(pr.get("state", "open")), None

    def files_at(self, ref: str, folder: str) -> dict[str, str]:
        tree = self._call("GET", f"/git/trees/{ref}", params={"recursive": "1"})
        out = {}
        for t in tree.get("tree", []):
            if t["type"] == "blob" and t["path"].startswith(folder.rstrip("/") + "/"):
                blob = self._call("GET", f"/git/blobs/{t['sha']}")
                out[t["path"][len(folder.rstrip("/")) + 1 :]] = base64.b64decode(blob["content"]).decode(
                    errors="replace"
                )
        return out
