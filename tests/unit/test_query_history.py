from __future__ import annotations

from gaia.adapters.base import QueryRecord
from gaia.readers.query_history import analyze_statements, normalize_predicate

SCHEMAS = {
    "cat.pos.txn_hdr": {
        "TXN_ID": "string",
        "C_O_D": "date",
        "AMT": "double",
        "LOC_NO": "int",
        "STS": "string",
    },
    "cat.erp.loc": {"LOC_NO": "int", "REGION": "string"},
}


def lookup(aid: str):
    return SCHEMAS.get(aid)


def test_aliases_filters_aggs_joins() -> None:
    qs = [
        QueryRecord(
            "SELECT C_O_D AS order_date, AMT AS amount FROM cat.pos.txn_hdr WHERE STS = 'A' AND C_O_D >= '2024-01-01'"
        ),
        QueryRecord("SELECT h.C_O_D AS order_date FROM cat.pos.txn_hdr h"),
        QueryRecord(
            "SELECT l.REGION, SUM(h.AMT) AS revenue FROM cat.pos.txn_hdr h JOIN cat.erp.loc l "
            "ON h.LOC_NO = l.LOC_NO GROUP BY l.REGION"
        ),
        QueryRecord("SELECT date_trunc('month', C_O_D) AS order_month FROM cat.pos.txn_hdr"),
        QueryRecord("THIS IS NOT SQL ((("),
    ]
    u = analyze_statements(qs, lookup)
    hdr = u["cat.pos.txn_hdr"]
    assert hdr.query_count == 4
    cod = hdr.for_column("C_O_D")
    assert cod.aliases == {"order_date": 2}
    assert cod.expression_aliases == {"order_month": 1}
    assert "c_o_d >= <date>" in cod.filters
    assert hdr.for_column("STS").filters == {"sts = 'A'": 1}
    assert hdr.for_column("AMT").aggregations == {"SUM": 1}
    assert [(j.column, j.other_asset, j.other_column) for j in hdr.joins] == [
        ("LOC_NO", "cat.erp.loc", "LOC_NO")
    ]
    loc = u["cat.erp.loc"]
    assert loc.for_column("REGION").group_by_count == 1


def test_default_catalog_and_unknown_tables() -> None:
    u = analyze_statements([QueryRecord("SELECT AMT AS a FROM pos.txn_hdr")], lookup, default_catalog="cat")
    assert u["cat.pos.txn_hdr"].for_column("AMT").aliases == {"a": 1}
    u = analyze_statements([QueryRecord("SELECT x AS y FROM other.tbl")], lookup, default_catalog="cat")
    assert u["cat.other.tbl"].query_count == 1


def test_normalize_predicate() -> None:
    assert normalize_predicate("d >= '2024-02-01' AND n > 10") == "d >= <date> AND n > <n>"
