"""What runs is exactly the approved version: no file of an earlier one stays behind, and nobody else's is touched."""

from __future__ import annotations

import base64
from types import SimpleNamespace as N
from typing import Any

import pytest
from databricks.sdk.service.workspace import ObjectType
from test_pipeline_per_environment import ADMIN, CODE, PID, _edit, _settle, approve, art, release_it
from test_pipeline_per_environment import g as g
from test_pipeline_per_environment import spec as one_table

from gaia.adapters.databricks.pipelines import DatabricksPipelineOps
from gaia.domain import Actor
from gaia.domain.pipelines import Dataset, Expectation, PipelineSpec
from gaia.services import items
from gaia.services.pipelines import draft, drift, release, render
from gaia.services.review import ReviewService


class Workspace:
    """A workspace that keeps files, and the settings of the pipelines made in it."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.specs: dict[str, dict[str, Any]] = {}
        self.workspace = N(
            mkdirs=lambda p: None,
            import_=lambda p, content, format, overwrite: self.files.update(
                {p: base64.b64decode(content).decode()}
            ),
            list=self._list,
            export=lambda p, format: N(content=base64.b64encode(self.files[p].encode()).decode()),
            delete=lambda p, recursive=False: self.files.pop(p),
        )
        self.pipelines = N(
            list_pipelines=lambda filter: [N(name=s["name"], pipeline_id=i) for i, s in self.specs.items()]
        )
        self.jobs = N(list=lambda name: [], create=lambda **k: N(job_id=1), reset=lambda *a: None)
        self.schemas = N(get=lambda n: n)
        self.api_client = N(do=self._do)

    def _list(self, folder: str) -> list[Any]:
        below = {p[len(folder) + 1 :] for p in self.files if p.startswith(f"{folder}/")}
        dirs = {x.split("/")[0] for x in below if "/" in x}
        return [N(path=f"{folder}/{x}", object_type=ObjectType.DIRECTORY) for x in dirs] + [
            N(path=f"{folder}/{x}", object_type=ObjectType.FILE) for x in below if "/" not in x
        ]

    def _do(self, method: str, path: str, body: Any = None) -> Any:
        if method == "GET":
            return {"spec": self.specs[path.rsplit("/", 1)[1]]}
        self.specs["p1"] = body
        return {"pipeline_id": "p1"}


def spec(*tables: str) -> PipelineSpec:
    s = one_table()
    s.datasets = [
        Dataset(name=t, layer="silver", kind="materialized_view", sql="SELECT 1 AS id", target=f"a.b.{t}")
        for t in tables
    ]
    return s


def files(s: PipelineSpec, version: int = 1) -> dict[str, str]:
    return {".gaia/spec.json": s.model_dump_json(by_alias=True), **render.files(s, draft.header(s, version))}


ROOT = "/Shared/gaia/x/dev"
ORDERS, VISITS = "transformations/silver/orders.sql", "transformations/silver/visits.sql"


def _deployed(w: Workspace, *tables: str) -> Any:
    ops = DatabricksPipelineOps(w, "/Shared/gaia")
    return ops, ops.deploy(spec(*tables), files(spec(*tables)), "dev", earlier=[ORDERS, VISITS])


def test_a_table_that_left_the_version_is_not_loaded_any_more() -> None:
    w = Workspace()
    _deployed(w, "orders", "visits")
    assert f"{ROOT}/{VISITS}" in w.files
    ops, ref = _deployed(w, "orders")
    assert sorted(ops.current_spec(ref)[1]) == [ORDERS] and f"{ROOT}/{VISITS}" not in w.files
    assert ref.others == [] and w.specs["p1"]["libraries"] == [
        {"glob": {"include": f"{ROOT}/transformations/**"}}
    ]


def test_a_file_somebody_else_put_there_stays_and_does_not_run() -> None:
    w = Workspace()
    ops, _ = _deployed(w, "orders", "visits")
    mine = {
        f"{ROOT}/transformations/mine.sql": "CREATE OR REFRESH MATERIALIZED VIEW mine AS SELECT 1",
        # somebody's copy of a file of Gaia: it still has the first line
        f"{ROOT}/transformations/silver/copy.sql": w.files[f"{ROOT}/{ORDERS}"],
        f"{ROOT}/notes/todo.md": "ask Ana",
    }
    w.files |= mine
    ops, ref = _deployed(w, "orders")
    assert {k: w.files.get(k) for k in mine} == mine and f"{ROOT}/{VISITS}" not in w.files
    assert ref.others == ["notes/todo.md", "transformations/mine.sql", "transformations/silver/copy.sql"]
    assert w.specs["p1"]["libraries"] == [{"glob": {"include": f"{ROOT}/{ORDERS}"}}]
    assert sorted(ops.current_spec(ref)[1]) == ["notes/todo.md", ORDERS]


def test_dev_only_passes_when_exactly_this_version_is_there(g: Any, monkeypatch: Any) -> None:
    approve(g, one_table())
    real = g.pipeline_ops.current_spec
    monkeypatch.setattr(
        g.pipeline_ops,
        "current_spec",
        lambda ref: (real(ref)[0], {**real(ref)[1], "transformations/silver/visits.sql": "SELECT 1"}),
    )
    with pytest.raises(release.ReleaseError, match=r"isn't exactly this version.*visits\.sql"):
        release.deploy_dev(g, PID)
    assert "first_run" not in items.loads(art(g)["validation_report_json"], {})
    assert release.not_run_in_dev(g, PID, art(g))


def _two(g: Any) -> PipelineSpec:
    s = one_table()
    s.datasets.append(
        Dataset(name="visits", layer="silver", kind="materialized_view", sql="SELECT 1 AS id", target="a.b.v")
    )
    return s


def _take_out(g: Any) -> None:
    """The version without the table: a table that goes is a breaking change, so two people approve it."""
    approve(g, one_table())
    assert art(g)["change_class"] == "breaking"
    other = Actor(name="ana@insightglobal.example", groups=ADMIN.groups)
    role = {"principal": other.name, "principal_type": "user", "role": "admin", "scope_pattern": "*"}
    g.store.insert("gaia_roles", [{**role, "created_by": "t", "created_at": items.now()}])
    ReviewService(g.store).approve("pipeline_artifact", CODE, other)
    assert release.deploy_dev(g, PID).ok


def test_dev_and_production_lose_the_file_and_no_drift_is_left(g: Any) -> None:
    release_it(g, _two(g))
    _take_out(g)
    assert release.promote(g, PID, ADMIN).action == "released"
    for env in ("dev", "prod"):
        there = g.pipeline_ops.current_spec(release.deployed(g, PID)[env])[1]
        assert ORDERS in there and VISITS not in there
    assert drift.check(g, PID).drifted == []


def test_restore_says_nothing_ran_that_is_not_ours(g: Any) -> None:
    """An edit is put back; a file that somebody added stays in the folder, and isn't part of the pipeline."""
    release_it(g, one_table())
    _edit(g, "prod")
    added = g.pipeline_ops._dir(release.deployed(g, PID)["prod"].platform_id) / "files/transformations/m.sql"
    added.write_text("SELECT 2")
    drift.check(g, PID)
    (ev,) = drift.open_events(g, PID)
    drift.restore(g, ev["drift_id"], ADMIN)
    assert added.exists() and release.deployed(g, PID)["prod"].others == ["transformations/m.sql"]
    assert drift.check(g, PID).drifted == []


def test_the_pull_request_takes_out_what_an_earlier_version_left(g: Any) -> None:
    release_it(g, _two(g))
    _settle(g)
    git = g.extras["git_ops"] = _Repo(release._bundle(g, _two(g), art(g)))
    g.cfg.pipelines.prod_deploy = "git"
    _take_out(g)
    assert release.promote(g, PID, ADMIN).action == "pr_opened"
    assert git.deleted == [f"pipelines/x/{VISITS}"]


class _Repo:
    def __init__(self, there: dict[str, str]) -> None:
        self.there = {**there, "transformations/mine.sql": "SELECT 1"}
        self.deleted: list[str] = []

    def files_at(self, ref: str, folder: str) -> dict[str, str]:
        return self.there

    def open_pull_request(self, *a: Any, delete: Any = ()) -> str:
        self.deleted = list(delete)
        return "https://git.example/1"


# -- labels ------------------------------------------------------------------------------------------------
def _aside_table(g: Any) -> PipelineSpec:
    s = one_table()
    s.dataset("orders").expectations = [
        Expectation(name="id_there", expr="id IS NOT NULL", action="quarantine")
    ]
    return s


def _relabel(monkeypatch: Any, *swaps: tuple[str, str]) -> None:
    real = render.files

    def changed(*a: Any) -> dict[str, str]:
        out = real(*a)
        for old, new in swaps:
            assert any(old in v for v in out.values())
            out = {k: v.replace(old, new) for k, v in out.items()}
        return out

    monkeypatch.setattr(draft.render, "files", changed)


def test_a_renamed_label_does_not_ask_anyone_to_review_again(g: Any, monkeypatch: Any) -> None:
    release_it(g, _aside_table(g))
    was = art(g)["version"]
    _relabel(
        monkeypatch, ("'gaia.sensitive' = 'true'", "'gaia.phi' = 'yes'"), ("\nFROM", "\n-- a note\nFROM")
    )
    assert not draft.save(g, _aside_table(g), actor="gaia:pipe-draft")
    assert art(g)["version"] == was and art(g)["status"] == "approved"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "'delta.deletedFileRetentionDuration' = 'interval 30 days'",
            "'delta.deletedFileRetentionDuration' = '1'",
        ),
        ("id IS NOT NULL", "id IS NULL"),
    ],
)
def test_a_setting_or_a_statement_still_does(g: Any, monkeypatch: Any, old: str, new: str) -> None:
    release_it(g, _aside_table(g))
    _relabel(monkeypatch, (old, new))
    assert draft.save(g, _aside_table(g), actor="gaia:pipe-draft")
    assert art(g)["status"] == "proposed"


def test_what_counts_in_the_code() -> None:
    def same(a: str, b: str) -> bool:
        return draft.substance({"x.sql": a}) == draft.substance({"x.sql": b})

    assert same("SELECT 1 -- one", "SELECT 1  -- two")
    assert not same("SELECT '-- one'", "SELECT '-- two'") and not same("SELECT a # 1", "SELECT a # 2")
    tag = "ALTER TABLE t ALTER COLUMN `a` SET TAGS ('gaia_phi' = 'true');"
    assert same(tag, tag.replace("gaia_phi", "gaia_sensitive")) and not same(tag, "")
    assert not same(tag, tag.replace("`a`", "`b`")) and not same(tag, tag.replace("gaia_phi", "team"))
