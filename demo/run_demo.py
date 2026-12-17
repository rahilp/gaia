"""``make demo-local``: generate demo data, run Core end to end with the fake LLM, score against golden.

Quality, Mapping and Semantics join this run as they're built (Phase B).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo")]

import generate_demo_data as gen  # noqa: E402
from evaluate import score_meanings  # noqa: E402
from gaia.domain import Actor, load_config  # noqa: E402
from gaia.factory import build_local  # noqa: E402
from gaia.jobs.core import job_discover, job_drift, job_infer, job_profile, job_setup  # noqa: E402
from gaia.services.publish import auto_publish_hook  # noqa: E402
from gaia.services.review import ReviewService  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", help="reuse generated data instead of a temp folder")
    ap.add_argument("--state", default=":memory:")
    args = ap.parse_args()
    data = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="gaia_demo_"))
    if not (data / "manifest.json").exists():
        gen.write(gen.build(date.today(), 42), data, date.today(), 42)
    g = build_local(load_config(ROOT / "demo" / "gaia.local.yaml"), data, args.state)

    print("== Core: setup, discover, profile, infer")
    job_setup(g, "core")
    print("discover:", job_discover(g))
    print("profile: ", job_profile(g))
    print("infer:   ", job_infer(g))

    rows = g.store.select("gaia_column_meanings", {"is_current": True})
    score = score_meanings(rows)
    print("\n== Meanings vs golden (spec 8.7: >= 70% match, >= 2 evidence, ambiguous -> owner)")
    print(json.dumps(score.as_dict(), indent=1))
    print("routing:", dict(Counter(f"{r['status']}/{r['assigned_role']}" for r in rows)))

    print("\n== Review: engineer bulk-approves high-confidence items; they publish as UC comments")
    rv = ReviewService(
        g.store,
        bulk_min_confidence=g.cfg.review.bulk_approve_min_confidence,
        on_approved=auto_publish_hook(g),
    )
    eng = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
    res = rv.bulk_approve("column_meaning", [r["item_id"] for r in rv.queue()], eng)
    print(f"bulk approved {len(res.approved)}, left for people: {len(res.skipped)}")
    published = g.store.select("gaia_column_meanings", {"is_current": True, "status": "published"})
    print(f"published comments: {len(published)}")

    print("\n== Drift: someone edits a published comment by hand")
    target = published[0]
    g.extras["platform"].set_comment(  # type: ignore[attr-defined]
        f"{target['asset_id']}.{target['column_name']}",
        "edited in the catalog UI",
        actor="analyst@crunchyfit.example",
    )
    print("drift:", job_drift(g))
    calls = g.store.select("gaia_llm_calls")
    print(f"\nLLM calls: {len(calls)}, tokens: {sum(c['input_tokens'] + c['output_tokens'] for c in calls)}")
    ok = (
        score.accuracy >= 0.7
        and score.min_evidence_ok == score.total
        and score.ambiguous_to_owner == score.ambiguous_total
    )
    print("\nCORE ACCEPTANCE (8.7):", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
