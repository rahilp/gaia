"""AI lineage (D-132, D-133): call ids on item versions, a manifest of fingerprints and names, logged embeddings."""

from __future__ import annotations

import json
from typing import Any

from gaia.domain import ai_lineage
from gaia.domain.config import LLMConfig
from gaia.domain.meanings import ColumnMeaningsResponse
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.gateway import Gateway, embed_logged
from gaia.llm.templates import render
from gaia.services import items, provenance

CTX = {
    "table": "cat.crm.mbr_mstr",
    "upstream_tables": ["cat.raw.members"],
    "columns": [
        {
            "name": "C_EML",
            "data_type": "string",
            "stats": {"type_shares": {"email": 1.0}, "unique_ratio": 1.0},
            "top_values": [{"value": "aaa@aaa.aaa", "count": 1}, {"value": "bbb@bbb.bbb", "count": 1}],
        },
    ],
}


def _gateway(store: Any, **kw: Any) -> Gateway:
    return Gateway(FakeBackend(), store, LLMConfig(backend="fake"), run_id="r1", **kw)


def _meaning(store: Any, previous: Any = None, **kw: Any) -> dict[str, Any]:
    row = {
        "asset_id": "cat.crm.mbr_mstr",
        "column_name": "C_EML",
        "business_name": "Email",
        "description": "d",
        "semantic_type": "email",
        "pii": "direct",
        "status": "proposed",
        "confidence": 0.9,
        "evidence_json": "[]",
        "alternatives_json": "[]",
        "rationale": "r",
        "proposed_by": "ai:test",
        "proposed_at": items.now(),
        "assigned_role": "engineer",
    }
    return items.add_version(
        store, "column_meaning", previous, row, actor="gaia-job", actor_type="service", action="propose", **kw
    )


def _creation(store: Any, mid: str, version: int) -> dict[str, Any]:
    rows = [
        r
        for r in store.select("gaia_audit_log", {"entity_type": "column_meaning", "entity_id": mid})
        if (items.loads(r["after_json"], {}) or {}).get("version") == version
    ]
    assert len(rows) == 1
    return rows[0]


def test_call_is_logged_as_fingerprints_and_a_manifest(store: Any) -> None:
    gw = _gateway(store, privacy_fingerprint="f" * 64, privacy_version="3")
    gw.complete_json(
        "column_meanings",
        render(
            "column_meanings", CTX, manifest_extra={"profiles": {"cat.crm.mbr_mstr": {"snapshot_id": "s1"}}}
        ),
        ColumnMeaningsResponse,
    )
    (c,) = store.select("gaia_llm_calls")
    assert c.get("call_kind") in (None, "chat")
    assert len(c["prompt_hash"]) == 64 and len(c["response_hash"]) == 64
    assert json.loads(c["tables_json"]) == ["cat.crm.mbr_mstr"]
    assert "cat.crm.mbr_mstr.C_EML" in json.loads(c["columns_json"])
    assert int(c["sample_values_sent"]) == 2
    assert c["privacy_fingerprint"] == "f" * 64 and c["privacy_version"] == "3"
    man = json.loads(c["manifest_json"])
    assert man["profiles"]["cat.crm.mbr_mstr"]["snapshot_id"] == "s1"
    assert "cat.raw.members" in man["referenced_tables"]
    dumped = json.dumps(c, default=str)
    assert "aaa@aaa.aaa" not in dumped and "Email" not in dumped  # no prompt or response text
    assert gw.last_call is not None and gw.last_call.call_id == c["call_id"]


def test_retries_are_attempts_of_one_call(store: Any) -> None:
    gw = Gateway(FakeBackend(fail_first=1), store, LLMConfig(backend="fake"))
    gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)
    first, second = sorted(store.select("gaia_llm_calls"), key=lambda r: int(r["attempt"]))
    assert (int(first["attempt"]), int(second["attempt"])) == (1, 2)
    assert second["retry_of"] == first["call_id"]
    assert "aaa@aaa.aaa" not in json.dumps([first, second], default=str)


def test_item_drafted_by_a_call_carries_its_id(store: Any) -> None:
    gw = _gateway(store)
    gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)
    with ai_lineage.drafted_by(gw.last_call):
        row = _meaning(store)
    audit = _creation(store, row["meaning_id"], 1)
    assert audit["ai_call_id"] == gw.last_call.call_id  # type: ignore[union-attr]
    assert audit["prompt_template"] == "column_meanings.v4" and audit["prompt_hash"]
    assert ai_lineage.current() is None  # the block ended


def test_edit_derives_from_the_previous_version_and_provenance_follows_it(store: Any) -> None:
    gw = _gateway(store)
    gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)
    with ai_lineage.drafted_by(gw.last_call):
        v1 = _meaning(store)
    v2 = _meaning(store, v1)  # a person's edit: no call of its own
    audit = _creation(store, v2["meaning_id"], 2)
    assert audit.get("ai_call_id") is None
    assert audit["derived_from"] == f"column_meaning:{v1['meaning_id']}:v1"
    p = provenance.provenance(store, "column_meaning", v2["meaning_id"])
    assert p is not None and p["call_id"] == gw.last_call.call_id  # type: ignore[union-attr]
    assert p["derived_from"] == audit["derived_from"]
    assert p["tables"] == ["cat.crm.mbr_mstr"]


def test_derived_from_block_and_scoped_adopt(store: Any) -> None:
    with ai_lineage.derived_from("dq_incident:i1"):
        row = _meaning(store)
    assert _creation(store, row["meaning_id"], 1)["derived_from"] == "dq_incident:i1"

    call = ai_lineage.AICall(call_id="c1")

    @ai_lineage.scoped
    def job() -> dict[str, Any]:
        ai_lineage.adopt(call)
        return _meaning(store)

    r2 = job()
    assert _creation(store, r2["meaning_id"], 1)["ai_call_id"] == "c1"
    assert ai_lineage.current() is None


def test_embeddings_are_logged_without_texts(store: Any) -> None:
    gw = _gateway(store)
    vecs = embed_logged(gw, ["member email", "zip code"], purpose="mapping_candidates", manifest={"n": 2})
    assert len(vecs) == 2
    (c,) = store.select("gaia_llm_calls")
    assert c["call_kind"] == "embed" and c["purpose"] == "mapping_candidates"
    assert int(c["input_count"]) == 2 and c["prompt_hash"] and c["response_hash"]
    assert "member email" not in json.dumps(c, default=str)
    assert gw.calls == 0  # not budgeted as a chat call


def test_embed_logged_falls_back_for_plain_backends() -> None:
    class Plain:
        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[1.0] for _ in texts]

    assert embed_logged(Plain(), ["a"], purpose="x") == [[1.0]]
