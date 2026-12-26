"""What a person decided stands, also when a job saves its own version at the same moment.

Found on the test workspace on Dec 25: a mask was turned down while a job checked it, and came back to the list as if
nobody had decided."""

from __future__ import annotations

from typing import Any

import pytest
from test_one_row_a_version import AI, MODEL, RULE, _nothing_to_report, _rule, _save, g, s  # noqa: F401

from gaia.domain import Actor
from gaia.domain.enums import ActorType, Status
from gaia.services import items, review
from gaia.services.review import ReviewService

SAM = Actor(name="sam@example.com")


def _reject(store: Any, row: dict[str, Any]) -> dict[str, Any]:
    more = {"reviewer": SAM.name, "reviewed_at": items.now(), "review_note": "not needed"}
    return items.set_status(store, "dq_rule", dict(row), Status.REJECTED, actor=SAM.name, extra=more)


def _states(g: Any) -> list[tuple[int, str, bool]]:  # noqa: F811
    rows = g.store.select("gaia_dq_rules", {"rule_id": RULE}, order_by="version")
    return [(int(r["version"]), str(r["status"]), bool(r["is_current"])) for r in rows]


def test_a_job_never_writes_over_a_decision_made_while_it_worked(g, s) -> None:  # noqa: F811
    read = _save(s, MODEL)
    _reject(s, read)
    with pytest.raises(items.ChangedMeanwhile):
        _save(s, AI, previous=dict(read))
    assert _states(g) == [(1, "rejected", True)]
    with items.decision_stands("the rule"):  # a job goes on with the rest
        _save(s, AI, previous=dict(read))
    assert _states(g) == [(1, "rejected", True)] and _nothing_to_report(g)


def test_one_decided_item_in_a_batch_stays_and_the_rest_are_saved(g, s) -> None:  # noqa: F811
    read = _save(s, MODEL)
    other = _save(s, MODEL, rule_id=f"{RULE}_2")
    _reject(s, read)
    saved = items.add_versions(
        s,
        "dq_rule",
        [(dict(read), _rule(*AI)), (dict(other), _rule(*AI, rule_id=f"{RULE}_2"))],
        actor=AI[1],
        actor_type=ActorType.AI,
        action="propose:ai",
    )
    assert saved == [False, True] and _states(g) == [(1, "rejected", True)]
    assert items.get_current(g.store, "dq_rule", f"{RULE}_2")["version"] == 2
    assert _nothing_to_report(g)


def test_a_job_that_replaces_its_own_item_still_can(g, s) -> None:  # noqa: F811
    read = _save(s, MODEL)
    items.set_status(s, "dq_rule", dict(read), Status.SUPERSEDED, actor="gaia:x", check=False)
    _save(s, AI, previous=dict(read))
    assert _states(g) == [(1, "superseded", False), (2, "proposed", True)]


def test_a_decision_on_a_replaced_version_is_not_lost_without_a_word(g, s) -> None:  # noqa: F811
    read = _save(s, MODEL)
    _save(s, AI, previous=dict(read))
    with pytest.raises(items.ChangedMeanwhile):
        _reject(s, read)
    assert _states(g) == [(1, "proposed", False), (2, "proposed", True)]


def _between(monkeypatch, g: Any, then: Any) -> None:  # noqa: F811
    """The job has ended version 1 and saves version 2 a moment later."""
    g.store.update("gaia_dq_rules", {"is_current": False}, {"rule_id": RULE, "version": 1})
    monkeypatch.setattr(review.time, "sleep", lambda _: then())
    monkeypatch.setattr(ReviewService, "_require", lambda *a, **k: None)


def test_a_no_while_a_job_saves_the_same_thing_goes_on_the_new_version(g, monkeypatch) -> None:  # noqa: F811
    _save(g.store, MODEL)
    _between(
        monkeypatch, g, lambda: g.store.insert("gaia_dq_rules", [_rule(*MODEL, version=2, is_current=True)])
    )
    ReviewService(g.store).reject("dq_rule", RULE, SAM, reason="not needed")
    assert _states(g) == [(1, "proposed", False), (2, "rejected", True)]


def test_a_no_is_not_put_on_something_else(g, monkeypatch) -> None:  # noqa: F811
    _save(g.store, MODEL)
    new = _rule(*AI, version=2, is_current=True, severity="warn")
    _between(monkeypatch, g, lambda: g.store.insert("gaia_dq_rules", [new]))
    with pytest.raises(items.ChangedMeanwhile, match="nothing was saved"):
        ReviewService(g.store).reject("dq_rule", RULE, SAM, reason="not needed")
    assert _states(g) == [(1, "proposed", False), (2, "proposed", True)]
