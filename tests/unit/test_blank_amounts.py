"""A blank number empties a whole sum: Gaia asks whether it means 0 and never decides it (D-229)."""

from __future__ import annotations

import pytest

from gaia.domain.assets import ColumnProfile
from gaia.services.mapping import blanks
from gaia.services.mapping.candidates import SourceColumn

SALE = "gaia_demo.pos.txn_hdr"


def _col(name: str, null_pct: float, dtype: str = "double") -> SourceColumn:
    p = ColumnProfile.model_construct(column_name=name, null_pct=null_pct)
    return SourceColumn(SALE, "t", name, dtype, None, p)


COLS = [
    _col("AMT", 0.0),
    _col("TAX", 0.0),
    _col("RFND", 0.92),
    _col("TIP", 0.5),
    _col("DAY", 0.0, "date"),
    _col("LAG", 0.4, "int"),
]


@pytest.mark.parametrize(
    ("expr", "filled"),
    [
        ("t.AMT - t.RFND", "t.AMT - COALESCE(t.RFND, 0)"),
        ("t.AMT + t.TAX - t.RFND", "t.AMT + t.TAX - COALESCE(t.RFND, 0)"),
        (
            "CAST(t.AMT + t.TIP - t.RFND AS DECIMAL(18, 2))",
            "CAST(t.AMT + COALESCE(t.TIP, 0) - COALESCE(t.RFND, 0) AS DECIMAL(18, 2))",
        ),
    ],
)
def test_the_sql_that_counts_the_blanks_as_zero(expr: str, filled: str) -> None:
    got = blanks.fill(expr, COLS)
    assert got is not None and got[0] == filled
    asked = blanks.asks("net", *got)
    assert "RFND" in asked and "mean 0?" in asked and filled in asked


@pytest.mark.parametrize(
    "expr",
    [
        "t.AMT",  # nothing is added up
        "t.AMT + t.TAX",  # nothing is blank
        "t.TIP - t.RFND",  # nothing says what the row is about
        "t.AMT - COALESCE(t.RFND, 0)",  # already decided
        "t.AMT * t.RFND",  # a blank factor isn't 0
        "t.DAY + t.LAG",  # a date, not an amount
        "t.AMT - CASE WHEN t.TIP > 1 THEN t.RFND END",
        "t.AMT -",
    ],
)
def test_anything_else_stays_as_it_is(expr: str) -> None:
    assert blanks.fill(expr, COLS) is None
