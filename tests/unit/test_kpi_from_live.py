"""What people met while making and changing a KPI: a table that can't answer, a question with a word missing, and
where the page is after a press."""

from __future__ import annotations

import inspect
import re
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.scrub import plain_error, readable_question
from gaia.ui.model import AppModel

LINES, PEOPLE, SALES = "c.a.order_lines", "c.a.people", "c.b.sales_hdr"
COLUMNS = {
    LINES: ["order_id", "customer_id", "qty"],
    PEOPLE: ["customer_id", "customer_name"],
    SALES: ["order_date", "refund_amount"],
    "c.a.returns_log": ["order_id"],
    "c.a.visits": ["customer_id", "store"],
    "c.a.stores": ["store"],
}
WORDS = "When a customer gets money back on an order, how much is that? Skip an order without a refund."


def _rows(table: str, where: Any = None) -> list[dict[str, Any]]:
    if table == "gaia_assets":
        return [{"asset_id": a, "row_count_est": 10} for a in COLUMNS]
    return [
        {"asset_id": a, "column_name": c, "business_name": None, "status": "approved"}
        for a, cols in COLUMNS.items()
        for c in cols
    ]


class Fake:
    kpi_fit = inspect.unwrap(AppModel.kpi_fit)
    draft_kpi = inspect.unwrap(AppModel.draft_kpi)

    def __init__(self) -> None:
        store = SimpleNamespace(select=_rows)
        self.g = SimpleNamespace(store=store, gateway=lambda **k: None)

    def kpi_tables(self) -> list[str]:
        return list(COLUMNS)

    def table_names(self) -> dict[str, str]:
        return {PEOPLE: "People"}

    def can_define_kpi(self, asset: str) -> bool:
        return True

    def can_view_values(self, asset: str) -> bool:
        return True

    def kpi_copies(self, *a: Any) -> str:
        return ""


def _only(monkeypatch: Any, *can: str) -> list[str]:
    from gaia.services.semantics import draft

    asked: list[str] = []

    def write(g: Any, gateway: Any, asset: str, *a: Any, **k: Any) -> dict[str, Any]:
        asked.append(asset)
        if asset not in can:
            raise draft.NotOnThisTable("Gaia couldn't turn that into a KPI. Which column is the refund?")
        return {"expression_sql": "SUM(x)", "unit": ""}

    monkeypatch.setattr(draft, "kpi_from_words", write)
    return asked


def test_a_word_only_one_table_has_counts_for_more_than_common_ones() -> None:
    assert Fake().kpi_fit(WORDS)["tables"][0]["asset"] == SALES


def test_the_draft_tries_the_other_fitting_tables_and_says_which_it_used(monkeypatch: Any) -> None:
    asked = _only(monkeypatch, SALES)
    assert Fake().draft_kpi("Refunds", LINES, WORDS)["asset"] == SALES
    assert asked == [LINES, SALES]


def test_a_table_the_person_keeps_is_the_only_one_tried(monkeypatch: Any) -> None:
    asked = _only(monkeypatch, SALES)
    with pytest.raises(ValueError, match="Which column is the refund"):
        Fake().draft_kpi("Refunds", LINES, WORDS, elsewhere=False)
    assert asked == [LINES]


def test_when_no_table_can_answer_it_says_where_it_looked(monkeypatch: Any) -> None:
    _only(monkeypatch)
    with pytest.raises(
        ValueError, match=r"refund\? Gaia also tried .*a\.order_lines.* can't answer it either"
    ):
        Fake().draft_kpi("Refunds", SALES, WORDS)


def test_a_question_reads_as_a_sentence_and_shows_no_value_of_the_data() -> None:
    asks = "Which column of the customer's orders says who 'buy a lot', and is \"MBR_STS\" 'Jane Roe' or not?"
    said = plain_error(readable_question(asks, "customers who buy a lot", "MBR_STS"))
    assert said == (
        "Which column of the customer's orders says who “buy a lot”, and is “MBR_STS” (a value Gaia hides here) or not?"
    )
    said = readable_question("Is it 'ana@mail.example'?", "of ana@mail.example")
    assert plain_error(said) == "Is it (a value Gaia hides here)?"


def test_what_is_brought_into_view_is_found_by_the_name_the_page_gives_it(monkeypatch: Any) -> None:
    from gaia.ui import layout

    ran: list[str] = []
    monkeypatch.setattr(layout, "run_script", lambda key, body: ran.append(body))
    layout.bring_into_view("kpi_c.b.sales:net x")
    assert re.search(r"\.st-key-kpi_c-b-sales-net-x\"", ran[0])
