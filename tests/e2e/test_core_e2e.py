"""M0 end-to-end: Core on demo data with the fake LLM (spec 14.1 M0 "done when", 8.7 acceptance)."""

from __future__ import annotations

import json
import re
from collections import Counter

import pytest

from evaluate import score_meanings
from gaia.domain import Actor, AssetRef
from gaia.jobs.core import job_discover, job_drift, job_infer, job_profile, job_publish, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.services import items
from gaia.services.publish import auto_publish_hook
from gaia.services.review import ReviewService

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
CRM_OWNER = Actor(name="crm-stewards@crunchyfit.example")
OPS_OWNER = Actor(name="ops-stewards@crunchyfit.example")


def run_core(g) -> None:
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)


def meaning(g, asset_id: str, col: str) -> dict:
    rows = g.store.select(
        "gaia_column_meanings", {"asset_id": asset_id, "column_name": col, "is_current": True}
    )
    assert len(rows) == 1
    return rows[0]


@pytest.fixture()
def core(gaia_local):
    run_core(gaia_local)
    return gaia_local


def test_inference_meets_acceptance(core) -> None:
    rows = core.store.select("gaia_column_meanings", {"is_current": True})
    score = score_meanings(rows)
    assert score.accuracy >= 0.70, score.as_dict()
    assert score.min_evidence_ok == score.total  # every proposal has >= 2 evidence strings
    assert score.ambiguous_to_owner == score.ambiguous_total == 2, score.ambiguous_misses
    # the review queue is filled, and needs_owner items are assigned to the table's owner
    queue = [r for r in ReviewService(core.store).queue() if r["item_type"] == "column_meaning"]
    assert len(queue) == score.total
    status = meaning(core, "gaia_demo.erp.cust", "STATUS")
    assert status["assigned_to"] == "ops-stewards@crunchyfit.example"
    assert status["question_for_owner"]


def test_query_aliases_resolve_dt1_dt2(core) -> None:
    dt1 = meaning(core, "gaia_demo.pos.txn_dtl", "DT1")
    assert dt1["business_name"] == "Line Order Date"
    assert any("aliased as line_order_date" in e for e in json.loads(dt1["evidence_json"]))


def test_runs_and_llm_calls_are_logged(core) -> None:
    runs = {r["job"]: r["status"] for r in core.store.select("gaia_runs")}
    assert runs["gaia-core-infer-meanings"] == "succeeded"
    calls = core.store.select("gaia_llm_calls")
    assert all(c["status"] == "ok" for c in calls)
    by = Counter(c["purpose"] for c in calls)  # one call per table (<60 columns), then its description
    assert by["column_meanings"] == 6 and by["table_description"] == 6


def test_pii_never_reaches_the_model(gaia_local) -> None:
    backend = FakeBackend()
    gaia_local.llm_backend = backend
    run_core(gaia_local)
    sent = json.dumps([c["context"] for c in backend.calls])
    assert "@example.com" not in sent  # emails masked to shapes
    assert "Riverside" not in sent  # city is part of an address: masked
    mstr = next(c["context"] for c in backend.calls if c["context"]["table"].endswith("mbr_mstr"))
    fst = next(c for c in mstr["columns"] if c["name"] == "FST_NM")
    assert fst["values_masked"] and all(
        re.fullmatch(r"\[\d+ letters?, capitalized\]", v["value"]) for v in fst["top_values"]
    )


def test_approve_publishes_comment_then_drift_roundtrip(core) -> None:
    g = core
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    m = meaning(g, "gaia_demo.pos.txn_hdr", "C_O_D")
    rv.approve("column_meaning", m["meaning_id"], ENGINEER)
    asset = AssetRef.parse("gaia_demo.pos.txn_hdr")
    published = meaning(g, asset.asset_id, "C_O_D")
    assert published["status"] == "published" and published["published_hash"]
    assert g.publisher.get_column_comment(asset, "C_O_D") == "Order Date: Calendar date: order date."

    # Someone edits the comment in the catalog by hand -> drift proposal for the owner
    platform = g.extras["platform"]
    platform.set_comment(
        f"{asset.asset_id}.C_O_D",
        "Order Date: Date the customer placed the order.",
        actor="analyst@crunchyfit.example",
    )
    stats = job_drift(g)
    assert stats.drifted == 1
    drifted = meaning(g, asset.asset_id, "C_O_D")
    assert drifted["status"] == "proposed" and drifted["assigned_role"] == "owner"
    assert drifted["description"] == "Date the customer placed the order."
    ev = json.loads(drifted["evidence_json"])
    assert "changed by: analyst@crunchyfit.example" in ev
    assert g.store.select("gaia_drift_events")[0]["changed_by"] == "analyst@crunchyfit.example"

    # Owner restores the approved value by rejecting the drift proposal
    fin = Actor(name="finance-stewards@crunchyfit.example")
    rv.reject("column_meaning", drifted["meaning_id"], fin, reason="keep the certified wording")
    assert g.publisher.get_column_comment(asset, "C_O_D") == "Order Date: Calendar date: order date."
    final = meaning(g, asset.asset_id, "C_O_D")
    assert final["status"] == "published"
    versions = [
        (h["version"], h["status"]) for h in items.history(g.store, "column_meaning", m["meaning_id"])
    ]
    assert versions == [(1, "drifted"), (2, "rejected"), (3, "published")]
    assert job_drift(g).drifted == 0


def test_keep_their_change_after_drift(core) -> None:
    g = core
    g.cfg.publish.overwrite_existing_column_comments = True  # LOC_NM has a seeded customer comment (D-142)
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    m = meaning(g, "gaia_demo.erp.loc", "LOC_NM")
    rv.approve("column_meaning", m["meaning_id"], ENGINEER)
    asset = AssetRef.parse("gaia_demo.erp.loc")
    g.extras["platform"].set_comment(
        f"{asset.asset_id}.LOC_NM", "Club Name: Public name of the gym.", actor="ops@x"
    )
    job_drift(g)
    d = meaning(g, asset.asset_id, "LOC_NM")
    rv.approve("column_meaning", d["meaning_id"], OPS_OWNER)
    assert meaning(g, asset.asset_id, "LOC_NM")["status"] == "published"
    assert g.publisher.get_column_comment(asset, "LOC_NM") == "Club Name: Public name of the gym."
    assert job_drift(g).drifted == 0


def test_publish_never_overwrites_unreviewed_platform_change(core) -> None:
    g = core
    g.cfg.publish.mode = "manual"
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    m = meaning(g, "gaia_demo.crm.mbr_mstr", "JN_DT")
    rv.approve("column_meaning", m["meaning_id"], ENGINEER)
    assert meaning(g, m["asset_id"], "JN_DT")["status"] == "approved"  # manual: waits for the sweep
    assert job_publish(g).published == 1
    first = meaning(g, m["asset_id"], "JN_DT")
    # A new approved version is waiting, but someone changed the catalog meanwhile.
    g.extras["platform"].set_comment(f"{m['asset_id']}.JN_DT", "hand written", actor="someone@x")
    g.store.update(
        "gaia_column_meanings",
        {"status": "approved", "published_hash": first["published_hash"]},
        {"meaning_id": m["meaning_id"], "version": first["version"]},
    )
    stats = job_publish(g)
    assert stats.blocked_by_drift == 1 and stats.published == 0
    assert g.publisher.get_column_comment(AssetRef.parse(m["asset_id"]), "JN_DT") == "hand written"
    assert meaning(g, m["asset_id"], "JN_DT")["assigned_role"] == "owner"


def test_bulk_approve_and_owner_decision(core) -> None:
    g = core
    rv = ReviewService(
        g.store,
        on_approved=auto_publish_hook(g),
        bulk_min_confidence=g.cfg.review.bulk_approve_min_confidence,
    )
    q = rv.queue(module="core")
    ids = [r["item_id"] for r in q]
    res = rv.bulk_approve("column_meaning", ids, ENGINEER)
    assert res.approved and all(float(r["confidence"]) >= 0.9 for r in q if r["item_id"] in res.approved)
    cd2 = meaning(g, "gaia_demo.erp.cust", "CD2")
    assert cd2["meaning_id"] in res.skipped
    rv.approve(
        "column_meaning",
        cd2["meaning_id"],
        OPS_OWNER,
        edits={"business_name": "Customer Type", "description": "R = retail, W = wholesale, X = staff."},
    )
    asset = AssetRef.parse("gaia_demo.erp.cust")
    assert (
        g.publisher.get_column_comment(asset, "CD2") == "Customer Type: R = retail, W = wholesale, X = staff."
    )


def test_rerun_is_cached_and_idempotent(core) -> None:
    g = core
    before = len(g.store.select("gaia_column_meanings"))
    assert job_setup(g, "core") == []
    assert job_discover(g).unchanged == 6
    assert job_profile(g).skipped == 6
    stats = job_infer(g)
    assert stats.skipped_cached == 6 and stats.llm_calls == 0
    assert len(g.store.select("gaia_column_meanings")) == before


def test_approved_meanings_become_known_facts(core) -> None:
    g = core
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    m = meaning(g, "gaia_demo.crm.mbr_mstr", "MBR_ID")
    rv.approve("column_meaning", m["meaning_id"], ENGINEER, edits={"business_name": "Member Number"})
    job_infer(g, force=True, assets=["gaia_demo.crm.mbr_addr"])
    addr = meaning(g, "gaia_demo.crm.mbr_addr", "MBR_ID")
    assert addr["business_name"] == "Member Number"
    assert any(
        "same meaning approved for gaia_demo.crm.mbr_mstr.MBR_ID" in e
        for e in json.loads(addr["evidence_json"])
    )


def test_inherit_prepass_same_table_other_environment(core) -> None:
    g = core
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    m = meaning(g, "gaia_demo.erp.loc", "REGION")
    rv.approve("column_meaning", m["meaning_id"], ENGINEER)
    approved = meaning(g, "gaia_demo.erp.loc", "REGION")
    # Pretend the same table exists in a dev catalog with an approved meaning.
    clone = {k: v for k, v in approved.items()}
    clone.update(asset_id="gaia_dev.erp.loc", meaning_id="dev-region")
    g.store.insert("gaia_column_meanings", [clone])
    calls_before = len(g.store.select("gaia_llm_calls"))
    job_infer(g, force=True, assets=["gaia_demo.erp.loc"])
    region = meaning(g, "gaia_demo.erp.loc", "REGION")
    assert region["status"] == "published"  # approved items are never re-proposed by force
    # a column that isn't approved yet does get inherited
    loc_nm = meaning(g, "gaia_demo.erp.loc", "LOC_NM")
    clone2 = dict(clone, column_name="LOC_NM", meaning_id="dev-locnm", business_name="Club Name")
    g.store.insert("gaia_column_meanings", [clone2])
    job_infer(g, force=True, assets=["gaia_demo.erp.loc"])
    inherited = meaning(g, "gaia_demo.erp.loc", "LOC_NM")
    assert inherited["proposed_by"] == "rule:inherit" and inherited["confidence"] == 0.95
    assert inherited["version"] == loc_nm["version"] + 1
    assert len(g.store.select("gaia_llm_calls")) > calls_before


def test_budget_exhaustion_marks_pending_ai(gaia_local) -> None:
    g = gaia_local
    g.cfg.llm.max_tokens_per_run = 1
    run_core(g)
    statuses = {r["status"] for r in g.store.select("gaia_column_meanings", {"is_current": True})}
    assert "pending_ai" in statuses and "proposed" in statuses  # first call goes through, then stops
    assert len(g.store.select("gaia_llm_calls")) == 1
    g.cfg.llm.max_tokens_per_run = 2_000_000
    stats = job_infer(g)
    assert stats.pending_ai == 0
    assert "pending_ai" not in {
        r["status"] for r in g.store.select("gaia_column_meanings", {"is_current": True})
    }


def test_ai_failure_marks_items_and_continues(gaia_local) -> None:
    g = gaia_local
    g.llm_backend = FakeBackend(fail_first=2)  # first table fails twice -> ai_failed
    run_core(g)
    current = g.store.select("gaia_column_meanings", {"is_current": True})
    failed = {r["asset_id"] for r in current if r["status"] == "ai_failed"}
    assert failed == {"gaia_demo.crm.mbr_addr"}
    assert any(r["status"] == "proposed" for r in current)
