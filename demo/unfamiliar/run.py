"""Run Gaia on public data it has never seen, with no AI service, and score it against truth.yaml.

Usage: python demo/unfamiliar/run.py DATA_DIR read                 reads and profiles every table (minutes)
       python demo/unfamiliar/run.py DATA_DIR floor|ceiling     drafts from that, and scores the drafts
       python demo/unfamiliar/run.py DATA_DIR queries           ceiling, plus one saved query for each true link
Results go to DATA_DIR/_results.

Gaia's drafts need a model, and none is called here. Two stand-ins bracket what a real one could do:
  floor    the test suite's fake model, which only knows the demo's abbreviations
  ceiling  the same, but told which columns are keys (from truth.yaml): what is still wrong with it is
           wrong in Gaia's own code, however good the model is
Nothing is tuned to these datasets, and nothing outside DATA_DIR is written.
"""

from __future__ import annotations

import argparse
import collections
import json
import logging
import shutil
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "src")]

from gaia.domain import load_config  # noqa: E402
from gaia.domain.mapping import TargetColumn, TargetModel  # noqa: E402
from gaia.factory import build_local  # noqa: E402
from gaia.jobs.core import job_discover, job_infer, job_setup  # noqa: E402
from gaia.jobs.quality import job_draft  # noqa: E402
from gaia.llm.backends.fake import FakeBackend  # noqa: E402
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS  # noqa: E402
from gaia.services.discovery import profile_assets  # noqa: E402
from gaia.services.mapping.joins import candidate_edges, measure_edge  # noqa: E402
from gaia.services.mapping.project import Project  # noqa: E402


def ceiling_backend(truth: dict[str, Any]) -> FakeBackend:
    ids = {(f"unseen.{t}", c.lower()) for t, keys in truth["keys"].items() for k in keys[:1] for c in k}
    refs = {(f"unseen.{link[0]}", link[1].lower()) for link in truth["links"]}

    def meanings(ctx: dict[str, Any]) -> dict[str, Any]:
        out = DEFAULT_RESPONDERS["column_meanings"](ctx)
        for c in out["columns"]:
            ref = (ctx["table"], c["column_name"].lower())
            if ref in ids or ref in refs:
                c["semantic_type"] = "identifier" if ref in ids else "foreign_key"
                c["confidence"], c["question_for_owner"] = 0.95, None
        return out

    return FakeBackend(responders={**DEFAULT_RESPONDERS, "column_meanings": meanings})


def check_profiles(g: Any, data: Path) -> dict[str, Any]:
    """Gaia's row, null and distinct counts against pandas reading the same files."""
    import pandas as pd

    out: dict[str, Any] = {"tables": 0, "columns": 0, "wrong": [], "not_compared": 0, "missing": []}
    for a in g.store.select("gaia_assets", order_by="asset_id"):
        rows = g.store.select("gaia_profiles", {"asset_id": a["asset_id"]})
        if not rows:
            out["missing"].append(a["asset_id"])
            continue
        out["tables"] += 1
        _, schema, table = a["asset_id"].split(".")
        df = pd.read_parquet(data / schema / f"{table}.parquet")
        for r in rows:
            p = json.loads(r["profile_json"])
            out["columns"] += 1
            s = df[r["column_name"]]
            if s.map(lambda v: isinstance(v, dict | list) or hasattr(v, "shape")).any():
                out["not_compared"] += 1
                continue
            want = (len(df), int(s.isna().sum()), int(s.nunique()))
            got = (p["table_row_count"], p["null_count"], p["distinct_count"])
            if want != got:
                out["wrong"].append([a["asset_id"], r["column_name"], got, want])
    return out


def score_keys(g: Any, truth: dict[str, Any]) -> dict[str, Any]:
    keys: dict[str, Any] = {}
    rows = g.store.select("gaia_table_keys", {"is_current": True})
    primary = {r["asset_id"].removeprefix("unseen."): r for r in rows if r["kind"] == "primary"}
    for table, ok in truth["keys"].items():
        r = primary.get(table)
        got = json.loads(r["columns_json"]) if r else None
        blocked = bool(r and r["rationale"])  # shown, but the data contradicts it: can't be approved
        right = {frozenset(c.lower() for c in k) for k in ok}
        mine = frozenset(c.lower() for c in got or [])
        if got is None:
            verdict = "none found, none exists" if not ok else "MISSED"
        elif blocked:
            verdict = "shown as not clean"
        else:
            verdict = "right" if mine in right else "unique, but not a real key"
        keys[table] = {"gaia": got, "verdict": verdict, "confidence": r["confidence"] if r else None}
    found = {
        (r["asset_id"], json.loads(r["columns_json"])[0].lower(), r["ref_asset"])
        for r in rows
        if r["kind"] == "foreign"
    }
    want = {(f"unseen.{a}", c.lower(), f"unseen.{p}"): share for a, c, p, _, share in truth["links"]}
    return {
        "primary": keys,
        "links_found": sorted(map(list, found & set(want))),
        "links_missed": sorted([*k, want[k]] for k in set(want) - found),
        "links_extra": sorted(map(list, found - set(want))),
    }


def read(g: Any, data: Path, res: dict[str, Any], limit: float) -> None:
    """Discover, then profile one table at a time, narrow ones first, giving up on one after ``limit`` seconds."""
    job_setup(g, "core")
    job_setup(g, "quality")
    job_discover(g)
    width = {a.asset_id: len(g.engine.columns(a)) for a in g.engine.assets()}
    res["tables"] = {}
    for asset, cols in sorted(width.items(), key=lambda x: x[1]):
        stop = threading.Timer(limit, g.engine.spark.sparkContext.cancelAllJobs)
        stop.start()
        t = time.time()
        stats = profile_assets(g, [asset])
        took = round(time.time() - t, 1)
        stop.cancel()
        res["tables"][asset] = {"columns": cols, "seconds": took, "errors": [e[:400] for e in stats.errors]}
        print(asset, res["tables"][asset], flush=True)
    res["profiles"] = check_profiles(g, data)


def score_joins(g: Any, truth: dict[str, Any]) -> list[dict[str, Any]]:
    """The joins Mapping would plan for each pair of tables that really are linked, with the measured match."""
    job_setup(g, "mapping")
    out = []
    pairs = {(a, p) for a, _, p, _, _ in truth["links"]}
    for a, p in sorted(pairs):
        want = {(c.lower(), k.lower()) for x, c, y, k, _ in truth["links"] if (x, y) == (a, p)}
        project = Project("probe", "probe", TargetModel(target="probe", columns=[TargetColumn(name="x", type="string")]), [f"unseen.{a}", f"unseen.{p}"], "probe")  # fmt: skip
        found = []
        for e in candidate_edges(g, project):
            measure_edge(g, e, fixes=False)
            left = (e.left_column.lower(), e.right_column.lower())
            pair = left if e.left_asset == f"unseen.{a}" else left[::-1]
            found.append(
                {"on": pair, "right": pair in want, "match_rate": e.match_rate, "why": e.evidence[:2]}
            )
        missed = sorted(want - {f["on"] for f in found})
        out.append({"tables": [a, p], "found": found, "missed": missed})
    return out


def draft(g: Any, truth: dict[str, Any], res: dict[str, Any]) -> None:
    for name, job in (("infer", job_infer), ("quality", job_draft)):
        t = time.time()
        try:
            res["errors"][name] = [e[:400] for e in getattr(job(g), "errors", None) or []]
        except Exception as e:
            res["errors"][name] = [f"{type(e).__name__}: {str(e)[:400]}"]
        print(name, round(time.time() - t, 1), "s", flush=True)
    res["keys"] = score_keys(g, truth)
    res["mapping_joins"] = score_joins(g, truth)
    fields = (
        "asset_id column_name rule_type params_json severity origin dryrun_fail_rate evidence_json status"
    )
    res["rules"] = [
        {k: r[k] for k in fields.split()} for r in g.store.select("gaia_dq_rules", {"is_current": True})
    ]
    fields = "asset_id column_name data_type semantic_type status confidence"
    res["meanings"] = [
        {k: r[k] for k in fields.split()}
        for r in g.store.select("gaia_column_meanings", {"is_current": True})
    ]
    calls: dict[str, Any] = collections.defaultdict(list)
    for c in g.store.select("gaia_llm_calls"):
        calls[c["purpose"]].append((c["input_tokens"], c["output_tokens"]))
    res["model_calls"] = {
        k: {
            "calls": len(v),
            "input": sum(a for a, _ in v),
            "largest_input": max(a for a, _ in v),
            "output": sum(b for _, b in v),
        }
        for k, v in calls.items()
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("data")
    ap.add_argument("stage", choices=["read", "floor", "ceiling", "queries"])
    ap.add_argument("--limit", type=float, default=300, help="seconds before giving up on one table")
    args = ap.parse_args()
    logging.basicConfig(level=logging.ERROR)
    data, out = Path(args.data), Path(args.data) / "_results"
    out.mkdir(exist_ok=True)
    truth = yaml.safe_load((HERE / "truth.yaml").read_text())
    state = out / f"{args.stage}.db"
    state.unlink(missing_ok=True)
    if args.stage != "read":
        shutil.copy(out / "read.db", state)
    backend = ceiling_backend(truth) if args.stage in ("ceiling", "queries") else FakeBackend()
    g = build_local(load_config(HERE / "gaia.local.yaml"), data, state, backend=backend)
    res: dict[str, Any] = {"stage": args.stage, "errors": {}}
    if args.stage == "queries":
        g.extras["platform"].query_history = [
            {
                "statement_text": f"SELECT COUNT(*) FROM unseen.{a} x JOIN unseen.{p} y ON x.`{c}` = y.`{k}`",
                "executed_by": "analyst@example.com",
                "start_time": datetime.now(UTC).isoformat(),
            }
            for a, c, p, k, _ in truth["links"]
        ]
    if args.stage == "read":
        read(g, data, res, args.limit)
    else:
        draft(g, truth, res)
    (out / f"{args.stage}.json").write_text(json.dumps(res, indent=1, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
