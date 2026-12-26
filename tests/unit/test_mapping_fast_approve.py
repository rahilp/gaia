"""Two Approve buttons pressed right after each other in Mapping: neither is lost, and one Undo covers both."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gaia.ui import evidence_words, workbench
from gaia.ui.workbench import _decide_pressed, _press


class Again(Exception):
    pass


@pytest.fixture
def page(monkeypatch: Any) -> Any:
    state: dict[str, Any] = {}
    asked: list[str] = []
    told: list[Any] = []

    def rerun() -> None:
        raise Again

    monkeypatch.setattr(workbench.st, "session_state", state)
    monkeypatch.setattr(workbench.st, "rerun", rerun)
    monkeypatch.setattr(workbench.ui, "_guard", lambda fn, *a: fn(*a))
    monkeypatch.setattr(workbench.ui, "_remember", lambda *a: told.append(a))
    monkeypatch.setattr(workbench.ui, "_recheck_due", lambda *_: None)
    monkeypatch.setattr(workbench.ui, "_run", dict)
    return SimpleNamespace(state=state, asked=asked, told=told)


def _w(**status: str) -> dict[str, Any]:
    return {"mappings": [{"mapping_id": k, "status": v} for k, v in status.items()]}


def test_both_are_approved_and_one_undo_covers_them(page: Any) -> None:
    m: Any = SimpleNamespace(approve=lambda t, iid: page.asked.append(iid) or True)
    _press("k", "mapping", "a", 1, "city approved.")
    _press("k", "mapping", "a", 1, "city approved.")  # the same button twice is one decision
    _press("k", "mapping", "b", 2, "state approved.")
    with pytest.raises(Again):
        _decide_pressed(m, _w(a="proposed", b="needs_owner"), [], "k")
    assert page.asked == ["a", "b"]
    assert page.told == [("k", "city approved. state approved.", [("mapping", "a", 1), ("mapping", "b", 2)])]
    _decide_pressed(m, _w(a="approved", b="approved"), [], "k")  # nothing left to do
    assert len(page.told) == 1


def test_the_second_press_cuts_the_first_one_short(page: Any) -> None:
    class Cut(Exception):
        pass

    def approve(_t: str, iid: str) -> bool:
        page.asked.append(iid)
        if len(page.asked) == 1:
            raise Cut  # Streamlit starts the page again for the second press, after the first was saved
        return True

    m: Any = SimpleNamespace(approve=approve)
    _press("k", "mapping", "a", 1, "city approved.")
    with pytest.raises(Cut):
        _decide_pressed(m, _w(a="proposed", b="proposed"), [], "k")
    _press("k", "map_join", "j", 4, "Join approved.")
    with pytest.raises(Again):
        _decide_pressed(m, _w(a="approved"), [{"item_id": "j", "status": "proposed"}], "k")
    assert page.asked == ["a", "j"]
    assert page.told[0][2] == [("mapping", "a", 1), ("map_join", "j", 4)]


def test_a_draft_that_changed_since_is_not_approved(page: Any, monkeypatch: Any) -> None:
    """The press was for version 1, and by the time Gaia looked, version 2 with other SQL stood there."""
    said: list[str] = []
    monkeypatch.setattr(workbench.st, "warning", said.append)
    m: Any = SimpleNamespace(approve=lambda t, iid: page.asked.append(iid) or True)
    now = {"mapping_id": "a", "status": "proposed", "version": 2, "target_column": "city"}
    _press("k", "mapping", "a", 1, "city approved.")
    _decide_pressed(m, {"mappings": [now]}, [], "k")
    assert page.asked == [] and page.state["k_pressed"] == [] and page.told == []
    assert said and said[0].startswith("city changed while you were viewing it")
    _press("k", "mapping", "a", 2, "city approved.")
    with pytest.raises(Again):
        _decide_pressed(m, {"mappings": [now]}, [], "k")
    assert page.asked == ["a"]


def test_one_that_cant_be_approved_stays_and_isnt_tried_forever(page: Any) -> None:
    m: Any = SimpleNamespace(approve=lambda *_: None)
    _press("k", "mapping", "a", 1, "city approved.")
    _decide_pressed(m, _w(a="proposed"), [], "k")
    assert page.state["k_pressed"] == [] and page.told == []


def test_match_scores_are_not_shown_to_a_person() -> None:
    assert evidence_words.said("model: LOC has a strong match score (0.7778) and fits.") == (
        "LOC has a strong match and fits."
    )
    assert evidence_words.said("candidate score 0.41 (rank 2 of 5)") == (
        "By name and type alone, 1 of the 5 closest source columns fits better."
    )
    assert (
        evidence_words.said("name match 0.45")
        == "Its name fits the new column's name or description only in part."
    )


def test_a_key_that_repeats_a_little_is_said() -> None:
    from gaia.services.mapping.grain import fit_words

    assert fit_words("txn_hdr", 8000, 8000) == "They fit."
    assert "except that 40 of 8,040 rows of txn_hdr repeat the key of another row" in fit_words(
        "txn_hdr", 8040, 8000
    )
