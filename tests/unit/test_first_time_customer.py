"""What a first-time customer sees on a question about one column (D-266)."""

from gaia.ui import questions as qs


def _row(**kw: object) -> dict[str, object]:
    return {"column_name": "CD2", "business_name": "Customer Code", **kw}


def test_a_guess_that_answers_nothing_says_so_once() -> None:
    r = _row(description="Coded value for customer code.")
    assert qs._lacks(r, "R, W, X") == "only repeats the name and doesn’t say what R, W and X mean"


def test_one_code_left_out_is_named_in_the_singular() -> None:
    r = _row(description="Sales channel: R = retail, W = web orders.")
    assert qs._lacks(r, "R, W, X") == "doesn’t say what X means"


def test_a_guess_that_answers_has_nothing_to_add() -> None:
    r = _row(description="Sales channel: R = retail, W = web, X = export orders.")
    assert qs._lacks(r, "R, W, X") == ""
