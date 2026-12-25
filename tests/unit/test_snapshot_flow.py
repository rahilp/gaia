"""Tables kept from snapshots: the table in SQL, its flow in Python, so every run after the first works (D-231)."""

from __future__ import annotations

from typing import Any

from gaia.domain.pipelines import Dataset, Expectation, PipelineSpec
from gaia.services.pipelines import render


def _calls(code: str, monkeypatch: Any) -> list[dict[str, Any]]:
    """Run the file with a stand-in for Databricks' module and return what it asked for."""
    import sys
    import types

    seen: list[dict[str, Any]] = []
    fake = types.ModuleType("pyspark")
    fake.pipelines = types.SimpleNamespace(  # type: ignore[attr-defined]
        create_auto_cdc_from_snapshot_flow=lambda **kw: seen.append(kw)
    )
    monkeypatch.setitem(sys.modules, "pyspark", fake)
    exec(compile(code, "flow.py", "exec"), {})
    return seen


def test_the_flow_reads_the_checked_view(monkeypatch: Any) -> None:
    d = Dataset(
        name="customer",
        layer="silver",
        kind="auto_cdc_snapshot",
        sql="SELECT * FROM {{stg_customer}}",
        keys=["company", "customer_no"],
        scd_type=2,
        track_history_except=["loaded_at"],
    )
    assert _calls(render.snapshot_flow(d, "GAIA v1"), monkeypatch) == [
        {
            "target": "customer",
            "source": "stg_customer",
            "keys": ["company", "customer_no"],
            "stored_as_scd_type": 2,
            "track_history_except_column_list": ["loaded_at"],
        }
    ]


def test_a_query_of_its_own_gets_a_view(monkeypatch: Any) -> None:
    d = Dataset(
        name="shop",
        layer="silver",
        kind="auto_cdc_snapshot",
        sql="SELECT id, name FROM {{shop_raw}} WHERE id > 0",
        keys=["id"],
        scd_type=1,
    )
    sql = render.render(None, d)  # type: ignore[arg-type]
    assert "CREATE TEMPORARY VIEW shop_src\nAS\nSELECT id, name FROM shop_raw WHERE id > 0;" in sql
    assert "FROM SNAPSHOT" not in sql
    call = _calls(render.snapshot_flow(d), monkeypatch)[0]
    assert call["source"] == "shop_src" and "track_history_except_column_list" not in call


def test_a_checked_source_is_materialized_so_its_rules_count() -> None:
    def spec(rules: list[Expectation]) -> PipelineSpec:
        return PipelineSpec(
            pipeline_id="pl:x",
            name="gaia_x",
            subject_area="X",
            catalog="acme",
            schema="gold",
            datasets=[
                Dataset(name="stg_shop", layer="staging", kind="temp_view", sql="SELECT 1 AS id", expectations=rules),
                Dataset(name="shop", layer="silver", kind="auto_cdc_snapshot", sql="SELECT * FROM {{stg_shop}}", keys=["id"]),
            ],
        )  # fmt: skip

    s = spec([Expectation(name="id_ok", expr="id IS NOT NULL", action="drop")])
    assert "CREATE PRIVATE MATERIALIZED VIEW stg_shop (" in render.render(s, s.datasets[0])
    s = spec([])
    assert "CREATE TEMPORARY VIEW stg_shop\n" in render.render(s, s.datasets[0])
