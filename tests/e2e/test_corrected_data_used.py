"""D-218: a corrected copy is read by mappings, pipelines and KPIs once a person chooses it, and not before."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_corrections import CAT, STATES, World, approve, rule, world  # noqa: F401

from gaia.domain import Actor
from gaia.jobs.core import job_setup
from gaia.jobs.mapping import job_codegen
from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.services.mapping.codegen import artifact_id, build_plan
from gaia.services.mapping.project import create_project, load_project
from gaia.services.quality import corrected_use
from gaia.services.semantics.sql import measure_value
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

TARGET = """target: order_state
description: Orders with their state
{extra}columns:
  - {{name: order_id, type: bigint, business_key: true, required: true, description: The order}}
  - {{name: state, type: string, description: Its state}}
"""


def corrected(w: World) -> tuple[Any, str]:
    t = w.table("t_a.Orders", STATES)
    m = w.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    approve(m, rid)
    return m, t


def mapped(m: Any, asset: str, name: str = "orders", extra: str = "") -> str:
    m.g.cfg.mapping.target_schema = f"{CAT}.fixed"
    if "mapping" not in m.installed():
        job_setup(m.g, "mapping")
    p = create_project(m.g, name, TARGET.format(extra=extra), [asset], "eng")
    for col, src, typ in (("order_id", "id", "bigint"), ("state", "`st code`", "string")):
        m.g.store.insert(
            "gaia_mappings",
            [
                {
                    "mapping_id": f"{p.project_id}:{col}",
                    "project_id": p.project_id,
                    "target_entity": "order_state",
                    "target_column": col,
                    "transform_type": "direct",
                    "transform_expr": f"orders.{src}",
                    "source_refs_json": json.dumps([f"{asset}.{src.strip('`')}"]),
                    "validation_json": json.dumps({"result_type": typ}),
                    "status": "approved",
                    "version": 1,
                    "is_current": True,
                }
            ],
        )
    return p.project_id


def states(m: Any, pid: str) -> set[str]:
    plan = build_plan(m.g, load_project(m.g, pid))
    assert not isinstance(plan, list), plan
    return {r["state"] for r in m.g.engine.sql(plan.select_sql)}


def test_a_mapping_reads_the_corrected_copy_only_after_someone_chooses_it(world) -> None:  # noqa: F811
    m, t = corrected(world)
    pid = mapped(m, t)
    assert "Ca" in states(m, pid)
    job_codegen(m.g)
    first = items.get_current(m.g.store, "map_artifact", artifact_id(load_project(m.g, pid)))
    assert first and "fixed" not in first["code"].split("FROM")[1].split("AS")[0]
    (row,) = m.corrected_readers()
    assert [(p["name"], p["reads"]) for p in row["projects"]] == [("orders", "")]

    m.use_corrected(pid, t)
    assert m.g.runtime.triggered[-1][0] == "gaia-map-codegen"
    assert states(m, pid) == {"CA", "N-Y", "Calif", None}
    job_codegen(m.g)
    second = items.get_current(m.g.store, "map_artifact", artifact_id(load_project(m.g, pid)))
    assert second["version"] == first["version"] + 1 and second["status"] in ("proposed", "needs_owner")
    assert "t_a_orders" in second["code"]  # and a person approves that code
    assert items.loads(second["validation_report_json"], {})["checks"]["row_count"]["ok"]

    m.use_corrected(pid, t, on=False)
    assert "Ca" in states(m, pid)
    assert m.corrected_readers()[0]["projects"][0]["reads"] == corrected_use.LOADED


def test_who_may_choose_it_and_what_cant_read_it(world) -> None:  # noqa: F811
    m, t = corrected(world)
    pid = mapped(m, t, extra="write_mode: append\n")
    with pytest.raises(PermissionError):
        AppModel(m.g, Actor(name="viewer@acme.example")).use_corrected(pid, t)
    with pytest.raises(ValueError, match="only adds new rows"):
        m.use_corrected(pid, t)
    assert m.corrected_readers()[0]["projects"][0]["why_not"]


def test_kpis_move_together_and_publish_the_number_people_saw(world) -> None:  # noqa: F811
    from gaia.services.publish import publish_pending

    m, t = corrected(world)
    m.g.cfg.semantics.metric_view_schema = f"{CAT}.fixed"
    job_setup(m.g, "semantics")
    if not m.g.store.select("gaia_assets", {"asset_id": t}):
        m.g.store.insert("gaia_assets", [{"asset_id": t, "in_scope": True}])
    k = m.define_kpi(
        "California orders", t, "COUNT(CASE WHEN `st code` = 'CA' THEN 1 END)", "Orders in CA", []
    )
    if k["status"] in items.WAITING:
        m.g.store.insert(
            "gaia_roles",
            [
                {"principal": "boss@acme.example", "principal_type": "user", "role": r, "scope_pattern": "*"}
                for r in ("admin", "owner")
            ],
        )
        AppModel(m.g, Actor(name="boss@acme.example")).approve("kpi", k["kpi_id"])
    publish_pending(m.g)
    seen = m.kpis_on_corrected(t)
    assert seen[0]["corrected"] == seen[0]["loaded"] + 2
    assert m.use_corrected_kpis(t) == 1
    publish_pending(m.g)
    now = items.get_current(m.g.store, "kpi", k["kpi_id"])
    assert now["status"] == "published" and now["publish_error"] is None and now["reviewer"] == m.actor.name
    assert measure_value(m.g, t, now["expression_sql"]) == seen[0]["corrected"]
    from gaia.services.semantics.metricview import view_ref

    assert f"source: {CAT}.fixed." in m.g.publisher.get_metric_view(view_ref(m.g, t))
