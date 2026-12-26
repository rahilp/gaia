"""An approved meaning is taken over only by a plain copy of its column, never by what is worked out from it."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.assets import (
    AssetRef,
    ColumnEdge,
    ColumnProfile,
    ColumnSchema,
    ContextPacket,
    Lineage,
    TableProfile,
    TableSchema,
)
from gaia.services import items
from gaia.services.meanings import _own_comments, inherit_prepass, inherited_too_easily, scale_against
from gaia.services.publish import built_with_comment, text_hash
from gaia.services.table_descriptions import grain_doubt

SRC, OUT = "cat.sales.loads", "cat.curated.by_month"


def _profile(name: str, dtype: str, **kw: Any) -> ColumnProfile:
    return ColumnProfile(column_name=name, data_type=dtype, **kw)


def _packet(
    name: str, dtype: str, read_from: str, *, comment: str | None = None, **prof: Any
) -> ContextPacket:
    asset = AssetRef.parse(OUT)
    p = _profile(name, dtype, **{"row_count": 100, "distinct_count": 40, **prof})
    return ContextPacket(
        schema_=TableSchema(asset=asset, columns=[ColumnSchema(name=name, data_type=dtype, comment=comment)]),
        profile=TableProfile(asset=asset, row_count=p.row_count, columns=[p]),
        lineage=Lineage(
            column_edges=[
                ColumnEdge(source_asset=SRC, source_column=read_from, target_asset=OUT, target_column=name)
            ]
        ),
    )


def _approved(
    column: str, dtype: str, kind: str = "date", text: str = "Date the load was recorded"
) -> dict[str, Any]:
    return {
        "asset_id": SRC, "column_name": column, "data_type": dtype, "business_name": "Load Date",
        "description": text, "semantic_type": kind, "unit": None, "pii": "none", "status": "published", "version": 1,
    }  # fmt: skip


@pytest.fixture()
def g(store: Any) -> Any:
    cfg = SimpleNamespace(publish=SimpleNamespace(comment_template="{business_name}: {description}"))
    return SimpleNamespace(store=store, cfg=cfg)


def _source(store: Any, column: str, dtype: str, **kw: Any) -> None:
    p = _profile(column, dtype, **{"row_count": 100, "distinct_count": 40, **kw})
    data = {**p.model_dump(), "table_row_count": p.row_count, "sampled": False}
    store.insert(
        "gaia_profiles", [{"asset_id": SRC, "column_name": column, "profile_json": json.dumps(data)}]
    )


def test_a_plain_copy_takes_over_name_and_text(g: Any) -> None:
    _source(g.store, "load_date", "date", min_value="2024-01-01", max_value="2024-12-31")
    got = inherit_prepass(
        g, _packet("load_date", "date", "load_date"), ["load_date"], [_approved("load_date", "date")]
    )
    m, why = got["load_date"]
    assert m["business_name"] == "Load Date" and "lineage" not in why and "Copied unchanged" in why


@pytest.mark.parametrize(
    ("column", "dtype", "kw"),
    [
        ("month", "date", {}),  # worked out from the date: another name
        ("load_date", "timestamp", {}),  # another type
        ("load_date", "date", {"comment": "First day of the month of the loads"}),  # its own comment says it
        ("load_date", "date", {"distinct_count": 90}),  # values the source doesn't have
    ],
)
def test_what_is_not_a_plain_copy_is_drafted_by_itself(
    g: Any, column: str, dtype: str, kw: dict[str, Any]
) -> None:
    _source(g.store, "load_date", "date")
    packet = _packet(column, dtype, "load_date", **kw)
    assert inherit_prepass(g, packet, [column], [_approved("load_date", "date")]) == {}


@pytest.mark.parametrize(
    "kw",
    [
        {"max_value": "900", "min_value": "10"},  # higher than any single charge: a total
        {"max_value": "40", "min_value": "10", "row_count": 12, "distinct_count": 11},  # one row for a group
    ],
)
def test_a_total_under_the_same_name_is_not_taken_over(g: Any, kw: dict[str, Any]) -> None:
    _source(g.store, "charges", "double", min_value="1", max_value="50")
    up = _approved("charges", "double", "amount", "Extra charges applied to the load")
    assert inherit_prepass(g, _packet("charges", "double", "charges", **kw), ["charges"], [up]) == {}


def test_the_comment_gaia_wrote_on_its_own_column_is_the_draft() -> None:
    packet = _packet("_source_system", "string", "match_id", comment="Source systems this row was built from")
    assert _own_comments(packet, ["_source_system"]) == {
        "_source_system": "Source systems this row was built from"
    }
    assert (
        "broke"
        in _own_comments(_packet("_gaia_failed_rules", "string", "x"), ["_gaia_failed_rules"])[
            "_gaia_failed_rules"
        ]
    )
    assert _own_comments(_packet("region", "string", "x", comment="Sales region"), ["region"]) == {}


def test_a_draft_from_before_is_made_again_once_unless_a_person_touched_it() -> None:
    old = {
        "proposed_by": "rule:inherit",
        "status": "proposed",
        "evidence_json": '["inherited from x (1:1 lineage)"]',
    }
    assert inherited_too_easily(old)
    assert not inherited_too_easily({**old, "status": "published"})
    assert not inherited_too_easily({**old, "review_note": "look at this"})
    assert not inherited_too_easily({**old, "evidence_json": '["Copied unchanged from x"]'})


@pytest.mark.parametrize(
    ("text", "top", "distinct", "wrong"),
    [
        ("Proportion between 0 and 1.", "100.00", 128, True),
        ("Share of deliveries on time (0‑1).", "100", 128, True),
        ("Share of deliveries on time (0–1).", "0.83", 128, False),
        ("Percentage from 0 to 100.", "0.83", 128, True),
        ("Percentage from 0 to 100.", "100", 128, False),
        ("Between 0 and 1,000 orders.", "900", 128, False),
        ("Grade from 0 to 10.", "10", 11, False),
    ],
)
def test_the_scale_a_draft_names_has_to_fit_the_values(
    text: str, top: str, distinct: int, wrong: bool
) -> None:
    p = _profile("rate", "decimal(5,2)", max_value=top, min_value="0", distinct_count=distinct)
    assert bool(scale_against(text, p)) is wrong


@pytest.mark.parametrize(
    ("text", "keys", "several", "doubt"),
    [
        ("one row per customer", ["customer_id"], True, True),
        ("one row per customer record", ["customer_id"], True, False),
        ("One row per customer, with the name and region.", ["customer_id"], True, True),
        ("one row per customer", ["customer_id"], False, False),
        ("one row per store", ["store_id", "month"], False, True),
        ("one row per store and month", ["store_id", "month"], False, False),
        ("one row per store per month", ["store_id", "month"], False, False),
        ("one row per order line", ["order_no", "line_no"], False, False),
    ],
)
def test_one_row_per_customer_has_to_agree_with_the_key(
    text: str, keys: list[str], several: bool, doubt: bool
) -> None:
    assert bool(grain_doubt(text, keys, several)) is doubt


def test_a_comment_gaias_own_pipelines_wrote_is_gaias(g: Any) -> None:
    built = "Which records are the same customers across systems."
    for kind, meant in (
        ("match_set", {"comment": built}),
        ("map_artifact", {"comment_sha256": text_hash("By month.")}),
    ):
        items.audit(
            g.store, actor="gaia:x", actor_type="service", entity_type=kind, entity_id="1",
            action="platform:set_table_comment", outcome="attempt",
            after={"target": {"object": OUT}, "intended": meant},
        )  # fmt: skip
    g.store.insert(
        "gaia_pipelines",
        [{"pipeline_id": "p", "spec_json": json.dumps({"datasets": [{"name": "by_month", "comment": "Built by GAIA."}]})}],
    )  # fmt: skip
    for text in (built, "By month.", "Built by GAIA."):
        assert built_with_comment(g, OUT, text)
    assert not built_with_comment(g, OUT, "Checked by finance, don't change")
    assert not built_with_comment(g, "cat.sales.other", built)
