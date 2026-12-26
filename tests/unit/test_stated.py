"""What a drafted text may state: nothing the counts speak against, and nothing that is only true today."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema
from gaia.domain.stated import (
    exact_limit,
    identity_against,
    part_against,
    period_guessed,
    vague_limit,
    without_today,
)
from gaia.services.meanings import limit_in_data
from gaia.services.table_descriptions import kinds_left_out, lasting


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("Trips. The table has not been refreshed since Dec 25, 2025.", "Trips."),
        ("One row per trip, last updated on 2025-12-25, with its costs.", "One row per trip, with its costs."),
        ("One row per trip (as of 25 December 2025).", "One row per trip."),
        ("One row per trip. Column definitions are still draft.", "One row per trip."),
        ("One row per trip, but the meanings are drafts.", "One row per trip."),
        ("One row per code, with a draft-status code column.", "One row per code."),
        ("Trips by truck since the merger in 2019.", "Trips by truck since the merger in 2019."),
        ("Orders, returns and refunds of a store.", "Orders, returns and refunds of a store."),
    ],
)  # fmt: skip
def test_a_text_that_stays_says_nothing_of_today(text: str, kept: str) -> None:
    assert without_today(text) == kept


def test_drafts_that_are_the_data_stay() -> None:
    text = "One row per contract, with the draft status of each."
    assert without_today(text, "draft_status Whether the contract is a draft") == text


def _p(name: str, kinds: int = 50, rows: int = 100, top: str | None = None, dtype: str = "double") -> Any:
    return ColumnProfile(
        column_name=name, data_type=dtype, row_count=rows, distinct_count=kinds, max_value=top
    )


@pytest.mark.parametrize(
    ("text", "top", "wrong"),
    [
        ("Usage of the truck over its capacity.", "1.8", True),
        ("Share of the total sales.", "240", True),
        ("Share of the total sales.", "0.9", False),
        ("Share of the total sales in percent.", "87.5", False),
        ("Trips per day.", "1.8", False),
    ],
)
def test_a_part_is_never_more_than_the_whole(text: str, top: str, wrong: bool) -> None:
    assert bool(part_against(text, _p("rate", top=top))) is wrong


def test_a_period_nothing_speaks_of_is_a_guess() -> None:
    assert "per month" in str(period_guessed("Average idle hours per month.", "average_idle_hours"))
    assert period_guessed("Trips per day.", "trips_daily") is None
    assert period_guessed("Trips per day.", "rate number of trips each day") is None
    assert period_guessed("The day of the trip.", "trip_date") is None


@pytest.mark.parametrize(
    ("column", "kinds", "text", "table", "wrong"),
    [
        ("trailer_number", 80, "Number that identifies the trailer.", "c.fleet.trailers", True),
        ("trailer_number", 100, "Number that identifies the trailer.", "c.fleet.trailers", False),
        ("fuel_card_number", 96, "Identifies the fuel card.", "c.fleet.drivers", True),
        ("fuel_card_number", 80, "Unique number of the fuel card.", "c.fleet.drivers", True),
        ("customer_id", 68, "Identifies the customer.", "c.erp.customer_addresses", False),
        (
            "trailer_number",
            80,
            "Some trailers share one: use Trailer ID to identify one.",
            "c.fleet.trailers",
            False,
        ),
        ("trailer_number", 80, "The number painted on the trailer.", "c.fleet.trailers", False),
    ],
)
def test_what_comes_back_identifies_nothing(
    column: str, kinds: int, text: str, table: str, wrong: bool
) -> None:
    assert bool(identity_against(text, _p(column, kinds), table, "identifier")) is wrong
    assert identity_against(text, _p(column, kinds), table, "foreign_key") is None


def test_a_vague_limit_and_the_one_the_data_shows() -> None:
    assert vague_limit("True when it arrived within the allowed window.") == "allowed window"
    assert vague_limit("True when it arrived within the allowed time window of 2 hours.") is None
    assert exact_limit(119.0, 121.0) == 120 and exact_limit(120.0, 120.5) == 120
    assert exact_limit(43.0, 47.0) == 45 and exact_limit(43.0, 44.0) == 43
    assert exact_limit(30.0, 900.0) is None and exact_limit(90.0, 60.0) is None


def test_the_limit_of_a_flag_is_read_from_two_times() -> None:
    schema = TableSchema(
        asset=AssetRef.parse("c.s.stops"),
        columns=[ColumnSchema(name="on_time", data_type="boolean")]
        + [ColumnSchema(name=n, data_type="timestamp") for n in ("planned", "arrived")],
    )
    packet: Any = SimpleNamespace(schema_=schema, asset=schema.asset)

    def with_rows(yes: dict[str, Any], no: dict[str, Any]) -> Any:
        rows = [{"f": True, "n0": 500} | yes, {"f": False, "n0": 300} | no]
        return SimpleNamespace(engine=SimpleNamespace(sql=lambda q: rows, table_name=str))

    both = with_rows(
        {"d0_lo": -120.0, "d0_hi": 120.0, "a0_lo": 0.0, "a0_hi": 120.0},
        {"d0_lo": -400.0, "d0_hi": 400.0, "a0_lo": 121.0, "a0_hi": 400.0},
    )
    assert limit_in_data(both, packet, "on_time") == (
        "It is true when planned and arrived are at most 120 minutes apart."
    )
    late = with_rows(
        {"d0_lo": -90.0, "d0_hi": 14.0, "a0_lo": 0.0, "a0_hi": 90.0},
        {"d0_lo": 16.0, "d0_hi": 80.0, "a0_lo": 16.0, "a0_hi": 80.0},
    )
    assert (
        limit_in_data(late, packet, "on_time")
        == "It is true when arrived is at most 15 minutes after planned."
    )
    mixed = {"d0_lo": -90.0, "d0_hi": 90.0, "a0_lo": 0.0, "a0_hi": 90.0}
    assert limit_in_data(with_rows(mixed, mixed), packet, "on_time") is None


def test_a_kind_of_row_that_was_left_out_is_named() -> None:
    kinds = {"event_type": ["Delivery", "Pickup"]}
    said = kinds_left_out("One row per delivery of a load.", kinds)
    assert said == "event_type is also Pickup, so not every row is one delivery"
    assert kinds_left_out("One row per delivery or pickup of a load.", kinds) is None
    assert kinds_left_out("One row per delivery. Pickups are here too.", kinds) is None
    assert kinds_left_out("One row per stop.", kinds) is None


def test_the_known_key_and_what_one_row_is_are_said_once() -> None:
    cols = [{"name": n, "business_name": n.replace("_", " ")} for n in ("sale_id", "store_no", "day")]
    ps = [_p("sale_id", 100), _p("store_no", 5), _p("day", 30)]
    prof = TableProfile(asset=AssetRef.parse("c.s.sales"), row_count=100, columns=ps)
    text = "One row per sale, identified by store_no and day. Each row is one sale. It holds the amount."
    assert lasting(text, cols, prof, ["sale_id"]) == "One row per sale. It holds the amount."
    assert "store_no and day" in lasting(text, cols, prof, ["store_no", "day"])
    more = "One row per sale, identified by sale_id from the tills, showing its store no and day."
    assert lasting(more, cols, prof, ["sale_id"]) == more
