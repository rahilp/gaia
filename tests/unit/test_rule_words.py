"""What a rule says must be true comes from what it checks (D-222)."""

import json

import pytest

from gaia.domain.assets import AssetRef, ColumnProfile, TableProfile, ValueCount
from gaia.domain.contracts import DraftedRule
from gaia.domain.rule_words import after_edit, pattern_words, rule_words, said
from gaia.services.quality.baseline import Draft
from gaia.services.quality.drafting import (
    Keys,
    _same_ground,
    part_of_the_key,
    points_elsewhere,
    todays_extremes,
)

NAMES = {"sts": "Status", "shp_dt": "Ship Date", "ord_dt": "Order Date", "qty": "Quantity"}


@pytest.mark.parametrize(
    ("type_", "column", "params", "words"),
    [
        ("not_null", "STS", {}, "Status is always filled in."),
        ("unique", "STS", {}, "No two rows have the same Status."),
        ("accepted_values", "STS", {"values": ["A", "B", "C"]}, "Status is always A, B or C."),
        ("range", "QTY", {"min": 0}, "Quantity is never negative."),
        ("range", "QTY", {"min": 1, "max": 5000.0}, "Quantity is always between 1 and 5,000."),
        ("range", "QTY", {"max": 0.25}, "Quantity is never more than 0.25."),
        ("range", "QTY", {}, None),
        ("range", "ORD_DT", {"min": "2000-01-01"}, "Order Date is never before 2000-01-01."),
        (
            "column_comparison",
            None,
            {"left": "SHP_DT", "op": ">=", "right": "ORD_DT"},
            "Ship Date is never before Order Date.",
        ),
        (
            "column_comparison",
            None,
            {"left": "QTY", "op": "<=", "right": "CAP"},
            "Quantity is never more than CAP.",
        ),
        (
            "unique_combination",
            None,
            {"columns": ["STS", "QTY"]},
            "No two rows have the same Status and Quantity together.",
        ),
        (
            "referential",
            "STS",
            {"ref_asset": "c.erp.codes", "ref_column": "ID"},
            "Every Status exists in erp.codes.",
        ),
        (
            "freshness",
            None,
            {"timestamp_column": "L", "max_age_hours": 24},
            "New data arrives at least every 24 hours.",
        ),
        ("custom_sql", None, {"row_condition": "a > 1"}, None),
    ],
)
def test_each_rule_type_has_a_sentence(type_, column, params, words):
    assert rule_words(type_, column, params, NAMES) == words


def test_a_sensitive_columns_values_stay_out_of_the_sentence():
    words = rule_words("accepted_values", "STS", {"values": ["Smith", "Jones"]}, NAMES, sensitive=True)
    assert words == "Status is always one of 2 allowed values."


@pytest.mark.parametrize(
    ("regex", "words"),
    [
        ("^[A-Z]{2}-[0-9]{4}$", "2 capital letters, then “-”, then 4 digits"),
        ("^[0-9]{5}$", "5 digits"),
        (r"^\d{3}\.[A-Z]$", "3 digits, then “.”, then 1 capital letter"),
        ("^[A-Z]{5,11}$", "5 to 11 capital letters"),
        ("^[0-9]{5}(-[0-9]{4})?$", "5 digits, sometimes followed by “-”, then 4 digits"),
        ("^(A|B)$", None),
        ("^(A|B)?$", None),
        ("[0-9]+", None),
        ("^ab+$", None),
    ],
)
def test_patterns_in_words(regex, words):
    assert pattern_words(regex) == words


def test_a_stored_rule_never_shows_its_type_as_its_statement():
    row = {"rule_type": "pattern", "column_name": "ZIP", "params_json": json.dumps({"regex": "^[0-9]{5}$"})}
    assert said(row) == "ZIP is always written as 5 digits."
    assert said({**row, "column_label": "Zip Code"}).startswith("Zip Code")
    assert said({**row, "description": "Zips have five digits."}) == "Zips have five digits."
    before = {**row, "description": "Zip Code always fits the pattern ^[0-9]{5}(-[0-9]{4})?$"}
    assert said(before) == "Zip Code is always written as 5 digits, sometimes followed by “-”, then 4 digits."
    other = {**row, "description": "Zip Code always fits the pattern ^(A|B)$"}
    assert said(other) == other["description"]
    sql = {"rule_type": "custom_sql", "params_json": json.dumps({"row_condition": "a <> 'XX'"})}
    assert said(sql) == "Every row meets this condition: a <> 'XX'"


def test_changing_the_check_changes_its_sentence():
    old = {
        "rule_type": "range",
        "column_name": "QTY",
        "params_json": '{"max": 5}',
        "description": "Quantity is never more than 5.",
    }
    assert after_edit(old, {**old, "params_json": '{"max": 9}'}) == "Quantity is never more than 9."
    mine = {**old, "params_json": '{"max": 9}', "description": "At most nine."}
    assert after_edit(old, mine) == "At most nine."
    assert after_edit(old, {**old, "severity": "error"}) == old["description"]


def test_a_changed_list_keeps_the_name_the_column_had():
    old = {
        "rule_type": "accepted_values",
        "column_name": "ST_CD",
        "params_json": '{"values": ["AK", "AL"]}',
        "description": "State is always AK or AL.",
    }
    new = {**old, "params_json": '{"values": ["AK", "AZ"]}'}
    assert (
        after_edit(old, new) == "State is always AK or AZ."
    )  # the old sentence named them, so this one does
    other = after_edit(old, {**new, "column_name": "ZIP"})  # another column: the old name would be wrong
    assert other and "State" not in other


def _profile(**kw):
    return TableProfile(
        asset=AssetRef.parse("c.s.t"),
        row_count=10,
        columns=[ColumnProfile(column_name="X", data_type="string", **kw)],
    )


def _rule(type_, column="X", **params):
    return DraftedRule(id="x", type=type_, column=column, params=params, rationale="r", confidence=0.9)


def test_todays_extremes_are_not_limits():
    p = _profile(min_length=3, max_length=14, min_value="101", max_value="125")
    assert todays_extremes(_rule("max_length", max=14), p, {})
    assert todays_extremes(_rule("max_length", max=15), p, {})
    assert todays_extremes(_rule("range", min=101, max=125), p, {})
    # a quantity keeps the bound its meaning gives, and loses the one that repeats the data
    q = _profile(min_value="1", max_value="5")
    r = _rule("range", min=1, max=5)
    assert todays_extremes(r, q, {"x": {"semantic_type": "quantity"}}) is None
    assert r.params == {"min": 1}
    share = _rule("range", min=0, max=100)
    assert todays_extremes(share, _profile(min_value="0", max_value="100"), {}) is None


def test_an_allowed_list_is_the_only_question_about_what_values_look_like():
    drafts = [
        Draft(_rule("accepted_values", values=["A"])),
        Draft(_rule("pattern", regex="^[A-Z]$")),
        Draft(_rule("not_null")),
    ]
    assert [d.rule.type for d in _same_ground(drafts)] == ["accepted_values", "not_null"]


def _values(seen: int, distinct: int) -> TableProfile:
    top = [ValueCount(value=f"V{i}", count=9) for i in range(seen)]
    return _profile(distinct_count=distinct, top_values=top)


def test_a_list_the_model_could_not_have_seen_is_a_guess():
    """It is shown the 20 most frequent values. Of 23 it listed 23, made up the last ones and left out real ones
    (D-248)."""
    guess = _rule("accepted_values", values=[f"V{i}" for i in range(20)] + ["X", "Y", "Z"])
    assert "20 of 23" in str(todays_extremes(guess, _values(20, 23), {}))
    # one it knows from elsewhere is longer than what is there (all 50 states), and the test run checks it
    known = _rule("accepted_values", values=[f"V{i}" for i in range(50)])
    assert todays_extremes(known, _values(20, 23), {}) is None
    # it saw every value and leaves one out on purpose: that is a finding
    assert todays_extremes(_rule("accepted_values", values=["V0", "V1"]), _values(3, 3), {}) is None


def test_the_same_value_in_every_row_is_not_a_rule():
    one = _values(1, 1)
    assert todays_extremes(_rule("accepted_values", values=["V0"]), one, {})
    always = DraftedRule(
        id="x", type="custom_sql", params={"row_condition": "X = 53"}, rationale="r", confidence=0.9
    )
    assert todays_extremes(always, one, {})
    assert todays_extremes(always, _values(2, 2), {}) is None
    always.params = {"row_condition": "X = 53 OR Y > 2"}
    assert todays_extremes(always, one, {}) is None


def test_a_link_rule_is_about_the_table_the_column_points_to():
    """An incident's truck is in Trucks, though Trips has a truck column too (D-248)."""
    keys = Keys(
        ["incident_id"],
        {"truck_id": ("co.fleet.trucks", "truck_id")},
        {"co.fleet.trucks": ["truck_id"], "co.ops.trips": ["trip_id"]},
    )
    rule = _rule("referential", "truck_id", ref_asset="co.ops.trips", ref_column="truck_id")
    assert points_elsewhere(rule, keys) is None
    assert rule.params == {"ref_asset": "co.fleet.trucks", "ref_column": "truck_id"}
    # a column Gaia found no link for: only another table's own key can be pointed at
    assert points_elsewhere(_rule("referential", "dr", ref_asset="co.ops.trips", ref_column="dr"), keys)
    assert not points_elsewhere(
        _rule("referential", "t", ref_asset="co.ops.trips", ref_column="trip_id"), keys
    )
    assert not points_elsewhere(_rule("referential", "x", ref_asset="co.new.table", ref_column="x"), keys)


def test_the_other_table_points_here_not_the_other_way_round():
    keys = Keys(["driver_id"], {}, {"co.people.drivers": ["driver_id"], "co.ops.trips": ["trip_id"]})
    why = points_elsewhere(
        _rule("referential", "driver_id", ref_asset="co.ops.trips", ref_column="driver_id"), keys
    )
    assert why and "own key" in why


def test_a_part_of_a_key_may_repeat() -> None:
    both = Keys(["customer", "company"], {}, {})
    assert part_of_the_key(_rule("unique", "customer"), both)
    assert part_of_the_key(_rule("unique", "email"), both) is None
    assert part_of_the_key(_rule("unique", "customer"), Keys(["customer"], {}, {})) is None
