"""How a KPI version reads, who used it, and the page itself (D-207)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from gaia.readers.kpi_sql import KPIObservation
from gaia.services.semantics import brief
from gaia.services.semantics.discover import Variant, model_context, used_by
from gaia.services.semantics.words import version_words

NAMES = {"amt": "Amount", "rfnd": "Refund", "sts": "Status", "unit no": "Unit", "dt": "Order Date"}


@pytest.mark.parametrize(
    ("expression", "filters", "date", "said"),
    [
        ("SUM(AMT)", [], "DT", "Total Amount, by Order Date"),
        ("SUM(AMT - COALESCE(RFND, 0))", [], None, "Amount less Refund"),
        ("COUNT(DISTINCT `Unit No`)", ["STS = 'A'"], None, "Number of different Unit, where Status is A"),
        ("COUNT(*)", ["STS IN ('A', 'B')", "NOT RFND IS NULL"], None,
         "Number of rows, where Status is A or B and Refund is not empty"),
        ("SUM(AMT) / NULLIF(COUNT(*), 0)", [], None, "Total Amount divided by number of rows"),
        ("SUM(AMT) FILTER(WHERE STS <> 'X')", [], None, "Total Amount where Status is not X"),
        ("SUM(CASE WHEN STS = 'A' THEN AMT END)", [], None, "SUM(CASE WHEN Status = 'A' THEN Amount END)"),
        ("COUNT(*)", ["STS = 'A' AND RFND > 1 OR AMT > 2"], None,
         "Number of rows, where Status = 'A' AND Refund > 1 OR Amount > 2"),
        ("not sql ((", [], None, "not sql (("),
    ],
)  # fmt: skip
def test_a_version_in_words(expression, filters, date, said) -> None:
    v = {"expression": expression, "filters": filters, "time_column": date}
    assert version_words(v, NAMES) == said


def test_a_result_is_said_without_a_made_up_unit() -> None:
    assert [brief.say(x) for x in (1234, Decimal("1234.50"), 0.01234, None, float("nan"), "x")] == [
        "1,234", "1,234.50", "0.0123", "No result", "Not a number", "x",
    ]  # fmt: skip
    assert brief._difference(110, 100, False) == "+10 (+10.0%)"
    assert brief._difference(Decimal("90.5"), 100.0, False) == "-9.50 (-9.5%)"
    assert brief._difference(5, 0, False) == "+5"
    assert brief._difference(-50, -100, False) == "+50 (+50.0%)"
    assert brief._difference(0.1 + 0.2, 0.3, False) == "Same"


def obs(source: str, who: str | None, statement: str = "") -> KPIObservation:
    return KPIObservation(
        "k", "SUM(AMT)", "SUM", "c.s.t", ["AMT"], source=source, executed_by=who, statement=statement
    )


def test_people_apps_and_dashboards_are_told_apart_and_names_stay_out_of_the_prompt(store) -> None:
    from types import SimpleNamespace

    from gaia.services.semantics.discover import Cluster

    named, counts = used_by(
        [
            obs("query_history", "ana@x"),
            obs("query_history", "ana@x"),
            obs("query_history", "0f8fad5b-d9cb-469f-a165-70867728950e"),
            obs("dashboard", "dashboard:Weekly/Sales"),
            obs("powerbi", "powerbi:Finance/Sales/Net"),
            obs("metric_view", None, "metric view c.s.mv"),
            obs("query_history", None),
        ]
    )
    assert counts == {"person": 1, "app": 1, "dashboard": 1, "report": 1, "metric_view": 1}
    said = brief.who_uses({"used_by": named, "used_by_counts": counts})
    assert said == (
        "1 person (ana@x), 1 app or job, 1 dashboard (Weekly/Sales), 1 report (Finance/Sales/Net), "
        "1 metric view (c.s.mv)"
    )
    v = Variant(
        "v1", "c.s.t", "SUM(AMT)", [], None, 2, {}, {}, 1, {}, [], used_by=named, used_by_counts=counts
    )
    assert "ana@x" not in str(model_context(SimpleNamespace(store=store), Cluster("c.s.t", "K", [v])))


def test_version_ids_read_as_the_page_numbers_them() -> None:
    assert brief._without_ids("V1 is used most, variant v2 less") == "Version 1 is used most, version 2 less"
    assert brief._without_ids(None) is None


def test_a_long_formula_is_shown_whole_and_once() -> None:
    long = "SUM(CASE WHEN STS = 'A' THEN AMT ELSE AMT * 2 END) / COUNT(DISTINCT `a very long column name indeed`)"
    vs = [
        {"variant_id": "v1", "expression": long, "usage_count": 2, "used_by_counts": {}},
        {"variant_id": "v2", "expression": "SUM(AMT)", "usage_count": 1, "used_by_counts": {}},
    ]
    c = {"candidate_id": "x", "kpi_name": "K", "source_asset": "c.s.t", "recommended_variant": "v1"}
    page = brief.to_html(brief.build(c, vs, {}, None))
    assert page.count("a very long column name indeed") == 1 and "<code>SUM(AMT)</code>" in page


def test_the_page_escapes_what_the_customer_wrote() -> None:
    c = {"candidate_id": "x", "kpi_name": "<b>K</b>", "source_asset": "c.s.t", "recommended_variant": "v1"}
    vs = [{"variant_id": "v1", "expression": "SUM(`<script>`)", "usage_count": 1, "used_by_counts": {}}]
    page = brief.to_html(brief.build(c, vs, {}, None))
    assert "<script>" not in page and "&lt;b&gt;K" in page
