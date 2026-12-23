"""D-215: a nested field is mapped, and a list inside a column becomes one row per item, in SQL that runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gaia.jobs.core import job_discover, job_setup
from gaia.jobs.mapping import job_codegen, job_propose
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services.discovery import profile_assets
from gaia.services.mapping.listrows import lists_in
from gaia.services.mapping.project import create_project

T = "uv.nest.orders"
WANT = {
    "order_no": (f"{T}.id", "orders.id"),
    "line_no": (f"{T}.lines.position", "orders.lines_position"),
    "sku": (f"{T}.lines.item.sku", "orders.lines_item.sku"),
    "city": (f"{T}.ship to.address.city", None),  # a plain copy: Gaia writes the expression
}
TARGET = """target: order_line
description: one line of an order
one_row_per: {rows}
columns:
  - {{ name: order_no, type: bigint, required: true, business_key: true, description: order }}
  - {{ name: line_no, type: int, required: true, business_key: true, description: line }}
  - {{ name: sku, type: string, description: product }}
  - {{ name: city, type: string, description: city }}
"""


@pytest.fixture(scope="module")
def g(tmp_path_factory: pytest.TempPathFactory) -> Any:
    from gaia.adapters.local.engine import get_spark
    from gaia.domain import load_config
    from gaia.factory import build_local
    from gaia.llm.backends.fake import FakeBackend

    root = tmp_path_factory.mktemp("nest")
    (root / "manifest.json").write_text(json.dumps({"catalog": "uv"}))
    get_spark().sql(
        """SELECT id, named_struct('address', named_struct('city', concat('City ', id % 5))) AS `ship to`,
           CASE WHEN id % 10 = 0 THEN array() ELSE
           transform(sequence(1, 1 + id % 3), n -> named_struct('sku', concat('S', id, '-', n), 'qty', n)) END AS lines
           FROM range(50)"""
    ).coalesce(1).write.parquet(str(root / "nest" / "orders.parquet"))

    def mapped(ctx: dict[str, Any]) -> dict[str, Any]:
        rows = [
            {"target_column": c, "source_refs": [ref], "transform_type": "direct", "transform_expr": e,
             "rationale": "r", "confidence": 0.95}
            for c, (ref, e) in WANT.items()
        ]  # fmt: skip
        return {"target_entity": ctx["target_entity"], "mappings": rows}

    cfg = load_config(Path(__file__).parents[2] / "demo" / "unfamiliar" / "gaia.local.yaml")
    cfg.scope.include = ["uv.nest.*"]
    got = build_local(cfg, root, backend=FakeBackend(responders={**DEFAULT_RESPONDERS, "mappings": mapped}))
    for m in ("core", "mapping"):
        job_setup(got, m)
    job_discover(got)
    assert not profile_assets(got).errors
    yield got
    got.engine.spark.sql("DROP DATABASE nest CASCADE")


def test_one_row_for_each_line(g: Any) -> None:
    kinds = {r["column_name"]: r["data_type"] for r in g.store.select("gaia_profiles", {"asset_id": T})}
    assert lists_in(kinds) == [("lines",)]
    p = create_project(g, "lines", TARGET.format(rows=f"{T}.lines"), [T], "u")
    job_propose(g, projects=["lines"])
    rows = g.store.select("gaia_mappings", {"project_id": p.project_id, "is_current": True})
    assert {r["target_column"] for r in rows} == set(WANT)
    for r in rows:
        assert json.loads(r["validation_json"])["compiled"], r["validation_json"]
        g.store.update(
            "gaia_mappings", {"status": "approved"}, {"mapping_id": r["mapping_id"], "is_current": True}
        )
    stats = job_codegen(g, projects=["lines"])
    assert not stats.errors and not stats.waiting, (stats.errors, stats.waiting)
    art = g.store.select("gaia_map_artifacts", {"project_id": p.project_id, "is_current": True})[0]
    report = json.loads(art["validation_report_json"])
    lines = sum(1 + i % 3 for i in range(50) if i % 10)
    assert report["checks"]["row_count"]["target_rows"] == lines
    assert all(c.get("ok") for c in report["checks"].values()), report["checks"]
    assert "5 rows of orders have nothing in lines" in json.dumps(report)  # said, not dropped in silence


def test_the_source_side_reads_the_part_that_is_copied() -> None:
    from gaia.services.mapping.reconcile import _source_col

    def read(ref: str, expr: str) -> str | None:
        m = {"transform_type": "direct", "status": "approved", "transform_expr": expr,
             "source_refs_json": json.dumps([f"{T}.{ref}"])}  # fmt: skip
        cols = {"orders": {"id", "ship", "lines", "lines_item"}}
        return _source_col(m, {T: "orders"}, cols, {"lines_item": "lines"})

    assert (
        read("lines", "orders.lines_item.sku") == "orders.lines_item.sku"
    )  # the model named only the column
    assert read("ship", "orders.ship.city") == "orders.ship.city"
    assert (
        read("id", "orders.lines_item") == "orders.id"
    )  # another column: the check has to see the difference


def test_a_list_that_is_not_there_is_refused(g: Any) -> None:
    with pytest.raises(ValueError, match="there is no list"):
        create_project(g, "wrong", TARGET.format(rows=f"{T}.id"), [T], "u")
