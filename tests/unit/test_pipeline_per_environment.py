"""What is approved, tested, shown and put back is what runs, in each environment on its own."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from slice2_fakes import gaia

from gaia.adapters.local.pipelines import LocalPipelineOps
from gaia.domain import Actor
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.pipelines import (
    ColumnDef,
    Dataset,
    Expectation,
    Flow,
    PipelineSpec,
    UpdateStatus,
    ValidationResult,
)
from gaia.jobs import pipelines as jobs
from gaia.services import items
from gaia.services.pipelines import change, checks, draft, drift, governance, harvest, precheck, release
from gaia.services.quality import correct
from gaia.services.review import ReviewService
from gaia.ui import control

ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
PID, CODE = "pl:x", "pl:x:code"
OLD, NEW = "gaia_demo.legacy.orders", "gaia_demo.erp.orders"


class Ops(LocalPipelineOps):
    """Deploys for real into a folder. No Spark: a run ends the way the test says."""

    state = "COMPLETED"
    during: Any = None

    def validate(self, ref: Any) -> ValidationResult:
        return ValidationResult(ok=True, datasets=["orders"])

    def start_update(self, ref: Any, full_refresh: Any = None) -> str:
        if self.during:
            self.during()
        return "u1"

    def update_status(self, ref: Any, update_id: str) -> UpdateStatus:
        return UpdateStatus(update_id=update_id, state=self.state)  # type: ignore[arg-type]


class Tables:
    """The source tables that are there, with their columns."""

    def __init__(self, **cols: Any) -> None:
        self.there: dict[str, list[str]] = {}

    def describe(self, asset: AssetRef) -> TableSchema:
        cols = self.there[asset.asset_id]  # KeyError: the table was dropped
        return TableSchema(asset=asset, columns=[ColumnSchema(name=c, data_type="string") for c in cols])


@pytest.fixture()
def g(store: Any, tmp_path: Path) -> Any:
    ops = Ops(SimpleNamespace(spark=None, data_dir=tmp_path))  # type: ignore[arg-type]
    engine = SimpleNamespace(table_name=lambda a: a.asset_id, sql=lambda q: [])
    got = dataclasses.replace(gaia(store), pipeline_ops=ops, collector=Tables(), engine=engine)
    got.runtime = SimpleNamespace(trigger_job=lambda *a, **k: "r")
    got.cfg.pipelines.prod_schema = "gaia_demo.prod"
    role = {"principal": ADMIN.name, "principal_type": "user", "role": "admin", "scope_pattern": "*"}
    store.insert("gaia_roles", [{**role, "created_by": "t", "created_at": items.now()}])
    got.cfg.pipelines.prod_deploy = "gaia"
    return got


def spec(sql: str = "SELECT 1 AS id", source: str = "gaia_demo.dev.orders") -> PipelineSpec:
    return PipelineSpec(
        pipeline_id=PID,
        name="gaia_x",
        subject_area="X",
        catalog="gaia_demo",
        schema="dev",
        schedule="0 0 6 * * ?",
        project_ids=["p1"],
        datasets=[
            Dataset(name="stg_orders", layer="staging", kind="temp_view", sql=sql),
            Dataset(
                name="orders",
                layer="silver",
                kind="materialized_view",
                sql="SELECT * FROM {{stg_orders}}",
                target=source,
            ),
        ],
    )


def approve(g: Any, s: PipelineSpec) -> None:
    assert draft.save(g, s, actor="gaia:pipe-draft")
    ReviewService(g.store).approve("pipeline_artifact", CODE, ADMIN)


def release_it(g: Any, s: PipelineSpec) -> None:
    approve(g, s)
    assert release.deploy_dev(g, PID).ok
    assert release.promote(g, PID, ADMIN).action == "released"


def art(g: Any) -> dict[str, Any]:
    return items.get_current(g.store, "pipeline_artifact", CODE) or {}


# -- only what ran in dev goes to production ---------------------------------------------------------------
def test_a_test_without_writing_is_no_run_in_dev_also_after_the_drift_check(g: Any) -> None:
    draft.save(g, spec(), actor="x")
    release.validate(g, PID)
    ReviewService(g.store).approve("pipeline_artifact", CODE, ADMIN)
    stats = drift.check(g, PID)
    assert stats.drifted == [] and release.deployed(g, PID)["dev"].code_hash != art(g)["code_hash"]
    with pytest.raises(release.ReleaseError, match="let it run"):
        release.promote(g, PID, ADMIN)
    assert release.deploy_dev(g, PID).ok
    assert release.promote(g, PID, ADMIN).action == "released"


def test_the_record_of_the_run_counts_and_not_the_code_that_is_there(g: Any) -> None:
    approve(g, spec())
    release.validate(g, PID)
    ref = release.deployed(g, PID)["dev"]  # as the drift check wrote it before this was fixed
    release._remember(g, PID, ref.model_copy(update={"code_hash": art(g)["code_hash"]}))
    with pytest.raises(release.ReleaseError, match="let it run"):
        release.promote(g, PID, ADMIN)
    g.pipeline_ops.state = "FAILED"
    assert not release.deploy_dev(g, PID).ok
    with pytest.raises(release.ReleaseError, match="failed"):
        release.promote(g, PID, ADMIN)


def test_a_draft_tested_without_writing_is_no_hand_edit_in_dev(g: Any) -> None:
    release_it(g, spec())
    draft.save(g, spec("SELECT 2 AS id"), actor="x")
    release.validate(g, PID)
    assert drift.check(g, PID).drifted == [] and drift.open_events(g, PID) == []


def test_a_run_in_dev_is_written_on_the_version_that_ran(g: Any) -> None:
    approve(g, spec())
    g.pipeline_ops.during = lambda: draft.save(g, spec("SELECT 2 AS id"), actor="x")
    assert release.deploy_dev(g, PID).ok
    first, second = items.history(g.store, "pipeline_artifact", CODE)
    assert items.loads(first["validation_report_json"], {})["first_run"]["state"] == "COMPLETED"
    assert items.loads(second["validation_report_json"], {}) == {}


def _edit(g: Any, env: str) -> None:
    ref = release.deployed(g, PID)[env]
    f = next((g.pipeline_ops._dir(ref.platform_id) / "files" / "transformations").rglob("orders.sql"))
    f.write_text(f.read_text() + "\n-- by hand\n")


def test_an_edit_that_is_kept_runs_in_dev_before_it_is_released(g: Any) -> None:
    release_it(g, spec())
    _edit(g, "dev")
    assert drift.check(g, PID).drifted == ["dev"]
    (ev,) = drift.open_events(g, PID)
    drift.keep(g, ev["drift_id"], ADMIN)
    assert items.loads(art(g)["validation_report_json"], {}) == {}
    with pytest.raises(release.ReleaseError, match="let it run"):
        release.promote(g, PID, ADMIN)


def test_keeping_an_edit_never_replaces_a_version_that_waits(g: Any) -> None:
    release_it(g, spec())
    draft.save(g, spec("SELECT 2 AS id"), actor="x")
    _edit(g, "prod")
    drift.check(g, PID)
    (ev,) = drift.open_events(g, PID)
    with pytest.raises(release.ReleaseError, match="waiting for a decision"):
        drift.keep(g, ev["drift_id"], ADMIN)
    ReviewService(g.store).reject("pipeline_artifact", CODE, ADMIN, reason="no")
    drift.keep(g, ev["drift_id"], ADMIN)
    # code of version 1, so its tables and steps are those of version 1
    assert int(art(g)["pipeline_version"]) == 1
    assert "SELECT 1" in str(draft.running_spec(g, PID, "prod").dataset("stg_orders").sql)
    assert "SELECT 1" in str(release.spec_for(g, PID, art(g)).dataset("stg_orders").sql)


# -- pull requests -----------------------------------------------------------------------------------------
class Git:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.state = "open"

    def open_pull_request(
        self, branch: str, base: str, files: dict[str, str], title: str, body: str, delete: Any = ()
    ) -> str:
        self.files, self.state = files, "open"
        return f"https://git.example/{branch}"

    def pull_request_state(self, url: str) -> tuple[str, str]:
        return self.state, "sha"

    def files_at(self, sha: str, folder: str) -> dict[str, str]:
        return {k.removeprefix(f"{folder}/"): v for k, v in self.files.items()}


def _prod(g: Any) -> list[str]:
    rows = g.store.select("gaia_pipeline_deployments", {"pipeline_id": PID, "env": "prod"})
    return [str(r["release_state"]) for r in sorted(rows, key=lambda r: str(r["deployed_at"]))]


def _pull_request(g: Any, s: PipelineSpec, mode: str = "git_then_gaia") -> Git:
    git = g.extras["git_ops"] = Git()
    g.cfg.pipelines.prod_deploy = mode
    approve(g, s)
    assert release.deploy_dev(g, PID).ok
    assert release.promote(g, PID, ADMIN).action == "pr_opened"
    return git


def _settle(g: Any) -> None:
    rs = ReviewService(g.store)
    if (items.get_current(g.store, "pipeline", PID) or {})["status"] in items.WAITING:
        rs.approve("pipeline", PID, ADMIN)


def test_the_dev_target_of_a_pull_request_never_writes_to_production(g: Any) -> None:
    git = _pull_request(g, spec())
    text = next(v for k, v in git.files.items() if k.endswith("databricks.yml"))
    targets = yaml.safe_load(text)["targets"]
    assert targets["dev"]["variables"]["schema"] == "dev"
    assert targets["prod"]["variables"]["schema"] == "prod"


def test_an_open_pull_request_is_not_released_because_the_old_version_still_runs(g: Any) -> None:
    release_it(g, spec())
    _settle(g)
    git = _pull_request(g, spec("SELECT 2 AS id"))
    assert drift.check(g, PID).drifted == []
    assert _prod(g) == ["released", "pending"]
    git.state = "merged"
    assert release.sync_release(g, PID).action == "released"
    assert draft.running_spec(g, PID, "prod").datasets[0].sql == "SELECT 2 AS id"


def test_code_whose_release_was_approved_is_no_hand_edit_when_cicd_deploys_it_late(g: Any) -> None:
    release_it(g, spec())
    _pull_request(g, spec("SELECT 2 AS id"), "git")
    merged = art(g)
    approve(g, spec("SELECT 3 AS id"))
    home = release.spec_for(g, PID, merged)
    g.pipeline_ops.deploy(release.for_env(g, home, "prod"), release._bundle(g, home, merged), "prod")
    got = drift.check(g, PID)
    assert "prod" not in got.drifted and _prod(g) == ["released", "released"]
    assert release.deployed(g, PID)["prod"].code_hash == merged["code_hash"]


def test_a_merge_never_deploys_a_version_that_was_approved_after_it(g: Any) -> None:
    git = _pull_request(g, spec())
    _settle(g)
    approve(g, spec("SELECT 2 AS id"))
    git.state = "merged"
    got = release.sync_release(g, PID)
    assert got.action == "refused" and "newer version" in got.messages[0]
    assert "prod" not in release.deployed(g, PID)


def test_nothing_that_was_reopened_goes_out_with_the_merge(g: Any) -> None:
    git = _pull_request(g, spec())
    git.state = "merged"
    got = release.sync_release(g, PID)
    assert got.action == "refused" and "Decide the schedule first" in got.messages[0]


# -- the check of the sources before a run -----------------------------------------------------------------
def _mapping(g: Any, ref: str) -> None:
    prev = items.get_current(g.store, "mapping", "p1:id")
    row = {
        "mapping_id": "p1:id",
        "project_id": "p1",
        "target_entity": "orders",
        "target_column": "id",
        "source_refs_json": items.dumps([ref]),
        "transform_type": "direct",
        "transform_expr": "orders." + ref.rsplit(".", 1)[-1],
        "status": "proposed",
        "confidence": 0.9,
        "evidence_json": "[]",
        "proposed_by": "ai:x",
        "proposed_at": items.now(),
        "assigned_role": "engineer",
    }
    items.add_version(
        g.store, "mapping", prev, row, actor="x", actor_type=items.ActorType.SERVICE, action="propose:mapping"
    )
    ReviewService(g.store).approve("mapping", "p1:id", ADMIN)


def _reads(table: str, col: str = "order_id") -> PipelineSpec:
    name = ".".join(f"`{p}`" for p in table.split("."))
    return spec(f"SELECT orders.{col} AS id FROM {name} AS orders")


@pytest.fixture()
def moved(g: Any, monkeypatch: Any) -> Any:
    """The mapping read the legacy table first, and the new one since."""
    monkeypatch.setattr(draft, "mapping_moved", lambda *a: False)
    g.store.insert(
        "gaia_map_projects",
        [
            {
                "project_id": "p1",
                "name": "orders",
                "target_model_yaml": "target: orders\ncolumns:\n  - {name: id, type: string, business_key: true}\n",
                "sources_json": items.dumps([NEW]),
                "status": "active",
                "created_by": "x",
                "created_at": items.now(),
                "updated_at": items.now(),
            }
        ],
    )
    _mapping(g, f"{OLD}.order_id")
    _mapping(g, f"{NEW}.order_id")
    g.collector.there = {NEW: ["order_id"]}
    return g


def test_a_table_that_production_no_longer_reads_can_go(moved: Any) -> None:
    g = moved
    release_it(g, _reads(NEW))
    got = precheck.precheck(g, PID)
    assert got.ok and got.paused == []
    assert release.run_now(g, PID, ADMIN).ok


def test_a_column_that_production_reads_is_missed_also_when_a_newer_version_waits(moved: Any) -> None:
    g = moved
    release_it(g, _reads(OLD))
    draft.save(g, _reads(NEW), actor="x")
    got = precheck.precheck(g, PID)
    assert got.blocked == {OLD: ["order_id"]} and "prod" in got.paused
    with pytest.raises(release.ReleaseError, match=r"legacy\.orders"):
        release.run_now(g, PID, ADMIN)
    with pytest.raises(SystemExit):
        jobs.job_precheck(g, pipeline=PID)


def test_what_only_dev_misses_does_not_stop_production(moved: Any) -> None:
    g = moved
    release_it(g, _reads(NEW))
    approve(g, _reads(OLD))
    assert release.deploy_dev(g, PID).ok
    got = precheck.precheck(g, PID)
    assert not got.ok and got.paused == ["dev"]
    assert release.run_now(g, PID, ADMIN).ok
    jobs.job_precheck(g, pipeline=PID)
    assert precheck.unpause(g, PID, actor=ADMIN.name) == ["prod"]


def test_the_corrected_copy_counts_as_its_table(moved: Any, monkeypatch: Any) -> None:
    copy = "gaia_demo.gaia.orders_corrected"
    monkeypatch.setattr(correct, "corrected_row", lambda g, a: {"target_object": copy} if a == NEW else None)
    assert precheck.running_columns(moved, _reads(copy)) == {NEW: {"order_id": "orders"}}


@pytest.mark.parametrize(
    ("sql", "a", "b"),
    [
        ("SELECT o.id, p.st FROM `c`.`s`.`a` AS o JOIN `c`.`s`.`b` AS p ON o.k = p.k", {"id", "k"}, {"st", "k"}),
        ("SELECT o.id FROM STREAM(`c`.`s`.`a`) AS o JOIN `c`.`s`.`b` AS p USING (k)", {"id", "k"}, {"k"}),
        ("SELECT t.id FROM (SELECT * FROM `c`.`s`.`a` AS x WHERE x.d > 1) AS t CROSS JOIN `c`.`s`.`b` b", {"id", "d"}, set()),
        ("WITH w AS (SELECT * FROM c.s.a) SELECT q.id FROM w AS q JOIN c.s.b AS p ON p.k = q.j", {"id", "j"}, {"k"}),
        ("SELECT id FROM c.s.a AS o JOIN c.s.b AS p ON o.k = p.k", {"id", "k"}, {"id", "k"}),
        ("SELECT o.addr.city FROM c.s.a AS o, c.s.b AS p", {"o", "addr", "city"}, set()),
        ("SELECT )( id FROM c.s.a AS o, c.s.b AS p", {"id"}, {"id"}),
    ],
)  # fmt: skip
def test_a_column_counts_for_the_table_its_alias_stands_for(sql: str, a: set[str], b: set[str]) -> None:
    got = precheck._reads(sql, ["c.s.a", "c.s.b"])
    assert a <= got["c.s.a"] and b <= got["c.s.b"]
    if "SELECT )(" not in sql:
        assert not ({"st", "id"} - b) & got["c.s.b"]


# -- the checks after a run --------------------------------------------------------------------------------
def test_the_checks_after_a_run_look_at_the_tables_of_that_environment(g: Any, monkeypatch: Any) -> None:
    looked: list[str] = []
    tagged: list[tuple[str, str]] = []

    def evaluate(g: Any, asset: Any, run: str, *, table: str, only: Any) -> Any:
        looked.append(f"{table} {sorted(only)}")
        return SimpleNamespace(results=[])

    monkeypatch.setattr(checks, "evaluate_and_record", evaluate)
    monkeypatch.setattr(
        governance, "apply", lambda g, s, uid, env: tagged.append((env, str(s.datasets[0].sql))) or []
    )
    one = spec()
    one.post_update_rules = ["r1"]
    release_it(g, one)
    two = spec("SELECT 2 AS id")
    two.post_update_rules = ["r2"]
    draft.save(g, two, actor="x")  # waits: it isn't what ran
    checks.post_update(g, PID, "job-1")
    assert looked == ["gaia_demo.prod.orders ['r1']"]
    assert sorted(tagged) == [("dev", "SELECT 1 AS id"), ("prod", "SELECT 1 AS id")]
    looked.clear()
    g.store.insert("gaia_pipeline_runs", [{"run_id": harvest.run_id("dev", "u9"), "pipeline_id": PID, "env": "dev", "update_id": "u9"}])  # fmt: skip
    checks.post_update(g, PID, "u9")
    assert looked == ["gaia_demo.dev.orders ['r1']"]


# -- rows that are kept aside ------------------------------------------------------------------------------
def _stream(action: str | None, expr: str = "s = 'A'") -> PipelineSpec:
    s = spec("SELECT * FROM STREAM(`gaia_demo`.`erp`.`orders`) AS orders")
    d = s.dataset("orders")
    d.kind, d.sql = "streaming_table", None
    d.flows = [Flow(name="f", sql="SELECT * FROM {{stream:stg_orders}}")]
    d.columns = [ColumnDef(name="id", type="string")]
    if action:
        d.expectations = [Expectation(name="st", expr=expr, action=action, description="Status is A")]  # type: ignore[arg-type]
    return s


@pytest.mark.parametrize("new", [_stream("warn"), _stream(None), _stream("quarantine", "s IN ('A', 'B')")])
def test_a_stream_does_not_load_rows_again(new: PipelineSpec) -> None:
    (said,) = [x for x in change.classify(_stream("quarantine"), new).reasons if "Status is A" in x]
    assert "new rows that it keeps out today can load" in said
    assert "Rows that are kept aside already stay that way until the table is rebuilt" in said


def test_a_stopped_stream_reads_its_rows_again() -> None:
    said = change.classify(_stream("fail"), _stream("warn")).reasons
    assert any("are a reason to stop the load today, and will load" in x for x in said)


def test_another_formula_only_fills_the_new_rows_of_a_stream() -> None:
    def fills(expr: str) -> PipelineSpec:
        s = _stream(None)
        s.dataset("stg_orders").sql = f"SELECT {expr} AS s FROM STREAM(`gaia_demo`.`erp`.`orders`) AS orders"
        return s

    said = change.classify(fills("orders.s"), fills("UPPER(orders.s)")).reasons
    assert any("only rows that arrive from now on" in x for x in said), said
    again = change.classify(spec("SELECT o.a AS s FROM c.s.t AS o"), spec("SELECT o.b AS s FROM c.s.t AS o"))
    assert again.reasons and not any("from now on" in x for x in again.reasons)  # rebuilt on every run


def test_the_page_says_that_rows_of_a_stream_stay_aside(g: Any) -> None:
    ((t, part),) = governance.rows_back(g, _stream("quarantine"), _stream("warn"))
    assert t.streaming and "stay aside until the table is rebuilt" in part.why
    seen = SimpleNamespace(total=3, rows=[{}])
    stays = control._back_words([{"of": "c.s.orders", "seen": seen, "stays": True}])
    assert "3 rows of orders" in stays and "stay aside" in stays and "Rebuild a table" in stays
    assert "would be loaded" not in stays
    both = control._back_words(
        [{"of": "c.s.orders", "seen": seen, "stays": True}, {"of": "c.s.trips", "seen": seen, "stays": False}]
    )
    assert "3 rows of trips that production keeps aside now would be loaded" in both and "stay aside" in both


def test_rows_kept_aside_stay_masked_when_a_newer_mapping_waits_or_reads_something_else(g: Any) -> None:
    class Tagged:
        def describe(self, asset: AssetRef) -> TableSchema:
            tags = {"pii": "email"}
            cols = [
                ColumnSchema(name="a", data_type="string", tags=tags),
                ColumnSchema(name="b", data_type="string"),
            ]
            return TableSchema(asset=asset, columns=cols)

    g.collector = Tagged()
    release_it(g, _stream("quarantine"))
    base = {"mapping_id": "m", "project_id": "p1", "target_column": "id", "transform_type": "direct"}
    was = {**base, "source_refs_json": json.dumps([f"{NEW}.a"]), "status": "approved", "version": 1}
    now = {**base, "source_refs_json": json.dumps([f"{NEW}.b"]), "is_current": True, "version": 2}
    for status in ("proposed", "approved"):
        g.store.update("gaia_mappings", {"project_id": "gone"}, {"mapping_id": "m"})
        g.store.insert(
            "gaia_mappings",
            [{**was, "is_current": False, "reviewed_at": items.now()}, {**now, "status": status}],
        )
        table = "gaia_demo.prod.orders_quarantine"
        assert "id" in governance.old_rows(g, PID, table, "2026-01-01").personal
    draft.save(g, spec(), actor="x")  # a version without that check waits: the rows are there all the same
    assert "id" in governance.old_rows(g, PID, table, "2026-01-01").personal


def test_a_table_only_a_waiting_version_has_is_not_said_to_be_loaded(g: Any) -> None:
    """Production ran version 2, and the page said that the pipeline keeps a table loaded that only version 6 had."""
    from gaia.ui.model import AppModel

    def loads(project: str) -> bool:
        return bool(AppModel.runs_in_production.__wrapped__(SimpleNamespace(g=g), PID, project))  # type: ignore[attr-defined]

    first = spec()
    first.project_ids = ["old"]
    release_it(g, first)
    newer = spec("SELECT 2 AS id")
    newer.project_ids = ["old", "new"]
    draft.save(g, newer, actor="x")
    assert loads("old") and not loads("new")
    row = items.get_current(g.store, "pipeline", PID) or {}
    ref = items.loads(row["deployed_json"], {})
    ref["prod"]["code_hash"] = "deployed before Gaia kept its code"
    items.set_fields(g.store, "pipeline", row, {"deployed_json": items.dumps(ref)}, actor="x", action="test")
    assert not loads("new")
