"""What a mapping's cards say and ask: the new table a row filter is for, the columns a question offers, the part a key
misses, and no heading above nothing."""

from __future__ import annotations

from gaia.domain.keys import missing_part
from gaia.services.review import approvable_together
from gaia.ui import asks
from gaia.ui import screens as ui

GAP = (
    "CUST_NO doesn't identify one row by itself: 775 rows share 493 values. Gaia recommends adding COMPANY_CODE to "
    "what identifies a row."
)


def test_a_row_filter_names_the_new_table_it_is_for() -> None:
    row = {"item_type": "map_filter", "asset_id": "c.erp2.cust_hdr", "filter_sql": "a = 1"}
    assert ui._card_parts({**row, "target_entity": "customer_account"})[1][-1] == "for customer_account"
    assert len(ui._card_parts(row)[1]) == 1


def test_a_card_that_adds_to_the_key_asks_just_that_and_alone() -> None:
    row = {
        "rationale": GAP,
        "target_entity": "accounts",
        "driving_asset": "c.s.cust_hdr",
        "status": "proposed",
        "assigned_role": "engineer",
        "confidence": 0.99,
    }
    assert missing_part(row) == "COMPANY_CODE"
    ask = asks.ask_for("map_branch", row)
    assert ask and ask.question == "Should COMPANY_CODE be part of what identifies a row in accounts?"
    assert not approvable_together("map_branch", row, 0.9)
    assert approvable_together("map_branch", {**row, "rationale": "They fit."}, 0.9)


def test_a_question_between_columns_says_which_one_gaia_recommends() -> None:
    row = {"question_for_owner": "id: t.A or t.B?", "target_column": "id", "recommends": "t.A"}
    ask = asks.ask_for("mapping", row, "id: t.A or t.B?")
    assert ask and "Gaia recommends t.A" in ask.why


def test_no_heading_when_the_checks_say_nothing() -> None:
    assert not ui._says_something({"blocker": False, "joins_used": [], "expr": "t.a"})
    assert not ui._says_something("{}")
    assert ui._says_something({"compiled": True}) and ui._says_something({"blocker": True})
