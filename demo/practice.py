"""Run GAIA on a practice company with the fake model and score it against the company's golden files.

Usage: python demo/practice.py [insurer|retailer|manufacturer] [--data-dir DIR] [--as-of 2026-12-22]

There is no pass mark: the fake model only knows Crunchy Fit's abbreviations, so its scores here are a floor
to compare a real model with. The run fails only when a job does.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo")]

import yaml  # noqa: E402

from evaluate import score_issues, score_joins, score_kpis, score_mappings, score_meanings  # noqa: E402
from gaia.demo.companies import COMPANIES  # noqa: E402
from gaia.domain import load_config  # noqa: E402
from gaia.factory import build_local  # noqa: E402
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup  # noqa: E402
from gaia.jobs.mapping import job_propose  # noqa: E402
from gaia.jobs.quality import job_draft  # noqa: E402
from gaia.jobs.semantics import job_discover as kpi_discover  # noqa: E402
from gaia.services.mapping.project import create_project, list_projects  # noqa: E402


def folder(key: str) -> Path:
    return ROOT / "demo" / "companies" / key


def build(key: str, data: Path, backend: Any = None) -> Any:
    """GAIA over a company's data folder. ``backend``: a model other than the fake one."""
    return build_local(load_config(folder(key) / "gaia.local.yaml"), data, backend=backend)


def run(g: Any, key: str) -> dict[str, Any]:
    """Draft everything GAIA drafts from the raw data, and score it. Nothing is approved or written."""
    golden = folder(key) / "golden"
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    job_draft(g)
    job_setup(g, "mapping")
    for target, spec in yaml.safe_load((golden / "mapping.yaml").read_text())["targets"].items():
        text = (folder(key) / "targets" / f"{target}.yaml").read_text()
        create_project(g, f"{key}_{target}", text, spec["sources"], "practice")
    job_propose(g)
    job_setup(g, "semantics")
    kpi_discover(g)

    def current(table: str) -> list[dict[str, Any]]:
        return g.store.select(table, {"is_current": True})

    required = {p.entity: {c.name for c in p.model.columns if c.required} for p in list_projects(g)}
    return {
        "meanings": score_meanings(current("gaia_column_meanings"), golden=golden).as_dict(),
        "issues": score_issues(current("gaia_dq_rules"), golden=golden).as_dict(),
        "mappings": score_mappings(current("gaia_mappings"), required, golden=golden).as_dict(),
        "joins": score_joins(current("gaia_map_joins"), golden=golden).as_dict(),
        "kpis": score_kpis(current("gaia_kpi_candidates"), golden=golden).as_dict(),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("company", choices=list(COMPANIES))
    ap.add_argument("--data-dir", help="reuse a folder, or where to write the data")
    ap.add_argument("--as-of", default=date.today().isoformat())
    args = ap.parse_args()
    data = Path(args.data_dir or tempfile.mkdtemp(prefix=f"gaia_{args.company}_"))
    if not (data / "manifest.json").exists():
        COMPANIES[args.company].write(data, date.fromisoformat(args.as_of))
    g = build(args.company, data)
    scores = run(g, args.company)
    print(json.dumps(scores, indent=1))
    calls = g.store.select("gaia_llm_calls")
    print(f"model calls: {len(calls)}, tokens: {sum(c['input_tokens'] + c['output_tokens'] for c in calls)}")
    bad = [f"{r['job']}: {r['status']}" for r in g.store.select("gaia_runs") if r["status"] != "succeeded"]
    print("jobs:", bad or "all succeeded")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
