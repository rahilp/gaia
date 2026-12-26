"""The pages around a build in plain words: its report, blanks said first, and what a decision
says when the next item takes its place."""

from __future__ import annotations

from typing import Any

from streamlit.testing.v1 import AppTest

from gaia.services.intent.plan import PlanStep, can_do, short_name
from gaia.ui import build, screens
from gaia.ui.workbench import _filter_example, _how, _unjoined

REPORT: dict[str, Any] = {
    "select_sql": "SELECT 1 AS a",
    "warnings": ["The date has no time zone."],
    "checks": {
        "compiles": {"ok": True},
        "row_count": {"ok": False, "driving_rows": 10, "target_rows": 8, "driving_source": "c.s.orders"},
    },
    "column_null_rates": {"store": 0.0, "total_refund_amount": 0.4412, "note": 0.03, "region": 1.0},
    "left_out": [{"why": "Extra copies of rows in orders. One of each stays", "rows": 40, "sql": "x"}],
}


def _page() -> None:
    from tests.unit.test_plain_words_build import REPORT

    from gaia.ui import build

    build.code_report(REPORT, "orders")


def test_the_build_report_is_read_and_not_dumped() -> None:
    at = AppTest.from_function(_page, default_timeout=60).run()
    assert not at.exception and not at.json
    said = " ".join(x.value for x in at.markdown)
    assert "The code runs" in said and "8 rows" in said and "44.1% of rows" in said
    assert "Blank in every row" in said and "40 rows" in said and "no time zone" in said
    assert "&lt;" not in said
    assert at.code[0].value == "SELECT 1 AS a"


def test_blanks_are_said_before_anyone_approves() -> None:
    said = build.blanks_first(REPORT)
    assert "<b>region</b> in every row, <b>total_refund_amount</b> in 44% of rows" in said
    assert "note" not in said and "recommends" in said
    assert build.blanks_first({"column_null_rates": {"note": 0.03}}) == "" == build.blanks_first({})


def _step(state: str, roles: tuple[str, ...] = ("engineer",)) -> PlanStep:
    return PlanStep("k", "t", state, "", "", roles)


def test_an_admin_alone_can_do_every_step() -> None:
    assert can_do(_step("ready", ("security",)), {"admin"})
    assert not can_do(_step("ready", ("security",)), {"engineer"})


def test_a_project_is_not_named_with_the_whole_sentence() -> None:
    long = "I need a table of store sales by month, with refunds, so that finance can close the books"
    assert short_name(long) == "Store sales by month"
    assert short_name("Customer 360") == "Customer 360"


def test_what_a_failed_row_does_is_a_choice() -> None:
    assert (
        set(screens.FIELD_CHOICES["action"])
        == set(screens.CHOICE_WORDS["action"])
        == set(screens.PIPE_ACTION)
    )


def test_a_decision_names_the_item() -> None:
    assert (
        screens._approved_words({"status": "approved"}, False, "Clean up refunds")
        == "Approved: Clean up refunds."
    )
    assert screens._approved_words({"name": "Revenue"}, True, "x") == "Approved with your changes: Revenue."


def test_a_column_of_a_rejected_join_says_so() -> None:
    w = {
        "joins": [
            {"right_asset": "c.s.loc", "status": "rejected"},
            {"right_asset": "c.s.b", "status": "approved"},
        ]
    }
    row = {"transform_type": "direct", "source_refs_json": '["c.s.loc.REGION"]'}
    assert _unjoined(w) == {"c.s.loc"}
    assert _how(row, "c.s.txn", "", _unjoined(w)) == "From loc, but its join was rejected"
    assert "joined" in _how(row, "c.s.txn")


def test_the_example_filter_names_a_column_the_table_has() -> None:
    assert (
        _filter_example({"right_asset": "c.s.loc", "keys_json": '[["LOC_NO", "LOC_ID"]]'})
        == "loc.LOC_ID IS NOT NULL"
    )
    assert _filter_example({"right_asset": "c.s.loc"}) == ""


def test_a_table_built_before_is_not_none_built() -> None:
    from types import SimpleNamespace

    from gaia.ui.model import AppModel

    def before(*published: str | None) -> bool:
        rows = [{"published_at": p} for p in published]
        store = SimpleNamespace(select=lambda *_: rows)
        m = SimpleNamespace(g=SimpleNamespace(store=store))
        return AppModel._built_before(m, "p")  # type: ignore[arg-type]

    assert before(None, "2026-12-25") and not before(None) and not before()


def _next_page() -> None:
    from gaia.ui.screens import _another_opened

    _another_opened("Approved: Clean up refunds.")


def test_the_next_item_says_it_took_the_place_of_the_last() -> None:
    at = AppTest.from_function(_next_page, default_timeout=60).run()
    assert not at.exception
    assert at.info[0].value == "Approved: Clean up refunds. This is the next one that waits."


def test_a_build_that_was_cut_off_isnt_being_built() -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from gaia.ui.model import AppModel

    def stopped(minutes: int, busy: bool, status: str = "approved") -> bool:
        m = SimpleNamespace(job_state=lambda job: SimpleNamespace(busy=busy))
        at = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        return AppModel.build_stopped.__wrapped__(m, {"status": status, "reviewed_at": at})  # type: ignore[arg-type]

    assert stopped(10, busy=False)
    assert not stopped(10, busy=True) and not stopped(1, busy=False) and not stopped(10, False, "published")
