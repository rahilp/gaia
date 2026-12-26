"""D-272: Gaia says what it would answer and why, takes back what it can answer itself, and approves nothing alone."""

from __future__ import annotations

import json
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.domain import questions as q
from gaia.domain.assets import ColumnProfile, ValueCount
from gaia.domain.matching import MatchPlan, advice, lean
from gaia.services import items
from gaia.services.link_meanings import settle_questions
from gaia.services.review import ReviewService, approvable_together

T, OTHER = "cat.ops.events", "cat.sales.loads"


def _draft(store: Any, col: str, name: str, question: str, **more: Any) -> None:
    row = {
        "asset_id": T, "column_name": col, "data_type": "string", "business_name": name, "description": f"{name}.",
        "semantic_type": "identifier", "pii": "none", "alternatives_json": "[]", "question_for_owner": question,
        "status": "needs_owner", "confidence": 0.78, "evidence_json": "[]", "proposed_by": "ai:fake:v1",
        "proposed_at": items.now(), "assigned_role": "owner", "assigned_to": "steward@x", **more,
    }  # fmt: skip
    items.add_version(store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose:ai")


def _now(store: Any, col: str) -> dict[str, Any]:
    return store.select("gaia_column_meanings", {"asset_id": T, "column_name": col, "is_current": True})[0]


def _values(values: list[str], *, sensitive: bool = False, distinct: int | None = None) -> ColumnProfile:
    return ColumnProfile(
        column_name="status", data_type="string", row_count=99, distinct_count=distinct or len(values),
        top_values=[ValueCount(value=v, count=9) for v in values], sensitive=sensitive,
    )  # fmt: skip


def _link(store: Any, col: str) -> None:
    store.insert("gaia_table_keys", [{
        "key_id": f"{col}-l", "asset_id": T, "kind": "foreign", "columns_json": json.dumps([col]),
        "ref_asset": OTHER, "ref_columns_json": '["load_id"]', "status": "proposed", "version": 1, "is_current": True,
        "checks_json": json.dumps({"rows": 100, "orphan_rows": 0}),
    }])  # fmt: skip


def test_a_question_the_link_answers_stays_open_with_the_answer_beside_it(store: Any) -> None:
    ask = "What business entity does load_id reference – a load, batch, or something else?"
    _draft(store, "load_id", "Load ID", ask)
    assert settle_questions(store) == 0  # no link yet, so it stays a question
    _link(store, "load_id")
    assert settle_questions(store) == 1
    row = _now(store, "load_id")
    assert row["question_for_owner"] == ask and row["status"] == "needs_owner"
    assert row["assigned_to"] == "steward@x"
    assert "Every value in load_id is in sales.loads.load_id" in row["evidence_json"]
    assert settle_questions(store) == 0


@pytest.mark.parametrize(
    "more",
    [
        {"business_name": "Distance"},  # the link speaks against the draft
        {"review_note": "[2026-12-25 10:00 ana@x] What is it?"},  # a person has been here
        {"question_for_owner": "Is load_id a load or a batch?"},  # not a question about the link
    ],
)
def test_other_questions_stay_open(store: Any, more: dict[str, Any]) -> None:
    _draft(store, "load_id", "Load ID", "What does load_id refer to?")
    _link(store, "load_id")
    row = _now(store, "load_id")
    store.update("gaia_column_meanings", more, {"meaning_id": row["meaning_id"]})
    assert settle_questions(store) == 0 and _now(store, "load_id")["question_for_owner"]


def test_a_name_gaia_can_read_by_now_is_still_asked_about(store: Any) -> None:
    ask = q.UNCLEAR_QUESTION.format(column="average_mpg")
    _draft(store, "average_mpg", "Average MPG", ask, evidence_json=json.dumps(["seen", q.UNCLEAR_NOTE]))
    assert settle_questions(store) == 0
    assert _now(store, "average_mpg")["question_for_owner"] == ask


def _next(store: Any, col: str, **more: Any) -> None:
    row = _now(store, col)
    items.add_version(
        store, "column_meaning", row, {**row, **more}, actor="gaia", actor_type="service", action="propose"
    )


def test_a_question_a_job_took_back_is_asked_again(store: Any) -> None:
    ask = q.UNCLEAR_QUESTION.format(column="cdl_class")
    lines = json.dumps(["seen", q.UNCLEAR_NOTE])
    gone = {
        "question_for_owner": None,
        "evidence_json": '["seen"]',
        "status": "proposed",
        "assigned_to": None,
    }
    for col in ("cdl_class", "answered", "redrafted"):
        _draft(store, col, "CDL Class", ask, evidence_json=lines)
    _next(store, "cdl_class", **gone)
    said = q.ANSWERS[q.BLANK][q.NO_VALUE].format(who="ana@x", values="NA")
    _next(store, "answered", **{**gone, "evidence_json": json.dumps(["seen", said])})
    _next(store, "redrafted", **{**gone, "proposed_at": items.now()})
    assert settle_questions(store) == 1
    row = _now(store, "cdl_class")
    assert (row["question_for_owner"], row["status"], row["assigned_to"]) == (ask, "needs_owner", "steward@x")
    assert q.UNCLEAR_NOTE in row["evidence_json"]
    assert settle_questions(store) == 0
    assert not _now(store, "answered")["question_for_owner"]
    assert not _now(store, "redrafted")["question_for_owner"]


def test_values_made_of_words_say_what_they_mean(store: Any) -> None:
    assert q.values_say(_values(["Active", "Maintenance", "Inactive"]))
    assert not q.values_say(_values(["A", "F"])) and not q.values_say(_values(["Active", "Zorbl"]))
    assert not q.values_say(_values(["Active"], sensitive=True))
    assert not q.values_say(_values(["Active"], distinct=4))  # Gaia hasn't seen them all
    ask = "What do the status values (Active, Maintenance, Inactive) represent for trucks?"
    _draft(store, "status", "Status", ask)
    prof = _values(["Active", "Maintenance", "Inactive"]).model_dump(mode="json")
    store.insert(
        "gaia_profiles",
        [
            {
                "asset_id": T,
                "column_name": "status",
                "profile_json": json.dumps(prof),
                "profiled_at": items.now(),
            }
        ],
    )
    assert settle_questions(store) == 1 and q.VALUES_SAY in _now(store, "status")["evidence_json"]
    assert _now(store, "status")["question_for_owner"] == ask and settle_questions(store) == 0
    assert not q.asks_what_values_mean("What does charges represent – an amount in dollars or a code?")


def test_not_personal_is_only_recommended_for_what_reads_as_a_thing() -> None:
    said = {n: q.likely_personal({"business_name": n, "pii": "none"}) for n in
            ("Trailer Type", "Weight", "Customer Name", "Apellidos", "Driver ID", "")}  # fmt: skip
    assert said == {"Trailer Type": False, "Weight": False, "Customer Name": True, "Apellidos": True,
                    "Driver ID": True, "": True}  # fmt: skip


# -- keys approved together ----------------------------------------------------------------------------------
def _key(store: Any, table: str, *, conf: float = 0.95, blank: int = 0) -> dict[str, Any]:
    row = {
        "key_id": f"{table}#pk", "asset_id": f"cat.crm.{table}", "kind": "primary", "columns_json": '["ID"]',
        "constraint_name": f"gaia_pk_{table}", "status": "proposed", "confidence": conf, "evidence_json": "[]",
        "checks_json": json.dumps({"columns": ["ID"], "rows": 50, "blank_rows": blank, "repeated_rows": 0}),
        "proposed_by": "gaia:keys", "proposed_at": items.now(), "assigned_role": "engineer",
    }  # fmt: skip
    return items.add_version(
        store, "table_key", None, row, actor="gaia:keys", actor_type="service", action="propose"
    )


def test_sure_keys_go_together_and_the_others_stay(store: Any) -> None:
    store.insert("gaia_roles", [{"principal": "eng@x", "principal_type": "user", "role": "engineer",
                                 "scope_pattern": "*", "created_by": "t", "created_at": items.now()}])  # fmt: skip
    rows = [_key(store, "a"), _key(store, "b"), _key(store, "c", conf=0.8), _key(store, "d", blank=3)]
    assert [approvable_together("table_key", r, 0.9) for r in rows] == [True, True, False, False]
    res = ReviewService(store).bulk_approve("table_key", [r["key_id"] for r in rows], Actor(name="eng@x"))
    assert res.approved == ["a#pk", "b#pk"]
    assert "confidence" in res.skipped["c#pk"] and "3 rows have no value" in res.skipped["d#pk"]


# -- match records -------------------------------------------------------------------------------------------
def _plan(kind: str = "id") -> MatchPlan:
    return MatchPlan.model_validate({
        "sources": [{"asset": a, "key": ["k"]} for a in ("a", "b", "c")],
        "fields": [{"name": "part_no", "kind": kind, "columns": {x: ["k"] for x in ("a", "b", "c")}}],
        "rules": [{"parts": [{"field": "part_no"}], "outcome": "ask"}],
    })  # fmt: skip


def _checks(unclear: int, **rule: Any) -> dict[str, Any]:
    return {
        "unclear": unclear,
        "sources": [{"filled": {"part_no": n}} for n in (120, 92, 80)],
        "rules": [{"rule": "part_no", "outcome": "ask", **rule}],
    }


@pytest.mark.parametrize(
    ("unclear", "rule", "kind", "off", "answer", "why"),
    [
        (252, {}, "id", False, "yes", "all of the 252 pairs"),
        (240, {}, "id", False, "yes", "240 of the 252 pairs"),
        (252, {"counted": True}, "id", False, "unsure", "goes up by one"),
        (20, {}, "id", False, "unsure", "only 8%"),
        (900, {}, "id", False, "unsure", "several records of one table"),
        (252, {}, "name", False, "unsure", "two different things"),
        (252, {}, "id", True, "unsure", "most other things don't"),
    ],
)
def test_what_gaia_recommends_about_a_rule(unclear, rule, kind, off, answer, why) -> None:
    p = _plan(kind)
    got = advice(p, p.rules[0], _checks(unclear, **rule), off)
    assert got[0] == answer and why in got[1]


def test_the_best_guess_for_a_pair_keeps_them_separate_when_in_doubt() -> None:
    number, name, mail = ("customer_no", "id"), ("customer_name", "name"), ("email", "email")
    region, status = ("region", "text"), ("status", "text")

    def guess(*seen: Any) -> tuple[str, str]:
        got = lean([(*f, v) for f, v in seen])
        assert got is not None
        return got

    # what identifies someone decides, however many of the others agree
    assert guess((number, "different"), (name, "same"), (region, "same"), (status, "same")) == (
        "different",
        "the customer no is different",
    )
    assert guess((number, "same"), (name, "different"), (region, "same"), (status, "same"))[0] == "different"
    assert guess((region, "same"), (status, "same"))[0] == "different"
    assert guess((name, "same"), (region, "different"), (status, "different"))[0] == "different"
    assert guess((name, "similar"), (mail, "missing"))[0] == "same"
    assert guess((number, "same"), (name, "same"), (mail, "different"))[0] == "same"
    assert guess((number, "same"), (region, "different"), (status, "different"))[0] == "same"
    assert lean([("customer_no", "id", "missing")]) is None


def test_a_number_each_system_gives_out_itself_says_nothing_about_a_pair() -> None:
    from gaia.services.matching.check import _own_numbers
    from gaia.services.matching.show import own_number

    p = _plan()
    counts = {(0, i): {"ints": 50, "vals": 50, "lo": 1, "hi": 50, "lettered": 0.0} for i in range(3)}
    asked = [{"rule": "part_no", "outcome": "ask"}]
    assert ["part_no", "a", "b"] in _own_numbers(p, counts, set(), asked)
    codes = {k: {**v, "ints": 0} for k, v in counts.items()}
    assert _own_numbers(p, codes, set(), asked) == []
    assert _own_numbers(p, codes, {(0, 0, 1), (0, 1, 0)}, asked) == [["part_no", "a", "b"]]
    checks = {"own": [["part_no", "a", "b"]]}
    assert own_number(p, "part_no", ["b", "a"], checks) and not own_number(p, "part_no", ["a", "c"], checks)
    assert own_number(p, "part_no", ["a", "a"], {})  # two rows of one list have two numbers there
