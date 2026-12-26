"""Found by reading the code before it went live: a locked table that couldn't be rebuilt, files that stopped every
deploy, comparisons through a mask, and edits that a release replaced without a word."""

from __future__ import annotations

import base64
from types import SimpleNamespace as N
from typing import Any

import pytest
import test_written_is_recorded as W
from databricks.sdk.errors import DatabricksError
from test_pipeline_exact_version import ORDERS, ROOT, Workspace
from test_pipeline_per_environment import ADMIN, PID, _edit, approve, art, release_it
from test_pipeline_per_environment import g as g
from test_pipeline_per_environment import spec as one_table
from test_written_is_recorded import g as catalog

from gaia.adapters.databricks.pipelines import DatabricksPipelineOps
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.governance import FilterState, MaskState, TableState
from gaia.domain.pipelines import RESET_ALLOWED, ColumnDef, Dataset, PipelineSpec, UpdateStatus
from gaia.services import items, publish
from gaia.services.pipelines import before, draft, drift, hidden, rebuild, release, requests
from gaia.services.publish import PublishStats
from gaia.services.review import ReviewService
from gaia.ui import control

__all__ = ["catalog"]


# -- a table whose history is protected --------------------------------------------------------------------
def _locked() -> PipelineSpec:
    s = one_table()
    for name in ("history", "ledger"):
        s.datasets.append(
            Dataset(name=name, layer="silver", kind="materialized_view", sql="SELECT 1 AS id",
                    target=f"a.b.{name}", properties={RESET_ALLOWED: "false"})
        )  # fmt: skip
    return s


@pytest.fixture()
def dbx(g: Any) -> Any:
    """Gaia with the real adapter, on a workspace that keeps the files."""
    w = Workspace()
    ops = DatabricksPipelineOps(w, "/Shared/gaia")
    ops.update_status = lambda ref, uid: UpdateStatus(update_id=uid, state=g.extras["ends"])  # type: ignore[method-assign]
    ops.events = lambda ref, since=None: []  # type: ignore[method-assign]
    g.extras |= {"w": w, "ran": [], "ends": "COMPLETED"}
    path = f"{ROOT}/transformations/silver/%s.sql"

    def start(pid: str, full_refresh_selection: Any = None, **kw: Any) -> Any:
        lock = {t: "'false'" in w.files[path % t] for t in ("history", "ledger")}
        g.extras["ran"].append((full_refresh_selection, lock))
        if g.extras["ends"] == "crash":
            raise RuntimeError("no compute")
        return N(update_id="u1")

    w.pipelines.start_update = start
    g.pipeline_ops = ops
    g.extras["lock"] = lambda t: "'pipelines.reset.allowed' = 'false'" in w.files[path % t]
    return g


@pytest.mark.parametrize("ends", ["COMPLETED", "FAILED", "crash"])
def test_an_approved_rebuild_unlocks_that_table_for_that_run_only(dbx: Any, ends: str) -> None:
    g = dbx
    approve(g, _locked())
    assert release.deploy_dev(g, PID).ok
    release.approve_full_refresh(g, PID, ["history"], ADMIN, note="copied")
    g.extras["ends"] = ends
    if ends == "crash":
        with pytest.raises(RuntimeError):
            release.full_refresh(g, PID, ["history"], ADMIN)
    else:
        assert release.full_refresh(g, PID, ["history"], ADMIN).ok is (ends == "COMPLETED")
    assert g.extras["ran"][-1] == (["history"], {"history": False, "ledger": True})
    assert g.extras["lock"]("history") and g.extras["lock"]("ledger")
    there, _ = g.pipeline_ops.current_spec(release.deployed(g, PID)["dev"])
    assert not there.dataset("history").resettable() and not there.dataset("ledger").resettable()
    assert drift.check(g, PID).drifted == []
    with pytest.raises(release.ReleaseError, match="used once"):
        release.full_refresh(g, PID, ["history"], ADMIN)


def test_the_local_stand_in_goes_by_the_files_too(g: Any) -> None:
    from gaia.adapters.local.pipelines import LocalPipelineOps
    from gaia.domain.pipelines import FullRefreshRefused

    s, free = _locked(), _locked()
    free.dataset("history").properties[RESET_ALLOWED] = "true"
    code = draft.render.files(s, draft.header(s, 1))
    ref = g.pipeline_ops.deploy(free, {**code, ".gaia/spec.json": s.model_dump_json(by_alias=True)}, "dev")
    assert not g.pipeline_ops.current_spec(ref)[0].dataset("history").resettable()
    ref = g.pipeline_ops.deploy(free, {**code, ".gaia/spec.json": free.model_dump_json(by_alias=True)}, "dev")
    with pytest.raises(FullRefreshRefused):  # the code still has the lock
        LocalPipelineOps.start_update(g.pipeline_ops, ref, ["history"])


# -- files that aren't Gaia's --------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["governance/mine.sql", "tasks/mine.sql", "notes/logo.png", "notes/too.big", "transformations/logo.png"])  # fmt: skip
def test_somebody_elses_file_stops_nothing(dbx: Any, path: str) -> None:
    g, w = dbx, dbx.extras["w"]
    approve(g, one_table())
    w.files |= {f"{ROOT}/{ORDERS.replace('orders', x)}": "" for x in ("history", "ledger")}  # for ``start``
    real, theirs = w.workspace.export, f"{ROOT}/{path}"
    w.files[theirs] = "x"
    png = N(content=base64.b64encode(b"\x89PNG\xff\xfe").decode())

    def export(p: str, format: Any) -> Any:
        if p == theirs and path.endswith(".big"):
            raise DatabricksError("this can't be exported")
        return png if p == theirs else real(p, format)

    w.workspace.export = export
    out = release.deploy_dev(g, PID)
    assert out.ok and path in " ".join(out.messages) and theirs in w.files
    assert drift.check(g, PID).drifted == []


# -- masks -------------------------------------------------------------------------------------------------
def _by(key: str, expr: str, kind: Any = "streaming_table") -> PipelineSpec:
    s = one_table(f"SELECT o.email AS email, {expr} AS amt FROM gaia_demo.erp.orders AS o")
    d = s.datasets[-1]
    d.kind, d.keys = kind, [key]
    d.columns = [ColumnDef(name="email", type="string"), ColumnDef(name="amt", type="int")]
    return s


def _masked(g: Any, table: str, column: str, row_filter: bool = False) -> list[str]:
    """What is asked of the tables, with a mask on one column of one of them."""
    ran: list[str] = []

    def states(assets: list[AssetRef]) -> Any:
        out = {}
        for a in assets:
            st = out[a.asset_id.lower()] = TableState(asset_id=a.asset_id)
            if a.asset_id == table:
                st.masks = {column: MaskState(function="a.b.f")} if not row_filter else {}
                st.row_filter = FilterState(function="a.b.f") if row_filter else None
        return out, {}

    def sql(q: str) -> list[dict[str, Any]]:
        ran.append(q)
        return [{"n": 9, "c0": 4}] if "COUNT(*)" in q else []

    g.governance_ops = N(states=states)
    g.pipeline_ops.engine.catalog = "gaia_demo"
    g.collector = N(
        describe=lambda a: TableSchema(
            asset=a, columns=[ColumnSchema(name=c, data_type="string") for c in ("email", "amt")]
        )
    )
    g.engine = N(
        catalog="gaia_demo",
        sql=sql,
        table_exists=lambda a: a.table == "orders",
        table_name=lambda a: a.asset_id,
    )
    return ran


@pytest.mark.parametrize("table", ["gaia_demo.prod.orders", "gaia_demo.dev.orders"])
def test_values_are_not_compared_by_a_masked_key(g: Any, monkeypatch: Any, table: str) -> None:
    monkeypatch.setattr(
        before, "_versions", lambda *a: tuple(_by("email", x, "auto_cdc_snapshot") for x in ("o.a", "o.b"))
    )
    ran = _masked(g, table, "email")
    (x,) = before.changing(g, PID)
    assert ran == [] and x.why_not == "email in orders is masked for Gaia too"


def test_values_are_compared_when_the_mask_is_on_another_column(g: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(
        before, "_versions", lambda *a: tuple(_by("email", x, "auto_cdc_snapshot") for x in ("o.a", "o.b"))
    )
    _masked(g, "gaia_demo.prod.orders", "phone")
    assert [(x.column, x.rows, x.of, x.why_not) for x in before.changing(g, PID)] == [("amt", 4, 9, "")]


@pytest.mark.parametrize("table", ["gaia_demo.prod.orders", "gaia_demo.erp.orders"])
def test_a_rebuild_is_not_compared_by_a_masked_key(g: Any, table: str) -> None:
    s = release.for_env(g, _by("email", "o.a"), "prod")
    _masked(g, table, "email")
    (x,) = rebuild.losses(g, s, ["orders"], "prod")
    assert x.parts == [] and x.why_not == "email in orders is masked for Gaia too"
    _masked(g, table, "email", row_filter=True)
    assert "row filter" in rebuild.losses(g, s, ["orders"], "prod")[0].why_not
    _masked(g, table, "a")  # it is only shown, not compared
    (x,) = rebuild.losses(g, s, ["orders"], "prod")
    assert x.why_not == "" and x.parts


def test_what_decides_goes_through_the_steps_of_a_query() -> None:
    import sqlglot

    sql = """WITH a AS (SELECT upper(t.mail) AS k, t.phone AS p FROM c.s.t AS t WHERE t.kind = 'x')
             SELECT q.k, q.p FROM (SELECT * , ROW_NUMBER() OVER (PARTITION BY k ORDER BY at) AS n FROM a) q WHERE n = 1"""
    got = hidden.deciding(sqlglot.parse_one(sql, read="databricks"), ["k"])
    assert {"k", "mail", "kind", "at", "n"} <= got and not got & {"phone", "p"}


def test_the_window_says_what_it_cannot_compare_beside_what_it_counted() -> None:
    gone = [N(rows=None, total=0, why="Gaia can't say it."), N(rows=[{}], total=2, why="")]
    said = control._gone_words(gone)
    assert (
        said.startswith("Gaia can't say it. 2 rows") and control._gone_words(gone[:1]) == "Gaia can't say it."
    )


# -- a rebuild together with the table it reads ------------------------------------------------------------
def test_a_table_filled_from_a_rebuilt_file_table_gets_only_the_files_that_are_there(g: Any) -> None:
    s = PipelineSpec(
        pipeline_id=PID, name="gaia_x", subject_area="X", catalog="c", schema="s",
        datasets=[
            Dataset(name="raw", layer="bronze", kind="files", path="/Volumes/c/s/v/raw", format="csv"),
            Dataset(name="orders", layer="silver", kind="streaming_table", sql="SELECT * FROM {{stream:raw}}"),
        ],
    )  # fmt: skip
    read = [{"_source_file": f"dbfs:/Volumes/c/s/v/raw/{x}.csv"} for x in ("a", "b")]
    g.engine = N(sql=lambda q: read, table_name=lambda a: a.asset_id)
    g.pipeline_ops = N(files=lambda p: ["a.csv"])
    both = rebuild.source(g, s, s.dataset("orders"), ["raw", "orders"])
    assert "NOT (" in both and "raw/b.csv" in both and "raw/a.csv" not in both
    assert "NOT (" not in rebuild.source(g, s, s.dataset("orders"), ["orders"])


# -- edits made outside Gaia -------------------------------------------------------------------------------
def _edited_and_a_new_version(g: Any) -> None:
    release_it(g, one_table())
    approve(g, one_table("SELECT 2 AS id"))
    assert release.deploy_dev(g, PID).ok
    _edit(g, "prod")


def _by_hand(g: Any) -> bool:
    return "by hand" in str(g.pipeline_ops.current_spec(release.deployed(g, PID)["prod"])[1])


def test_a_release_never_replaces_an_edit_that_nobody_was_told_about(g: Any) -> None:
    _edited_and_a_new_version(g)  # made after the last check, so only the release itself finds it
    with pytest.raises(release.ReleaseError, match="edited the code in production"):
        release.promote(g, PID, ADMIN)
    (ev,) = drift.open_events(g, PID)
    assert _by_hand(g)
    with pytest.raises(release.ReleaseError, match="edited the code in production"):
        requests.request(g, PID, "promote", ADMIN, {"note": ""})
    if (items.get_current(g.store, "pipeline", PID) or {})["status"] in items.WAITING:
        ReviewService(g.store).approve("pipeline", PID, ADMIN)
    requests.request(g, PID, "promote", ADMIN, {"replaces": [ev["drift_id"]]})
    assert not requests.carry_out(g, PID).failed
    assert not _by_hand(g) and drift.open_events(g, PID) == []
    (row,) = g.store.select("gaia_drift_events", {"drift_id": ev["drift_id"]})
    assert row["status"] == "replaced"


def test_an_edit_that_is_gone_is_not_open_any_more_and_cannot_be_kept(g: Any) -> None:
    release_it(g, one_table())
    ref = release.deployed(g, PID)["prod"]
    f = next((g.pipeline_ops._dir(ref.platform_id) / "files" / "transformations").rglob("orders.sql"))
    was = f.read_text()
    _edit(g, "prod")
    drift.check(g, PID)
    (ev,) = drift.open_events(g, PID)
    f.write_text(was)
    version = art(g)["version"]
    with pytest.raises(release.ReleaseError, match="nothing to keep"):
        drift.keep(g, ev["drift_id"], ADMIN)
    assert drift.open_events(g, PID) == [] and art(g)["version"] == version


def test_a_run_in_dev_says_that_it_replaced_an_edit(g: Any) -> None:
    release_it(g, one_table())
    _edit(g, "dev")
    drift.check(g, PID)
    out = release.deploy_dev(g, PID)
    assert "replaced an edit" in " ".join(out.messages) and drift.open_events(g, PID) == []


def test_the_window_is_about_the_version_that_a_kept_edit_belongs_to(g: Any) -> None:
    release_it(g, one_table())
    approve(g, one_table("SELECT 2 AS id"))
    _edit(g, "prod")
    drift.check(g, PID)
    (ev,) = drift.open_events(g, PID)
    drift.keep(g, ev["drift_id"], ADMIN)
    both = before._versions(g, PID)
    assert both and "SELECT 1" in str(both[1].dataset("stg_orders").sql)


# -- undo --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("in_place", [True, False])
def test_an_undone_text_never_comes_back(catalog: Any, in_place: bool) -> None:
    g = catalog
    mid = W._tagged(g, description="FIRST")["meaning_id"]

    def now() -> dict[str, Any]:
        return items.get_current(g.store, "column_meaning", mid) or {}

    W._undo(g.store, "column_meaning", now())
    publish.withdraw_retired(g)
    new = {"description": "SECOND", "pii": "none", "review_note": None}
    if in_place:  # as an approval without edits writes it
        row = items.set_status(
            g.store, "column_meaning", now(), items.Status.APPROVED, actor=W.PAT, extra=new
        )
    else:
        row = W._next(g.store, "column_meaning", now(), "approve", status="approved", published_hash=None, **new)  # fmt: skip
    publish.publish_column_meaning(g, row, PublishStats())
    assert "SECOND" in g.publisher.get_column_comment(*W.ZIP)
    W._undo(g.store, "column_meaning", now())
    for _ in range(2):
        publish.withdraw_retired(g)
        assert not g.publisher.get_column_comment(*W.ZIP) and not g.publisher.get_column_tags(*W.ZIP)
