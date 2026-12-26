"""Small promises of D-260 that need no data."""

from __future__ import annotations

from types import SimpleNamespace

from gaia.services import search
from gaia.ui.settings_page import WEBHOOK
from gaia.ui.target_form import tidy, unfinished, yaml_from_rows

NAN = float("nan")


def test_an_unfinished_row_is_named_and_blanks_are_not_saved_as_nan() -> None:
    rows = [
        {"name": "id", "type": "string", "required": True, "business_key": True, "description": NAN},
        {
            "name": NAN,
            "type": "string",
            "required": False,
            "business_key": False,
            "description": "Their plan",
        },
        {"name": "city", "type": None, "required": NAN, "business_key": None, "description": None},
        {"name": None, "type": "string", "required": None, "business_key": None, "description": None},
    ]
    assert unfinished(rows) == [
        "Row 2 has no name, so it isn't included in the table yet.",
        "city has no type. Choose one.",
    ]
    assert "nan" not in yaml_from_rows("t", "", rows) and tidy(rows[0])["description"] is None


def test_the_search_finds_an_approved_row_filter() -> None:
    row = {
        "filter_id": "f1",
        "asset_id": "main.crm.people",
        "description": "Leave out test records",
        "filter_sql": "p.is_test = false",
        "status": "approved",
    }
    store = SimpleNamespace(
        table_exists=lambda t: t == "gaia_map_filters", select=lambda t, where: [dict(row)]
    )
    (hit,) = search.find(search.build(store), "test records")
    assert (hit.kind, hit.id) == ("filter", "f1")


def test_only_an_https_address_is_a_webhook() -> None:
    assert WEBHOOK.fullmatch("https://hooks.example.com/services/T0/B0/x")
    for bad in ("not a webhook", "http://hooks.example.com/x", "https://hooks", "https://hooks.example.com"):
        assert not WEBHOOK.fullmatch(bad)
