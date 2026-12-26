"""D-218: once mappings and KPIs read corrected data, nothing moves them back, or changes a number, unsaid."""

from __future__ import annotations

from typing import Any

import pytest
from test_corrected_data_used import TARGET, corrected, mapped, states
from test_corrections import CAT, world  # noqa: F401

from gaia.domain import Actor
from gaia.jobs.core import job_setup, job_teardown
from gaia.jobs.mapping import job_codegen
from gaia.services import items
from gaia.services.mapping.codegen import build_plan
from gaia.services.mapping.project import create_project, load_project
from gaia.services.publish import publish_pending
from gaia.services.semantics import brief
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

CALIFORNIA = "COUNT(CASE WHEN `st code` = 'CA' THEN 1 END)"


def as_(m: Any, who: str) -> AppModel:
    return AppModel(m.g, Actor(name=f"{who}@acme.example"))


def with_kpi(m: Any, t: str, sql: str = CALIFORNIA) -> dict[str, Any]:
    m.g.cfg.semantics.metric_view_schema = f"{CAT}.fixed"
    job_setup(m.g, "semantics")
    if not m.g.store.select("gaia_assets", {"asset_id": t}):
        m.g.store.insert("gaia_assets", [{"asset_id": t, "in_scope": True}])
    said = [("boss", "admin"), ("boss", "owner"), ("biz", "owner"), ("eng", "engineer")]
    m.g.store.insert(
        "gaia_roles",
        [
            {"principal": f"{p}@acme.example", "principal_type": "user", "role": r, "scope_pattern": "*"}
            for p, r in said
        ],
    )
    k = m.define_kpi("California orders", t, sql, "Orders in CA", [])
    if k["status"] in items.WAITING:
        as_(m, "boss").approve("kpi", k["kpi_id"])
    publish_pending(m.g)
    return k


def test_a_correction_names_the_numbers_it_changes_at_once(world) -> None:  # noqa: F811
    m, t = corrected(world)
    with_kpi(m, t)
    pid = mapped(m, t)
    assert "California orders" not in m.correction_effect(t)
    m.use_corrected_kpis(t)
    assert "KPI California orders reads that data" in m.correction_effect(t)
    m.use_corrected(pid, t)
    assert "KPI California orders and the mapping orders read that data" in m.correction_effect(t)


@pytest.mark.parametrize("purge", [False, True])
def test_quality_stays_on_while_something_reads_corrected_data(world, purge: bool) -> None:  # noqa: F811
    m, t = corrected(world)
    with_kpi(m, t)
    m.use_corrected_kpis(t)
    with pytest.raises(ValueError, match=r"the KPIs on .* read corrected data"):
        job_teardown(m.g, "quality", purge=purge, reason="r")
    with pytest.raises(ValueError, match="read corrected data"):  # said on the Settings page, before any job
        m.module_action("quality", "uninstall", confirm="quality")
    assert "quality" in items.installed_modules(m.g.store)
    m.use_corrected_kpis(t, on=False)
    job_teardown(m.g, "quality", purge=purge, reason="r")
    assert "quality" not in items.installed_modules(m.g.store)


def test_a_mapping_that_later_only_adds_rows_says_so_and_can_go_back(world) -> None:  # noqa: F811
    m, t = corrected(world)
    pid = mapped(m, t)
    m.use_corrected(pid, t)
    job_codegen(m.g)
    create_project(m.g, "orders", TARGET.format(extra="write_mode: append\n"), [t], "eng")
    problems = build_plan(m.g, load_project(m.g, pid))
    assert isinstance(problems, list) and "only adds new rows" in " ".join(problems)
    (p,) = m.corrected_readers()[0]["projects"]
    assert p["reads"] == "corrected" and p["why_not"]
    m.use_corrected(pid, t, on=False)
    assert "Ca" in states(m, pid)


def test_versions_are_compared_on_the_data_the_kpis_use(world) -> None:  # noqa: F811
    m, t = corrected(world)
    with_kpi(m, t)
    cand = {
        "candidate_id": "c1", "source_asset": t, "recommended_variant": "v1", "kpi_name": "x",
        "variants_json": items.dumps([{"variant_id": "v1", "expression": CALIFORNIA, "filters": []}]),
    }  # fmt: skip
    before = brief.work_out(m.g, cand)
    m.use_corrected_kpis(t)
    after = brief.work_out(m.g, cand)
    assert after["all"]["v1"] == before["all"]["v1"] + 2
    assert after["corrected"] and not before["corrected"]


def test_home_tells_whoever_decides_and_nobody_else(world) -> None:  # noqa: F811
    m, t = corrected(world)
    with_kpi(m, t)
    mapped(m, t)

    def line(who: str) -> str:
        u = as_(m, who)
        return next((x["title"] for x in u.needs_you(u.command()) if x["title"].startswith("Use the")), "")

    assert line("biz") == "Use the corrected data in 1 KPI"  # the business owner approves KPIs
    assert "1 mapping" in line("eng")
    assert line("nobody") == ""


def test_a_value_of_a_column_is_not_shown_to_everyone(world) -> None:  # noqa: F811
    m, t = corrected(world)
    k = with_kpi(m, t)
    # written before a KPI had to be a number
    m.g.store.update("gaia_kpis", {"expression_sql": "MAX(`st code`)"}, {"kpi_id": k["kpi_id"]})
    (row,) = as_(m, "nobody").kpis_on_corrected(t)
    assert row["hidden"] and row["loaded"] is None and row["corrected"] is None and "changes" in row


def test_kpis_without_a_table_cant_be_switched(world) -> None:  # noqa: F811
    m, t = corrected(world)
    job_setup(m.g, "semantics")
    with pytest.raises(ValueError, match="has no KPIs"):
        m.use_corrected_kpis(t)


def test_the_dialog_shows_text_as_text_and_stops_when_a_number_is_missing(monkeypatch) -> None:
    from gaia.ui import steps

    out: list[str] = []
    asked: list[str] = []
    row = {"name": "n", "loaded": "<img src=x>", "corrected": None, "failed": [], "hidden": False}
    monkeypatch.setattr(
        steps.st, "session_state", {"kpis_corrected": {"asset": "a", "rows": [row]}}, raising=False
    )
    monkeypatch.setattr(steps.st, "markdown", lambda x, **k: out.append(x))
    monkeypatch.setattr(steps.st, "warning", lambda x, **k: out.append(x))
    monkeypatch.setattr(steps, "meta", lambda *a, **k: None)
    monkeypatch.setattr(steps.st, "button", lambda label, **k: bool(asked.append(label)))
    show = steps._kpis_corrected.__wrapped__
    show(None, "a", True)
    page = " ".join(out)
    assert "<img" not in page and "&lt;img" in page and "No value" in page and asked
    row["failed"], asked[:] = ["corrected"], []
    show(None, "a", True)
    assert "n couldn't be calculated on the corrected data" in out[-1] and not asked
