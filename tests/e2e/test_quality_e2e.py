"""Quality module end to end on the demo data with the fake LLM (spec 9.9 acceptance criteria)."""

from __future__ import annotations

import json
import shutil

import pytest

from evaluate import score_issues
from gaia.domain import Actor, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.quality import job_draft, job_monitor, job_run
from gaia.services import items
from gaia.services.quality.drafting import FLAG_LABEL, export_yaml, import_yaml
from gaia.services.quality.run import DQCheckFailed, check
from gaia.services.review import ReviewService

pytestmark = pytest.mark.spark

ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
RUNS_BEFORE_INJECTION = 3


@pytest.fixture(scope="module")
def qg(tmp_path_factory, demo_data):
    """Core + Quality on a private copy of the demo data (the anomaly test changes it)."""
    import conftest

    data = tmp_path_factory.mktemp("dq_data")
    shutil.copytree(demo_data, data, dirs_exist_ok=True)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "quality")
    g.extras["draft_stats"] = job_draft(g)
    g.extras["data_dir"] = data
    yield g
    from gaia.adapters.local.engine import LocalSparkEngine

    LocalSparkEngine(demo_data)  # point the shared Spark catalog back at the session's demo data


def current_rules(g) -> list[dict]:
    return g.store.select("gaia_dq_rules", {"is_current": True})


def test_drafting_catches_planted_issues_with_dry_runs(qg) -> None:
    rows = current_rules(qg)
    score = score_issues(rows)
    assert len(score.caught) >= 8, score.as_dict()
    assert all(r["dryrun_rows_checked"] is not None for r in rows)
    stats = qg.extras["draft_stats"]
    assert stats.baseline and stats.ai and stats.llm_calls == 6 and not stats.invalid
    # the reviewer sees the dry run in the evidence
    dup = items.get_current(qg.store, "dq_rule", "gaia_demo.pos.txn_hdr:unique_txn_id")
    assert dup and dup["dryrun_rows_failed"] == 40
    assert any("would fail 0.5% of rows today (40 rows)" in e for e in json.loads(dup["evidence_json"]))
    # stale ERP location load: freshness fails outright and is flagged for a human decision
    fresh = items.get_current(qg.store, "dq_rule", "gaia_demo.erp.loc:fresh_load_ts")
    assert fresh and fresh["dryrun_fail_rate"] == 1.0
    assert any(FLAG_LABEL in e for e in json.loads(fresh["evidence_json"]))
    # failure samples are masked for sensitive columns (ZIP is part of an address)
    zip_rule = items.get_current(qg.store, "dq_rule", "gaia_demo.crm.mbr_addr:pattern_zip5")
    samples = json.loads(zip_rule["dryrun_samples_json"])
    assert samples and all(set(str(s["ZIP5"])) <= {"9"} for s in samples)
    # rules land in the review queue for engineers
    queue = ReviewService(qg.store).queue(module="quality")
    assert len(queue) == len(rows) and {q["assigned_role"] for q in queue} == {"engineer"}


def test_redraft_keeps_decisions(qg) -> None:
    rv = ReviewService(qg.store)
    for r in current_rules(qg):
        if r["status"] == "proposed":
            rv.approve("dq_rule", r["rule_id"], ADMIN, note="demo: approve all")
    before = {r["rule_id"]: r["version"] for r in current_rules(qg)}
    stats = job_draft(qg)
    assert stats.proposed == 0 and stats.kept_decided == len(before)
    assert {r["rule_id"]: r["version"] for r in current_rules(qg)} == before


def test_dq_run_is_deterministic_and_one_pass(qg) -> None:
    calls_before = len(qg.store.select("gaia_llm_calls"))
    for _ in range(RUNS_BEFORE_INJECTION):
        stats = job_run(qg)
        assert stats.assets == 6 and stats.row_pass_queries == 6 and not stats.errors
        assert job_monitor(qg).incidents == 0  # stable data: no false alarms
    # 9.9 #2: no model calls from gaia-dq-run
    dq_runs = [r["run_id"] for r in qg.store.select("gaia_runs", {"job": "gaia-dq-run"})]
    assert len(dq_runs) == RUNS_BEFORE_INJECTION
    assert qg.store.select("gaia_llm_calls", {"run_id": dq_runs}) == []
    # The monitor asks once about a failing value Gaia can't match to an accepted one, never again on later runs (D-209)
    mon = [r["run_id"] for r in qg.store.select("gaia_runs", {"job": "gaia-dq-monitor"})]
    asked = qg.store.select("gaia_llm_calls", {"run_id": mon})
    assert [c["purpose"] for c in asked] == ["crosswalks"]
    assert len(qg.store.select("gaia_llm_calls")) == calls_before + 1
    # results: every approved rule once per run, plus monitor stats
    results = qg.store.select("gaia_dq_results", {"run_id": dq_runs[-1]})
    assert len([r for r in results if not r["rule_id"].startswith("stat:")]) == len(current_rules(qg))
    dup = next(r for r in results if r["rule_id"] == "gaia_demo.pos.txn_hdr:unique_txn_id")
    assert dup["rows_failed"] == 40 and not dup["passed"] and len(json.loads(dup["samples_json"])) == 5


def test_scores_per_asset_per_run(qg) -> None:
    scores = qg.store.select("gaia_dq_scores")
    runs = {r["run_id"] for r in qg.store.select("gaia_runs", {"job": "gaia-dq-run"})}
    assert {(s["run_id"], s["asset_id"]) for s in scores} == {
        (r, a) for r in runs for a in {s["asset_id"] for s in scores}
    }
    assert len({s["asset_id"] for s in scores}) == 6
    loc = next(s for s in scores if s["asset_id"] == "gaia_demo.erp.loc")
    assert loc["timeliness"] == 0.0 and 0 < loc["overall"] < 1
    cust = next(s for s in scores if s["asset_id"] == "gaia_demo.erp.cust")
    assert cust["overall"] == 1.0


def test_check_stops_a_pipeline(qg) -> None:
    # 9.9 #5: error-severity rule fails -> raise
    with pytest.raises(DQCheckFailed) as exc:
        check(qg, "gaia_demo.pos.txn_hdr", fail_on="error")
    failed = {r.spec.id for r in exc.value.report.failed_errors}
    assert {"unique_txn_id", "not_future_c_o_d", "rfnd_amt_lte_amt"} <= failed
    # a DataFrame about to be written: cleaned member rows pass the error rules
    df = qg.engine.spark.sql("SELECT * FROM `crm`.`mbr_mstr` WHERE MBR_ID IS NOT NULL")
    report = check(qg, df, asset_id="gaia_demo.crm.mbr_mstr", fail_on="error")
    assert not report.failed_errors and report.scores["completeness"] == 1.0
    assert check(qg, "gaia_demo.pos.txn_hdr", fail_on=None).failed  # report only
    with pytest.raises(ValueError):
        check(qg, df, fail_on="error")  # a DataFrame needs asset_id


def test_yaml_export_and_import(qg) -> None:
    text = export_yaml(qg, "gaia_demo.pos.txn_hdr")
    assert "asset: gaia_demo.pos.txn_hdr" in text and "id: unique_txn_id" in text
    custom = """
asset: gaia_demo.pos.txn_hdr
rules:
  - id: refund_not_more_than_amount
    type: custom_sql
    params: { row_condition: "RFND_AMT IS NULL OR RFND_AMT <= AMT" }
    severity: error
  - id: bad
    type: not_null
    column: NO_SUCH_COLUMN
"""
    stats = import_yaml(qg, custom, "eng@crunchyfit.example")
    assert stats.proposed == 1 and stats.invalid == 1
    row = items.get_current(qg.store, "dq_rule", "gaia_demo.pos.txn_hdr:refund_not_more_than_amount")
    assert row["status"] == "proposed" and row["origin"] == "import" and row["dryrun_rows_failed"] == 28
    assert row["proposed_by"] == "user:eng@crunchyfit.example"


def test_dqx_export(qg) -> None:
    import yaml

    from gaia.services.quality.dqx import export_dqx

    text = export_dqx(qg, "gaia_demo.pos.txn_hdr")
    checks = yaml.safe_load(text)
    by_name = {c["name"]: c for c in checks}
    unique = by_name["unique_txn_id"]
    assert unique["check"] == {"function": "is_unique", "arguments": {"columns": ["TXN_ID"]}}
    assert unique["criticality"] == "error"
    row_checks = [c for c in checks if c["check"]["function"] == "sql_expression"]
    assert row_checks and all(
        c["check"]["arguments"]["expression"].startswith("NOT coalesce(") for c in row_checks
    )
    # only approved rules, and every one is either exported or named as not exported
    from gaia.services.quality.rules import runnable_rules

    runnable = {r["rule_id"].split(":", 1)[1] for r in runnable_rules(qg.store, "gaia_demo.pos.txn_hdr")}
    listed = set(by_name) | {
        line.removeprefix("# not exported: ").split(": ")[0]
        for line in text.splitlines()
        if line.startswith("# not exported:")
    }
    assert runnable and runnable <= listed


def test_zip_blank_injection_opens_one_incident(qg) -> None:
    import generate_demo_data as gen

    gen.set_zip_blank_rate(qg.extras["data_dir"], 0.20)
    qg.engine.refresh()  # type: ignore[attr-defined]
    qg.cfg.quality.notify_webhook = "https://hooks.example/gaia"
    sent: list[tuple[str, dict]] = []
    job_run(qg)
    stats = job_monitor(qg, sender=lambda url, payload: sent.append((url, payload)))
    incidents = qg.store.select("gaia_dq_incidents")
    assert stats.incidents == 1 and len(incidents) == 1, incidents
    inc = incidents[0]
    assert inc["asset_id"] == "gaia_demo.crm.mbr_addr" and inc["kind"] == "anomaly:null_pct"
    assert inc["summary"] == "Blanks in ZIP Code jumped from 1% to 20% in the latest load."
    assert inc["status"] == "open" and inc["assignee"] == "crm-stewards@crunchyfit.example"
    assert len(sent) == 1 and "ZIP Code" in sent[0][1]["text"]
    # the explanation's proposed rule enters review as a normal proposal
    proposals = [r for r in current_rules(qg) if r["origin"] == "incident"]
    assert len(proposals) == 1 and proposals[0]["status"] == "proposed"
    # the explanation call is logged against the monitor run; the next monitor doesn't reopen it
    mon = [r["run_id"] for r in qg.store.select("gaia_runs", {"job": "gaia-dq-monitor"})]
    explained = {"run_id": mon, "purpose": "dq_incident_explain"}
    assert len(qg.store.select("gaia_llm_calls", explained)) == 1
    job_run(qg)
    assert job_monitor(qg).incidents == 0


def test_failing_rows_say_which_rows_they_are(qg) -> None:
    """The table's own key comes first, so someone can find the row again (D-227)."""
    from gaia.domain.assets import AssetRef
    from gaia.domain.contracts import RuleSpec
    from gaia.services.quality.executor import RuleToRun, evaluate_asset

    asset = "gaia_demo.crm.mbr_addr"
    qg.store.delete("gaia_table_keys", {"asset_id": asset, "kind": "primary"})
    qg.store.insert(
        "gaia_table_keys",
        [{"key_id": f"{asset}#pk", "asset_id": asset, "kind": "primary", "columns_json": '["mbr_id"]',
          "status": "approved", "version": 1, "is_current": True}],
    )  # fmt: skip
    spec = RuleSpec(id="r1", type="not_null", column="ZIP5", severity="error")
    res = evaluate_asset(qg, AssetRef.parse(asset), [RuleToRun("r1", 1, spec)], with_stats=False)
    (one,) = res.results
    names = list(one.samples[0]) if one.samples else []
    assert names[:1] == ["MBR_ID"] and names[-1] == "ZIP5", one.samples
    assert len(names) > 2  # this key is hidden here, so other columns stand beside it
