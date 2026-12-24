"""D-221: of two combined keys that are about as tight, the one the rest of the schema uses goes first."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from gaia.domain.assets import AssetRef, ColumnProfile, ColumnSchema, TableProfile, TableSchema
from gaia.services import items, key_evidence


def _first(
    store: Any, table: str, distinct: dict[str, int], rows: int, others: dict[str, list[str]]
) -> list[str]:
    asset = AssetRef.parse(f"c.s.{table}")
    for other, cols in others.items():
        store.insert("gaia_profiles", [{"asset_id": f"c.s.{other}", "column_name": c, "profile_json": "{}",
                                        "profiled_at": items.now()} for c in cols])  # fmt: skip
    engine = SimpleNamespace(
        sql=lambda _q: [{f"d{i}": rows for i in range(50)}], table_name=lambda a: a.asset_id
    )
    g: Any = SimpleNamespace(store=store, engine=engine)
    schema = TableSchema(asset=asset, columns=[ColumnSchema(name=c, data_type="string", ordinal=i)
                                               for i, c in enumerate(distinct)])  # fmt: skip
    prof = TableProfile(asset=asset, row_count=rows, columns=[
        ColumnProfile(column_name=c, data_type="string", row_count=rows, distinct_count=n, max_length=4)
        for c, n in distinct.items()])  # fmt: skip
    return key_evidence.combined_keys(g, schema, prof, {}, 0.98)[0]


def test_of_two_ids_for_the_same_team_the_one_other_tables_use_is_the_key(store) -> None:
    distinct = {"yearID": 151, "teamID": 149, "teamIDBR": 101}
    assert _first(store, "teams", distinct, 2985, {"batting": ["YEARID", "TEAMID"]}) == ["yearID", "teamID"]


def test_two_ids_that_other_tables_use_dont_beat_a_much_tighter_key(store) -> None:
    distinct = {"order_id": 1000, "line_no": 9, "product_id": 1200}
    others = {"orders": ["order_id"], "products": ["product_id"]}
    assert _first(store, "order_items", distinct, 4000, others) == ["order_id", "line_no"]
