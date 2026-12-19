"""Interpretation: slash skips the model, the model picks only known objects, keywords back it up."""

from __future__ import annotations

from gaia.domain.intent import GoalType
from gaia.jobs.core import job_discover, job_setup
from gaia.services.intent.catalog import build_catalog
from gaia.services.intent.interpret import context, interpret
from gaia.services.intent.parse import parse
from gaia.services.intent.resolve import resolve


def _ready(g):
    job_setup(g, "core")
    job_discover(g)
    return build_catalog(g)


def _calls(g):
    return len(g.store.select("gaia_llm_calls"))


def test_model_reads_the_goal_and_keeps_explicit_tables(gaia_local):
    cat = _ready(gaia_local)
    goal = interpret(gaia_local, cat, "check data quality on @mbr_mstr")
    assert goal.source == "model"
    assert goal.goal_type == GoalType.QUALITY
    assert "table:gaia_demo.crm.mbr_mstr" in [o.ref for o in goal.objects]


def test_slash_skips_the_model(gaia_local):
    cat = _ready(gaia_local)
    before = _calls(gaia_local)
    goal = interpret(gaia_local, cat, "/describe @crm")
    assert goal.goal_type == GoalType.DESCRIBE and goal.source == "slash"
    assert _calls(gaia_local) == before


def test_model_failure_falls_back_to_keywords(gaia_local, monkeypatch):
    cat = _ready(gaia_local)

    def boom(**_):
        raise RuntimeError("endpoint down")

    monkeypatch.setattr(gaia_local, "gateway", boom)
    goal = interpret(gaia_local, cat, "document what the tables in @crm mean")
    assert goal.source == "keyword" and goal.confidence <= 0.6
    assert goal.goal_type == GoalType.DESCRIBE


def test_unknown_refs_from_the_model_are_dropped(gaia_local, monkeypatch):
    from gaia.domain.intent import IntentResponse

    cat = _ready(gaia_local)

    class Gw:
        def complete_json(self, *a, **k):
            return IntentResponse.model_validate(
                {
                    "goal_type": "quality",
                    "objects": [{"ref": "table:made.up.table"}, {"ref": "schema:gaia_demo.crm"}],
                    "summary": "Check quality",
                    "confidence": 0.9,
                }
            )

    monkeypatch.setattr(gaia_local, "gateway", lambda **_: Gw())
    goal = interpret(gaia_local, cat, "check quality on @crm")
    assert "table:made.up.table" in goal.dropped
    assert "table:made.up.table" not in [o.ref for o in goal.objects]


def test_unclear_asks_a_question(gaia_local):
    cat = _ready(gaia_local)
    goal = interpret(gaia_local, cat, "hello there", use_model=False)
    assert goal.goal_type == GoalType.UNCLEAR and goal.clarification


def test_model_sees_only_names(gaia_local):
    cat = _ready(gaia_local)
    text = "check members"
    ctx = context(cat, text, resolve(parse(text), cat))
    assert set(ctx) == {"text", "goal_types", "candidates", "explicit"}
    for c in ctx["candidates"]:
        assert set(c) == {"ref", "kind", "label", "group", "business_names"}
