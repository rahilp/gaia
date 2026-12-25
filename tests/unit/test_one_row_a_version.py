"""One version of an item is one row (D-242).

Found on the test workspace on Dec 24: the job that builds a mapping's table proposed the rules of the target
model while the drafting job, started for the new table, drafted the same rule. Both found no
``not_null_store_id``, both saved version 1, and the nightly check read the two rows as one that "no longer
holds what the audit log recorded for origin, proposed_by, rationale"."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import gaia

from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import DraftedRule
from gaia.domain.enums import ActorType
from gaia.jobs.core import job_setup
from gaia.services import audit_chain, items
from gaia.services.quality import drafting
from gaia.services.quality.baseline import Draft
from gaia.services.quality.executor import RuleResult

TABLE = "gaia_demo.curated.daily_store_sales"
RULE = f"{TABLE}:not_null_store_id"
MODEL = ("target_model", "mapping:Sales", "from target model Sales")
AI = ("ai", "ai:databricks:dq_rules.v3", "A sale always has a store.")


class NoTx:
    """A store without transactions, as Delta is: the audit row first, then the change (D-116)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name == "transaction":
            raise AttributeError(name)
        return getattr(self._inner, name)


@pytest.fixture()
def g(store) -> Any:
    gg = gaia(store)
    job_setup(gg, "core")
    job_setup(gg, "quality")
    return gg


@pytest.fixture(params=["sqlite", "no transactions"])
def s(request, g) -> Any:
    return g.store if request.param == "sqlite" else NoTx(g.store)


def _rule(origin: str, by: str, why: str, **more: Any) -> dict[str, Any]:
    """A rule as ``drafting.propose`` writes one."""
    return {
        "rule_id": RULE, "asset_id": TABLE, "column_name": "store_id", "rule_type": "not_null",
        "params_json": "{}", "severity": "error", "description": "Store ID is never empty.", "origin": origin,
        "dryrun_rows_checked": 10, "dryrun_rows_failed": 0, "dryrun_fail_rate": 0.0, "dryrun_samples_json": "[]",
        "status": "proposed", "confidence": 0.9, "evidence_json": "[]", "rationale": why, "proposed_by": by,
        "proposed_at": items.now(), "assigned_role": "engineer", "assigned_to": None, "reviewer": None,
        "reviewed_at": None, "review_note": None, "published_at": None, "published_hash": None,
        "publish_error": None, **more,
    }  # fmt: skip


def _save(store: Any, who: tuple[str, str, str], previous: Any = None, **more: Any) -> dict[str, Any]:
    origin, by, why = who
    return items.add_version(
        store, "dq_rule", previous, _rule(origin, by, why, **more), actor=by, actor_type="service",
        action=f"propose:{origin}",
    )  # fmt: skip


def _rows(g: Any) -> list[tuple[int, bool, str]]:
    rows = g.store.select("gaia_dq_rules", {"rule_id": RULE}, order_by="version")
    return [(int(r["version"]), bool(r["is_current"]), str(r["origin"])) for r in rows]


def _later() -> Any:
    return items.now() + timedelta(hours=3)  # past the hour in which a change may still be landing


def _nothing_to_report(g: Any) -> bool:
    later = _later()
    return not (
        audit_chain.item_changes(g.store, now=later)
        or audit_chain.reconcile_items(g.store, now=later)
        or audit_chain.unresolved_attempts(g.store, now=later)
    )


# --- saving a version --------------------------------------------------------------------------------------
def test_two_who_save_the_same_new_item_leave_one_row(g, s) -> None:
    _save(s, MODEL)
    with pytest.raises(items.ChangedMeanwhile):
        _save(s, AI)  # read before the other's row was there, so this is version 1 as well
    assert _rows(g) == [(1, True, "target_model")]
    assert _nothing_to_report(g)


def test_the_log_keeps_the_attempt_that_was_refused(g) -> None:
    s = NoTx(g.store)
    _save(s, MODEL)
    with pytest.raises(items.ChangedMeanwhile):
        _save(s, AI)
    log = g.store.select("gaia_audit_log", {"entity_type": "dq_rule"}, order_by="event_at")
    assert [(r["action"], r["outcome"]) for r in log] == [
        ("propose:target_model", "attempt"),
        ("propose:target_model", "done"),
        ("propose:ai", "attempt"),
        ("propose:ai", "failed"),
    ]
    said = items.loads(log[3]["after_json"], {})
    assert said["attempt"] == log[2]["event_id"] and "Someone else just changed this one" in said["error"]


def test_two_who_change_the_same_version_leave_one_new_one(g, s) -> None:
    first = _save(s, MODEL)
    _save(s, AI, previous=dict(first), severity="warn")
    with pytest.raises(items.ChangedMeanwhile):
        _save(s, ("import", "user:eng@x", "ours"), previous=dict(first))  # still holds version 1
    # the other's version 2 stays the current one: the one who lost touches only the version they read
    assert _rows(g) == [(1, False, "target_model"), (2, True, "ai")]
    assert _nothing_to_report(g)


def test_a_refused_change_never_leaves_an_item_without_a_current_version(g, s) -> None:
    first = _save(s, MODEL)
    # a version 2 that isn't current, put there outside Gaia
    g.store.insert("gaia_dq_rules", [{**_rule(*AI), "version": 2, "is_current": False}])
    with pytest.raises(items.ChangedMeanwhile):
        _save(s, AI, previous=dict(first))
    assert _rows(g) == [(1, True, "target_model"), (2, False, "ai")]


def test_the_one_who_lost_puts_back_only_what_they_ended(g, s) -> None:
    first = _save(s, MODEL)
    second = _save(s, AI, previous=dict(first))
    # a third writer read version 2 and is between ending it and saving version 3
    g.store.update("gaia_dq_rules", {"is_current": False}, {"rule_id": RULE, "version": 2})
    with pytest.raises(items.ChangedMeanwhile):
        _save(s, ("import", "user:eng@x", "ours"), previous=dict(first))  # still holds version 1
    assert _rows(g) == [(1, False, "target_model"), (2, False, "ai")]  # version 1 wasn't theirs to put back
    _save(s, MODEL, previous=dict(second))
    assert [(v, cur) for v, cur, _ in _rows(g)] == [(1, False), (2, False), (3, True)]


def _stopped(*_: Any) -> bool:
    raise RuntimeError("the warehouse stopped")


def test_a_save_that_failed_puts_back_the_version_it_ended(g, s, monkeypatch) -> None:
    first = _save(s, MODEL)
    monkeypatch.setattr(g.store, "insert_if_absent", _stopped, raising=False)
    with pytest.raises(RuntimeError, match="the warehouse stopped"):
        _save(s, AI, previous=dict(first))
    assert _rows(g) == [(1, True, "target_model")]


def test_but_not_beside_a_version_that_got_in_meanwhile(g, monkeypatch) -> None:
    first = _save(NoTx(g.store), MODEL)

    def theirs_then_stopped(table: str, row: dict[str, Any], key: Any) -> bool:
        g.store.insert(table, [{**row, "origin": "import"}])  # someone else's version 2, a moment earlier
        return _stopped()

    monkeypatch.setattr(g.store, "insert_if_absent", theirs_then_stopped, raising=False)
    with pytest.raises(RuntimeError, match="the warehouse stopped"):
        _save(NoTx(g.store), AI, previous=dict(first))
    assert _rows(g) == [(1, False, "target_model"), (2, True, "import")]


def test_another_item_and_the_next_version_go_in_as_before(g, s) -> None:
    first = _save(s, MODEL)
    second = _save(s, AI, previous=first)
    other = _save(s, MODEL, rule_id=f"{TABLE}:not_null_sale_date", column_name="sale_date")
    assert (first["version"], second["version"], other["version"]) == (1, 2, 1)
    assert _rows(g) == [(1, False, "target_model"), (2, True, "ai")]
    assert _nothing_to_report(g)


# --- many at once (D-246) ------------------------------------------------------------------------------------
class Counting(NoTx):
    def __init__(self, inner: Any) -> None:
        super().__init__(inner)
        self.writes: list[str] = []

    def __getattr__(self, name: str) -> Any:
        f = super().__getattr__(name)
        if name not in ("insert", "insert_if_absent", "insert_absent", "update"):
            return f

        def counted(table: str, *a: Any, **k: Any) -> Any:
            self.writes.append(f"{name} {table}")
            return f(table, *a, **k)

        return counted


def _many(store: Any, who: tuple[str, str, str], changes: list[Any]) -> list[bool]:
    return items.add_versions(
        store, "dq_rule", changes, actor=who[1], actor_type=ActorType.AI, action=f"propose:{who[0]}"
    )


def _rules(n: int, who: tuple[str, str, str] = AI) -> list[dict[str, Any]]:
    return [_rule(*who, rule_id=f"{TABLE}:r{i}") for i in range(n)]


def test_many_go_in_with_three_writes_and_the_log_of_one_at_a_time(g) -> None:
    s = Counting(g.store)
    assert _many(s, AI, [(None, r) for r in _rules(40)]) == [True] * 40
    assert s.writes == ["insert gaia_audit_log", "insert_absent gaia_dq_rules", "insert gaia_audit_log"]
    log = g.store.select("gaia_audit_log", {"entity_type": "dq_rule"})
    assert sorted(r["outcome"] for r in log) == ["attempt"] * 40 + ["done"] * 40
    named = {items.loads(r["after_json"], {}).get("attempt") for r in log if r["outcome"] == "done"}
    assert named == {r["event_id"] for r in log if r["outcome"] == "attempt"}
    assert _nothing_to_report(g)


def test_one_that_someone_changed_meanwhile_keeps_theirs_and_the_rest_go_in(g, s) -> None:
    first = _rules(3, MODEL)
    _many(s, MODEL, [(None, r) for r in first])
    theirs = _rules(3, AI)[1]
    assert _many(s, AI, [(dict(first[1]), theirs)]) == [True]
    mine = _rules(3, ("import", "user:eng@x", "ours"))
    saved = _many(
        s, ("import", "user:eng@x", "ours"), [(dict(f), m) for f, m in zip(first, mine, strict=True)]
    )
    assert saved == [True, False, True]
    now = items.get_current_many(g.store, "dq_rule", [f"{TABLE}:r{i}" for i in range(3)])
    assert [(r["version"], r["origin"]) for _, r in sorted(now.items())] == [
        (2, "import"),
        (2, "ai"),
        (2, "import"),
    ]
    assert _nothing_to_report(g)


def test_a_batch_that_failed_puts_every_version_back(g, monkeypatch) -> None:
    s = NoTx(g.store)
    first = _rules(3, MODEL)
    _many(s, MODEL, [(None, r) for r in first])
    monkeypatch.setattr(g.store, "insert_absent", _stopped)
    with pytest.raises(RuntimeError, match="the warehouse stopped"):
        _many(s, AI, [(dict(f), n) for f, n in zip(first, _rules(3), strict=True)])
    now = items.get_current_many(g.store, "dq_rule", [f"{TABLE}:r{i}" for i in range(3)])
    assert [(r["version"], r["origin"]) for r in now.values()] == [(1, "target_model")] * 3
    failed = g.store.select("gaia_audit_log", {"entity_type": "dq_rule", "outcome": "failed"})
    assert len(failed) == 3


def test_the_same_item_twice_in_a_batch_is_refused(g) -> None:
    with pytest.raises(ValueError, match="twice"):
        _many(NoTx(g.store), AI, [(None, _rule(*AI)), (None, _rule(*AI))])


# --- the two jobs --------------------------------------------------------------------------------------------
ASSET = AssetRef.parse(TABLE)
SCHEMA = TableSchema(asset=ASSET, columns=[ColumnSchema(name="store_id", data_type="string")])


def _draft(origin: str, why: str, **params: Any) -> Draft:
    rule = DraftedRule(
        id="not_null_store_id", type="not_null", column="store_id", params=params, severity="error",
        description="store_id is required by the target model.", rationale=why, confidence=0.9,
    )  # fmt: skip
    return Draft(rule, [], origin)


def _propose(g: Any, d: Draft, by: str) -> drafting.DraftStats:
    stats = drafting.DraftStats()
    drafting.propose(
        g, ASSET, SCHEMA, [d], proposed_by=by, owner="owner@x", stats=stats, actor_type=ActorType.AI
    )
    return stats


@pytest.fixture()
def at_once(g, monkeypatch) -> Any:
    """The drafting job reads a rule before the publish job's row for it is there: the first look at each rule
    finds nothing."""
    monkeypatch.setattr(
        drafting,
        "dry_run",
        lambda g, asset, schema, drafts: {
            f"{TABLE}:{d.rule.id}": RuleResult(f"{TABLE}:{d.rule.id}", 0, d.rule, rows_checked=10)
            for d in drafts
        },
    )
    _propose(g, _draft("target_model", MODEL[2]), MODEL[1])
    monkeypatch.setattr(items, "get_current_many", lambda *_: {})
    return g


def test_two_jobs_that_draft_the_same_rule_save_it_once(at_once) -> None:
    stats = _propose(at_once, _draft("ai", AI[2]), AI[1])
    assert _rows(at_once) == [(1, True, "target_model")]
    assert (stats.proposed, stats.unchanged, stats.kept_decided) == (0, 1, 0)
    assert _nothing_to_report(at_once)


def test_a_different_check_under_the_same_name_goes_on_top(at_once) -> None:
    stats = _propose(at_once, _draft("ai", AI[2], treat_blank_as_null=True), AI[1])
    assert _rows(at_once) == [(1, False, "target_model"), (2, True, "ai")]
    assert (stats.proposed, stats.unchanged) == (1, 0)
    assert _nothing_to_report(at_once)


def test_a_rule_that_was_decided_meanwhile_is_kept(at_once) -> None:
    at_once.store.update("gaia_dq_rules", {"status": "approved"}, {"rule_id": RULE})
    stats = _propose(at_once, _draft("ai", AI[2], treat_blank_as_null=True), AI[1])
    assert _rows(at_once) == [(1, True, "target_model")]
    assert (stats.proposed, stats.unchanged, stats.kept_decided) == (0, 0, 1)


# --- what the nightly check says about a version that is there twice ---------------------------------------
def _as_it_was(store: Any, monkeypatch: Any) -> None:
    """Before D-242 a version was inserted whatever was there."""
    monkeypatch.setattr(
        store, "insert_if_absent", lambda table, row, key: store.insert(table, [row]) or True, raising=False
    )


def test_a_version_that_is_there_twice_is_said_to_be(g, monkeypatch) -> None:
    _as_it_was(g.store, monkeypatch)
    _save(g.store, MODEL)
    _save(g.store, AI)
    assert _rows(g) == [(1, True, "target_model"), (1, True, "ai")]
    (found,) = audit_chain.item_changes(g.store, now=_later())
    assert found.kind == "item_changed" and found.subject == f"dq_rule:{RULE}:v1"
    assert "version 1 is in gaia_dq_rules 2 times, and one version is one row" in found.detail
    assert "records 2 saves of it: propose:target_model by mapping:Sales at " in found.detail
    assert "; propose:ai by ai:databricks:dq_rules.v3 at " in found.detail
    assert "no longer holds" not in found.detail  # what it said on Dec 24, about one of the two rows


def test_a_second_row_that_nobody_recorded_is_said_to_have_no_record(g) -> None:
    _save(g.store, MODEL)
    g.store.insert("gaia_dq_rules", [{**_rule(*AI), "version": 1, "is_current": True}])
    (found,) = audit_chain.item_changes(g.store, now=_later())
    assert "is in gaia_dq_rules 2 times" in found.detail
    assert "records one save of it (propose:target_model by mapping:Sales at " in found.detail
    assert found.detail.endswith("so the other row has no record.")
