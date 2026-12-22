"""``make demo-local``: generate demo data, run Core end to end with the fake LLM, score against golden.

Then Quality: draft rules, approve, run, score, monitor, and an injected ZIP-blank anomaly (spec 9.9).
Mapping and Semantics join this run as they're built (Phase B).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo")]

import generate_demo_data as gen  # noqa: E402
from evaluate import (  # noqa: E402
    score_issues,
    score_joins,
    score_kpis,
    score_mappings,
    score_meanings,
    score_ref_tables,
)
from gaia.domain import Actor, AssetRef, load_config  # noqa: E402
from gaia.factory import build_local  # noqa: E402
from gaia.jobs.core import job_discover, job_drift, job_infer, job_profile, job_setup  # noqa: E402
from gaia.jobs.mapping import job_codegen, job_propose  # noqa: E402
from gaia.jobs.quality import job_draft, job_monitor, job_run  # noqa: E402
from gaia.jobs.semantics import job_discover as kpi_discover  # noqa: E402
from gaia.services.mapping.project import create_project, list_projects  # noqa: E402
from gaia.services.publish import auto_publish_hook  # noqa: E402
from gaia.services.quality.run import DQCheckFailed, check  # noqa: E402
from gaia.services.review import ReviewService  # noqa: E402
from gaia.services.semantics.decide import KPIChoice, certify  # noqa: E402
from gaia.services.semantics.sql import measure_value  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", help="reuse generated data instead of a temp folder")
    ap.add_argument("--state", default=":memory:")
    ap.add_argument(
        "--store",
        choices=["sqlite", "delta"],
        default="sqlite",
        help="delta: keep GAIA's state in Delta tables with the Databricks state store (needs make jars)",
    )
    args = ap.parse_args()
    data = Path(tempfile.mkdtemp(prefix="gaia_demo_"))
    if args.data_dir and (Path(args.data_dir) / "manifest.json").exists():
        shutil.copytree(args.data_dir, data, dirs_exist_ok=True)  # the anomaly step edits the data
    if not (data / "manifest.json").exists():
        gen.write(gen.build(date.today(), 42), data, date.today(), 42)
    g = build_local(load_config(ROOT / "demo" / "gaia.local.yaml"), data, args.state)
    if args.store == "delta":
        from gaia.adapters.databricks import DeltaStateStore, SparkRunner

        g.store = DeltaStateStore(SparkRunner(g.engine.spark), "spark_catalog", "gaia_state")  # type: ignore[attr-defined]
        g.store.ensure_schema()
        print("state store: Delta tables in spark_catalog.gaia_state")

    ok = core(g)
    q_ok = quality(g, data)
    m_ok = mapping(g)
    s_ok = semantics(g)
    calls = g.store.select("gaia_llm_calls")
    print(f"\nLLM calls: {len(calls)}, tokens: {sum(c['input_tokens'] + c['output_tokens'] for c in calls)}")
    return 0 if ok and q_ok and m_ok and s_ok else 1


def core(g) -> bool:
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
    ok = (
        score.accuracy >= 0.7
        and score.min_evidence_ok == score.total
        and score.ambiguous_to_owner == score.ambiguous_total
    )
    print("\nCORE ACCEPTANCE (8.7):", "PASS" if ok else "FAIL")
    return ok


def scores_ok(g) -> bool:
    runs = [r["run_id"] for r in g.store.select("gaia_runs", {"job": "gaia-dq-run"})]
    pairs = {(s["run_id"], s["asset_id"]) for s in g.store.select("gaia_dq_scores", {"run_id": runs})}
    return len(pairs) == 6 * len(runs)


def quality(g, data: Path) -> bool:
    print("\n== Quality: setup, draft rules (baseline + model), dry-run each")
    job_setup(g, "quality")
    print("draft:", job_draft(g))
    issues = score_issues(g.store.select("gaia_dq_rules", {"is_current": True}))
    print("planted issues caught by a proposed rule with a dry-run failure:", issues.as_dict())

    print("\n== Review: an admin approves every proposed rule (a real team reviews them in the app)")
    rv = ReviewService(g.store)
    admin = Actor(name="gaia-admin@insightglobal.example")
    for r in g.store.select("gaia_dq_rules", {"is_current": True, "status": "proposed"}):
        rv.approve("dq_rule", r["rule_id"], admin, note="demo")

    print("\n== gaia-dq-run x3 (deterministic, no model) + gaia-dq-monitor after each")
    for _ in range(3):
        print("run:", job_run(g))
        job_monitor(g)
    dq_runs = [r["run_id"] for r in g.store.select("gaia_runs", {"job": "gaia-dq-run"})]
    dq_calls = len(g.store.select("gaia_llm_calls", {"run_id": dq_runs}))
    print(f"model calls from gaia-dq-run: {dq_calls}")
    last = dq_runs[-1]
    for s in g.store.select("gaia_dq_scores", {"run_id": last}, order_by="asset_id"):
        print(f"  score {s['asset_id']:<26} overall {s['overall']:.3f}")

    print("\n== Pipeline hook: gaia.quality.check(txn_hdr, fail_on='error')")
    stopped = False
    try:
        check(g, "gaia_demo.pos.txn_hdr", fail_on="error")
    except DQCheckFailed as e:
        stopped = True
        print("pipeline stopped:\n" + e.report.summary())

    print("\n== Anomaly: ZIP blanks raised from 1% to 20%, then the next run and monitor")
    gen.set_zip_blank_rate(data, 0.20)
    g.engine.refresh()
    job_run(g)
    print("monitor:", job_monitor(g))
    incidents = g.store.select("gaia_dq_incidents")
    for i in incidents:
        print(
            f"  [{i['kind']}] {i['summary']}\n    cause: {i['likely_cause']}\n    action: {i['suggested_action']}"
        )
    ok = (
        len(issues.caught) >= 8
        and dq_calls == 0
        and stopped
        and len(incidents) == 1
        and "ZIP" in incidents[0]["summary"]
        and "20%" in incidents[0]["summary"]
        and scores_ok(g)
    )
    print("\nQUALITY ACCEPTANCE (9.9 #1, #2, #4, #5, #6):", "PASS" if ok else "FAIL")
    return ok


def mapping(g) -> bool:
    print("\n== Mapping: two projects (customer, order) from CRM, POS and ERP sources")
    job_setup(g, "mapping")
    targets = ROOT / "demo" / "targets"
    create_project(
        g,
        "crunchy_customer",
        (targets / "customer.yaml").read_text(),
        ["gaia_demo.crm.mbr_mstr", "gaia_demo.crm.mbr_addr", "gaia_demo.erp.cust"],
        "demo",
    )
    create_project(
        g,
        "crunchy_order",
        (targets / "order.yaml").read_text(),
        ["gaia_demo.pos.txn_hdr", "gaia_demo.erp.loc"],
        "demo",
    )
    print("propose:", job_propose(g))
    maps = g.store.select("gaia_mappings", {"is_current": True})
    joins = g.store.select("gaia_map_joins", {"is_current": True})
    for j in joins:
        print(f"  join {j['condition_sql']:<40} match {j['expected_match_rate']:.1%}  {j['status']}")
    required = {}
    for p in list_projects(g):
        required[p.entity] = {c.name for c in p.model.columns if c.required}
    m_score = score_mappings(maps, required)
    j_score = score_joins(joins)
    print("mappings vs golden:", json.dumps(m_score.as_dict()))
    print("joins vs golden:   ", json.dumps(j_score.as_dict()))
    ref_miss = score_ref_tables(
        g.store.select("gaia_ref_tables", {"is_current": True}), g.store.select("gaia_ref_values")
    )
    print("reference tables vs golden:", ref_miss or "all match")

    print("\n== Review: an admin approves joins and mappings; GAIA generates and validates code")
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    admin = Actor(name="gaia-admin@insightglobal.example")
    for kind, table, key in (
        ("map_join", "gaia_map_joins", "join_id"),
        ("mapping", "gaia_mappings", "mapping_id"),
        ("ref_table", "gaia_ref_tables", "ref_table_id"),
    ):
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner"):
                rv.approve(kind, r[key], admin, note="demo")
    print("codegen:", job_codegen(g))
    arts = g.store.select("gaia_map_artifacts", {"is_current": True})
    before = {a["target_object"]: g.engine.table_exists(AssetRef.parse(a["target_object"])) for a in arts}
    validated = all(a["validation_status"] == "passed" for a in arts) and len(arts) == 2
    for a in arts:
        checks = json.loads(a["validation_report_json"])["checks"]
        print(
            f"  {a['target_object']}: validation {a['validation_status']}, "
            f"{checks['row_count']['target_rows']:,} rows; exists before approval: {before[a['target_object']]}"
        )

    print("\n== Approve each artifact (one at a time): GAIA writes the target, then proposes its rules")
    for a in arts:
        rv.approve("map_artifact", a["artifact_id"], admin, note="demo")
    arts = g.store.select("gaia_map_artifacts", {"is_current": True})
    written = all(
        a["status"] == "published" and g.engine.table_exists(AssetRef.parse(a["target_object"])) for a in arts
    )
    for r in g.store.select("gaia_dq_rules", {"is_current": True, "status": "proposed"}):
        if r["asset_id"].startswith("gaia_demo.curated."):
            rv.approve("dq_rule", r["rule_id"], admin, note="demo")
    run = job_run(g, assets=[a["target_object"] for a in arts])
    print("target rules run:", run)
    ok = (
        m_score.accuracy >= 0.6
        and not m_score.required_unhandled
        and not j_score.missed
        and not ref_miss
        and validated
        and not any(before.values())
        and written
        and run.rules > 0
        and run.failed == 0
    )
    print("\nMAPPING ACCEPTANCE (10.7 #1-#4):", "PASS" if ok else "FAIL")
    return ok


def semantics(g) -> bool:
    import yaml

    print("\n== Semantics: find KPI variants in 200 logged queries; the model explains the differences")
    job_setup(g, "semantics")
    print("discover:", kpi_discover(g))
    cands = g.store.select("gaia_kpi_candidates", {"is_current": True})
    for c in cands:
        print(f"  {c['kpi_name']} ({c['source_asset']}) -> {c['assigned_to']}\n    {c['diff_summary']}")
        for v in json.loads(c["variants_json"]):
            print(
                f"      {v['variant_id']} {v['usage_count']:>3} uses  {v['sql']}"
                + (f"  by {v['time_column']}" if v.get("time_column") else "")
            )
    k_score = score_kpis(cands)
    print("KPI variants vs golden:", json.dumps(k_score.as_dict()))

    print("\n== Owners certify: Finance splits revenue into gross and net; CRM picks status A only")
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    fin = Actor(name="cfo@crunchyfit.example", groups=["finance-stewards@crunchyfit.example"])
    crm = Actor(name="crm-lead@crunchyfit.example", groups=["crm-stewards@crunchyfit.example"])
    kpis = certify(
        g,
        rv,
        "gaia_demo.pos.txn_hdr:revenue",
        fin,
        [
            KPIChoice("Gross revenue", "v1"),
            KPIChoice("Net revenue", "v2", definition="Transaction amount minus refunds, by order date."),
        ],
    )
    kpis += certify(g, rv, "gaia_demo.crm.mbr_mstr:active_members", crm, [KPIChoice("Active members", "v1")])
    same = True
    for k in kpis:
        view = AssetRef.parse(
            f"{g.cfg.semantics.metric_view_schema}.{AssetRef.parse(k['source_asset']).table}_metrics"
        )
        mname = k["name"].lower().replace(" ", "_")
        got = g.publisher.measure_value(view, mname) if k["status"] == "published" else None
        want = measure_value(g, k["source_asset"], k["expression_sql"])
        same = same and got is not None and abs(float(got) - float(want)) < 1e-6
        print(f"  {k['status']:<9} {view.asset_id}#{mname}: metric view {got} vs certified SQL {want}")

    print("\n== Drift: someone edits net_revenue in the metric view by hand")
    view = AssetRef.parse(f"{g.cfg.semantics.metric_view_schema}.txn_hdr_metrics")
    spec = yaml.safe_load(g.publisher.get_metric_view(view))
    for m in spec["measures"]:
        if m["name"] == "net_revenue":
            m["expr"] = "SUM(AMT - TAX_AMT)"
    g.extras["platform"].set_metric_view(
        view.asset_id, yaml.safe_dump(spec), actor="analyst@crunchyfit.example"
    )
    drift = job_drift(g)
    print("drift:", drift)
    net = g.store.select("gaia_kpis", {"kpi_id": "gaia_demo.pos.txn_hdr:net_revenue", "is_current": True})[0]
    print(f"  new proposal for {net['assigned_to']}: {net['expression_sql']} ({net['status']})")
    ok = (
        k_score.recall >= 0.85
        and not k_score.summaries_missing
        and same
        and "gaia_demo.metrics.txn_hdr_metrics#net_revenue" in drift.events
        and net["status"] == "proposed"
    )
    print("\nSEMANTICS ACCEPTANCE (11.8 #1-#4):", "PASS" if ok else "FAIL")
    return ok


if __name__ == "__main__":
    raise SystemExit(main())
