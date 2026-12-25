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


def test_a_first_version_is_shown_as_plain_code():
    from gaia.services.pipelines.draft import diff
    from gaia.ui.screens import _all_new

    new = {"transformations/a.sql": "-- v1\nSELECT 1\n-- end\n", "databricks.yml": "# v1\nname: x\n"}
    assert _all_new(diff({}, new)) == [
        ("transformations/a.sql", "SELECT 1\n-- end"),
        ("databricks.yml", "name: x"),
    ]
    old = {**new, "databricks.yml": "# v1\nname: y\n"}
    assert _all_new(diff(old, {**new, "b.sql": "-- v1\nSELECT 2\n"})) == []
    assert _all_new("") == []
