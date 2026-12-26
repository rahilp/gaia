"""What a live test of Data quality found (2026-12-26): a correction that was taken back stayed in use, a try from
before the last load was called today's, a rule for a wrong column, a swap without evidence, and decisions nobody
saw. The tables are made up per test."""

from __future__ import annotations

from typing import Any

import pytest
from test_corrected_data_used import corrected, mapped
from test_corrections import CAT, STATES, _app, _item_screen, _words, approve, drafts, rule, world  # noqa: F401
from test_fix_what_fails import _dates

from gaia.domain import Actor
from gaia.jobs.core import job_setup
from gaia.jobs.mapping import job_codegen
from gaia.jobs.quality import job_corrections, job_run
from gaia.services import items, publish, snapshot
from gaia.services.publish import CORRECT_JOB, publish_pending
from gaia.services.quality import correct, drafting, failing, origin, tried
from gaia.services.quality.drafting import AlreadyThere, Asks
from gaia.ui.model import PUBLISH_JOB, AppModel, PublishTrigger

pytestmark = pytest.mark.spark

CORRECTED = "SELECT * FROM fixed.t_a_orders WHERE size(_gaia_original) > 0"


def _take_back_while_busy(m: AppModel, cid: str, monkeypatch: Any) -> None:
    """As on Databricks: the decision is there, and the job that carries it out hasn't run."""
    with monkeypatch.context() as p:
        p.setattr(AppModel, "_withdraw", lambda *a, **k: None)
        m.retire_item("dq_correction", cid, "fixed at the source")


# -- Taking a correction back ----------------------------------------------------------------------------------
def test_a_correction_has_a_short_run_of_its_own(world, monkeypatch) -> None:  # noqa: F811
    m, _ = corrected(world)
    monkeypatch.setattr(snapshot, "aside", lambda run, name: run())
    hook = PublishTrigger(m.g, min_interval_s=60)
    m.g.runtime.triggered.clear()
    hook("column_meaning", {})
    hook("dq_correction", {})  # not held back by the publish run of a moment ago
    hook.withdraw("dq_correction", {})
    assert [j for j, _ in m.g.runtime.triggered] == [PUBLISH_JOB, CORRECT_JOB, CORRECT_JOB]
    # one that waits to start is enough
    m.g.runtime.job_waiting = lambda job: job == CORRECT_JOB
    hook.withdraw("dq_correction", {})
    assert len(m.g.runtime.triggered) == 3
    # until the bundle with the job is deployed, the publish job does it
    m.g.runtime.job_id = lambda job, strict=True: None
    hook.withdraw("dq_correction", {})
    assert m.g.runtime.triggered[-1][0] == PUBLISH_JOB and len(m.g.runtime.triggered) == 4


def test_what_is_taken_back_leaves_first_and_until_then_the_page_says_so(world, monkeypatch) -> None:  # noqa: F811
    m, t = corrected(world)
    pid = mapped(m, t)
    m.use_corrected(pid, t)
    (cid,) = {r["correction_id"] for r in correct.active(m.g, t)}
    _take_back_while_busy(m, cid, monkeypatch)
    assert len(world.rows(CORRECTED)) == 4  # nothing has run yet
    (row,) = m.corrected_tables()
    assert row["corrections"] == [] and len(row["leaving"]) == 1 and row["read_by"] == ["the mapping orders"]
    said = " ".join(str(x.value) for x in _app(m, monkeypatch).warning)
    assert "Taken back, but still in this table" in said and "the mapping orders" in said
    assert job_corrections(m.g).withdrawn == 1
    assert not world.rows(CORRECTED)
    assert m.corrected_tables()[0]["leaving"] == []
    assert not [x for x in _app(m, monkeypatch).warning if "Taken back" in str(x.value)]


def test_the_publish_job_takes_corrections_before_everything_else(world, monkeypatch) -> None:  # noqa: F811
    m, t = corrected(world)
    (cid,) = {r["correction_id"] for r in correct.active(m.g, t)}
    _take_back_while_busy(m, cid, monkeypatch)
    m.g.store.update("gaia_column_meanings", {"status": "approved", "publish_error": None}, {"asset_id": t})
    seen: list[int] = []

    def comment(*a: Any, **k: Any) -> Any:
        seen.append(len(world.rows(CORRECTED)))
        return {}

    monkeypatch.setattr(publish, "_publish_one", comment)
    publish_pending(m.g)
    assert seen and set(seen) == {0}


def test_a_decision_during_the_write_is_not_missed(world, monkeypatch) -> None:  # noqa: F811
    m, t = corrected(world)
    (cid,) = {r["correction_id"] for r in correct.active(m.g, t)}
    m.g.store.update(correct.CORRECTED, {"definition_hash": "old"}, {"asset_id": t})
    write, once = m.g.engine.write_view, [True]

    def slow(*a: Any, **k: Any) -> Any:
        if once.pop() if once else False:
            _take_back_while_busy(m, cid, monkeypatch)
        return write(*a, **k)

    monkeypatch.setattr(m.g.engine, "write_view", slow)
    correct.sync(m.g, t)
    assert not world.rows(CORRECTED) and items.loads(correct.corrected_row(m.g, t)["corrections_json"]) == []


def test_a_swap_that_is_taken_back_says_so_and_can_be_decided_again(world, monkeypatch) -> None:  # noqa: F811
    m, t, rid = _dates(world)
    job_run(m.g)
    # who can fix it where it is loaded reads what Gaia found
    note = m.dq_corrections([rid])[rid]["note"]
    assert "Ship Date" in note and "Order Date" in note and "look entered the wrong way round" in note
    done = approve(m, rid)
    cid = done["correction_id"]
    assert "1 row" in m.dq_corrections([rid])[rid]["why_not"]  # what the swap leaves
    m.retire_item("dq_correction", cid, "fixed at the source")
    got = m.dq_corrections([rid])[rid]
    assert got["why_not"] == "" and got["taken_back"]["correction_id"] == cid
    at = _app(m, monkeypatch)
    assert "Taken back by" in _words(at) and "fixed at the source" in _words(at)
    at.button(key=f"cor_again_{cid}").click().run()
    assert not at.exception and [d["correction_id"] for d in drafts(m, rid)] == [cid]
    assert m.dq_corrections([rid])[rid]["taken_back"] is None
    approve(m, rid)
    job_setup(m.g, "mapping")
    (c,) = m.mapping_on_corrected("none", t)["corrections"]
    assert c["changed"] == 9 and len(c["rows"]) == 5 and "Ship Date" in c["title"]


def test_what_an_earlier_version_found_is_looked_at_again(world, monkeypatch) -> None:  # noqa: F811
    m, _, rid = _dates(world)
    job_run(m.g)
    was = origin.latest(m.g, [rid])[rid]["signature"]
    job_run(m.g)
    assert origin.latest(m.g, [rid])[rid]["signature"] == was  # same data, same method: no second look
    monkeypatch.setattr(origin, "METHOD", origin.METHOD + 1)
    job_run(m.g)
    assert origin.latest(m.g, [rid])[rid]["signature"] != was


# -- A swap needs evidence --------------------------------------------------------------------------------------
def test_hours_that_can_be_anything_are_no_sign_of_a_swap(world) -> None:  # noqa: F811
    """Usually the machine stands longer than people work on it, by an hour or by two days. Rows where it is the
    other way round by two hours fit that range too, and say nothing."""
    t = world.table(
        "t_w.jobs",
        "SELECT id, CAST(IF(id < 40, 2, 4 + id % 45) AS DOUBLE) AS down_h, CAST(IF(id < 40, 4, 3) AS DOUBLE) AS labor_h "
        "FROM range(1000)",
    )
    m = world.start()
    rid = rule(m, t, "column_comparison", "", {"left": "down_h", "op": ">=", "right": "labor_h"})
    job_run(m.g)
    assert drafts(m, rid) == []


# -- When a waiting rule was tried -----------------------------------------------------------------------------
def _waiting(world: Any) -> tuple[AppModel, str, str]:  # noqa: F811
    t = world.table("t_a.orders", "SELECT id, CAST(id AS INT) AS n FROM range(50)")
    m = world.start()
    out = m.write_rule(t, "range", "n", {"min": 0}, "error", "n is never below 0")
    return m, t, str(out["rule_id"])


def test_a_try_from_before_the_last_load_says_so_and_is_done_again(world, monkeypatch) -> None:  # noqa: F811
    m, _t, rid = _waiting(world)
    first = m.g.store.select("gaia_dq_rules", {"rule_id": rid, "is_current": True})[0]
    assert first["dryrun_rows_failed"] == 0 and first["dryrun_at"] and first["dryrun_table"]
    assert not m.item("dq_rule", rid)["dry_run"]["stale"]
    world.table("t_a.orders", "SELECT id, CAST(-id - 1 AS INT) AS n FROM range(60)")
    m = AppModel(m.g, m.actor)
    m.g.extras.clear()
    assert m.item("dq_rule", rid)["dry_run"]["stale"]
    at = _app(m, monkeypatch, _item_screen, ("dq_rule", rid))
    assert "The table was loaded again since this test" in _words(at) and "today's data" not in _words(at)
    at.button(key=f"try_again_{rid}").click().run()
    assert not at.exception, at.exception
    now = items.get_current(m.g.store, "dq_rule", rid)
    assert (now["dryrun_rows_failed"], now["dryrun_rows_checked"], now["status"]) == (60, 60, first["status"])
    assert "The table was loaded again" not in _words(at) and "60" in _words(at)


def test_the_daily_check_tries_waiting_rules_again(world) -> None:  # noqa: F811
    m, _t, rid = _waiting(world)
    assert tried.retry_waiting(m.g) == 0
    world.table("t_a.orders", "SELECT id, CAST(-id - 1 AS INT) AS n FROM range(60)")
    assert job_run(m.g).tried_again == 1
    now = items.get_current(m.g.store, "dq_rule", rid)
    assert now["dryrun_rows_failed"] == 60 and now["status"] in items.WAITING
    assert any("60" in str(x) for x in items.loads(now["evidence_json"]) if str(x).startswith("dry run:"))
    assert job_run(m.g).tried_again == 0
    # one that passes again only gets its new date
    world.table("t_a.orders", "SELECT id, CAST(id AS INT) AS n FROM range(70)")
    assert tried.retry_waiting(m.g) == 1
    world.table("t_a.orders", "SELECT id, CAST(id AS INT) AS n FROM range(80)")
    assert tried.retry_waiting(m.g) == 0
    assert items.get_current(m.g.store, "dq_rule", rid)["dryrun_rows_checked"] == 80


# -- A rule from a person's own sentence -----------------------------------------------------------------------
def test_a_rule_about_somebody_the_table_does_not_name_is_asked_about(world, monkeypatch) -> None:  # noqa: F811
    from gaia.domain.contracts import DraftedRule, RuleFromWordsResponse
    from gaia.llm.gateway import Gateway

    t = world.table("t_a.trips", "SELECT id, DATE'2026-01-01' AS dispatch_date FROM range(20)")
    m = world.start()
    rid = rule(m, t, "not_null", "dispatch_date", {})
    m.g.store.update(
        "gaia_column_meanings",
        {"business_name": "Dispatch Date"},
        {"asset_id": t, "column_name": "dispatch_date"},
    )
    got = DraftedRule(id="x", type="not_null", column="dispatch_date", params={}, severity="error",
                      description="d", rationale="r", confidence=0.9)  # fmt: skip
    monkeypatch.setattr(
        Gateway, "complete_json", lambda *a, **k: RuleFromWordsResponse(rule=got.model_copy())
    )
    with pytest.raises(Asks, match="No column of this table has the dispatcher in its name") as asks:
        m.draft_rule(t, "Every trip has a dispatcher")
    assert "The nearest is Dispatch Date" in str(asks.value)
    with pytest.raises(AlreadyThere) as there:  # the answer names the column
        m.draft_rule(t, "Every trip has a dispatcher: the dispatch date is filled in")
    assert there.value.rule_id == rid


def test_only_somebody_without_a_column_is_asked_about() -> None:
    from gaia.domain.contracts import DraftedRule

    def ask(words: str, column: str, **labels: str) -> str:
        r = DraftedRule(id="x", type="not_null", column=column, params={}, severity="error", description="d",
                        rationale="r", confidence=0.9)  # fmt: skip
        return drafting._no_such_thing(words, r, labels)

    assert ask("Every load has a driver", "drive_type", drive_type="Drive Type")
    assert not ask("Every load has a driver", "driver_id", driver_id="Driver ID")
    assert not ask("Every order number is filled in", "order_date", order_date="Order Date")
    assert not ask("The dispatch date is never blank", "dispatch_date", dispatch_date="Dispatch Date")


# -- Decisions that wait -------------------------------------------------------------------------------------------
def test_a_drafted_correction_is_announced_and_its_approval_too(world, monkeypatch) -> None:  # noqa: F811
    t = world.table("t_a.orders", STATES)
    m = world.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    (d,) = drafts(m, rid)
    assert m.corrections_waiting(mine=True) == {d["correction_id"]: rid}
    nobody = AppModel(m.g, Actor(name="viewer@acme.example"))
    assert nobody.corrections_waiting(mine=True) == {}
    assert "Decide 1 correction Gaia drafted" in [x["title"] for x in m.needs_you(m.command())]
    assert "Decide 1 correction Gaia drafted" not in [x["title"] for x in nobody.needs_you(nobody.command())]
    assert "1 correction to decide" in next(s.status for s in m.steps("quality") if s.key == "fix")
    at = _app(m, monkeypatch)
    assert "1 correction waits for a decision" in _words(at)
    at.button(key="to_decide_show").click().run()
    assert not at.exception and at.session_state["failing_first"] == failing.READY
    at.button(key=f"cor_ok_{d['correction_id']}").click().run()
    assert not at.exception, at.exception
    said = _words(at) + " ".join(str(x.value) for x in at.success)
    assert "waits for you" not in said and at.session_state["fix_first"] == d["correction_id"]


# -- What a mapping reads ----------------------------------------------------------------------------------------
def _readers_screen() -> None:
    from gaia.ui import screens, steps

    steps.corrected_readers(screens._model())


def test_a_mapping_shows_what_changes_before_it_changes(world, monkeypatch) -> None:  # noqa: F811
    m, t = corrected(world)
    pid = mapped(m, t)
    assert m.corrected_readers()[0]["projects"][0]["code"] == ""
    job_codegen(m.g)
    m.g.store.update("gaia_map_artifacts", {"status": "published"}, {"project_id": pid})
    got = m.mapping_on_corrected(pid, t)
    (c,) = got["corrections"]
    assert got["has_code"] and c["changed"] == 4 and len(c["rows"]) == 4 and not c["withheld"]
    (hidden,) = AppModel(m.g, Actor(name="viewer@acme.example")).mapping_on_corrected(pid, t)["corrections"]
    assert "N/A" not in str(hidden) and " ca" not in str(hidden["rows"])

    at = _app(m, monkeypatch, _readers_screen)
    next(b for b in at.button if "corrected data" in b.label.lower()).click().run()
    assert not at.exception, at.exception
    assert m.corrected_readers()[0]["projects"][0]["reads"] != "corrected"  # nothing happened yet
    assert "keeps reading the loaded data until that code is approved" in _words(at)
    at.button(key="mapping_corrected_go").click().run()
    assert not at.exception, at.exception
    p = m.corrected_readers()[0]["projects"][0]
    assert (p["reads"], p["code"]) == ("corrected", "writing")
    assert "its table keeps reading the loaded data" in _words(_app(m, monkeypatch, _readers_screen))
    job_codegen(m.g)
    assert m.corrected_readers()[0]["projects"][0]["code"] == "waits"
    m.g.store.update("gaia_map_artifacts", {"status": "published"}, {"project_id": pid, "is_current": True})
    assert m.corrected_readers()[0]["projects"][0]["code"] == "done"


def test_the_job_is_in_the_bundle_and_starts_as_an_entry_point() -> None:
    from pathlib import Path

    root = Path(publish.__file__).resolve().parents[3]
    bundle = (root / "platforms/databricks/quality/databricks.yml").read_text()
    assert CORRECT_JOB in bundle and "quality_corrections" in bundle
    assert (
        'quality_corrections = "gaia.jobs.quality:corrections_main"' in (root / "pyproject.toml").read_text()
    )
