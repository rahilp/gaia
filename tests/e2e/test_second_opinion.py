"""D-187: a second model checks the drafts Gaia is sure about, and what both agree on can be approved without
a person once an admin turns that on."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from gaia.domain.config import load_config
from gaia.domain.review import Actor
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import autopilot, items
from gaia.services import second_opinion as so
from gaia.services.review import ReviewService

DEMO_CONFIG = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
ENGINEER = Actor(name="data-engineers@crunchyfit.example")
OTHER_ENGINEER = Actor(name="data-engineers@crunchyfit.example", groups=[])


@pytest.fixture(scope="module")
def described(demo_data: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    state = tmp_path_factory.mktemp("second") / "state.db"
    g = build_local(load_config(DEMO_CONFIG), demo_data, state)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    return state


@pytest.fixture()
def g(cfg: Any, demo_data: Path, described: Path, tmp_path: Path) -> Any:
    for f in described.parent.iterdir():
        shutil.copy(f, tmp_path / f.name)
    return build_local(cfg, demo_data, tmp_path / "state.db")


def _sure(g: Any) -> list[dict[str, Any]]:
    rows = g.store.select("gaia_column_meanings", {"is_current": True, "status": "proposed"})
    return [r for r in rows if so._sure(g, r)]


def _by_gaia(g: Any) -> list[dict[str, Any]]:
    rows = g.store.select("gaia_column_meanings", {"is_current": True, "reviewer": so.AUTO_REVIEWER})
    return [r for r in rows if r["status"] in ("approved", "published")]


def _opinions(g: Any) -> dict[str, dict[str, Any]]:
    return {str(r["item_id"]): r for r in g.store.select(so.TABLE, order_by="checked_at")}


def test_the_meanings_job_checks_what_gaia_is_sure_about_and_nothing_else(g) -> None:
    sure = _sure(g)
    seen = _opinions(g)
    assert sure and set(seen) == {str(r["meaning_id"]) for r in sure}
    # one call per table that had a sure draft, logged like any other call
    calls = g.store.select("gaia_llm_calls", {"purpose": "second_opinion"})
    assert len(calls) == len({str(r["asset_id"]) for r in sure})
    assert all(c["status"] == "ok" and c["prompt_template"] == "second_opinion.v3" for c in calls)
    one = next(iter(seen.values()))
    assert one["verdict"] in ("agree", "disagree", "unsure") and one["call_id"] and one["draft_hash"]


def test_a_second_run_asks_nothing_and_an_edited_draft_is_asked_again(g) -> None:
    before = len(g.store.select("gaia_llm_calls", {"purpose": "second_opinion"}))
    job_infer(g)
    assert len(g.store.select("gaia_llm_calls", {"purpose": "second_opinion"})) == before
    row = _sure(g)[0]
    new = {**row, "description": "Something else entirely.", "proposed_at": items.now()}
    items.add_version(
        g.store, "column_meaning", row, new, actor="rule:test", actor_type="service", action="x"
    )
    assert [len(v) for v in so.unchecked(g).values()] == [1]
    job_infer(g)
    assert len(g.store.select("gaia_llm_calls", {"purpose": "second_opinion"})) == before + 1


def test_a_newer_check_reads_again_only_what_the_older_one_doubted(g) -> None:
    doubted, agreed = _sure(g)[:2]
    g.store.update(so.TABLE, {"prompt_template": "second_opinion.v1"}, {"item_type": so.ITEM_TYPE})
    g.store.update(so.TABLE, {"verdict": "unsure"}, {"item_id": str(doubted["meaning_id"])})
    todo = [r["meaning_id"] for rows in so.unchecked(g).values() for r in rows]
    assert todo == [doubted["meaning_id"]] and agreed["meaning_id"] not in todo
    before = len(g.store.select("gaia_llm_calls", {"purpose": "second_opinion"}))
    job_infer(g)
    assert len(g.store.select("gaia_llm_calls", {"purpose": "second_opinion"})) == before + 1
    assert _opinions(g)[str(doubted["meaning_id"])]["prompt_template"] == so.versioned(so.PURPOSE)
    assert so.unchecked(g) == {}  # and a doubt from the current check is not asked again


def test_the_checker_sees_the_draft_but_not_the_first_models_reasons(g) -> None:
    row = _sure(g)[0]
    g.store.delete(so.TABLE, {"item_id": str(row["meaning_id"])})
    backend = g.llm_backend
    backend.calls.clear()
    so.review(g, g.gateway(run_id=None), [str(row["asset_id"])])
    (call,) = [c for c in backend.calls if c["purpose"] == "second_opinion"]
    ctx = call["context"]
    assert [d["column_name"] for d in ctx["drafts"]] == [row["column_name"]]
    assert [c["name"] for c in ctx["columns"]] == [row["column_name"]]  # evidence for that column only
    assert set(ctx["drafts"][0]) == {"column_name", *so.HASHED}  # no confidence, no evidence strings


def test_nothing_is_approved_until_an_admin_turns_it_on(g) -> None:
    assert not g.cfg.review.auto_approve
    assert so.auto_approve(g) == [] and not so.waiting_to_approve(g)
    assert "approved" not in autopilot.advance(g, actor="job")


def _disagree_with(column: str) -> FakeBackend:
    def answer(ctx: dict[str, Any]) -> dict[str, Any]:
        out = DEFAULT_RESPONDERS["second_opinion"](ctx)
        for c in out["columns"]:
            if c["column_name"] == column:
                c.update(verdict="disagree", reason="The values look like dates, not amounts.")
        return out

    return FakeBackend(responders={**DEFAULT_RESPONDERS, "second_opinion": answer})


def test_gaia_approves_what_both_models_agree_on_and_leaves_the_rest(g) -> None:
    sure = _sure(g)
    doubted = next(r for r in sure if str(r.get("pii") or "none") == "none")
    g.store.delete(so.TABLE, {})
    g.llm_backend = _disagree_with(str(doubted["column_name"]))
    so.review(g, g.gateway(run_id=None))
    g.cfg.review.auto_approve = True
    assert so.waiting_to_approve(g) and autopilot.has_work(g)
    did = autopilot.advance(g, actor="job")
    now = {str(r["meaning_id"]): r for r in g.store.select("gaia_column_meanings", {"is_current": True})}
    approved = [r for r in now.values() if r.get("reviewer") == so.AUTO_REVIEWER]
    assert did["approved"] == len(approved) > 0
    seen = _opinions(g)
    for r in approved:
        assert r["status"] == "approved" and str(r.get("pii") or "none") == "none"
        assert seen[str(r["meaning_id"])]["verdict"] == "agree"
        assert "second model" in r["review_note"]
    # the one the checker doubted, and every personal column, still wait for a person
    assert now[str(doubted["meaning_id"])]["status"] == "proposed"
    personal = [r for r in sure if str(r.get("pii") or "none") != "none"]
    assert all(now[str(r["meaning_id"])]["status"] == "proposed" for r in personal)
    # each approval is its own audit row, by a service, never a person's
    audit = g.store.select("gaia_audit_log", {"action": so.AUTO_APPROVE})
    assert len(audit) == len(approved)
    assert {a["actor"] for a in audit} == {so.AUTO_ACTOR} and {a["actor_type"] for a in audit} == {"service"}
    assert {a["approval_kind"] for a in audit} == {"auto"}
    assert autopilot.advance(g, actor="job").get("approved") is None  # and nothing is approved twice


def test_anyone_who_may_approve_can_undo_it_and_it_stays_undone(g) -> None:
    g.cfg.review.auto_approve = True
    (iid, *_rest) = so.auto_approve(g)
    review = ReviewService(g.store)
    row = review.get("column_meaning", iid)
    with pytest.raises(PermissionError):
        review.undo(
            "column_meaning", iid, Actor(name="nobody@crunchyfit.example"), version=int(row["version"])
        )
    back = review.undo("column_meaning", iid, ENGINEER, version=int(row["version"]))
    assert back["status"] == "proposed" and back["review_note"] == items.UNDONE
    assert iid not in so.auto_approve(g)
    assert review.get("column_meaning", iid)["status"] == "proposed"
    # the same for one a person reopened: once a person has touched a draft, it stays with people
    other = str(_by_gaia(g)[0]["meaning_id"])
    review.retire("column_meaning", other, ENGINEER, reason="Not what the column holds")
    review.reopen("column_meaning", other, ENGINEER, note="Look again")
    assert review.get("column_meaning", other)["status"] == "proposed"
    assert other not in so.auto_approve(g)
    assert review.get("column_meaning", other)["status"] == "proposed"
    # the words didn't change, so the second opinion still stands and no new call is needed
    assert not any(str(r["meaning_id"]) == iid for rows in so.unchecked(g).values() for r in rows)


def test_approve_all_skips_what_the_second_model_doubts(g) -> None:
    row = _sure(g)[0]
    g.store.update(
        so.TABLE,
        {"verdict": "disagree", "reason": "It names a unit the data doesn't show."},
        {"item_id": str(row["meaning_id"])},
    )
    other = _sure(g)[1]
    res = ReviewService(g.store).bulk_approve(
        "column_meaning", [str(row["meaning_id"]), str(other["meaning_id"])], ENGINEER
    )
    assert res.approved == [str(other["meaning_id"])]
    assert "second model disagreed" in res.skipped[str(row["meaning_id"])]


def test_no_second_opinions_once_the_budget_is_nearly_used(g) -> None:
    g.store.delete(so.TABLE, {})
    g.cfg.llm.max_tokens_per_month = 1000
    gateway = g.gateway(run_id=None)
    gateway.month_tokens = 850  # under the limit, inside the share kept for drafting
    stats = so.review(g, gateway)
    assert stats.llm_calls == 0 and stats.left_for_budget == len(_sure(g))


def test_autopilot_checks_older_drafts_once(g) -> None:
    g.store.delete(so.TABLE, {})
    due = [d for d in autopilot.due(g) if d.key == autopilot.SECOND_OPINION]
    assert [d.job for d in due] == ["gaia-core-infer-meanings"]
    g.cfg.review.second_opinion = False
    assert not [d for d in autopilot.due(g) if d.key == autopilot.SECOND_OPINION]


# -- In the app ---------------------------------------------------------------------------------------------
def _review_screen() -> None:
    from gaia.ui import screens, workbench

    workbench.meanings_review(screens._model(), "t")


def _app(g: Any, monkeypatch: Any) -> Any:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def get() -> Any:
        return g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(_review_screen, default_timeout=180)
    at.session_state["act_as"] = ENGINEER.name
    at.run()
    assert not at.exception, at.exception
    return at


def _words(at: Any) -> str:
    return " ".join(str(x.value) for x in at.markdown)


def test_the_review_screen_says_what_the_second_model_thought(g, monkeypatch) -> None:
    from gaia.ui.model import AppModel

    m = AppModel(g, ENGINEER)
    rows = [r for r in m.waiting(["column_meaning"]) if r.get("second_opinion")]
    assert rows and {r["second_opinion"]["verdict"] for r in rows} == {"agree"}
    at = _app(g, monkeypatch)
    assert "A second model checked the column meanings and agrees." in _words(at)
    sure = re.search(r"Gaia is sure about ([\d,]+) drafts", _words(at))
    assert sure, _words(at)[:400]
    doubted = rows[0]
    g.store.update(
        so.TABLE,
        {"verdict": "disagree", "reason": "It names a unit the data doesn't show."},
        {"item_id": str(doubted["item_id"])},
    )
    at = _app(g, monkeypatch)
    words = _words(at)
    n = int(sure.group(1).replace(",", "")) - 1
    assert f"Gaia is sure about {n:,} drafts" in words  # the doubted one left the banner
    assert "Second model disagrees" in words and "A second model checked the column meanings" in words


def test_what_gaia_approved_is_said_on_the_review_screen_with_one_undo(g, monkeypatch) -> None:
    from gaia.domain.assets import AssetRef
    from gaia.services.publish import publish_pending

    g.cfg.review.auto_approve = True
    done = so.auto_approve(g)
    publish_pending(g)
    one = ReviewService(g.store).get("column_meaning", done[0])
    where = (AssetRef.parse(one["asset_id"]), one["column_name"])
    assert one["status"] == "published" and g.publisher.get_column_comment(*where)
    at = _app(g, monkeypatch)
    said = f"Gaia approved {len(done):,} column meanings by itself this week"
    assert said in _words(at)
    next(b for b in at.button if b.key == "t_auto_undo").click().run()
    assert not at.exception, at.exception
    assert said not in _words(at)
    back = ReviewService(g.store).get("column_meaning", done[0])
    assert back["status"] == "proposed" and not g.publisher.get_column_comment(*where)
    assert so.auto_approve(g) == []  # undone ones stay with people


def test_turning_it_on_needs_a_reason(g) -> None:
    from gaia.services import settings

    admin = g.admin_principal()
    with pytest.raises(settings.SettingsError):
        settings.save(g.store, g.cfg, "review", {"auto_approve": True}, admin, "")
    settings.save(g.store, g.cfg, "review", {"auto_approve": True}, admin, "Agreed with the owners")
    assert settings.saved(g.store)["review"]["auto_approve"] is True
