"""Rows without an ID aren't in the matches, and the page has to say so (D-243)."""

from streamlit.testing.v1 import AppTest


def _page() -> None:
    from gaia.domain.matching import MatchPlan, MatchSource
    from gaia.ui import matches

    a, b = "shop.erp.cust", "shop.web.buyers"
    plan = MatchPlan(
        sources=[MatchSource(asset=a, key=["cust_no"]), MatchSource(asset=b, key=["buyer_no", "old_no"])],
        fields=[],
        rules=[],
    )
    counted = [
        {"asset": a, "rows": 1500, "blank": 0, "records": 1500},
        {"asset": b, "rows": 800, "blank": 500, "records": 300},
    ]
    matches._result(
        {"checks": {"groups": {"records_across": 600}, "sources": counted}, "plan": plan, "open": 0}
    )


def test_the_rows_the_matches_leave_out_are_said():
    at = AppTest.from_function(_page).run()
    assert not at.exception, at.exception
    said = " ".join(m.value for m in at.markdown)
    assert "<b>500 rows</b> of 800 in web.buyers have no buyer_no, old_no" in said
    assert said.count("are left out. To use") == 1  # the table with every ID says nothing
