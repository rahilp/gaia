"""Score GAIA's output against the golden files (spec 8.7 acceptance and later milestones)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

GOLDEN = Path(__file__).parent / "golden"


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


@dataclass
class MeaningScore:
    total: int = 0
    matched: int = 0
    min_evidence_ok: int = 0
    ambiguous_total: int = 0
    ambiguous_to_owner: int = 0
    misses: list[str] = field(default_factory=list)
    ambiguous_misses: list[str] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return self.matched / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "matched": self.matched,
            "accuracy": round(self.accuracy, 3),
            "evidence_ok": self.min_evidence_ok,
            "ambiguous_total": self.ambiguous_total,
            "ambiguous_to_owner": self.ambiguous_to_owner,
            "misses": self.misses,
            "ambiguous_misses": self.ambiguous_misses,
        }


def load_golden_meanings() -> dict[str, dict[str, Any]]:
    data: dict[str, dict[str, Any]] = yaml.safe_load((GOLDEN / "meanings.yaml").read_text())
    return data


def score_meanings(rows: list[dict[str, Any]]) -> MeaningScore:
    """``rows`` are the *first AI proposal* (or current row) per column from gaia_column_meanings."""
    golden = load_golden_meanings()
    by_key = {f"{r['asset_id']}.{r['column_name']}".lower(): r for r in rows}
    s = MeaningScore()
    for asset, cols in golden.items():
        for col, g in cols.items():
            s.total += 1
            key = f"{asset}.{col}".lower()
            r = by_key.get(key)
            if g.get("ambiguous"):
                s.ambiguous_total += 1
                if r and r["status"] == "needs_owner":
                    s.ambiguous_to_owner += 1
                else:
                    s.ambiguous_misses.append(key)
            if r is None:
                s.misses.append(f"{key}: no proposal")
                continue
            ev = json.loads(r["evidence_json"] or "[]")
            if len(ev) >= 2:
                s.min_evidence_ok += 1
            names = {_norm(n) for n in g["names"]}
            if _norm(r["business_name"]) in names and r["semantic_type"] in g["types"]:
                s.matched += 1
            else:
                s.misses.append(f"{key}: got {r['business_name']!r}/{r['semantic_type']}")
    return s


@dataclass
class IssueScore:
    total: int = 0
    caught: list[int] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"total": self.total, "caught": len(self.caught), "missed": self.missed}


def _rule_columns(r: dict[str, Any]) -> set[str]:
    params = json.loads(r.get("params_json") or "{}")
    cols = {r.get("column_name"), params.get("left"), params.get("right"), params.get("timestamp_column")}
    cols |= set(params.get("columns") or [])
    return {str(c).lower() for c in cols if c}


def score_issues(rule_rows: list[dict[str, Any]]) -> IssueScore:
    """Quality 9.9 #1: a planted issue counts as caught when a current rule of a `catch_with` type covers
    its column and the rule's dry run found failing rows."""
    golden = yaml.safe_load((GOLDEN / "issues.yaml").read_text())
    score = IssueScore()
    for issue in golden["issues"]:
        score.total += 1
        hit = [
            r
            for r in rule_rows
            if r["asset_id"].lower() == issue["asset"].lower()
            and r["rule_type"] in issue["catch_with"]
            and issue["column"].lower() in _rule_columns(r)
            and (r.get("dryrun_rows_failed") or 0) > 0
        ]
        if hit:
            score.caught.append(issue["id"])
        else:
            score.missed.append(f"#{issue['id']} {issue['asset']}.{issue['column']}: {issue['issue']}")
    return score
