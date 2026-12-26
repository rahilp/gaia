"""D-279: a SQL job reads its sources whole on every run, so an append may only add what isn't there yet."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gaia.domain.pipelines import ColumnDef, Dataset, PipelineSpec
from gaia.services.pipelines import draft
from gaia.services.pipelines.render import write_task


def _spec(mode: str, keys: list[str]) -> tuple[PipelineSpec, Dataset]:
    d = Dataset(
        name="orders",
        layer="silver",
        kind="merge_task",
        sql="SELECT 1 AS id, 2 AS qty",
        keys=keys,
        target="c.s.orders",
        properties={"gaia.write_mode": mode},
    )
    cols = [ColumnDef(name=n, type="int") for n in ("id", "qty")]
    spec = PipelineSpec(
        pipeline_id="p",
        name="p",
        subject_area="A",
        catalog="c",
        schema="s",
        datasets=[d],
        outputs={"orders": cols},
    )
    return spec, d


def test_an_append_adds_only_keys_that_are_not_there_and_changes_no_row() -> None:
    sql = write_task(*_spec("append", ["id"]))
    assert "MERGE INTO c.s.orders" in sql and "WHEN NOT MATCHED THEN INSERT" in sql
    assert "WHEN MATCHED" not in sql and "INSERT INTO" not in sql


def test_a_merge_still_updates_the_rows_that_are_there() -> None:
    assert "WHEN MATCHED THEN UPDATE SET t.`qty` = s.`qty`" in write_task(*_spec("merge", ["id"]))


@pytest.mark.parametrize("mode", ["append", "merge"])
def test_without_a_key_nothing_is_written_or_drafted(monkeypatch, mode) -> None:
    with pytest.raises(ValueError, match="no business key"):
        write_task(*_spec(mode, []))

    model = SimpleNamespace(target="orders", description="")
    t = SimpleNamespace(
        mode=mode,
        plan=SimpleNamespace(business_keys=[], target_object="c.s.orders", code_sql="SELECT 1", columns=[]),
        project=SimpleNamespace(name="Orders", project_id="x", sources=[], model=model),
    )
    monkeypatch.setattr(draft, "_kept", lambda *a: "c.s")
    monkeypatch.setattr(draft, "_landed_in", lambda *a: ("c", "s"))
    monkeypatch.setattr(draft.ingest, "advise", lambda *a, **k: [])
    p = SimpleNamespace(dev_schema=None, schedule="", timezone="UTC", run_as_dev="")
    g = SimpleNamespace(cfg=SimpleNamespace(pipelines=p, home=lambda *a: "c.s"))
    spec, extra = draft.build_job_spec(g, "Sales", [t])
    assert not spec.datasets
    assert "add all of them again" in extra["problems"][0] and "in the mapping" in extra["problems"][0]
