"""D-221: a guess the data speaks against gives way, or says what speaks against it."""

from __future__ import annotations

import json

import pytest

from gaia.domain import questions as q
from gaia.domain.assets import ColumnProfile, ValueCount
from gaia.domain.unfamiliar import is_measured, misfit, unchecked_reason
from gaia.services import items
from gaia.services.link_meanings import BY, FIRST_GUESS, GONE, follow_links

ROUTES, AIRPORTS, AIRLINES = "cat.air.routes", "cat.air.airports", "cat.air.airlines"


def _draft(store, col: str, name: str, *, asset: str = ROUTES, unclear: bool = True, own: str | None = None,
           **more) -> dict:  # fmt: skip
    row = {
        "asset_id": asset, "column_name": col, "data_type": "string", "business_name": name,
        "description": f"{name} of the route", "semantic_type": "quantity", "unit": "km", "pii": "none",
        "alternatives_json": "[]",
        "question_for_owner": q.compose(own, unclear=q.UNCLEAR_QUESTION.format(column=col) if unclear else None),
        "status": "needs_owner", "confidence": 0.6,
        "evidence_json": json.dumps(["from the model", *([q.UNCLEAR_NOTE] if unclear else [])]),
        "proposed_by": "ai:fake:v1", "proposed_at": items.now(), "assigned_role": "owner",
        "assigned_to": "steward@x", **more,
    }  # fmt: skip
    return items.add_version(
        store, "column_meaning", None, row, actor="ai", actor_type="ai", action="propose:ai"
    )


def _link(store, col: str, to: str = AIRPORTS, *, status: str = "proposed", rows: int = 100, orphans: int = 0,
          **checks) -> None:  # fmt: skip
    store.insert("gaia_table_keys", [{
        "key_id": f"{col}-{to}", "asset_id": ROUTES, "kind": "foreign", "columns_json": json.dumps([col]),
        "ref_asset": to, "ref_columns_json": '["_c0"]', "status": status, "version": 1, "is_current": True,
        "checks_json": json.dumps({"rows": rows, "orphan_rows": orphans, **checks}),
    }])  # fmt: skip


def _now(store, col: str, asset: str = ROUTES) -> dict:
    return store.select("gaia_column_meanings", {"asset_id": asset, "column_name": col, "is_current": True})[
        0
    ]


def test_a_distance_whose_values_are_airports_becomes_a_link_and_stays_a_question(store) -> None:
    _draft(store, "_c3", "Distance", own="Miles or kilometres?")
    _link(store, "_c3", orphans=1)
    assert follow_links(store) == 1
    row = _now(store, "_c3")
    assert row["business_name"] == "Link to airports" and row["semantic_type"] == "foreign_key"
    assert row["unit"] is None and row["proposed_by"] == BY and row["status"] == "needs_owner"
    assert "Miles" not in row["question_for_owner"]  # it was about the guess
    said = json.loads(row["evidence_json"])
    assert FIRST_GUESS.format(guess="Distance") in said and said[0].startswith("99.0% of the rows")
    assert [p.cause for p in q.parts(row)] == [q.UNCLEAR]
    assert follow_links(store) == 0  # said once


def test_the_first_guess_stands_again_when_the_link_is_gone(store) -> None:
    _draft(store, "_c3", "Distance")
    _link(store, "_c3")
    follow_links(store)
    store.update("gaia_table_keys", {"status": "rejected"}, {"key_id": f"_c3-{AIRPORTS}"})
    assert follow_links(store) == 1
    row = _now(store, "_c3")
    assert row["business_name"] == "Distance" and row["unit"] == "km" and row["proposed_by"] == "ai:fake:v1"
    assert follow_links(store) == 0


@pytest.mark.parametrize(
    "draft",
    [
        {"name": "Origin airport", "semantic_type": "identifier"},  # agrees with the link
        {"name": "Distance", "unclear": False},  # the name or a comment says it
        {"name": "Distance", "proposed_by": "user:ana@x"},
        {"name": "Distance", "reviewer": "ana@x"},  # a person has been here
        {"name": "Day", "data_type": "date", "semantic_type": "date"},
    ],
)
def test_a_guess_that_may_be_right_or_that_a_person_touched_is_left_alone(store, draft) -> None:
    _draft(store, "_c3", **draft)
    _link(store, "_c3")
    assert follow_links(store) == 0 and _now(store, "_c3")["business_name"] == draft["name"]


def test_values_that_are_in_two_tables_dont_say_which_one_is_meant(store) -> None:
    _draft(store, "_c3", "Distance")
    _link(store, "_c3")
    _link(store, "_c3", AIRLINES)
    assert follow_links(store) == 0


def test_a_link_the_values_dont_bear_out_changes_nothing(store) -> None:
    _draft(store, "_c3", "Distance")
    _link(store, "_c3", problem="too many rows")
    assert follow_links(store) == 0


def test_a_key_whose_guess_is_about_another_table_says_so(store) -> None:
    _draft(store, "_c0", "Route ID", asset=AIRLINES, semantic_type="identifier", unit=None)
    _draft(store, "_c0", "Airport ID", asset=AIRPORTS, semantic_type="identifier", unit=None)
    store.insert("gaia_assets", [{"asset_id": a, "in_scope": True} for a in (ROUTES, AIRPORTS, AIRLINES)])
    store.insert("gaia_table_keys", [
        {"key_id": a, "asset_id": a, "kind": "primary", "columns_json": '["_c0"]', "status": "proposed",
         "version": 1, "is_current": True} for a in (AIRPORTS, AIRLINES)
    ])  # fmt: skip
    assert follow_links(store) == 1
    row = _now(store, "_c0", AIRLINES)
    assert row["business_name"] == "Route ID"  # Gaia can't say what is right, only that this isn't
    assert "one row of air.airlines, but the guess is about air.routes" in row["evidence_json"]
    assert follow_links(store) == 0


def _col(dtype: str, values: list[str], *, distinct: int = 0, blanks: tuple[str, ...] = ()) -> ColumnProfile:
    lengths = [len(v) for v in values]
    return ColumnProfile(
        column_name="zq", data_type=dtype, row_count=100, distinct_count=distinct or len(values),
        top_values=[ValueCount(value=v, count=1) for v in values], min_length=min(lengths),
        max_length=max(lengths), blank_text_count=len(blanks), blank_texts=list(blanks),
    )  # fmt: skip


def test_a_flag_with_many_values_and_a_measure_without_a_digit_are_said() -> None:
    assert "holds 345 different values" in (
        misfit("flag", _col("double", ["0.0", "6.16"], distinct=345)) or ""
    )
    assert misfit("flag", _col("string", ["Y", "N", "U", "NA"], blanks=("NA",))) is None
    assert misfit("category", _col("double", ["0.0", "6.16"], distinct=345)) is None
    assert "is a number" in (misfit("amount", _col("string", ["red", "blue"])) or "")
    assert misfit("amount", _col("string", ["三千", "二百"])) is None
    assert (
        misfit("flag", _col("string", ["Y", "N", "y", "n", "Yes", "No"])) is None
    )  # four answers, spelled twice
    assert misfit("amount", _col("string", ["$1,200", "n/k"])) is None


def test_measurements_stored_as_text_arent_taken_for_someones_number() -> None:
    wind = _col("string", ["NA", "20.714039999999997", "26.46794", "24.16638"], blanks=("NA",))
    assert unchecked_reason(wind) is None and is_measured(wind)
    same = _col(
        "string", ["1234.567890123456", "4321.098765432109"]
    )  # always written the same way: may be an id
    assert unchecked_reason(same) and not is_measured(same)
    phones = _col("string", ["4155550123", "4155550199"])
    assert unchecked_reason(phones) and not is_measured(phones)


def test_a_latitude_is_kept_as_a_number_and_a_phone_number_stays_masked() -> None:
    from gaia.domain.config import PrivacyConfig
    from gaia.domain.sensitivity import NOT_SENSITIVE
    from gaia.services.masking import mask_column_profile

    def kept(p: ColumnProfile) -> list:
        return [v.value for v in mask_column_profile(p, NOT_SENSITIVE, PrivacyConfig()).top_values]

    assert kept(_col("double", ["-41.97859955012345", "7.5"])) == ["-41.9785", "7.5"]
    assert kept(_col("double", ["4155550123.0"])) == ["9999999999.9"]
    assert kept(_col("string", ["415.5550123"])) == ["999.9999999"]
    dotted = ["030.1234567", "0171.123456", "089.1234567", "0221.98765432"]  # never cut to its first digits
    assert unchecked_reason(_col("string", dotted)) and "030.1234" not in kept(_col("string", dotted))
    assert not is_measured(_col("string", ["30.1234567", "171.123456"]))


def test_what_a_person_did_while_the_links_were_compared_is_not_written_over(store, monkeypatch) -> None:
    from gaia.services import link_meanings

    row = _draft(store, "_c3", "Distance")
    _link(store, "_c3")
    name = link_meanings._name

    def meanwhile(*a):  # between reading the drafts and writing one
        now = _now(store, "_c3")
        if now["status"] == "needs_owner":
            items.add_version(store, "column_meaning", now,
                              {**now, "status": "approved", "reviewer": "ana@x", "business_name": "Distance flown"},
                              actor="ana@x", actor_type="user", action="approve")  # fmt: skip
        return name(*a)

    monkeypatch.setattr(link_meanings, "_name", meanwhile)
    assert follow_links(store) == 0
    assert _now(store, "_c3")["business_name"] == "Distance flown"
    rows = store.select("gaia_column_meanings", {"meaning_id": row["meaning_id"]})
    assert sorted(r["version"] for r in rows) == [1, 2]


def _answer(store, col: str, choice: str) -> None:
    """As ``ReviewService.answer`` leaves a draft: the question is gone, and who answered is in the evidence."""
    now = _now(store, col)
    line = q.ANSWERS[q.HIDDEN][choice].format(who="ana@x", values="")
    items.add_version(store, "column_meaning", now, {
        **now, "question_for_owner": q.without(now, q.HIDDEN),
        "evidence_json": json.dumps([*json.loads(now["evidence_json"]), line]),
        "pii": "likely" if choice == q.PERSONAL else "none",
    }, actor="ana@x", actor_type="user", action="answer:hidden")  # fmt: skip


def test_giving_the_guess_back_keeps_the_answers_people_gave(store) -> None:
    asked = q.compose(None, unclear=q.UNCLEAR_QUESTION.format(column="_c3"), hidden=True)
    _draft(store, "_c3", "Distance", question_for_owner=asked)
    _link(store, "_c3")
    assert follow_links(store) == 1
    _answer(store, "_c3", q.PERSONAL)
    store.update("gaia_table_keys", {"status": "rejected"}, {"key_id": f"_c3-{AIRPORTS}"})
    assert follow_links(store) == 1
    row = _now(store, "_c3")
    assert row["business_name"] == "Distance" and row["pii"] == "likely"
    assert [p.cause for p in q.parts(row)] == [q.UNCLEAR] and q.answered(row)


def test_a_link_a_person_rejected_is_not_suggested_again(store) -> None:
    _draft(store, "_c3", "Distance")
    _link(store, "_c3")
    follow_links(store)
    now = _now(store, "_c3")
    no = items.add_version(store, "column_meaning", now, {**now, "status": "rejected", "reviewer": "ana@x"},
                           actor="ana@x", actor_type="user", action="reject")  # fmt: skip
    again = {**no, "status": "needs_owner", "reviewer": None, "business_name": "Distance", "proposed_by": "ai:fake:v1",
             "semantic_type": "quantity"}  # fmt: skip
    items.add_version(store, "column_meaning", no, again, actor="ai", actor_type="ai", action="propose:ai")
    assert follow_links(store) == 0 and _now(store, "_c3")["business_name"] == "Distance"


def test_a_touched_draft_stops_claiming_a_link_that_is_gone(store) -> None:
    _draft(store, "_c3", "Distance")
    _link(store, "_c3")
    follow_links(store)
    now = _now(store, "_c3")
    items.add_version(store, "column_meaning", now, {**now, "review_note": "ana@x doesn't know"},
                      actor="ana@x", actor_type="user", action="dont_know")  # fmt: skip
    _link(store, "_c3", AIRLINES)  # now it could be either
    assert follow_links(store) == 1
    row = _now(store, "_c3")
    assert row["business_name"] == "Link to airports" and GONE in json.loads(row["evidence_json"])
    assert follow_links(store) == 0
