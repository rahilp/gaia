"""What a person read wrong, or not at all, when one table was built in the live app."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.mapping import TargetColumn
from gaia.services.mapping.candidates import Candidate, SourceColumn
from gaia.services.mapping.conditions import STAYS, _keeps_rows
from gaia.services.mapping.filters import asks_for_none, bare
from gaia.services.mapping.propose import MappingDecision, doubt, meant_alike
from gaia.ui import build, screens, workbench


@pytest.mark.parametrize(
    ("words", "stays"),
    [
        ("Keep receipts whose store is not in the store list", True),
        ("Also show customers with no match", True),
        ("Include orders even if the customer is unknown", True),
        ("Keep only receipts whose store is in the store list", False),
        ("Keep receipts that are not refunded", False),
        ("Leave out receipts whose store is not in the store list", False),
        ("Keep receipts paid in cash", False),
    ],
)
def test_a_wish_to_keep_rows_is_no_missing_filter(words: str, stays: bool) -> None:
    assert bool(STAYS.search(words)) is stays


def test_a_list_that_is_no_source_table_says_which_rows_count() -> None:
    p: Any = SimpleNamespace(sources=["c.pos.receipts", "c.pos.store_master"])
    assert _keeps_rows(p, "Keep receipts whose store is not in the store list")
    assert _keeps_rows(p, "Also show receipts with no match")
    for words in ("Count customers who are not on the blocked list", "Include stores not on the VIP list"):
        assert STAYS.search(words) and not _keeps_rows(p, words)


@pytest.mark.parametrize(
    ("sql", "none"),
    [
        ("r.AMT IS NULL OR r.AMT = 0", True),
        ("r.ID IS NULL", True),
        ("COALESCE(r.AMT, 0) <= 0", True),
        ("r.AMT = 0", False),
        ("r.AMT IS NOT NULL", False),
        ("r.STATUS IS NULL OR r.STATUS <> 'CLOSED'", False),
        ("r.AMT IS NULL AND r.KIND = 'A'", False),
        ("COALESCE(r.KIND, 'REAL') = 'REAL'", False),
    ],
)
def test_a_condition_that_asks_for_nothing_there(sql: str, none: bool) -> None:
    assert asks_for_none(sql) is none


def test_only_a_bracket_around_the_whole_rest_is_taken_off() -> None:
    assert bare("r.ID IS NULL OR (r.A = 1 OR r.B = ')')", "r.ID") == "r.A = 1 OR r.B = ')'"
    for sql in (
        "r.ID IS NOT NULL AND (r.A = 1 OR r.B = 1) AND (r.C = 1 OR r.D = 1)",
        "r.ID IS NULL OR (r.A = 1) OR (r.B = 1)",
    ):
        assert bare(sql, "r.ID") == sql


def _source(column: str, kind: str, said: str, status: str = "approved") -> SourceColumn:
    meaning = {"business_name": column, "description": said, "semantic_type": kind, "status": status}
    return SourceColumn("c.pos.lines", "lines", column, "int", meaning, None)


def test_a_quantity_nothing_was_found_for_takes_the_column_whose_meaning_says_it() -> None:
    none = MappingDecision(
        target_column="total_units", transform_type="unmapped", rationale="", confidence=0.0
    )
    t = TargetColumn(name="total_units", type="bigint")
    qty = _source("QTY", "quantity", "Number of units of the product on this line")
    other = _source("LN_NO", "identifier", "Number of the line")
    got = meant_alike(t, none, [other, qty])
    assert got.transform_expr == "lines.QTY" and "Number of units" in str(got.question_for_owner)
    assert got.confidence < 0.9
    assert meant_alike(t, none, [other]).transform_type == "unmapped"
    assert meant_alike(t, none, [qty, _source("FREE", "quantity", "Free units")]).transform_type == "unmapped"
    unread = _source("QTY", "quantity", "Number of units", "proposed")
    assert meant_alike(t, none, [unread]).transform_type == "unmapped"


def test_retiring_a_filter_says_its_rows_come_back_at_the_next_build() -> None:
    said = screens._retire_effect("map_filter", {"rows_removed": 1518})
    assert said.startswith("The 1,518 rows it leaves out come back the next time the table is built.")
    assert "The row it leaves out comes back" in screens._retire_effect("map_filter", {"rows_removed": 1})
    assert "next build" in screens._retire_effect("mapping", {})
    assert screens._retire_effect("dq_rule", {}) == screens.RETIRE_EFFECT["dq_rule"]


def test_a_long_table_name_breaks_after_a_dot_or_an_underscore() -> None:
    got = build.breaks('<span class="a_b">demo.curated.test_cash_receipts</span>')
    assert '<span class="a_b">demo.<wbr>curated.<wbr>test_<wbr>cash_<wbr>receipts</span>' in got


def test_an_approved_table_says_which_run_it_waits_for(monkeypatch: Any) -> None:
    now = SimpleNamespace(busy=True, waits=True, at=None, began=None)
    monkeypatch.setattr(build.job_status, "state", lambda *_a: now)
    monkeypatch.setattr(
        build.job_status, "how_long", lambda *_a: "Once it starts, it usually takes about 9 minutes."
    )
    monkeypatch.setattr(build.ui, "_near", lambda _x: "today, 10:00")
    said = build._waits_for_build(SimpleNamespace(), {"reviewed_at": "x"})  # type: ignore[arg-type]
    assert "Publish approved items" in said and "waits for its turn" in said and "about 9 minutes" in said
    now.busy = now.waits = False
    assert "starts automatically in a moment" in build._waits_for_build(SimpleNamespace(), {})  # type: ignore[arg-type]


def test_two_drawings_of_the_page_never_approve_the_same_mapping(monkeypatch: Any) -> None:
    """The second press draws the page again while the first approval is being saved. Both approved the first mapping,
    and the page said that someone else had changed it."""
    state: dict[str, Any] = {}
    status = {"a": "proposed", "b": "proposed"}
    wrong: list[str] = []
    saving, pressed = threading.Event(), threading.Event()

    class Cut(Exception):
        pass

    def approve(_t: str, iid: str) -> bool:
        if status[iid] != "proposed":
            wrong.append(iid)
        if iid == "a":
            saving.set()
            pressed.wait(5)
        status[iid] = "approved"
        return True

    def guard(fn: Any, *a: Any) -> Any:
        out = fn(*a)
        if threading.current_thread().name == "first":
            raise Cut  # Streamlit stops this drawing as soon as it says something
        return out

    def rerun() -> None:
        raise Cut

    told: list[Any] = []
    monkeypatch.setattr(workbench.st, "session_state", state)
    monkeypatch.setattr(workbench.st, "rerun", rerun)
    monkeypatch.setattr(workbench.ui, "_guard", guard)
    monkeypatch.setattr(workbench.ui, "_remember", lambda *a: told.append(a))
    monkeypatch.setattr(workbench.ui, "_recheck_due", lambda *_: None)
    monkeypatch.setattr(workbench.ui, "_run", dict)
    m: Any = SimpleNamespace(
        approve=approve,
        mapping_workbench=lambda _p: {
            "mappings": [{"mapping_id": k, "status": v} for k, v in status.items()],
            "joins": [],
        },
    )

    def draw() -> None:
        with pytest.raises(Cut):
            workbench._settle_pressed(m, "p", "k")

    workbench._settle_pressed(m, "p", "k")  # the page is drawn before anything can be pressed on it
    workbench._press("k", "mapping", "a", 1, "a approved.")
    first = threading.Thread(target=draw, name="first")
    first.start()
    assert saving.wait(5)
    workbench._press("k", "mapping", "b", 1, "b approved.")
    second = threading.Thread(target=draw, name="second")
    second.start()
    pressed.set()
    first.join(5)
    second.join(5)
    assert not wrong and status == {"a": "approved", "b": "approved"}
    assert [d[1] for d in told[0][2]] == ["a", "b"]


def _date(column: str, called: str) -> Candidate:
    meaning = {"business_name": called}
    return Candidate(SourceColumn("c.s.txn", "txn", column, "date", meaning, None), 0.5, {})


@pytest.mark.parametrize(
    ("target", "others", "asks"),
    [
        ("sale_date", [("C_O_D", "Order closed date")], True),
        ("sale_date", [("LOAD_DT", "Load date")], False),  # nobody means the day it was loaded
        ("sale_date", [], False),
        ("invoice_date", [("C_O_D", "Order closed date")], False),  # its name says which one
    ],
)
def test_one_of_several_dates_is_a_question(target: str, others: list[tuple[str, str]], asks: bool) -> None:
    cands = [_date("INV_DT", "Invoice date"), *(_date(*x) for x in others)]
    d = MappingDecision(
        target_column=target,
        transform_type="direct",
        source_refs=["c.s.txn.INV_DT"],
        transform_expr="txn.INV_DT",
        confidence=0.95,
        rationale="It is the day of the sale.",
    )
    said = doubt(TargetColumn(name=target, type="date"), d, {"compiled": True}, cands)
    assert bool(said) is asks
    if said:
        assert "INV_DT (Invoice date), C_O_D (Order closed date)" in said and "sale_date?" in said


def test_the_table_is_called_what_the_project_is_called(monkeypatch: pytest.MonkeyPatch) -> None:
    ss: dict[str, Any] = {
        "np_name": "Test cash receipts",
        "np_target": "transactions",
        "np_named": {"np_target": "transactions"},
    }
    monkeypatch.setattr(build.st, "session_state", ss)
    build._table_from_name()
    assert ss["np_target"] == "test_cash_receipts"  # Gaia's own word made way
    ss["np_name"] = "2026 receipts"
    build._table_from_name()
    assert ss["np_target"] == "t_2026_receipts"
    ss.update(np_target="receipts", np_name="Cash")
    build._table_from_name()
    assert ss["np_target"] == "receipts"  # the person's own name stays


def test_an_amount_without_a_total_says_why() -> None:
    assert build._not_added({"reconciliation": {"ok": True}}) == ""
    said = build._not_added({"reconciliation": {"not_added": ["total_amount"]}})
    assert said.startswith("total_amount has no total here.") and "row by row" in said


def test_the_join_card_says_that_the_repeats_are_copies() -> None:
    d = {
        "measured": True,
        "fan_out": False,
        "fixed": True,
        "left": 761,
        "before": 801,
        "after": 761,
        "unmatched": 0,
        "summary": "Keep one store row per key",
    }
    r = {"left_asset": "c.s.txn", "right_asset": "c.s.store", "join_type": "left"}
    assert "exact copies" in workbench._join_cards(r, {**d, "copies": True})
    assert "exact copies" not in workbench._join_cards(r, {**d, "copies": False})
