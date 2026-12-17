"""``gaia`` command line, mainly for local runs and admins.

Examples (local demo):
  gaia --config demo/gaia.local.yaml --data-dir demo/data --state .gaia/state.db setup
  gaia ... discover && gaia ... profile && gaia ... infer
  gaia ... queue --role owner
  gaia ... approve <item_id> --as eng@x --groups data-engineers@crunchyfit.example
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

from gaia.domain import Actor


def _print(obj: Any) -> None:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = dataclasses.asdict(obj)
    print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gaia", description="GAIA: AI drafts, people approve.")
    ap.add_argument("--config", required=True)
    ap.add_argument("--data-dir", help="local adapter: folder made by demo/generate_demo_data.py")
    ap.add_argument("--state", default=".gaia/state.db", help="local adapter: SQLite state file")
    ap.add_argument("--catalog")
    ap.add_argument("--schema")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument("module", nargs="?", default="core", choices=["core", "quality", "mapping", "semantics"])
    sub.add_parser("discover")
    for name in ("profile", "infer"):
        p = sub.add_parser(name)
        p.add_argument("--force", action="store_true")
        p.add_argument("--asset", action="append")
    sub.add_parser("publish")
    sub.add_parser("drift")
    q = sub.add_parser("queue")
    q.add_argument("--role")
    q.add_argument("--module")
    q.add_argument("--min-confidence", type=float)
    for name in ("approve", "reject", "bulk-approve"):
        p = sub.add_parser(name)
        p.add_argument("item_ids", nargs="+")
        p.add_argument("--type", default="column_meaning")
        p.add_argument("--as", dest="actor", required=True)
        p.add_argument("--groups", default="")
        if name == "approve":
            p.add_argument("--note")
            p.add_argument(
                "--set", action="append", default=[], help="field=value edit, e.g. business_name=Order Date"
            )
        if name == "reject":
            p.add_argument("--reason", required=True)
    args = ap.parse_args(argv)

    if args.state and args.state != ":memory:":
        Path(args.state).parent.mkdir(parents=True, exist_ok=True)
    from gaia.factory import build_from_args
    from gaia.jobs import core as jobs
    from gaia.services.publish import auto_publish_hook
    from gaia.services.review import ReviewService

    g = build_from_args(args)
    if args.cmd == "setup":
        _print(jobs.job_setup(g, args.module))
    elif args.cmd == "discover":
        _print(jobs.job_discover(g))
    elif args.cmd == "profile":
        _print(jobs.job_profile(g, force=args.force, assets=args.asset))
    elif args.cmd == "infer":
        _print(jobs.job_infer(g, force=args.force, assets=args.asset))
    elif args.cmd == "publish":
        _print(jobs.job_publish(g))
    elif args.cmd == "drift":
        _print(jobs.job_drift(g))
    else:
        rv = ReviewService(
            g.store,
            bulk_min_confidence=g.cfg.review.bulk_approve_min_confidence,
            on_approved=auto_publish_hook(g),
        )
        if args.cmd == "queue":
            rows = rv.queue(module=args.module, role=args.role, min_confidence=args.min_confidence)
            for r in rows:
                print(
                    f"{r['item_id']}  {r['confidence']:.2f}  {r['status']:<11} {r['assigned_role']:<8} "
                    f"{r['asset']}.{r['title']}  {r['summary']}"
                )
            print(f"{len(rows)} item(s)", file=sys.stderr)
            return 0
        actor = Actor(name=args.actor, groups=[x for x in args.groups.split(",") if x])
        if args.cmd == "approve":
            edits = dict(kv.split("=", 1) for kv in args.set) or None
            for iid in args.item_ids:
                rv.approve(args.type, iid, actor, note=args.note, edits=edits)
                _print({"item_id": iid, "status": rv.get(args.type, iid)["status"]})
        elif args.cmd == "reject":
            for iid in args.item_ids:
                rv.reject(args.type, iid, actor, reason=args.reason)
                _print({"item_id": iid, "status": rv.get(args.type, iid)["status"]})
        elif args.cmd == "bulk-approve":
            _print(rv.bulk_approve(args.type, args.item_ids, actor))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
