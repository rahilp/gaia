"""Names, keys and descriptions Gaia drafts: nothing the counts contradict, and no two tables with one name."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from gaia.domain.assets import AssetRef, ColumnProfile, TableProfile
from gaia.domain.keys import broken_key
from gaia.services.meanings import distinct_name
from gaia.services.table_descriptions import _repeats, grain_doubt, lasting
from gaia.ui import evidence_words, screens

ADDR = "shop.curated.test_customer_addresses"


def _col(name: str, distinct: int, blank: int = 0) -> ColumnProfile:
    return ColumnProfile(
        column_name=name,
        data_type="string",
        row_count=668,
        null_count=blank,
        null_pct=blank / 668,
        distinct_count=distinct,
    )


PROFILE = TableProfile(
    asset=AssetRef.parse(ADDR),
    row_count=668,
    sampled=False,
    profiled_at=datetime.now(UTC),
    columns=[
        _col("customer_id", 455),
        _col("company_code", 3),
        _col("legacy_id", 258, 410),
        _col("addr_id", 668),
    ],
)
COLS = [
    {"name": "customer_id", "business_name": "Customer ID", "semantic_type": "identifier"},
    {"name": "company_code", "business_name": "Company Code", "semantic_type": "code"},
    {"name": "legacy_id", "business_name": "Legacy Customer Number", "semantic_type": "identifier"},
    {"name": "addr_id", "business_name": "Address ID", "semantic_type": "identifier"},
]


def test_a_column_with_blanks_or_repeats_is_no_key() -> None:
    assert broken_key(["legacy_id"], PROFILE) and broken_key(["customer_id"], PROFILE)
    assert broken_key(["customer_id", "legacy_id"], PROFILE)  # blanks count together too
    assert not broken_key(["addr_id"], PROFILE)
    assert not broken_key(["customer_id", "company_code"], PROFILE)  # together they may differ in every row


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (
            "One row per customer address, identified by Legacy Customer Number (legacy_id). 61.4% of rows have no "
            "Legacy Customer Number.",
            "One row per customer address.",
        ),
        (
            "One row per address, identified by Legacy Customer Number (legacy_id), with the city and the state.",
            "One row per address, with the city and the state.",
        ),
        ("Addresses of customers. Each row is identified by customer_id.", "Addresses of customers."),
        (
            "One row per address, identified by Address ID (addr_id). Column definitions are still draft.",
            "One row per address, identified by Address ID (addr_id).",
        ),
        (
            "One row per address, identified by customer_id and company_code together.",
            "One row per address, identified by customer_id and company_code together.",
        ),
    ],
)
def test_a_description_keeps_only_what_the_counts_bear_out(text: str, kept: str) -> None:
    assert lasting(text, COLS, PROFILE) == kept


def test_one_row_per_customer_is_doubted_when_customers_come_back() -> None:
    repeats = _repeats(COLS, PROFILE)
    said = grain_doubt("One row per active ERP2 customer, with the address", ["addr_id"], False, repeats)
    assert said == "Customer ID has 455 different values in 668 rows, so one customer can have several rows"
    assert not grain_doubt("One row per customer address", ["addr_id"], False, repeats)
    assert not grain_doubt("One row per address of a customer", ["addr_id"], False, repeats)


@pytest.mark.parametrize(
    ("asset", "others", "name"),
    [
        ("shop.erp.cust", ["shop.crm.customers"], "Customers (ERP)"),
        ("shop.fleet_ops.cust", ["shop.crm.customers"], "Customers (Fleet OPS)"),
        (ADDR, ["shop.curated.all_customers", "shop.erp.cust"], "Customers (Test Addresses)"),
        ("prod.erp.cust", ["dev.erp.cust"], "Customers (Prod)"),
        ("shop.erp.cust", [], "Customers"),
    ],
)
def test_a_name_says_what_tells_the_table_apart(asset: str, others: list[str], name: str) -> None:
    assert distinct_name(asset, "Customers", others) == name


def test_a_second_models_doubt_comes_with_what_to_do() -> None:
    row = {
        "item_type": "column_meaning",
        "confidence": 0.96,
        "proposed_by": "ai:x:column_meanings.v5",
        "status": "proposed",
        "second_opinion": {"verdict": "disagree", "reason": "It may be a ship date."},
    }
    assert "%" not in screens._sure_chip(row) and "Check this one" in screens._sure_chip(row)
    assert "Gaia recommends" in screens.doubt_says(row["second_opinion"], 0.96)


def test_history_names_nobody_by_a_number() -> None:
    note = (
        "follows map artifact a48922dd-ec3c-48b6-b62e-fda22879e250:all_customers v1 approved by ana@x.example"
    )
    assert evidence_words.note(note) == "Follows the table code that ana@x.example approved."
    assert evidence_words.note("Wrong grain") == "Wrong grain"
    assert screens._who_words("drift:unknown") == "Gaia, after a change in Databricks"
