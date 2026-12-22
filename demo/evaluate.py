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


def load_golden_meanings(golden: Path = GOLDEN) -> dict[str, dict[str, Any]]:
    data: dict[str, dict[str, Any]] = yaml.safe_load((golden / "meanings.yaml").read_text())
    return data


def score_meanings(rows: list[dict[str, Any]], *, golden: Path = GOLDEN) -> MeaningScore:
    """``rows`` are the *first AI proposal* (or current row) per column from gaia_column_meanings."""
    expected = load_golden_meanings(golden)
    by_key = {f"{r['asset_id']}.{r['column_name']}".lower(): r for r in rows}
    s = MeaningScore()
    for asset, cols in expected.items():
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


def score_issues(rule_rows: list[dict[str, Any]], *, golden: Path = GOLDEN) -> IssueScore:
    """Quality 9.9 #1: a planted issue counts as caught when a current rule of a `catch_with` type covers
    its column and the rule's dry run found failing rows."""
    expected = yaml.safe_load((golden / "issues.yaml").read_text())
    score = IssueScore()
    for issue in expected["issues"]:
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


# --- Mapping (spec 10.7) ---------------------------------------------------------------------------
def _norm_expr(s: str | None) -> str:
    """Compare expressions without alias prefixes, quoting, whitespace or case."""
    return _norm(re.sub(r"\b[A-Za-z_][A-Za-z0-9_]*\.(?=[A-Za-z_`])", "", (s or "").replace("`", "")))


@dataclass
class MappingScore:
    total: int = 0
    matched: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    required_unhandled: list[str] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return len(self.matched) / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "matched": len(self.matched),
            "accuracy": round(self.accuracy, 3),
            "mismatched": self.mismatched,
            "required_unhandled": self.required_unhandled,
        }


def load_golden_mapping(golden: Path = GOLDEN) -> dict[str, Any]:
    return dict(yaml.safe_load((golden / "mapping.yaml").read_text())["targets"])


def _one_of(v: Any) -> list[Any]:
    """A golden answer, or a list of answers that are all right."""
    return v if isinstance(v, list) else [v]


def score_mappings(
    rows: list[dict[str, Any]], required: dict[str, set[str]] | None = None, *, golden: Path = GOLDEN
) -> MappingScore:
    """10.7 #1: a proposal counts as accepted without edit when its sources and transform type match the
    golden file and, where the golden file gives an expression, the expression matches too. ``transform`` and
    ``expr`` may each list several right answers.
    ``required`` (target -> column names) adds the check that every required column is mapped or flagged."""
    expected = load_golden_mapping(golden)
    by_key = {(str(r["target_entity"]).lower(), str(r["target_column"]).lower()): r for r in rows}
    score = MappingScore()
    for target, spec in expected.items():
        for col, want in spec["columns"].items():
            score.total += 1
            key = f"{target}.{col}"
            r = by_key.get((target.lower(), col.lower()))
            if r is None:
                score.mismatched.append(f"{key}: no proposal")
                continue
            got_src = {s.lower() for s in json.loads(r.get("source_refs_json") or "[]")}
            ok = got_src == {s.lower() for s in want["sources"]} and r.get("transform_type") in _one_of(
                want["transform"]
            )
            if ok and want.get("expr"):
                ok = _norm_expr(r.get("transform_expr")) in {_norm_expr(e) for e in _one_of(want["expr"])}
            if ok:
                score.matched.append(key)
            else:
                score.mismatched.append(
                    f"{key}: got {sorted(got_src)} {r.get('transform_type')} {r.get('transform_expr')!r}"
                )
    for target, cols in (required or {}).items():
        for col in cols:
            r = by_key.get((target.lower(), col.lower()))
            handled = r is not None and (
                (r.get("transform_type") not in (None, "unmapped")) or r.get("status") == "needs_owner"
            )
            if not handled:
                score.required_unhandled.append(f"{target}.{col}")
    return score


def score_ref_tables(
    tables: list[dict[str, Any]], values: list[dict[str, Any]], *, golden: Path = GOLDEN
) -> list[str]:
    """Reference tables in the golden file: each exists with its default and translations. Returns
    mismatches (empty when all match)."""
    out: list[str] = []
    head = {str(t["ref_table_id"]): t for t in tables}
    for target, spec in load_golden_mapping(golden).items():
        for col, want in spec["columns"].items():
            ref = want.get("ref_table")
            if not ref:
                continue
            rid = str(want["expr"]).split("'")[1]
            t = head.get(rid)
            if t is None:
                out.append(f"{target}.{col}: no reference table {rid}")
                continue
            got = {
                str(v["source_code"]): v["target_value"]
                for v in values
                if v["ref_table_id"] == rid and v["ref_version"] == t["version"] and v["target_value"]
            }
            if got != {str(k): v for k, v in ref["values"].items()} or t["default_value"] != ref["default"]:
                out.append(f"{target}.{col}: {rid} has {got}, default {t['default_value']!r}")
    return out


@dataclass
class JoinScore:
    total: int = 0
    found: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"total": self.total, "found": len(self.found), "missed": self.missed}


def score_joins(rows: list[dict[str, Any]], tolerance: float = 0.05, *, golden: Path = GOLDEN) -> JoinScore:
    """10.7 #2: each golden join is proposed on the same key columns, with a match rate within 5 points.
    ``also_on`` lists the other column pairs of a composite key; they must be in the condition too."""
    expected = load_golden_mapping(golden)
    score = JoinScore()
    for target, spec in expected.items():
        for j in spec.get("joins") or []:
            score.total += 1
            la, lc = j["left"].rsplit(".", 1)
            ra, rc = j["right"].rsplit(".", 1)
            label = f"{target}: {j['left']} = {j['right']}"
            hit = None
            for r in rows:
                if str(r["target_entity"]).lower() != target.lower():
                    continue
                assets = {str(r["left_asset"]).lower(), str(r["right_asset"]).lower()}
                cond = _norm_expr(r.get("condition_sql"))
                keys = [lc, rc, *(c for pair in j.get("also_on") or [] for c in pair)]
                if assets == {la.lower(), ra.lower()} and all(_norm(c) in cond for c in keys):
                    hit = r
                    break
            if hit is None:
                score.missed.append(f"{label}: not proposed")
            elif abs(float(hit["expected_match_rate"] or 0) - float(j["expected_match_rate"])) > tolerance:
                score.missed.append(
                    f"{label}: match {hit['expected_match_rate']:.3f} vs {j['expected_match_rate']}"
                )
            else:
                score.found.append(label)
    return score


# --- Semantics (spec 11.8) ---------------------------------------------------------------------------
@dataclass
class KPIScore:
    total_variants: int = 0
    found: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    summaries_ok: list[str] = field(default_factory=list)
    summaries_missing: list[str] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return len(self.found) / self.total_variants if self.total_variants else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "variants": self.total_variants,
            "found": len(self.found),
            "recall": round(self.recall, 3),
            "missed": self.missed,
            "summaries_ok": self.summaries_ok,
            "summaries_missing": self.summaries_missing,
        }


def score_kpis(candidate_rows: list[dict[str, Any]], *, golden: Path = GOLDEN) -> KPIScore:
    """11.8 #1: a planted variant is found when a candidate has a variant with the same expression, filter
    and time column. 11.8 #2: the candidate's diff summary names every planted difference (rubric words)."""
    expected = yaml.safe_load((golden / "kpis.yaml").read_text())["kpis"]
    score = KPIScore()
    for kpi, spec in expected.items():
        holder = None
        for want in spec["variants"]:
            score.total_variants += 1
            hit = None
            for c in candidate_rows:
                for v in json.loads(c.get("variants_json") or "[]"):
                    same_expr = _norm_expr(v["expression"]) == _norm_expr(want["expression"])
                    want_f = _one_of(want["filter"]) if want.get("filter") else []
                    same_filter = sorted(_norm_expr(f) for f in v["filters"]) == sorted(
                        _norm_expr(f) for f in want_f
                    )
                    same_time = _norm(v.get("time_column")) == _norm(want.get("time_column"))
                    if same_expr and same_filter and same_time:
                        hit = c
            if hit is None:
                score.missed.append(f"{kpi}.{want['id']}")
            else:
                score.found.append(f"{kpi}.{want['id']}")
                holder = holder or hit
        summary = str((holder or {}).get("diff_summary") or "").lower()
        missing = [
            alts[0] for alts in spec.get("must_mention", []) if not any(a.lower() in summary for a in alts)
        ]
        (score.summaries_missing if missing or not summary else score.summaries_ok).append(
            kpi + (f": missing {missing}" if missing else "")
        )
    return score
