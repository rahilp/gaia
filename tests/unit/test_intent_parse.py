"""Intent text: tokens, slash commands, plain @names, the length cap and keyword fallback (spec 4.2, 6.7)."""

from __future__ import annotations

from gaia.domain.intent import GOALS, MAX_TEXT, GoalType
from gaia.services.intent.keywords import LEXICON, classify
from gaia.services.intent.parse import parse, render


def test_tokens_slash_and_names() -> None:
    p = parse("/build a customer table from @[table:gaia_demo.crm.mbr_mstr] and @erp2 for finance")
    assert p.slash is GoalType.BUILD
    assert p.mentions == [("table", "gaia_demo.crm.mbr_mstr")]
    assert p.names == ["erp2"]
    assert p.clean_text == "a customer table from crm.mbr_mstr and erp2 for finance"


def test_unknown_slash_and_odd_input() -> None:
    p = parse("/frobnicate @[kpi:k-1] <script>alert(1)</script> e-mail me@x.com")
    assert p.slash is None and p.bad_slash == "frobnicate"
    assert p.mentions == [("kpi", "k-1")]
    assert "me@x.com" in p.clean_text and p.names == []  # an e-mail is not a mention
    assert parse("/unclear x").slash is None
    assert len(parse("a" * 2000).clean_text) == MAX_TEXT


def test_render_round_trip() -> None:
    text = render(GoalType.KPI, " net revenue ", ["@[table:c.s.t]"])
    assert text == "/kpi net revenue @[table:c.s.t]"
    p = parse(text)
    assert p.slash is GoalType.KPI and p.mentions == [("table", "c.s.t")]


def test_every_goal_type_has_a_description_and_keywords() -> None:
    for g in GoalType:
        if g is GoalType.UNCLEAR:
            continue
        assert g in GOALS and g in LEXICON


def test_keywords_pick_clear_types_and_refuse_close_ones() -> None:
    assert classify("Why does net revenue differ from the finance report?")[0] is GoalType.EXPLAIN
    assert classify("Load the customer table every night")[0] is GoalType.PIPELINE
    assert classify("Define the active members KPI")[0] is GoalType.KPI
    goal, top2, conf = classify("clean customer table")  # build and quality both fit
    assert goal is GoalType.UNCLEAR and set(top2) == {GoalType.BUILD, GoalType.QUALITY} and conf < 0.6
    assert classify("hello there")[0] is GoalType.UNCLEAR
    assert classify("Document what the CRM columns mean")[2] <= 0.6
