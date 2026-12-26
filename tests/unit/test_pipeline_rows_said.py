"""What a page says about rows before someone releases a pipeline, and about pipelines that aren't the picked one."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.pipelines import Dataset, Expectation, PipelineSpec
from gaia.services.leftout import Seen, by_code
from gaia.services.pipelines.change import classify, condition, let_in
from gaia.ui import control


def spec(*checks: Expectation, on: str = "orders") -> PipelineSpec:
    view = "SELECT * FROM {{stg_orders}}"
    out = PipelineSpec(
        pipeline_id="pl:x",
        name="gaia_x",
        subject_area="X",
        catalog="c",
        schema="s",
        datasets=[
            Dataset(name="stg_orders", layer="staging", kind="temp_view", sql="SELECT 1"),
            Dataset(name="orders", layer="silver", kind="materialized_view", sql=view),
        ],
    )
    out.dataset(on).expectations = list(checks)
    return out


ASIDE = Expectation(name="status", expr="s = 'A'", action="quarantine", description="Status is A")


def test_a_check_that_no_longer_keeps_rows_out_is_named() -> None:
    warn = ASIDE.model_copy(update={"action": "warn"})
    assert 'orders: rows that fail "Status is A" are kept aside today, and will load' in (
        classify(spec(ASIDE), spec(warn)).reasons
    )
    gone = classify(spec(ASIDE), spec()).reasons
    assert any("is gone" in x and "will load" in x for x in gone)
    other = ASIDE.model_copy(update={"expr": "s IN ('A', 'X')"})
    assert any("tests something else" in x for x in classify(spec(ASIDE), spec(other)).reasons)
    assert any("will be kept aside" in x for x in classify(spec(), spec(ASIDE)).reasons)
    assert let_in(spec(ASIDE), spec(ASIDE), "orders") == []


def test_the_checks_of_a_table_kept_by_its_key_count_too() -> None:
    """They are on the step before the table."""
    assert any("1 check removed" in x for x in classify(spec(ASIDE, on="stg_orders"), spec()).reasons)


def test_a_table_that_goes_says_why_when_gaia_knows() -> None:
    new = spec()
    new.datasets = []
    ch = classify(spec(), new, why_gone={"orders": "Its mapping project orders was archived"})
    assert ch.breaking == [
        "orders is no longer built (its table stays, but stops loading). Its mapping project orders was archived"
    ]


def test_what_the_code_leaves_out_is_repeats_and_refused_blanks() -> None:
    import json

    whys = [
        "Rows not used, because another row has the same id",
        "erp: rows not used, because a newer row of the same system has the same id",
        "Rows without a value in name, which is required",
        "Rows without a value in id, which identifies a row of orders",
        "Extra copies of rows in t. One of each stays",
        "Rows of t left out by s = 'A'",
    ]
    left = [{"why": w, "sql": "SELECT 1", "rows": 0} for w in whys]
    art = {"project_id": "p", "validation_report_json": json.dumps({"left_out": left})}
    g: Any = None
    assert [p.why for p in by_code(g, art)] == whys[:3]
    assert [p.why for p in by_code(g, art, keys_too=True)] == whys[:4]


def test_problems_of_every_pipeline_show_under_their_names(monkeypatch: Any) -> None:
    said: list[str] = []
    for f in ("title", "meta", "text"):
        monkeypatch.setattr(control, f, said.append)
    monkeypatch.setattr(control.st, "markdown", lambda x, **_: said.append(x))
    monkeypatch.setattr(control.st, "container", lambda **_: SimpleNamespace())
    monkeypatch.setattr(control.ui, "_incident_action", lambda *a: False)
    one = {"incident_id": "i", "status": "open", "summary": "The run failed", "kind": "x", "opened_at": "1"}
    m: Any = None
    control._problems(m, [("Sales", {"incidents": []}), ("Operations", {"incidents": [one]})])
    assert "Operations" in said and "**The run failed**" in said and "**Nothing needs attention**" not in said
    said.clear()
    control._problems(m, [("Sales", {"incidents": []}), ("Operations", {"incidents": []})])
    assert "**Nothing needs attention**" in said and any(
        "All 2 pipelines have no open problem" in x for x in said
    )


@pytest.mark.parametrize(("rows", "words"), [([{}], "13 rows of orders"), (None, "Rows of orders")])
def test_rows_that_would_load_again_are_counted(rows: Any, words: str) -> None:
    said = control._back_words([{"of": "c.s.orders", "seen": Seen("why", 13, rows)}])
    assert said.startswith(words) and "would be loaded into the table" in said


def test_an_open_question_about_copies_links_to_it(monkeypatch: Any) -> None:
    said: list[str] = []
    opened: list[Any] = []

    class Box:
        def __enter__(self) -> None: ...
        def __exit__(self, *_: Any) -> None: ...

    monkeypatch.setattr(control.st, "container", lambda **_: Box())
    monkeypatch.setattr(control.st, "markdown", lambda x, **_: said.append(x))
    monkeypatch.setattr(control.st, "button", lambda *a, **k: True)
    monkeypatch.setattr(control.ui, "_open_item", lambda *a: opened.append(a))
    row = {"filter_id": "p:t:copies", "asset_id": "c.s.txn_hdr", "rows_removed": 40, "fills": "store_sales"}
    m: Any = SimpleNamespace(open_copies=lambda pid: [row])
    assert control._copies_asked(m, "pl:x", "page") == 1
    assert "40 rows are exact copies of another row, so store_sales counts them twice" in said[0]
    assert opened == [("map_filter", "p:t:copies", ("Pipelines", "Back to Pipelines"))]


def test_the_same_check_under_another_name_is_not_gone() -> None:
    """Found live: a check that Gaia drafted again got another name and spelling, and the page said that its rows
    would load."""
    was = Expectation(
        name="id_present", expr="`Id` IS NOT NULL", action="quarantine", description="Id is there"
    )
    now = Expectation(name="not_null_id", expr="NOT COALESCE((`id` IS NULL), FALSE)", action="quarantine")
    assert let_in(spec(was), spec(now), "orders") == []
    said = classify(spec(was), spec(now)).reasons
    assert said == ["the same tables and columns, loaded with changed code"]
    # it only counts them now: that is a change, and it isn't "gone"
    warn = now.model_copy(update={"action": "warn", "description": "Id is there"})
    said = classify(spec(was), spec(warn)).reasons
    assert "orders: 1 check changed" in said and not any("is gone" in x for x in said)
    assert 'orders: rows that fail "Id is there" are kept aside today, and will load' in said


def test_a_condition_is_the_same_only_when_it_tests_the_same() -> None:
    assert condition("(a > 1)") == condition("`A` > 1")
    assert condition("(a OR b) AND c") != condition("a OR b AND c")
    assert condition("COALESCE(a IS NULL, TRUE)") == condition("a IS NULL")
    assert condition("COALESCE(a > 1, FALSE)") != condition("a > 1")
    assert condition("s = 'A'") != condition("s = 'a'")
