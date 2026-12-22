"""The prompt bench (demo/bench.py): real answers are paid for once, and never past the cap."""

from __future__ import annotations

import json

import pytest

from bench import CachedBackend, CallCapReached, Case, check_answer, load_cases, run_cases
from gaia.domain.config import LLMConfig
from gaia.llm.backends.base import ChatResult
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.templates import REGISTRY, render


class Endpoint:
    """Stands in for a paid endpoint and counts what reaches it."""

    name = "stub"

    def __init__(self, answers: list[str] | None = None) -> None:
        self.answers = answers or ['{"cause": "c", "next_step": "n"}']
        self.chats = 0
        self.embedded: list[str] = []

    def chat(self, *, purpose, system, user, json_schema, max_tokens) -> ChatResult:
        text = self.answers[min(self.chats, len(self.answers) - 1)]
        self.chats += 1
        return ChatResult(text, 10, 5, "stub-1")

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.embedded += texts
        return [[float(len(t))] for t in texts]


def ask(backend, user: str = "u", purpose: str = "job_failure") -> ChatResult:
    return backend.chat(purpose=purpose, system="s", user=user, json_schema=None, max_tokens=None)


def test_an_answer_is_paid_for_once(tmp_path):
    paid = Endpoint()
    first = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=5)
    again = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=0)

    assert ask(first).text == ask(first).text == ask(again).text
    assert paid.chats == 1
    assert [e.cached for e in first.ledger + again.ledger] == [False, True, True]


def test_a_changed_prompt_or_another_endpoint_is_asked_again(tmp_path):
    paid = Endpoint()
    ask(CachedBackend(paid, tmp_path, variant="ep", max_new_calls=5))
    ask(CachedBackend(paid, tmp_path, variant="ep", max_new_calls=5), user="rewritten")
    ask(CachedBackend(paid, tmp_path, variant="other-ep", max_new_calls=5))

    assert paid.chats == 3


def test_the_cap_stops_the_run_before_anything_is_sent(tmp_path):
    paid = Endpoint()
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=1)
    ask(backend, "one")

    with pytest.raises(CallCapReached):
        ask(backend, "two")
    assert paid.chats == 1
    assert ask(backend, "one").text  # what is cached still answers


def test_offline_never_calls_the_endpoint(tmp_path):
    paid = Endpoint()
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=50, offline=True)

    with pytest.raises(CallCapReached):
        ask(backend)
    with pytest.raises(CallCapReached):
        backend.embed(["a"])
    assert paid.chats == 0 and paid.embedded == []


def test_a_failed_call_counts_against_the_cap_and_is_not_cached(tmp_path):
    class Down(Endpoint):
        def chat(self, **kw):
            self.chats += 1
            raise RuntimeError("429 REQUEST_LIMIT_EXCEEDED")

    paid = Down()
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=1)

    with pytest.raises(RuntimeError):
        ask(backend)
    with pytest.raises(CallCapReached):
        ask(backend)
    assert paid.chats == 1 and backend.ledger[0].error


def test_only_texts_not_seen_before_are_embedded(tmp_path):
    paid = Endpoint()
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=5)

    assert backend.embed(["a", "bb"]) == [[1.0], [2.0]]
    assert backend.embed(["bb", "ccc", "a"]) == [[2.0], [3.0], [1.0]]
    assert paid.embedded == ["a", "bb", "ccc"]
    assert backend.embed(["a"]) == [[1.0]] and backend.ledger[-1].cached


def test_checks_catch_a_missing_point_a_wrong_claim_and_an_invented_name():
    context = {"table": "crm.mbr_mstr", "columns": [{"name": "MBR_STS_CD"}]}
    expect = {"must": ["status"], "must_not": ["revenue"], "grounded": ["column_name", "tables"]}
    good = {"columns": [{"column_name": "mbr_sts_cd", "business_name": "Member status"}]}
    bad = {"columns": [{"column_name": "MBR_TIER", "business_name": "Revenue"}], "tables": ["crm.orders"]}

    assert check_answer(good, context, expect) == []
    assert check_answer(bad, context, expect) == [
        "does not say /status/",
        "says /revenue/",
        "names 'MBR_TIER', which is not in the context",
        "names 'crm.orders', which is not in the context",
    ]


def test_cases_use_the_apps_own_validation_and_retry(tmp_path):
    case = Case("job_failure", "x", {"job": "gaia-dq-run", "error": "boom"}, expect={"must": ["warehouse"]})
    paid = Endpoint(["not json", '{"cause": "The warehouse was stopped.", "next_step": "Start it."}'])
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=5)

    (first,) = run_cases(backend, [case], LLMConfig())
    (replayed,) = run_cases(backend, [case], LLMConfig())

    assert (first.status, first.problems, first.new_calls) == ("ok_after_retry", [], 2)
    assert (replayed.status, replayed.new_calls, paid.chats) == ("ok_after_retry", 0, 2)


def test_cases_past_the_cap_are_reported_as_not_run(tmp_path):
    cases = [Case("job_failure", n, {"job": n, "error": "boom"}) for n in ("a", "b", "c")]
    paid = Endpoint()
    run_cases(CachedBackend(paid, tmp_path, variant="ep", max_new_calls=1), cases[2:], LLMConfig())
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=1)

    # "b" is past the cap; "c" was paid for by an earlier run, so it still answers
    assert [r.status for r in run_cases(backend, cases, LLMConfig())] == ["ok", "not_run", "ok"]
    assert paid.chats == 2


# -- the saved cases --------------------------------------------------------------------------------
def test_every_prompt_has_a_saved_case():
    assert {c.purpose for c in load_cases()} == set(REGISTRY)


def test_saved_cases_render_and_get_a_valid_answer_from_the_fake_model(tmp_path):
    cases = load_cases()
    for c in cases:
        assert json.dumps(c.context) and render(c.purpose, c.context).user  # today's template takes it
        assert set(c.expect) <= {"must", "must_not", "grounded", "rules_run", "note"}, c.name
    backend = CachedBackend(FakeBackend(), tmp_path, variant="fake", max_new_calls=10 * len(cases))

    failed = [
        f"{r.purpose}/{r.case}: {r.error}" for r in run_cases(backend, cases, LLMConfig()) if not r.answer
    ]
    assert not failed


def test_run_ids_and_clock_times_do_not_make_a_prompt_new(tmp_path):
    paid = Endpoint()
    backend = CachedBackend(paid, tmp_path, variant="ep", max_new_calls=5)
    ask(
        backend,
        '{"run_id": "6e7f97b6-7558-4ea7-b970-f4182923fa0f", "at": "2026-12-22T18:44:51.275064+00:00"}',
    )
    ask(backend, '{"run_id": "e4048325-2241-4f71-8746-b04a5f5b5c2f", "at": "2026-12-23T09:01:02.5+00:00"}')
    ask(backend, '{"run_id": "e4048325-2241-4f71-8746-b04a5f5b5c2f", "day": "2026-12-23"}')

    assert paid.chats == 2  # a date in the data is part of the question; when the run happened is not


def test_a_quality_rule_gaia_cannot_run_is_a_problem():
    context = {
        "table": "c.s.orders",
        "columns": [{"name": "SHP_DT", "data_type": "date"}, {"name": "ORD_DT", "data_type": "date"}],
    }
    rule = {"id": "r", "type": "column_comparison", "rationale": "x", "confidence": 0.9}
    good = {"rule": {**rule, "params": {"left": "SHP_DT", "op": ">=", "right": "ORD_DT"}}}
    bad = {"rule": {**rule, "params": {"compare_to": "ORD_DT", "operator": "gte"}}}

    assert check_answer(good, context, {"rules_run": True}) == []
    assert "cannot run: left column is required" in check_answer(bad, context, {"rules_run": True})[0]
