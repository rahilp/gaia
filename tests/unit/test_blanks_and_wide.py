"""Blanks written as text, and tables with very many columns (D-214)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema, ValueCount
from gaia.domain.blanks import is_blank, shown, surely_blank
from gaia.domain.unfamiliar import unchecked_reason
from gaia.services import profiling
from gaia.services.meanings import blank_note
from gaia.services.quality.baseline import baseline_rules
from gaia.services.quality.drafting import _parts

ASSET = AssetRef.parse("c.s.t")


def test_which_texts_stand_for_no_value() -> None:
    assert all(surely_blank(v) for v in ("\\N", "", "  ", "null", "NULL", "#N/A", "NaN"))
    assert all(is_blank(v) and not surely_blank(v) for v in ("NA", "-", "None", "?"))
    assert not any(is_blank(v) for v in ("N", "0", "unknown", "NAM", None))
    assert shown(["NA"]) == "NA" and shown(["", "NA"]) == "an empty text and NA"


def _col(name: str, values: dict[str, int], blanks: dict[str, int] | None = None, **kw: Any) -> ColumnProfile:
    every = {**values, **(blanks or {})}
    return ColumnProfile(
        column_name=name, data_type="string", row_count=sum(every.values()), distinct_count=len(every),
        top_values=[ValueCount(value=v, count=n) for v, n in every.items()], min_value=min(every),
        max_value=max(every), max_length=max(map(len, every)), min_length=min(map(len, every)),
        blank_text_count=sum((blanks or {}).values()), blank_texts=list(blanks or {}), **kw,
    )  # fmt: skip


def test_only_what_could_be_real_is_asked_about() -> None:
    note, ask = blank_note(_col("lg", {"AL": 5}, {"NA": 3}))
    assert note.startswith("3 of 8 rows hold NA") and ask and "real one" in ask
    note, ask = blank_note(_col("lg", {"AL": 5}, {"\\N": 3}))
    assert "\\N" in note and ask is None


def test_a_column_is_judged_by_its_real_values() -> None:
    assert unchecked_reason(_col("zzkx", {"12.5": 3, "7.25": 2}, {"NA": 1})) is None  # a measure
    assert unchecked_reason(_col("zzkx", {"Ann Bell": 3}, {"NA": 1}))  # a name stays hidden
    assert unchecked_reason(_col("zzkx", {}, {"NA": 4})) is None  # nothing to hide


def _rules(p: ColumnProfile, kind: str = "code", dtype: str = "string") -> dict[str, Any]:
    schema = TableSchema(asset=ASSET, columns=[ColumnSchema(name=p.column_name, data_type=dtype)])
    prof = TableProfile(
        asset=ASSET, row_count=p.row_count, columns=[p], profiled_at=datetime(2026, 6, 1, tzinfo=UTC)
    )
    drafts = baseline_rules(schema, prof, {p.column_name: {"semantic_type": kind, "business_name": "X"}})
    return {d.rule.type: d for d in drafts}


def test_a_blank_is_not_an_allowed_value() -> None:
    d = _rules(_col("status", {"A": 5, "B": 2}, {"\\N": 1}))["accepted_values"]
    assert d.rule.params["values"] == ["A", "B"] and any("left out: \\N" in e for e in d.evidence)
    d = _rules(_col("status", {"A": 5, "B": 2}, {"NA": 1}))["accepted_values"]
    assert "NA" in d.rule.params["values"] and any(e.startswith("check: NA") for e in d.evidence)
    assert "accepted_values" not in _rules(_col("status", {}, {"": 3}))
    assert "not_null" not in _rules(_col("order_id", {"1": 1, "2": 1}, {"NULL": 2}), "identifier")
    assert "not_null" in _rules(_col("order_id", {"1": 1, "2": 1}), "identifier")


def _loaded(newest: str, drafted: bool = True) -> Any:
    p = ColumnProfile(
        column_name="load_ts", data_type="timestamp", row_count=9, distinct_count=9, max_value=newest
    )
    got = _rules(p, "timestamp", "timestamp")
    return got["freshness"].rule if drafted else got


def test_past_data_is_not_late() -> None:
    old, new = _loaded("2026-04-20 23:00:00"), _loaded("2026-05-31 03:00:00")
    assert (old.severity, new.severity) == ("warn", "error") and "2026-04-20" in old.rationale
    # years old: a rule about fresh data could only ever fail (D-258)
    assert "freshness" not in _loaded("2013-12-31 23:00:00", drafted=False)


def test_a_wide_table_is_asked_about_in_parts() -> None:
    schema = TableSchema(
        asset=ASSET, columns=[ColumnSchema(name=f"c{i}", data_type="int") for i in range(130)]
    )
    parts = _parts(schema, 60)
    assert [len(p or []) for p in parts] == [60, 60, 10] and _parts(schema, 200) == [None]


class _Engine:
    def __init__(self) -> None:
        self.widths: list[int] = []

    def table_name(self, a: AssetRef) -> str:
        return "t"

    def sql(self, q: str) -> list[dict[str, Any]]:
        if q.startswith("SELECT COUNT(*) AS n FROM"):
            return [{"n": 10}]
        if "__rows" in q:
            assert "COUNT(DISTINCT" not in q
            self.widths.append(q.count(" IS NULL THEN 1 ELSE 0 END) AS n"))
            return [{"__rows": 10}]
        return []


def test_no_statement_holds_a_whole_wide_table() -> None:
    eng = _Engine()
    schema = TableSchema(
        asset=ASSET, columns=[ColumnSchema(name=f"c{i}", data_type="double") for i in range(1147)]
    )
    prof = profiling.profile_table(eng, schema)  # type: ignore[arg-type]
    assert len(prof.columns) == 1147 and max(eng.widths) <= profiling.BATCH and sum(eng.widths) == 1147


@pytest.fixture()
def spark(tmp_path: Any) -> Any:
    from gaia.adapters.local.engine import LocalSparkEngine

    (tmp_path / "s").mkdir()
    return LocalSparkEngine(tmp_path, "c")


def test_counts_are_exact(spark: Any) -> None:
    spark.spark.sql("CREATE DATABASE IF NOT EXISTS s")
    spark.spark.sql(
        "CREATE OR REPLACE TEMP VIEW gaia_blank_t AS SELECT * FROM VALUES "
        "('a', 0.0D, 1, map('k', 1)), ('NA', -0.0D, 2, map('k', 1)), (' ', 1.5D, NULL, NULL), (NULL, NULL, 2, NULL) "
        "AS t(txt, dbl, num, m)"
    )
    kinds = {"txt": "string", "dbl": "double", "num": "int", "m": "map<string,int>"}
    schema = TableSchema(asset=ASSET, columns=[ColumnSchema(name=n, data_type=t) for n, t in kinds.items()])
    spark.table_name = lambda a: "gaia_blank_t"
    p = {c.column_name: c for c in profiling.profile_table(spark, schema).columns}
    assert {n: c.distinct_count for n, c in p.items()} == {"txt": 3, "dbl": 2, "num": 2, "m": 1}
    assert (p["txt"].blank_text_count, p["txt"].blank_texts) == (2, ["", "NA"])
