"""Pipelines slice 1: the local simulator runs a PipelineSpec the way Lakeflow does (spec 12.11)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from gaia.domain import load_config
from gaia.domain.pipelines import (
    RESET_ALLOWED,
    Dataset,
    Expectation,
    Flow,
    FullRefreshRefused,
    PipelineSpec,
)
from gaia.factory import build_local
from gaia.jobs.core import job_setup

ROOT = Path(__file__).resolve().parents[2]
CUST_COLS = "COMPANY_CODE, CUST_NO, CUST_NAME, EMAIL, REGION"


@pytest.fixture()
def g(demo_data, tmp_path):
    import conftest
    from gaia.demo import changes

    data = tmp_path / "data"
    shutil.copytree(demo_data, data)
    g = build_local(load_config(conftest.DEMO_CONFIG), data)
    g.extras["data"] = data
    g.extras["changes"] = changes
    return g


def spec(*datasets: Dataset, schema: str = "pipe_t") -> PipelineSpec:
    return PipelineSpec(pipeline_id="p1", name="test", subject_area="Customers", catalog="gaia_demo",
                        schema=schema, datasets=list(datasets))  # fmt: skip


def table(g, name: str, schema: str = "pipe_t") -> list[dict]:
    return g.engine.sql(f"SELECT * FROM `{schema}`.`{name}`")


def test_customer_history_from_snapshots(g) -> None:
    """SCD 2 from successive snapshots: updates open a new version, soft deletes close the current one."""
    ops = g.pipeline_ops
    s = spec(
        Dataset(
            name="customer",
            layer="silver",
            kind="auto_cdc_snapshot",
            sql=f"SELECT {CUST_COLS} FROM gaia_demo.erp2.cust_hdr WHERE IS_DELETED = 'N' AND IS_TEST = 'N'",
            keys=["COMPANY_CODE", "CUST_NO"],
            scd_type=2,
            properties={RESET_ALLOWED: "false"},
        )
    )
    ref = ops.deploy(s, {"customer.sql": "-- test"}, "dev")
    assert ops.validate(ref).ok
    assert ops.update_status(ref, ops.start_update(ref)).state == "COMPLETED"
    first = table(g, "customer")
    assert first and all(r["__END_AT"] is None for r in first)

    changed = g.extras["changes"].apply_change_batch(g.extras["data"])
    gold = yaml.safe_load((ROOT / "demo/golden/pipelines.yaml").read_text())["change_batch"]
    assert (len(changed["moved"]), len(changed["deleted"])) == (gold["moved"], gold["soft_deleted"])
    assert (len(changed["new_lines"]), len(changed["late_lines"])) == (
        gold["new_order_lines"],
        gold["late_order_lines"],
    )
    g.engine.refresh()
    uid = ops.start_update(ref)
    assert ops.update_status(ref, uid).state == "COMPLETED"
    rows = table(g, "customer")
    by = {}
    for r in rows:
        by.setdefault((r["COMPANY_CODE"], r["CUST_NO"]), []).append(r)
    moved = by[changed["moved"][0]]
    assert len(moved) == 2
    old, new = sorted(moved, key=lambda r: r["__START_AT"])
    assert old["__END_AT"] == new["__START_AT"] and new["__END_AT"] is None
    assert new["EMAIL"].startswith("moved1.")
    gone = by[changed["deleted"][0]]
    assert len(gone) == 1 and gone[0]["__END_AT"] is not None  # soft delete closed the current version
    assert len(rows) == len(first) + len(changed["moved"])

    with pytest.raises(FullRefreshRefused):  # SCD 2 history is protected
        ops.start_update(ref, full_refresh=["customer"])
    kinds = [e.event_type for e in ops.events(ref)]
    assert kinds.count("create_update") == 2 and "flow_progress" in kinds


def test_append_flow_reads_only_new_rows_and_late_ones(g) -> None:
    ops = g.pipeline_ops
    s = spec(
        Dataset(
            name="order_line",
            layer="silver",
            kind="streaming_table",
            flows=[Flow(name="erp2_lines", sql="SELECT * FROM STREAM(gaia_demo.erp2.ord_line)")],
        )
    )
    ref = ops.deploy(s, {}, "dev")
    ops.start_update(ref)
    n1 = len(table(g, "order_line"))
    changed = g.extras["changes"].apply_change_batch(g.extras["data"])
    g.engine.refresh()
    ops.start_update(ref)
    rows = table(g, "order_line")
    assert len(rows) == n1 + len(changed["new_lines"])
    assert set(changed["late_lines"]) <= {r["ORDER_NO"] for r in rows}
    ops.start_update(ref)  # nothing new: nothing appended
    assert len(table(g, "order_line")) == len(rows)


def test_expectations_warn_drop_quarantine_and_fail(g) -> None:
    ops = g.pipeline_ops
    g.extras["changes"].inject_bad_rows(g.extras["data"])
    g.engine.refresh()
    exp = [
        Expectation(name="order_no_present", expr="ORDER_NO IS NOT NULL", action="quarantine", rule_id="r1"),
        Expectation(
            name="not_future", expr="NOT (ORDER_DT > current_date())", action="quarantine", rule_id="r2"
        ),
        Expectation(name="qty_small", expr="QTY < 5", action="warn"),
    ]
    s = spec(
        Dataset(name="lines_stage", layer="staging", kind="temp_view", sql="SELECT * FROM gaia_demo.erp2.ord_line"),
        Dataset(name="order_line", layer="silver", kind="materialized_view", sql="SELECT * FROM {{lines_stage}}",
                expectations=exp),
    )  # fmt: skip
    ref = ops.deploy(s, {}, "dev")
    uid = ops.start_update(ref)
    assert ops.update_status(ref, uid).state == "COMPLETED"
    q = table(g, "order_line_quarantine")
    assert {r["_gaia_failed_rules"] for r in q} == {"order_no_present", "not_future"}
    assert all(r["_gaia_update_id"] == uid for r in q)
    good = table(g, "order_line")
    assert all(r["ORDER_NO"] is not None for r in good) and "SO999999" not in {r["ORDER_NO"] for r in good}
    ev = next(e for e in ops.events(ref) if e.dataset == "order_line" and e.event_type == "flow_progress")
    stats = {x["name"]: x for x in ev.details["flow_progress"]["data_quality"]["expectations"]}
    assert stats["order_no_present"]["failed_records"] == 1 and stats["not_future"]["failed_records"] == 1
    assert stats["qty_small"]["failed_records"] > 0  # warn: counted, rows kept
    assert any(r["QTY"] >= 5 for r in good)

    s.dataset("order_line").expectations[0].action = "fail"
    ref = ops.deploy(s, {}, "dev")
    st = ops.update_status(ref, ops.start_update(ref))
    assert st.state == "FAILED" and "order_no_present" in (st.error or "")


def test_change_feed_scd1_keeps_latest_by_sequence(g) -> None:
    ops = g.pipeline_ops
    s = spec(
        Dataset(
            name="customer_current",
            layer="silver",
            kind="auto_cdc",
            flows=[
                Flow(
                    name="erp2_cust",
                    sql=f"SELECT {CUST_COLS}, IS_DELETED, UPDATED_TS FROM STREAM(gaia_demo.erp2.cust_hdr)",
                )
            ],
            keys=["COMPANY_CODE", "CUST_NO"],
            sequence_by="UPDATED_TS",
            delete_when="IS_DELETED = 'Y'",
            except_columns=["IS_DELETED"],
        )
    )
    ref = ops.deploy(s, {}, "dev")
    ops.start_update(ref)
    n1 = len(table(g, "customer_current"))
    changed = g.extras["changes"].apply_change_batch(g.extras["data"])
    g.engine.refresh()
    ops.start_update(ref)
    rows = {(r["COMPANY_CODE"], r["CUST_NO"]): r for r in table(g, "customer_current")}
    assert len(rows) == n1 - len(changed["deleted"])
    assert rows[changed["moved"][0]]["EMAIL"].startswith("moved1.")
    assert "IS_DELETED" not in next(iter(rows.values()))


def test_auto_loader_takes_new_files_only(g) -> None:
    from datetime import date

    ops = g.pipeline_ops
    s = spec(Dataset(name="partner_visits_bronze", layer="bronze", kind="files",
                     path="/Volumes/gaia_demo/landing/partner_feed", format="csv"))  # fmt: skip
    ref = ops.deploy(s, {}, "dev")
    assert ops.validate(ref).ok
    ops.start_update(ref)
    n1 = len(table(g, "partner_visits_bronze"))
    assert n1 == 200
    g.extras["changes"].write_partner_drop(g.extras["data"], date.today(), batch=1, rows=50)
    ops.start_update(ref)
    rows = table(g, "partner_visits_bronze")
    assert len(rows) == 250 and all(r["_source_file"] for r in rows)


def test_validate_reports_problems_without_running(g) -> None:
    ops = g.pipeline_ops
    s = spec(
        Dataset(name="a", layer="silver", kind="materialized_view", sql="SELECT NOPE FROM gaia_demo.erp2.ord_line"),
        Dataset(name="b", layer="gold", kind="auto_cdc", flows=[Flow(name="f", sql="SELECT * FROM {{a}}")],
                keys=["ORDER_NO"]),
        Dataset(name="c", layer="bronze", kind="files", path="/Volumes/gaia_demo/landing/nothing_here"),
    )  # fmt: skip
    ref = ops.deploy(s, {}, "dev")
    res = ops.validate(ref)
    assert not res.ok
    text = " ".join(res.errors)
    assert "a:" in text and "b:" in text and "no csv files" in text
    assert not g.engine.table_exists(ops.asset(s, "a"))  # validate never materializes anything
    with pytest.raises(ValueError, match="isn't in this pipeline"):
        spec(
            Dataset(name="x", layer="gold", kind="materialized_view", sql="SELECT * FROM {{missing}}")
        ).order()


def test_pipelines_needs_mapping(g) -> None:
    job_setup(g, "core")
    with pytest.raises(RuntimeError, match="install mapping before pipelines"):
        job_setup(g, "pipelines")
    job_setup(g, "mapping")
    assert job_setup(g, "pipelines")
    assert g.store.table_exists("gaia_pipeline_runs")
    from gaia.services.discovery import uninstall_module

    with pytest.raises(ValueError, match="uninstall pipelines first"):
        uninstall_module(g, "mapping")
