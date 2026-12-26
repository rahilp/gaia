"""Usual ranges that Gaia finds too tight are widened together, and a KPI and an old problem say what they are about."""

from __future__ import annotations

import json
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest
from test_corrections import _words, not_personal, rule, world  # noqa: F401
from test_quality_fix import _app

from gaia.domain.assets import AssetRef
from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.ui import screens
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark

# 300 parcels; one of them is just above the usual weight, one just above the usual size
SQL = """SELECT concat('P', id) AS parcel, 10 + id % 90 + IF(id = 7, 90, 0) AS weight,
  20 + id % 80 + IF(id = 9, 80, 0) AS size, IF(id % 3 = 0, NULL, id % 4) AS wait,
  TIMESTAMP'2026-01-01 08:00:00' AS loaded_at FROM range(300)"""


def _two(m: AppModel, t: str) -> list[str]:
    a = rule(m, t, "range", "weight", {"min": 10, "max": 99})
    b = rule(m, t, "range", "size", {"min": 20, "max": 99})
    job_run(m.g, assets=[t])
    return [a, b]


def test_tight_ranges_are_reviewed_and_widened_together(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("post.parcels", SQL)
    m = world.start()
    rids = _two(m, t)
    at = _app(m.g, monkeypatch)
    assert "2 of these ranges look too tight" in _words(at)
    next(b for b in at.button if b.key == "tight_open").click().run()
    assert not at.exception, at.exception
    assert len([d for d in at.dataframe if len(d.value) == 1]) >= 2  # each with the row it misses
    next(b for b in at.button if b.key == "tight_go").click().run()
    assert not at.exception, at.exception
    tops = {json.loads(m.review.get("dq_rule", r)["params_json"])["max"] for r in rids}
    assert tops == {107, 109}
    assert "look too tight" not in _words(_app(m.g, monkeypatch))


def test_one_that_changed_meanwhile_does_not_stop_the_other(world) -> None:  # noqa: F811
    t = world.table("post.parcels", SQL)
    m = world.start()
    a, b = _two(m, t)
    fixes = m.dq_fixes([a, b])
    ids = [str(fixes[r][0]["fix_id"]) for r in (a, b)]
    m.dismiss_dq_fix(ids[0])
    got = m.apply_dq_fixes(ids)
    assert got["applied"] == [ids[1]] and "changed since" in got["failed"][ids[0]]


def test_a_formula_says_how_many_rows_it_counts(world) -> None:  # noqa: F811
    t = world.table("post.parcels", SQL)
    m = world.start()
    not_personal(m, t)
    said = " ".join(m.kpi_counts(t, "AVG(wait) FILTER (WHERE weight > 50)"))
    n = m.g.engine.sql(f"SELECT COUNT_IF(weight > 50) AS n FROM {m.g.engine.table_name(AssetRef.parse(t))}")[
        0
    ]["n"]
    assert f"{n} of 300" in said and "are left out" in said and "count, as 0" in said
    every = m.kpi_counts(t, "AVG(wait)")
    assert (
        every[0] == "It looks at all 300 rows of the table."
        and "100 rows without wait are left out." in every
    )
    assert m.kpi_counts(t, "AVG(wai") == []


def _table_quality(asset: str) -> None:
    from gaia.ui import browse, screens

    m = screens._model()
    rules = m.g.store.select("gaia_dq_rules", {"asset_id": asset, "is_current": True})
    browse._quality(m, asset, {"rules": rules, "incidents": m.g.store.select("gaia_dq_incidents", {})})


def test_a_problem_an_earlier_version_stored_is_said_in_todays_words(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("post.parcels", SQL)
    m = world.start()
    params = {"timestamp_column": "loaded_at", "max_age_hours": 24}
    rid = str(m.write_rule(t, "freshness", None, params, "warn", "New data every day")["rule_id"])
    m.approve("dq_rule", rid)
    inc: dict[str, Any] = {
        "incident_id": "i1", "asset_id": t, "rule_id": rid, "kind": "rule_flip", "status": "open",
        "summary": "Freshness rule on LOADED_AT jumped from 0% to 100% fail rate", "suggested_action": "OLD", "opened_at": items.now(),
    }  # fmt: skip
    m.g.store.insert("gaia_dq_incidents", [inc])

    monkeypatch.setattr(screens, "_gaia", lambda: m.g)
    at = AppTest.from_function(_table_quality, args=(t,), default_timeout=180)
    at.session_state["act_as"] = m.actor.name
    at.run()
    assert not at.exception, at.exception
    said = _words(at)
    assert "gaia-note" in said and "jumped from" not in said and "OLD" not in said
