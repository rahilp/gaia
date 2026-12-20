"""Slice 4 on the demo: platform writes have attempt and outcome rows (D-128), drift names who changed what
(D-137), and verify finds nothing unresolved."""

from __future__ import annotations

import json
from datetime import timedelta

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_drift, job_infer, job_profile, job_setup
from gaia.services import audit_chain, items
from gaia.services.publish import auto_publish_hook, withdraw_retired
from gaia.services.review import ReviewService

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
TXN = "gaia_demo.pos.txn_hdr"


def _meaning(g, col: str) -> dict:
    (row,) = g.store.select("gaia_column_meanings", {"asset_id": TXN, "column_name": col, "is_current": True})
    return row


def _writes(g, op: str) -> list[dict]:
    return g.store.select("gaia_audit_log", {"action": f"platform:{op}"})


def test_publish_retire_and_drift_are_platform_writes(gaia_local) -> None:
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    rv = ReviewService(g.store, on_approved=auto_publish_hook(g))
    m = _meaning(g, "C_O_D")
    rv.approve("column_meaning", m["meaning_id"], ENGINEER)
    (attempt,) = [r for r in _writes(g, "set_column_comment") if r["outcome"] == "attempt"]
    (done,) = [r for r in _writes(g, "set_column_comment") if r["outcome"] == "done"]
    after = json.loads(done["after_json"])
    assert after["attempt"] == attempt["event_id"] and after["comment_sha256"] and after["written"]
    assert json.loads(attempt["after_json"])["target"]["object"] == f"{TXN}.C_O_D"
    assert "Order Date" not in done["after_json"]  # the text is a hash on the outcome row

    g.extras["platform"].set_comment(
        f"{TXN}.C_O_D", "Order Date: by hand.", actor="analyst@crunchyfit.example"
    )
    assert job_drift(g).drifted == 1
    (ev,) = g.store.select("gaia_drift_events")
    assert ev["changed_by"] == "analyst@crunchyfit.example" and ev["changed_at"]
    assert ev["changed_by_source"] == "local_audit" and ev["drift_kind"] == "comment"
    rv.reject(
        "column_meaning", _meaning(g, "C_O_D")["meaning_id"], Actor(name="finance-stewards@crunchyfit.example"),
        reason="keep ours",
    )  # fmt: skip
    (ev,) = g.store.select("gaia_drift_events")
    assert ev["status"] == "resolved" and ev["resolution"] == "restored" and ev["resolved_by"]
    assert ev["changed_by"] == "analyst@crunchyfit.example"

    rv.retire("column_meaning", m["meaning_id"], ENGINEER, reason="column dropped next release")
    withdraw_retired(g)
    assert [r["outcome"] for r in _writes(g, "clear_column_comment")].count("done") == 1
    found = audit_chain.unresolved_attempts(g.store, now=items.now() + timedelta(hours=2))
    assert not found, [f.detail for f in found]


def test_scope_changes_keep_before_and_after(gaia_local) -> None:
    """D-136: a table leaving and re-entering scope is audited with its before and after."""
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    g.cfg.scope.exclude = [*g.cfg.scope.exclude, TXN]
    job_discover(g)
    (out,) = g.store.select("gaia_audit_log", {"action": "scope:out", "entity_id": TXN})
    assert json.loads(out["before_json"]) == {"in_scope": True}
    assert json.loads(out["after_json"]) == {"in_scope": False}
    g.cfg.scope.exclude = [p for p in g.cfg.scope.exclude if p != TXN]
    job_discover(g)
    (back,) = g.store.select("gaia_audit_log", {"action": "scope:in", "entity_id": TXN})
    assert json.loads(back["before_json"]) == {"in_scope": False}
    assert json.loads(back["after_json"]) == {"in_scope": True}
