"""SQL literals in query history are masked before they are stored, shown or sent to a model (D-120)."""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.adapters.base import QueryRecord
from gaia.domain.assets import AssetRef, ColumnSchema, Lineage, TableSchema
from gaia.readers.sql_mask import mask_sql_literals as m

T = "gaia_demo.crm.mbr_mstr"


@pytest.mark.parametrize(
    ("sql", "kept", "gone"),
    [
        ("SELECT * FROM t WHERE MBR_ID = 'M000123'", "'<masked>'", "M000123"),
        ("SELECT 1 FROM t WHERE email = 'a@b.com'", "'<masked>'", "a@b.com"),
        ("SELECT 1 FROM t WHERE x = '123-45-6789'", "'<masked>'", "123-45-6789"),
        ("SELECT 1 FROM t WHERE member_id IN ('1','2')", "IN ('<masked>', '<masked>')", "'1'"),
        ("SELECT 1 FROM t WHERE dob BETWEEN '1980-01-01' AND '1981-01-01'", "'<date>'", "1980"),
        ("SELECT 1 FROM t WHERE ssn_like = 123456789", "'<masked>'", "123456789"),
        ("SELECT 1 FROM t WHERE home_addr LIKE '%Main St%'", "'<masked>'", "Main St"),
        ("SELECT 1 FROM t WHERE mbr_zip = '02139'", "'<masked>'", "02139"),
        ("SELECT 1 FROM t WHERE contains(lst_nm, 'Smith')", "'<masked>'", "Smith"),
        ("SELECT 1 FROM t WHERE startswith(LNAME, 'Smi')", "'<masked>'", "Smi"),
        ("SELECT 1 FROM t WHERE MEMBER_NAME RLIKE 'Young'", "'<masked>'", "Young"),
        ("SELECT 1 FROM t WHERE array_contains(array(fst_nm), 'John')", "'<masked>'", "John"),
        ("INSERT INTO m VALUES ('M000123', 'John', '1980-02-03')", "'<date>'", "John"),
        ("INSERT INTO m SELECT 'M000123', 'John'", "'<masked>'", "M000123"),
        ("UPDATE m SET lst_nm = 'Smith' WHERE sts = 'A'", "sts = 'A'", "Smith"),
        ("WITH a AS (SELECT fst_nm AS f FROM t) SELECT * FROM a WHERE f = 'John'", "'<masked>'", "John"),
        ("SELECT 'John Smith' AS who FROM t", "'<masked>'", "John Smith"),
    ],
)
def test_masked(sql: str, kept: str, gone: str) -> None:
    out = m(sql)
    assert kept in out and gone not in out


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM t WHERE MBR_STS_CD = 'A'",
        "SELECT 1 FROM t WHERE order_dt >= '2024-01-01'",
        "SELECT SUM(a) FROM t WHERE amount > 1000",
        "SELECT CASE WHEN sts = 'A' THEN 'Active' END FROM t",
        "SELECT 1 FROM t WHERE ip_ind = 'Y'",
    ],
)
def test_kept_as_written(sql: str) -> None:
    assert m(sql) == sql


def test_unparsable_uses_regex_fallback() -> None:
    out = m("SELEC garbage 'John Smith' 1234567 FROM")
    assert "John Smith" not in out and "1234567" not in out and "'<masked>'" in out


@pytest.mark.parametrize(
    ("sql", "gone"),
    [
        ("SELECT 1 FROM t WHERE sts = 'A' -- asked by John Smith, SSN 123-45-6789", "John Smith"),
        ("SELECT /* ticket for jane@x.com */ 1 FROM t WHERE sts = 'A'", "jane@x.com"),
        ("SELECT 1 FROM t /* member M000123\n called twice */ WHERE sts = 'A'", "M000123"),
    ],
)
def test_comments_are_removed(sql: str, gone: str) -> None:
    # people paste names and ticket text into comments; nothing downstream needs them
    out = m(sql)
    assert gone not in out and "--" not in out and "/*" not in out and "sts = 'A'" in out


def test_a_hint_is_not_a_comment() -> None:
    sql = "SELECT /*+ BROADCAST(t) */ 1 FROM t WHERE sts = 'A'"
    assert m(sql) == sql
    assert m("SELECT '--not a comment' AS c FROM t WHERE sts = 'A'").endswith("WHERE sts = 'A'")


@pytest.mark.parametrize(
    "literal",
    [
        "r'Smith'",  # raw
        "N'Smith'",  # national
        "X'DEADBEEF01'",  # hex
        "U&'Smith'",  # unicode
        "$$Smith$$",  # dollar quoted
        '"Smith"',  # Spark reads double quotes as text
    ],
)
def test_every_way_to_write_text_is_masked(literal: str) -> None:
    out = m(f"SELECT 1 FROM t WHERE lst_nm = {literal}")
    assert out == "SELECT 1 FROM t WHERE lst_nm = '<masked>'"


def test_fallback_masks_comments_and_every_kind_of_string() -> None:
    out = m("SELEKT broken ( 'John Smith' -- call 555-123-4567\n /* jane@x.com */ $$Jane Doe$$ 123456789")
    for gone in ("John Smith", "555-123-4567", "jane@x.com", "Jane Doe", "123456789"):
        assert gone not in out
    # a quote inside a comment does not start a string that swallows the rest
    out = m("SELEKT broken -- it's fine\n WHERE nm = 'Jane Doe' AND sts = 'A'")
    assert "Jane Doe" not in out and "it's" not in out and "sts = 'A'" in out


def test_callback_marks_tagged_column() -> None:
    sql = "SELECT 1 FROM t WHERE SEGMENT_CD = 'F'"
    assert m(sql) == sql
    assert "'F'" not in m(sql, lambda c: c.lower() == "segment_cd")


def test_local_collector_masks() -> None:
    from gaia.adapters.local.context import LocalContextCollector

    c = LocalContextCollector.__new__(LocalContextCollector)
    c.platform = SimpleNamespace(  # type: ignore[attr-defined]
        query_history=[{"statement_text": f"SELECT * FROM {T} WHERE MBR_ID = 'M000777'", "executed_by": "a"}]
    )
    (rec,) = c.query_history(AssetRef.parse(T), 30)
    assert "M000777" not in rec.statement_text and "<masked>" in rec.statement_text


class _Collector:
    """Raw history (as an adapter without masking would return it) and a schema with a tagged column."""

    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def query_history(self, asset: AssetRef, days: int) -> list[QueryRecord]:
        return [QueryRecord(s, "analyst@x", "2026-01-01T00:00:00") for s in self.statements]

    def describe(self, asset: AssetRef) -> TableSchema:
        cols = [
            ColumnSchema(name="MBR_ID", data_type="string"),
            ColumnSchema(name="GENDER_CD", data_type="string", tags={"pii": "gender"}),
            ColumnSchema(name="MBR_STS_CD", data_type="string"),
            ColumnSchema(name="JN_DT", data_type="date"),
        ]
        return TableSchema(asset=asset, columns=cols)

    def lineage(self, asset: AssetRef, hops: int = 1) -> Lineage:
        return Lineage()


RAW = [
    f"SELECT COUNT(*) AS members FROM {T} WHERE MBR_ID = 'M000123' AND MBR_STS_CD = 'A'",
    f"SELECT COUNT(*) AS members FROM {T} WHERE GENDER_CD = 'F' AND MBR_STS_CD = 'A'",
] * 3


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    return dataclasses.replace(gg, collector=_Collector(RAW))


def test_service_history_uses_tags(g) -> None:
    from gaia.services.context import history

    texts = [r.statement_text for r in history(g, AssetRef.parse(T))]
    assert all("M000123" not in t and "'F'" not in t for t in texts)
    assert all("'A'" in t for t in texts)  # a code on a plain column is the logic


def test_query_usage_filters(g) -> None:
    from gaia.services.context import SchemaCache, query_usage

    u = query_usage(g, AssetRef.parse(T), SchemaCache(g))
    blob = json.dumps(u.model_dump())
    assert "M000123" not in blob and "'F'" not in blob


def test_repeated_logic_snippets(g) -> None:
    from gaia.services.rule_drafting import repeated_logic

    snippets = repeated_logic(g, [T], min_repeats=1)
    blob = json.dumps(snippets)
    assert snippets and "M000123" not in blob and "'F'" not in blob


def test_collect_query_history_observations(g) -> None:
    from gaia.services.context import SchemaCache
    from gaia.services.semantics.discover import collect_query_history

    _, obs = collect_query_history(g, [T], SchemaCache(g))
    blob = json.dumps([o.statement for o in obs])
    assert "M000123" not in blob and "'F'" not in blob
