"""What the release window says about the tables and values it changes, and what Home and Jobs say about work that
couldn't be done."""

from __future__ import annotations

import html
from types import SimpleNamespace as N
from typing import Any

import pytest
from test_pipeline_per_environment import ADMIN, PID, approve, spec
from test_pipeline_per_environment import g as g

from gaia.domain.pipelines import Dataset
from gaia.services import items
from gaia.services.job_state import unfinished
from gaia.services.mapping.sqlchange import refilled
from gaia.services.pipelines import requests
from gaia.services.pipelines.before import Changing, Going, changing
from gaia.ui import browse, control
from gaia.ui.model import AppModel


def test_a_table_that_goes_is_said_with_its_rows_and_readers() -> None:
    x = Going("c.gold.orders", 655, ["c.bi.sales"], ["ana@x"], 30, ["Revenue"])
    said = control._going_words(x)
    assert "It has 655 rows now." in said and "sales" in said and "Revenue" in said and "ana@x" in said
    none = control._going_words(Going("c.gold.orders", 1, [], [], 30))
    assert "It has 1 row now." in none and "nobody read it in the last 30 days" in none
    blind = html.unescape(control._going_words(Going("c.gold.orders")))
    assert (
        "rows couldn't be counted" in blind
        and "couldn't read which tables are filled from it or who" in blind
    )


def test_what_databricks_does_with_a_table_that_goes() -> None:
    """Docs, 2026-12-26: the next update marks it inactive, it stays readable, and only a DROP removes it."""
    said = control._going_note([Going("c.gold.orders")])
    assert (
        "its rows stay" in said
        and "inactive" in said
        and "until someone drops it" in said
        and "7 days" in said
    )
    assert "Databricks marks" not in control._going_note([Going("c.gold.orders", job=True)])


def test_a_value_that_changes_in_every_row() -> None:
    assert "changes in every row (668)" in control._changing_words(Changing("t", "region", 668, 668))
    assert "changes in 3 of 668 rows" in control._changing_words(Changing("t", "region", 3, 668))
    old = "SELECT a AS id, r AS region FROM t"
    assert refilled(old, old.replace("r AS", "LOWER(r) AS")) == ["region"] and refilled(old, old) == []


def _versions(monkeypatch: Any, **on: Any) -> None:
    from gaia.services.pipelines import before

    def one(expr: str) -> Any:
        s = spec()
        s.datasets = [
            Dataset(
                name="orders",
                layer="silver",
                kind=on.get("kind", "materialized_view"),
                sql=f"SELECT id, {expr} AS region FROM t",
                keys=["id"],
                masks=on.get("masks", {}),
                target="a.b.orders",
            )
        ]
        return s

    monkeypatch.setattr(before, "_versions", lambda g, pid: (one("r"), one("LOWER(r)")))


@pytest.mark.parametrize(
    ("on", "want"),
    [({}, [("region", 5, 5)]), ({"masks": {"region": "c.s.m"}}, []), ({"kind": "streaming_table"}, [])],
)
def test_masked_columns_and_streams_are_not_compared(g: Any, monkeypatch: Any, on: Any, want: Any) -> None:
    _versions(monkeypatch, **on)
    g.collector.describe = lambda t: N(columns=[N(name="id"), N(name="region")])
    asked: list[str] = []
    g.engine.sql = lambda q: asked.append(q) or [{"n": 5, "c0": 5}]
    assert [(x.column, x.rows, x.of) for x in changing(g, PID)] == want
    assert all("SELECT COUNT(*) AS n, COUNT_IF(" in q for q in asked)  # counts only, no value


# -- work that couldn't be done ----------------------------------------------------------------------------
def _run(job: str, stats: Any, status: str = "succeeded") -> dict[str, Any]:
    return {"job": job, "status": status, "stats_json": items.dumps(stats)}


def test_a_run_that_left_work_undone_is_not_only_finished() -> None:
    act = _run("gaia-pipe-act", {"done": [], "failed": {"r1": "The connection is missing."}})
    assert unfinished(act) == (1, ["The connection is missing."])
    assert browse.run_chip(act) == browse.NOT_ALL
    assert unfinished(_run("gaia-core-publish", {"failed": 2, "errors": ["a"]})) == (2, ["a"])
    # these count rules that rows break, which is what the job is for
    assert unfinished(_run("gaia-dq-run", {"failed": 7})) == (0, [])
    for fine in (_run("gaia-pipe-act", {"done": ["r1"], "failed": {}}), _run("x", {}), _run("x", None), None):
        assert unfinished(fine) == (0, [])
    assert browse.run_chip(_run("x", {}, "failed"))[0] == "Failed"


def test_home_names_the_action_that_could_not_be_done_until_it_is_asked_again(
    g: Any, monkeypatch: Any
) -> None:
    approve(g, spec())
    row = {
        "request_id": "r1",
        "pipeline_id": PID,
        "kind": "promote",
        "params_json": "{}",
        "requested_by": "ana",
    }
    row |= {
        "groups_json": "[]",
        "requested_at": items.now(),
        "status": "failed",
        "result": "No access to c.gold.",
    }
    g.store.insert(requests.TABLE, [row])
    said: list[tuple[Any, ...]] = []
    AppModel(g, ADMIN)._actions_not_done(lambda *a, **k: said.append((*a, k)))
    ((rank, title, detail, screen, _, ctx),) = said
    assert rank == 0 and "wasn't released to production" in title and screen == "Pipelines"
    assert detail == "No access to c.gold. Fix that, then request it again." and ctx["pipeline"] == PID
    g.store.insert(
        requests.TABLE, [{**row, "request_id": "r2", "requested_at": items.now(), "status": "done"}]
    )
    assert requests.not_done(g) == []
