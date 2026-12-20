"""Slice 4 on the demo: every AI-drafted item names its AI call, and the call log is a manifest of
fingerprints and names, never the prompt or answer (D-132, D-133, D-138)."""

from __future__ import annotations

import json

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.services import items, provenance
from gaia.ui.model import AppModel

ENGINEER = Actor(name="eng@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])


def test_meanings_and_descriptions_name_their_ai_call(gaia_local) -> None:
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    calls = {c["call_id"]: c for c in g.store.select("gaia_llm_calls")}
    for item_type, table, key in (
        ("column_meaning", "gaia_column_meanings", "meaning_id"),
        ("table_description", "gaia_table_descriptions", "description_id"),
    ):
        rows = g.store.select(table, {"is_current": True})
        assert rows
        for r in rows:
            p = provenance.provenance(g.store, item_type, r[key])
            assert p is not None and p["call_id"] in calls, (item_type, r[key])
            call = calls[p["call_id"]]
            assert (
                call["status"] == "ok" and len(call["prompt_hash"]) == 64 and len(call["response_hash"]) == 64
            )
            assert r["asset_id"] in json.loads(call["tables_json"])
            snap = p["evidence"]["profiles"][r["asset_id"]]["snapshot_id"]
            assert g.store.select("gaia_profile_history", {"asset_id": r["asset_id"], "snapshot_id": snap})
    dumped = json.dumps(list(calls.values()), default=str)
    assert "@example.com" not in dumped and "Riverside" not in dumped  # no prompt text, no values
    assert all(c.get("privacy_fingerprint") and c.get("privacy_version") for c in calls.values())


def test_review_page_shows_the_call_and_an_edit_keeps_the_lineage(gaia_local) -> None:
    g = gaia_local
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    m = AppModel(g, ENGINEER)
    (row,) = g.store.select(
        "gaia_column_meanings",
        {"asset_id": "gaia_demo.pos.txn_hdr", "column_name": "C_O_D", "is_current": True},
    )
    first = m.item("column_meaning", row["meaning_id"])["provenance"]
    assert first and first["call_id"] and first["prompt_template"].startswith("column_meanings")
    m.approve("column_meaning", row["meaning_id"], edits={"business_name": "Order day"})
    cur = items.get_current(g.store, "column_meaning", row["meaning_id"])
    after = m.item("column_meaning", row["meaning_id"])["provenance"]
    assert after["call_id"] == first["call_id"]
    assert after["derived_from"] == f"column_meaning:{row['meaning_id']}:v{int(cur['version']) - 1}"
