from __future__ import annotations

import json

import pytest

from gaia.domain.config import LLMConfig
from gaia.domain.meanings import ColumnMeaningsResponse
from gaia.llm.backends.base import ChatResult
from gaia.llm.backends.fake import FakeBackend, RecordingBackend
from gaia.llm.gateway import AIFailed, BudgetExceeded, Gateway, parse_json_text
from gaia.llm.templates import GUARDRAIL, REGISTRY, extract_context, load_template, render

CTX = {
    "table": "cat.crm.mbr_mstr",
    "columns": [
        {
            "name": "C_EML",
            "data_type": "string",
            "stats": {"type_shares": {"email": 1.0}, "unique_ratio": 1.0},
            "query_usage": {"aliases": {"email": 6}},
            "top_values": [{"value": "aaa@aaa.aaa", "count": 1}],
        },
    ],
}


def test_all_prompts_render_with_guardrail_and_context() -> None:
    for purpose in REGISTRY:
        system, user = load_template(purpose, 1)
        assert GUARDRAIL in system and "{{schema}}" in system and "{{context}}" in user
        p = render(purpose, {"table": "t"})
        assert extract_context(p.user) == {"table": "t"}
        assert '"properties"' in p.system


def test_parse_json_text_handles_fences() -> None:
    assert parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_text('Sure! {"a": [1]} hope that helps') == {"a": [1]}


def test_valid_call_is_logged_without_prompt_text(store) -> None:
    gw = Gateway(FakeBackend(), store, LLMConfig(backend="fake"), run_id="r1")
    resp = gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)
    assert resp.columns[0].business_name == "Email" and resp.columns[0].semantic_type == "email"
    calls = store.select("gaia_llm_calls")
    assert (
        len(calls) == 1 and calls[0]["status"] == "ok" and calls[0]["prompt_template"] == "column_meanings.v5"
    )
    assert "aaa@aaa.aaa" not in json.dumps(calls)  # only a hash of the prompt is kept


def test_retry_once_then_succeed(store) -> None:
    gw = Gateway(FakeBackend(fail_first=1), store, LLMConfig(backend="fake"))
    gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)
    assert [c["status"] for c in store.select("gaia_llm_calls")] == ["invalid", "ok_after_retry"]


def test_two_failures_raise_ai_failed(store) -> None:
    gw = Gateway(FakeBackend(fail_first=2), store, LLMConfig(backend="fake"))
    with pytest.raises(AIFailed):
        gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)


def test_run_budget(store) -> None:
    gw = Gateway(FakeBackend(), store, LLMConfig(backend="fake", max_tokens_per_run=10))
    gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)
    with pytest.raises(BudgetExceeded):
        gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)


def test_month_budget_counts_previous_calls(store) -> None:
    Gateway(FakeBackend(), store, LLMConfig(backend="fake")).complete_json(
        "column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse
    )
    gw = Gateway(FakeBackend(), store, LLMConfig(backend="fake", max_tokens_per_month=50))
    with pytest.raises(BudgetExceeded):
        gw.complete_json("column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse)


def test_recording_then_canned_replay(tmp_path) -> None:
    class Real:
        name = "real"

        def chat(self, **kw):
            data = {"table_summary": "recorded", "columns": []}
            return ChatResult(json.dumps(data), 1, 1, "m")

        def embed(self, texts):
            return [[0.0] for _ in texts]

    rec = RecordingBackend(Real(), tmp_path)
    Gateway(rec, None, LLMConfig()).complete_json(
        "column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse
    )
    replay = FakeBackend(tmp_path)
    out = Gateway(replay, None, LLMConfig()).complete_json(
        "column_meanings", render("column_meanings", CTX), ColumnMeaningsResponse
    )
    assert out.table_summary == "recorded"


def test_fake_embeddings_are_deterministic_and_similar() -> None:
    fb = FakeBackend()
    a, b, c = fb.embed(["order date", "order date", "refund amount"])
    assert a == b
    sim = lambda x, y: sum(p * q for p, q in zip(x, y, strict=True))  # noqa: E731
    assert sim(a, b) > sim(a, c)
