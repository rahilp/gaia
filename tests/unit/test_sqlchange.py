"""What a new version of a table's SQL does differently, in words."""

from __future__ import annotations

from gaia.services.mapping.sqlchange import OTHERWISE, columns, in_words

ONE = """WITH src AS (
  SELECT h.NO AS `id`,  -- the number
    h.NAME AS `name`,
    ROW_NUMBER() OVER (PARTITION BY h.NO ORDER BY h.NAME) AS _gaia_rn
  FROM `c`.`s`.`hdr` AS h
  WHERE h.STATUS <> 'I'
)
SELECT `id`, `name` FROM src WHERE _gaia_rn = 1"""


def test_a_changed_formula_is_said() -> None:
    new = ONE.replace("h.NAME AS", "UPPER(h.NAME) AS").replace("ORDER BY h.NAME", "ORDER BY UPPER(h.NAME)")
    assert in_words(ONE, new) == [
        "name is filled in another way: it was a copy of h.NAME, and is now UPPER(h.NAME)"
    ]


def test_a_comment_or_the_layout_is_no_change() -> None:
    assert in_words(ONE, ONE.replace("-- the number", "-- the customer's number")) == []
    assert in_words(ONE, ONE.replace("\n  WHERE", " WHERE")) == []


def test_rows_and_tables() -> None:
    new = ONE.replace("AS h\n", "AS h\n  LEFT JOIN `c`.`s`.`addr` AS a ON a.NO = h.NO\n").replace(
        "<> 'I'", "<> 'I' AND h.DEL IS NULL"
    )
    assert in_words(ONE, new) == [
        "it now only keeps rows where h.DEL IS NULL",
        "it now also reads s.addr",
    ]
    assert in_words(new, new.replace("a.NO = h.NO", "a.NO = h.NAME")) == ["s.addr is joined in another way"]


def test_a_value_is_never_in_the_words() -> None:
    said = in_words(ONE, ONE.replace("'I'", "'SECRET'"))
    assert said == ["a value in what decides which rows are kept changed"]
    new = ONE.replace("h.NAME AS", "COALESCE(h.NAME, 'Jane Smith') AS")
    assert "Jane" not in " ".join(in_words(ONE, new)) and in_words(ONE, new)


def test_a_hidden_value_leaves_a_sentence_that_reads() -> None:
    def kept(cond: str) -> list[str]:
        return in_words(ONE, ONE.replace("<> 'I'", f"<> 'I' AND {cond}"))

    assert kept("h.AREA IN ('N', 'S')") == [
        "it now only keeps rows where h.AREA is one of 2 values the code shows"
    ]
    assert kept("h.AREA NOT IN ('N', 'S')") == [
        "it now only keeps rows where h.AREA is none of 2 values the code shows"
    ]
    assert kept("h.AREA = 'N'") == ["it now only keeps rows where h.AREA is (a value the code shows)"]


def test_columns_pipeline_places_and_sql_it_cant_read() -> None:
    assert columns(ONE, ONE.replace("    h.NAME AS `name`,\n", "")) == ["column name is gone"]
    assert in_words("SELECT * FROM {{stg}}", "SELECT * FROM {{stream:stg}}") in ([], [OTHERWISE])
    assert in_words("SELECT ((", "SELECT 1") == [OTHERWISE]
    two = "SELECT a.X AS `x` FROM a UNION ALL SELECT b.X AS `x` FROM b"
    assert in_words(two, two.replace("b.X", "TRIM(b.X)")) == [
        "x is filled in another way: it was a copy of b.X, and is now TRIM(b.X)"
    ]
