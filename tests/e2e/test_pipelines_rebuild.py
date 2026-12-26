"""What a rebuild loses is shown before anyone asks for it, and is exactly what the rebuild then loses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gaia.domain import Actor, load_config
from gaia.domain.pipelines import RESET_ALLOWED, ColumnDef, Dataset, Expectation, Flow, PipelineSpec
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_profile, job_setup
from gaia.services import access
from gaia.services.pipelines import draft, release
from gaia.services.review import ReviewService
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
PID, SRC = "pl:x", "gaia_demo.src"
COLS = [ColumnDef(name="id", type="string"), ColumnDef(name="last_name", type="string"), ColumnDef(name="amount", type="bigint")]  # fmt: skip


def _table(data: Path, name: str, rows: list[tuple[Any, ...]], cols: tuple[str, ...]) -> None:
    (data / "src").mkdir(exist_ok=True)
    kinds = {"amount": pa.int64(), "at": pa.int64()}
    schema = pa.schema([(c, kinds.get(c, pa.string())) for c in cols])
    pq.write_table(
        pa.Table.from_pylist([dict(zip(cols, r, strict=True)) for r in rows], schema=schema),
        data / "src" / f"{name}.parquet",
    )


def _orders(data: Path, rows: list[tuple[Any, ...]]) -> None:
    _table(data, "orders", rows, ("id", "last_name", "amount"))


def _spec() -> PipelineSpec:
    there = Expectation(name="amount_present", expr="`amount` IS NOT NULL", action="quarantine")
    common: dict[str, Any] = {"layer": "silver"}
    return PipelineSpec(
        pipeline_id=PID, name="gaia_x", subject_area="X", catalog="gaia_demo", schema="dev", schedule="0 0 6 * * ?",
        outputs={"accounts": COLS},
        datasets=[
            Dataset(name="stg_orders", layer="staging", kind="temp_view",
                    sql="SELECT o.`id`, o.`last_name`, o.`amount`  -- as it is\nFROM STREAM(`gaia_demo`.`src`.`orders`) AS o"),
            Dataset(name="orders", kind="streaming_table", columns=COLS, expectations=[there],
                    flows=[Flow(name="f", sql="SELECT * FROM {{stream:stg_orders}}")], **common),
            Dataset(name="orders_key_check", layer="validation", kind="materialized_view",
                    sql="SELECT `id`, COUNT(*) AS n FROM {{orders}} GROUP BY `id` HAVING COUNT(*) > 1",
                    expectations=[Expectation(name="unique", expr="n = 1")]),
            Dataset(name="notes", kind="streaming_table", columns=COLS[:2],
                    flows=[Flow(name="n", sql="SELECT `id`, `last_name` FROM STREAM(`gaia_demo`.`src`.`notes`)")], **common),
            Dataset(name="stg_accounts", layer="staging", kind="temp_view", expectations=[there], quarantine="accounts_quarantine",
                    sql="SELECT * FROM STREAM(`gaia_demo`.`src`.`accounts`) AS a"),
            Dataset(name="accounts", kind="auto_cdc", keys=["id"], sequence_by="at", except_columns=["at"],
                    flows=[Flow(name="a", sql="SELECT * FROM {{stream:stg_accounts}}")], **common),
            Dataset(name="ledger", kind="auto_cdc_snapshot", keys=["id"], scd_type=2, properties={RESET_ALLOWED: "false"},
                    sql="SELECT a.`id`, a.`last_name`, a.`amount` FROM `gaia_demo`.`src`.`accounts` AS a", **common),
            Dataset(name="totals", layer="gold", kind="materialized_view",
                    sql="SELECT COUNT(*) AS n FROM {{orders}}"),
        ],
    )  # fmt: skip


@pytest.fixture()
def g(tmp_path: Path) -> Any:
    import conftest

    data = tmp_path / "data"
    data.mkdir()
    _orders(data, [("1", "Ada", 5), ("2", "Bo", 6), ("3", "Cy", None), (None, "Di", 7), (None, "Ed", 8)])
    _table(data, "notes", [("1", "Ada"), ("1", "Ada"), ("2", "Bo")], ("id", "last_name"))
    _table(data, "accounts", [("1", "Ada", 5, 1), ("2", "Bo", 6, 1), ("3", "Cy", None, 1)], ("id", "last_name", "amount", "at"))  # fmt: skip
    cfg = load_config(conftest.DEMO_CONFIG)
    cfg.scope.include = [f"{SRC}.*"]
    cfg.pipelines.prod_deploy = "gaia"
    g = build_local(cfg, data)
    g.extras["data"] = data
    g.engine.spark.sql("DROP DATABASE IF EXISTS dev CASCADE")  # the tests share one Spark session
    for m in ("core", "mapping", "pipelines"):
        job_setup(g, m)
    job_discover(g)
    job_profile(g)
    draft.save(g, _spec(), actor="gaia:pipe-draft")
    ReviewService(g.store).approve("pipeline_artifact", f"{PID}:code", ADMIN)
    assert release.deploy_dev(g, PID).ok
    g.engine.refresh()
    return g


def _ids(g: Any, table: str, by: str = "last_name") -> list[str]:
    g.engine.refresh()
    return sorted(str(r[by]) for r in g.engine.sql(f"SELECT {by} FROM dev.{table}"))


def _loses(g: Any, name: str) -> dict[str, Any]:
    g.engine.refresh()
    return AppModel(g, ADMIN).rebuild_loses(PID, [name], "dev")[0]


def _real(g: Any, seen: Any) -> list[int]:
    """The rows are shown masked. The query beside them gives the real ones."""
    return sorted(int(r["amount"]) for r in g.engine.sql(seen.query))


def test_nothing_is_lost_while_the_source_has_every_row(g: Any) -> None:
    for name, by in (("orders", "by id"), ("notes", "by whole rows"), ("accounts", "by id")):
        x = _loses(g, name)
        assert x["seen"] == [] and not x["unread"], x
        assert "loses no rows" in x["said"] and by in x["said"]
    assert "makes the whole table again" in _loses(g, "totals")["said"]


def test_the_rows_shown_are_the_rows_a_rebuild_loses(g: Any) -> None:
    data = g.extras["data"]
    _orders(data, [("1", "Ada", 5), (None, "Di", 7), ("4", "Fay", None)])  # 2, 3 and Ed are gone
    x = _loses(g, "orders")
    main, aside = x["seen"]
    assert (main.total, aside.total) == (2, 1) and "keep aside" in aside.why
    assert _real(g, main) == [6, 8]  # Bo and Ed
    assert "Bo" not in str(main.rows) and "Cy" not in str(aside.rows)  # masked by the usual rules
    before, kept = _ids(g, "orders"), _ids(g, "orders_quarantine")
    assert before == ["Ada", "Bo", "Di", "Ed"] and kept == ["Cy"]
    assert release.full_refresh(g, PID, ["orders"], ADMIN).ok
    assert _ids(g, "orders") == ["Ada", "Di"] and _ids(g, "orders_quarantine") == ["Fay"]


def test_a_row_that_fails_a_check_now_is_shown_and_rows_that_only_changed_are_not(g: Any) -> None:
    _orders(g.extras["data"], [("1", "Ada", 50), ("2", "Bo", None), ("3", "Cy", 1), (None, "Di", 7), (None, "Ed", 8)])  # fmt: skip
    (main,) = _loses(g, "orders")["seen"]
    assert main.total == 1 and _real(g, main) == [6]


def test_a_row_that_is_there_more_often_than_its_source_has_it_is_shown(g: Any) -> None:
    _orders(g.extras["data"], [("1", "Ada", 9), ("2", "Bo", 6), ("3", "Cy", None), (None, "Di", 7), (None, "Ed", 8)])  # fmt: skip
    ref = release.deployed(g, PID)["dev"]
    g.pipeline_ops.start_update(ref)  # the changed row comes in beside the old one
    (more,) = _loses(g, "orders")["seen"]
    assert more.total == 2 and "more often" in more.why and _real(g, more) == [5, 9]


def test_a_table_without_a_key_is_compared_by_whole_rows_with_their_repeats(g: Any) -> None:
    _table(g.extras["data"], "notes", [("1", "Ada"), ("2", "Bob")], ("id", "last_name"))
    (seen,) = _loses(g, "notes")["seen"]
    assert seen.total == 2  # one of the two Adas, and Bo


def test_a_table_kept_by_change_capture_and_its_kept_aside_rows_are_rebuilt_together(g: Any) -> None:
    _table(g.extras["data"], "accounts", [("1", "Ada", 5, 1), ("4", "Fay", None, 1)], ("id", "last_name", "amount", "at"))  # fmt: skip
    main, aside = _loses(g, "accounts")["seen"]
    assert (main.total, aside.total) == (1, 1)
    assert release.full_refresh(g, PID, ["accounts"], ADMIN).ok
    assert _ids(g, "accounts") == ["Ada"] and _ids(g, "accounts_quarantine") == [
        "Fay"
    ]  # once, and no old one


def test_the_earlier_versions_of_a_table_that_keeps_history_are_shown(g: Any) -> None:
    assert "loses no rows" in _loses(g, "ledger")["said"]
    _table(g.extras["data"], "accounts", [("1", "Ada", 50, 2), ("2", "Bo", 6, 1)], ("id", "last_name", "amount", "at"))  # fmt: skip
    ref = release.deployed(g, PID)["dev"]
    assert g.pipeline_ops.update_status(ref, g.pipeline_ops.start_update(ref)).state == "COMPLETED"
    (seen,) = _loses(g, "ledger")["seen"]
    assert seen.total == 2 and "Earlier versions" in seen.why  # Ada with 5, and Cy, who is gone


def test_a_source_that_is_gone_is_said_plainly(g: Any) -> None:
    g.engine.spark.sql("DROP TABLE IF EXISTS src.notes")
    (g.extras["data"] / "src" / "notes.parquet").unlink()
    x = AppModel(g, ADMIN).rebuild_loses(PID, ["notes"], "dev")[0]
    (seen,) = x["seen"]
    assert x["unread"] and x["said"] == "" and seen.rows is None
    assert "recommends that you don't rebuild it before you have a copy" in seen.why


def test_someone_who_may_not_see_values_is_told_to_have_someone_look(g: Any, monkeypatch: Any) -> None:
    _orders(g.extras["data"], [("1", "Ada", 5), (None, "Di", 7)])
    monkeypatch.setattr(access, "can_view_values", lambda roles: False)
    x = _loses(g, "orders")
    assert x["unread"] and x["said"] == "" and all(p.rows is None for p in x["seen"])
    assert "Someone who may see values has to look first" in x["seen"][0].why
