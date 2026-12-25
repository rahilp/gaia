"""D-264: what Gaia makes stays in the catalog its data comes from. The demo's catalog is the one in the settings
here, and a second company's tables are read next to it."""

from __future__ import annotations

from types import SimpleNamespace as N
from typing import Any

import pytest

from gaia.adapters.databricks.grants import governance_section, pipeline_schema_grants
from gaia.domain import AssetRef
from gaia.domain.config import GaiaConfig
from gaia.domain.enums import Status
from gaia.domain.governance import Control
from gaia.jobs.core import job_setup
from gaia.services import governance, items
from gaia.services.mapping import codegen, target
from gaia.services.mapping.project import create_project, load_project
from gaia.services.matching.draft import default_target
from gaia.services.pipelines import release
from gaia.services.quality import correct
from gaia.services.semantics.metricview import view_ref
from gaia.ui.model import AppModel

YAML = "target: daily\ncolumns:\n  - { name: id, type: string, business_key: true }\n"
TRUCKS = "acme.ops.trucks"


def _two(cfg: GaiaConfig) -> GaiaConfig:
    cfg.scope.include = ["gaia_demo.*.*", "acme.*.*"]
    cfg.mapping.target_schema = "gaia_demo.curated"
    cfg.semantics.metric_view_schema = "gaia_demo.metrics"
    cfg.governance.policy_schema = "gaia_demo.policies"
    cfg.quality.corrected_schema = "gaia_demo.corrected"
    cfg.pipelines.dev_schema, cfg.pipelines.prod_schema = "gaia_demo.dev", "gaia_demo.live"
    return cfg


@pytest.mark.parametrize(
    ("place", "sources", "include", "goes"),
    [
        ("main.gold", ["main.a.b"], ["main.*.*", "acme.*.*"], "main.gold"),
        ("main.gold", ["acme.a.b", "ACME.c.d"], ["main.*.*", "acme.*.*"], "acme.gold"),
        ("main.gold", ["acme.a.b", "main.c.d"], ["main.*.*", "acme.*.*"], "main.gold"),  # from both
        ("out.gold", ["acme.a.b"], ["main.*.*", "acme.*.*"], "out.gold"),  # one place chosen for everything
        ("main.gold", ["acme.a.b"], ["*.*.*"], "main.gold"),
        ("main.gold", [], ["main.*.*", "acme.*.*"], "main.gold"),
        ("", ["acme.a.b"], ["main.*.*", "acme.*.*"], ""),
    ],
)
def test_where_it_goes(place: str, sources: list[str], include: list[str], goes: str) -> None:
    cfg = GaiaConfig()
    cfg.scope.include = include
    assert cfg.home(place, sources) == goes
    cfg.publish.beside_sources = False
    assert cfg.home(place, sources) == place


def test_pipelines_keep_dev_and_production_apart_in_each_catalog() -> None:
    cfg = _two(GaiaConfig())
    assert cfg.pipeline_dev_schema("acme.curated") == "acme.dev"
    assert cfg.pipeline_dev_schema("gaia_demo.curated") == "gaia_demo.dev" == cfg.pipeline_dev_schema()
    assert cfg.pipeline_prod_schema("acme") == "acme.live"
    cfg.pipelines.prod_schema = "acme_prod.live"  # production has a catalog of its own
    assert cfg.pipeline_prod_schema("acme") == "acme_prod.live"


def test_the_grants_script_names_every_place() -> None:
    cfg = _two(GaiaConfig())
    cfg.modules = [*cfg.modules, "governance", "pipelines"]
    sql = "\n".join([*governance_section(cfg, "sp"), *pipeline_schema_grants(cfg, "sp")])
    for place in ("policies", "dev", "live"):
        for cat in ("gaia_demo", "acme"):
            assert f"CREATE SCHEMA IF NOT EXISTS `{cat}`.`{place}`" in sql


@pytest.fixture()
def g(gaia_local: Any) -> Any:
    _two(gaia_local.cfg)
    for module in ("core", "mapping", "governance", "quality"):
        job_setup(gaia_local, module)
    return gaia_local


def _project(g: Any, yaml: str = YAML) -> str:
    if not g.store.select("gaia_assets", {"asset_id": TRUCKS}):
        g.store.insert("gaia_assets", [{"asset_id": TRUCKS}])
    return create_project(g, "Trucks", yaml, [TRUCKS], "eng").project_id


def _built(g: Any, pid: str, table: str) -> None:
    row = {
        "artifact_id": f"{pid}:daily",
        "version": 1,
        "is_current": True,
        "project_id": pid,
        "target_object": table,
        "status": Status.PUBLISHED.value,
        "published_at": items.now(),
        "assigned_role": "engineer",
        "validation_report_json": '{"made_from": {}}',
    }
    g.store.insert("gaia_map_artifacts", [row])


def test_a_mapping_stays_in_its_catalog_and_a_built_one_stays_put(g: Any) -> None:
    pid = _project(g)
    assert target.target_object(g, load_project(g, pid)) == "acme.curated.daily"
    _built(g, pid, "gaia_demo.curated.daily")
    assert target.target_object(g, load_project(g, pid)) == "gaia_demo.curated.daily"


def test_another_place_makes_the_code_old_and_names_the_table_left(g: Any) -> None:
    pid = _project(g)
    _built(g, pid, "acme.curated.daily")
    assert not codegen.behind(g, pid)
    _project(g, YAML + "target_schema: acme.gold\n")
    assert target.target_object(g, load_project(g, pid)) == "acme.gold.daily"
    assert codegen.behind(g, pid)
    _built(g, pid, "acme.gold.daily")  # new code; the old one stays on record and doesn't count
    assert not codegen.behind(g, pid)
    assert target.left_behind(g, pid, "acme.gold.daily") == ["acme.curated.daily"]


def test_the_app_says_the_same_place(g: Any) -> None:
    m = AppModel(g, N(name="a", groups=[]))  # type: ignore[arg-type]
    assert m.target_location("daily", [TRUCKS]) == "acme.curated.daily"
    assert m.target_location("daily", [TRUCKS], "acme.gold") == "acme.gold.daily"
    with pytest.raises(ValueError, match="as catalog"):
        m.target_location("daily", [TRUCKS], "gold")


def test_matches_masks_kpis_and_corrections_follow(g: Any) -> None:
    assert str(default_target(g, "trucks", "s1", [TRUCKS])).startswith("acme.curated.")
    old = {"target_object": "gaia_demo.curated.trucks_matches"}
    assert str(default_target(g, "trucks", "s1", [TRUCKS], old)).startswith("acme.curated.")  # never written
    assert view_ref(g, TRUCKS).asset_id.startswith("acme.metrics.")
    assert correct.target_for(g, AssetRef.parse(TRUCKS)).asset_id.startswith("acme.corrected.")
    assert governance._function(g, "mask", TRUCKS, "vin").startswith("acme.policies.")


def test_a_mask_in_place_keeps_its_function(g: Any) -> None:
    c = Control(
        kind="mask",
        asset_id=TRUCKS,
        column_name="vin",
        params={"function": "gaia_demo.policies.gaia_mask_x", "strategy": "hash"},
    )
    row = {
        "control_id": c.control_id(),
        "version": 1,
        "is_current": True,
        "kind": c.kind,
        "operation": "apply",
        "asset_id": TRUCKS,
        "column_name": "vin",
        "params_json": items.dumps(c.params),
        "status": Status.PUBLISHED.value,
        "published_at": items.now(),
        "assigned_role": "security",
    }
    g.store.insert("gaia_gov_controls", [row])
    assert governance._function(g, "mask", TRUCKS, "vin") == "gaia_demo.policies.gaia_mask_x"


def test_a_view_in_use_stays_where_dashboards_read_it(g: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    text = f"source: {TRUCKS}\ncomment: KPIs certified in GAIA\n"
    monkeypatch.setattr(g.publisher, "get_metric_view", lambda ref: text)
    assert view_ref(g, TRUCKS).asset_id.startswith("gaia_demo.metrics.")


def test_production_follows_the_test_tables(g: Any) -> None:
    from gaia.domain.pipelines import PipelineSpec

    spec = PipelineSpec(pipeline_id="p", name="n", subject_area="s", catalog="acme", schema_="dev")
    got = release.for_env(g, spec, "prod")
    assert (got.catalog, got.schema_) == ("acme", "live")


def _form(m) -> None:  # type: ignore[no-untyped-def]
    import streamlit as st

    from gaia.ui import build

    st.session_state.setdefault("np_loaded", m.project_id)
    st.session_state.setdefault("np_home", m.project_schema(m.project_id))
    place = build._where_created(m, "daily", ["acme.ops.trucks"], editing=True)
    st.text(f"kept: {place} / {m.said_place(place, ['acme.ops.trucks'])}")


def test_the_form_lets_people_choose_and_names_what_stays_behind(
    g: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    # the list is cached for the whole process, so another test's schemas could show here
    monkeypatch.setattr(screens, "_option_list", lambda kind, arg="": ["acme.curated", "acme.gold"])
    pid = _project(g)
    _built(g, pid, "acme.curated.daily")
    m = AppModel(g, N(name="a", groups=[]))  # type: ignore[arg-type]
    m.project_id = pid  # type: ignore[attr-defined]
    at = AppTest.from_function(_form, args=(m,)).run(timeout=60)
    assert not at.exception and not at.warning
    (field,) = [*at.selectbox, *at.text_input]
    assert field.value == "acme.curated"
    (field.set_value if hasattr(field, "set_value") else field.input)("acme.gold")
    for _ in range(3):  # the choice holds on later runs
        at.run(timeout=60)
        assert not at.exception
        assert at.text[0].value == "kept: acme.gold / acme.gold"
        assert "acme.curated.daily" in at.warning[0].value
    (field,) = [*at.selectbox, *at.text_input]
    field.set_value("acme.curated")
    for _ in range(3):
        at.run(timeout=60)
        assert at.text[0].value == "kept: acme.curated / acme.curated" and not at.warning
