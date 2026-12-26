"""The advice on matching rules: one careful answer, at the top and under each rule, compared with today."""

from __future__ import annotations

import json
from typing import Any

from streamlit.testing.v1 import AppTest

from gaia.domain.matching import MatchPlan
from gaia.ui import matches

A, B = "shop.erp.cust", "shop.web.buyers"


def _set(first: str = "same", second: str = "same", **more: Any) -> dict[str, Any]:
    plan = MatchPlan.model_validate({
        "sources": [{"asset": A, "key": ["no"]}, {"asset": B, "key": ["no"]}],
        "fields": [
            {"name": "customer_number", "kind": "id", "columns": {A: ["no"], B: ["no"]}},
            {"name": "customer_name", "kind": "name", "columns": {A: ["nm"], B: ["nm"]}},
        ],
        "rules": [
            {"parts": [{"field": "customer_number"}], "outcome": first},
            {"parts": [{"field": "customer_name"}], "outcome": second},
        ],
    })  # fmt: skip
    rules = [
        {"rule": "customer_number", "outcome": first, "records": 582, "compared": 300, "agree": 291, "set_aside": 9, "sure": True},
        {"rule": "customer_name", "outcome": second, "records": 1600, "compared": 1993, "agree": 1349, "set_aside": 0, "sure": True},
    ]  # fmt: skip
    return {
        "row": {"status": "proposed", "name": "customers", "proposed_by": "user:x", "target_object": "c.s.t"},
        "plan": plan,
        "checks": {"rules": rules, "groups": {"across": 700, "records_across": 1738, "largest": 10}, "sources": [{"asset": A, "records": 2300, "rows": 2300}]},
        "in_use": None,
        "written": {},
        "open": 0,
        "decided": 0,
        **more,
    }  # fmt: skip


def _used(plan: MatchPlan) -> dict[str, Any]:
    return {"plan_json": plan.model_dump_json(), "target_object": "c.s.t", "status": "published"}


def test_a_rule_whose_pairs_differ_is_for_a_person() -> None:
    s = _set()
    assert matches._doubtful(s) == [1]  # the first rule's odd pairs are kept apart already
    assert [r.outcome for r in matches._with_a_person(s).rules] == ["same", "ask"]


def test_a_change_that_changes_nothing_is_said() -> None:
    s = _set()
    assert matches._nothing_new(s) == ""
    assert "in use already" in matches._nothing_new({**s, "in_use": _used(s["plan"])})
    careful = _used(matches._with_a_person(s))
    assert "already ask a person" in matches._nothing_new({**s, "in_use": careful})
    row = {**s["row"], "status": "published"}
    assert matches._nothing_new({**s, "row": row, "in_use": _used(s["plan"])}) == ""


def test_new_rules_are_compared_with_the_table_people_use() -> None:
    s = _set()
    assert matches._against_today(s) == ""
    was = {"across": 291, "records_across": 582, "largest": 2}
    said = matches._against_today({**s, "in_use": _used(s["plan"]), "written": was})
    assert "<b>582 records</b> matched into 291 customers now" in said
    assert (
        "<b>1,738 records</b> matched into 700 customers: 1,156 more" in said and "holds 10 records" in said
    )


def _advice() -> None:
    import sys

    from gaia.ui import matches

    s = sys.modules["test_match_advice_set"].s  # type: ignore[attr-defined]
    matches._recommend_rules(s)
    matches._rule_lines(s)


def test_the_top_and_the_rule_give_the_same_advice(monkeypatch) -> None:
    import sys
    from types import ModuleType

    mod: Any = ModuleType("test_match_advice_set")
    mod.s = _set()
    monkeypatch.setitem(sys.modules, "test_match_advice_set", mod)
    at = AppTest.from_function(_advice).run()
    assert not at.exception, at.exception
    said = " ".join(x.value for x in at.markdown)
    assert matches.ASK_FIRST in said and "Approve the rules" not in said
    assert "Gaia recommends <b>Ask a person</b> for this rule" in said
    assert "not on what says who they are (customer name)" in said


def _list() -> None:
    import sys
    from types import SimpleNamespace

    import streamlit as st

    from gaia.ui import matches

    s, rows = sys.modules["test_match_advice_list"].it  # type: ignore[attr-defined]
    m = SimpleNamespace(sees_values_as=lambda a: "x", match_pair_labels=lambda sid, some: {})
    shown = matches._guessed(s, rows, "k")
    matches._find(rows, shown, "k", guess=True)
    with matches._pick_pair(m, s, shown, "k"):  # type: ignore[arg-type]
        st.text(f"open {shown[int(st.session_state.get('k', 0))]['pair_id']} of {len(shown)}")


def test_the_open_pair_follows_the_page_a_jump_and_a_filter(monkeypatch) -> None:
    import sys
    from types import ModuleType

    s = _set()
    s["row"]["set_id"] = "s1"
    rows = [
        {
            "pair_id": f"p{i}", "status": "open", "left_asset": A, "right_asset": B,
            "verdicts_json": json.dumps({"customer_number": "different" if i % 2 else "same", "customer_name": "same"}),
        }
        for i in range(40)
    ]  # fmt: skip
    mod: Any = ModuleType("test_match_advice_list")
    mod.it = (s, rows)
    monkeypatch.setitem(sys.modules, "test_match_advice_list", mod)
    at = AppTest.from_function(_list).run()
    assert not at.exception, at.exception
    assert at.text[0].value == "open p0 of 40"
    next(b for b in at.button if b.label == "Next page").click().run()
    assert at.text[0].value == "open p8 of 40"
    at.number_input[0].set_value(31).run()
    assert at.text[0].value == "open p30 of 40" and any(b.label == "Open pair 31" for b in at.button)
    at.selectbox[0].set_value("different").run()
    assert at.text[0].value == "open p1 of 20"
    assert "Different: customer number" in " ".join(x.value for x in at.markdown)


def test_one_number_of_unclear_pairs_and_how_many_of_them_are_asked() -> None:
    from gaia.services.matching import sets

    row = {"checks_json": json.dumps({"unclear": 2316, "checked_at": "2026-01-02T00:00:00+00:00"})}
    ask = {"kind": "ask", "decided_at": None}
    kept: list[dict[str, Any]] = [{**ask, "status": "open"}] * 509
    assert sets.unclear(row, kept) == 2316
    later = {**ask, "status": "same", "decided_at": "2026-01-03T00:00:00+00:00"}
    before = {**later, "decided_at": "2026-01-01T00:00:00+00:00"}  # the count knows this answer already
    joined = {**later, "kind": "joined", "status": "different"}  # was never an unclear one
    assert sets.unclear(row, [*kept, later, before, joined]) == 2315
    # an answer that count knew, taken back after it: the pair is unclear again. One given and taken back since isn't new
    back = {**later, "status": "open", "found_at": "2026-01-01T00:00:00+00:00"}
    assert sets.unclear(row, [*kept, back]) == 2317
    assert sets.unclear(row, [*kept, {**back, "found_at": "2026-01-02T00:00:01+00:00"}]) == 2316
    assert sets.unclear({}, kept) == 509  # nothing counted yet
