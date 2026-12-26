"""To review and Audit keep their place in the address, and a decision says what happened."""

from __future__ import annotations

from typing import Any

import pytest
from test_questions_e2e import T, _draft

from gaia.jobs.core import job_setup
from gaia.services import items


def _screen(name: str) -> None:
    from gaia.ui.screens import render

    render(name)


@pytest.fixture()
def g(gaia_local: Any, monkeypatch: Any) -> Any:
    from gaia.ui import screens

    job_setup(gaia_local, "core")
    _draft(gaia_local, "mdvis", unclear=True)
    for col in ("city", "state", "zip"):
        _draft(gaia_local, col)

    def get() -> Any:
        return gaia_local

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    return gaia_local


def _open(g: Any, name: str, state: dict[str, Any] | None = None, **address: str) -> Any:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_screen, args=(name,), default_timeout=180)
    at.session_state["act_as"] = g.admin_principal()
    for k, v in (state or {}).items():
        at.session_state[k] = v
    for k, v in address.items():
        at.query_params[k] = v
    at.run()
    assert not at.exception, at.exception
    return at


def _address(at: Any) -> dict[str, str]:
    return {k: v[0] if isinstance(v, list) else v for k, v in dict(at.query_params).items()}


def _words(at: Any) -> str:
    return " ".join(str(x.value) for x in at.markdown) + " ".join(str(x.proto) for x in at.get("html"))


def test_a_reload_of_to_review_keeps_the_filters(g) -> None:
    at = _open(g, "Review queue")
    assert _address(at) == {}  # as it opens by itself
    at.selectbox(key="queue_conf").set_value(-90).run()
    assert not at.exception, at.exception
    assert _address(at) == {"sure": "-90"}
    again = _open(g, "Review queue", **_address(at))  # a new session, as after a reload
    assert again.selectbox(key="queue_conf").value == -90
    assert "1 of 4 waiting drafts match your filters" in _words(again)
    again.button(key="queue_clear").click().run()
    assert not again.exception, again.exception
    assert again.selectbox(key="queue_conf").value == 0 and _address(again) == {}


def test_an_address_with_nonsense_opens_the_page_as_usual(g) -> None:
    at = _open(g, "Review queue", show="nope", sure="12", page="x", **{"for": "nobody"})
    assert at.selectbox(key="queue_conf").value == 0 and _address(at) == {}
    assert not _open(g, "Audit", show="nope", since="yesterday", page="-3").exception


def test_a_reload_of_audit_keeps_the_tab_and_the_filters(g) -> None:
    at = _open(g, "Audit", show="runs", actor="ana")
    assert at.session_state["audit_src"] == "Runs"
    assert at.text_input(key="audit_actor").value == "ana"
    assert _address(at) == {"show": "runs", "actor": "ana"}


def test_least_sure_comes_first_when_only_the_unsure_are_shown(g) -> None:
    from gaia.domain import Actor
    from gaia.ui.model import AppModel

    m = AppModel(g, Actor(name=g.admin_principal()))
    assert {r["title"] for r in m.queue(below=0.9)} < {r["title"] for r in m.queue()}
    got = [float(r["confidence"] or 0) for r in m.queue(below=0.99)]
    assert got == sorted(got) and len(got) == 4


def test_home_and_to_review_count_the_same_questions(g) -> None:
    from gaia.domain import Actor
    from gaia.ui.model import AppModel

    row = _draft(g, "unsure")  # sent to its owner because Gaia is unsure, without a question
    g.store.update("gaia_column_meanings", {"status": "needs_owner"}, {"meaning_id": row["meaning_id"]})
    m = AppModel(g, Actor(name=g.admin_principal()))
    rows = [r for r in m.queue() if r["item_type"] == "column_meaning"]
    assert len(rows) == 5 and len(m._asking(rows)) == 1
    assert "Gaia has 1 question for you" in _words(_open(g, "Review queue"))


def test_a_decision_on_the_items_page_can_be_undone_and_never_hits_the_next_one(g) -> None:
    row = g.store.select("gaia_column_meanings", {"asset_id": T, "column_name": "city", "is_current": True})[
        0
    ]
    iid = str(row["meaning_id"])
    at = _open(g, "Review item", {"item": ("column_meaning", iid)})
    key = f"item_ok_{iid}_{row['version']}"
    at.button(key=key).click().run()
    assert not at.exception, at.exception
    assert items.get_current(g.store, "column_meaning", iid)["status"] in ("approved", "published")
    assert any("Approved" in x.value and ".." not in x.value for x in at.markdown) and not at.toast
    assert key not in [b.key for b in at.button]  # the next draft has a button of its own
    next(b for b in at.button if b.label == "Undo").click().run()
    assert not at.exception, at.exception
    assert items.get_current(g.store, "column_meaning", iid)["status"] == "proposed"


def test_undo_opens_the_list_the_draft_went_back_to(g) -> None:
    """After the last question the page goes on to the next kind; Undo then said nothing there."""
    g.store.delete("gaia_column_meanings", {"asset_id": T, "status": "proposed"})
    g.store.update(
        "gaia_column_meanings", {"status": "proposed", "question_for_owner": None}, {"asset_id": T}
    )
    row = g.store.select("gaia_column_meanings", {"asset_id": T, "is_current": True})[0]
    items.add_version(
        g.store,
        "table_meaning",
        None,
        {"asset_id": T, "business_name": "Members", "description": "People.", "status": "proposed",
         "confidence": 0.8, "proposed_by": "ai:fake", "proposed_at": items.now(), "assigned_role": "engineer"},
        actor="ai", actor_type="ai", action="propose",
    )  # fmt: skip
    at = _open(g, "Review queue", show="columns")
    next(b for b in at.button if b.label == "Approve").click().run()
    assert not at.exception, at.exception
    assert items.get_current(g.store, "column_meaning", str(row["meaning_id"]))["status"] != "proposed"
    assert at.session_state["queue_type"] == "tables"
    next(b for b in at.button if b.label == "Undo").click().run()
    assert not at.exception, at.exception
    assert at.session_state["queue_type"] == "columns"
    assert "Undone. It waits for your decision again." in _words(at)
