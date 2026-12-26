"""Masking off (D-150): admins only, with a reason, for a limited time; logged, fingerprinted, fails closed."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from slice2_fakes import ENGINEER_GROUP, gaia

from gaia.domain import Actor, evidence
from gaia.jobs.core import config_fingerprint, job_setup
from gaia.services import access_log, items, masking_window, settings

ADMIN = Actor(name="gaia-admin@insightglobal.example")
ENGINEER = Actor(name="eng@x", groups=[ENGINEER_GROUP])


@pytest.fixture()
def g(store) -> Any:
    access_log.DEDUPE.clear()
    gg = gaia(store)
    job_setup(gg, "core")
    yield gg
    access_log.DEDUPE.clear()


def _model(g: Any, actor: Actor) -> Any:
    from gaia.ui.model import AppModel

    return AppModel(g, actor, session_id="s1")


def test_masking_on_by_default(g) -> None:
    st = masking_window.current(g)
    assert st.on and st.masking_off_id is None
    assert settings.effective(g.cfg, g.store).privacy.mask_pii is True


def test_turn_off_needs_reason_and_limit(g) -> None:
    with pytest.raises(ValueError, match="Enter why"):
        masking_window.turn_off(g, ADMIN, reason=" ")
    with pytest.raises(ValueError, match="at most"):
        masking_window.turn_off(g, ADMIN, reason="r", hours=10_000)
    assert masking_window.current(g).on


def test_off_then_on_is_logged_and_hashed(g) -> None:
    st = masking_window.turn_off(g, ADMIN, reason="investigate a mismatch", hours=2)
    assert not st.on and st.masking_off_id and st.reason == "investigate a mismatch"
    assert settings.effective(g.cfg, g.store).privacy.mask_pii is False
    (off,) = g.store.select("gaia_audit_log", {"action": "masking_off"})
    assert off["actor"] == ADMIN.name and off["reason"] == "investigate a mismatch"
    assert json.loads(off["after_json"])["masking_off_id"] == st.masking_off_id
    with pytest.raises(ValueError, match="already off"):
        masking_window.turn_off(g, ADMIN, reason="again")
    masking_window.turn_on(g, ADMIN, reason="done")
    assert masking_window.current(g).on
    rows = g.store.select("gaia_masking_windows")
    assert sorted(r["state"] for r in rows) == ["off", "on"]
    for r in rows:
        assert r["row_hash"] == evidence.row_hash("gaia_masking_windows", r)
    assert g.store.select("gaia_audit_log", {"action": "masking_on"})


def test_window_expires_on_its_own(g) -> None:
    st = masking_window.turn_off(g, ADMIN, reason="short look", hours=1)
    later = items.now() + timedelta(hours=2)
    assert masking_window.current(g, later).on  # reads expire without writing
    assert masking_window.expire_due(g, later) == {"expired": st.masking_off_id}
    (on,) = g.store.select("gaia_masking_windows", {"state": "on"})
    assert on["ended_reason"] == "expired" and on["actor"] == masking_window.SERVICE
    assert masking_window.expire_due(g, later) == {"expired": None}


def test_fails_closed_when_unreadable(g, monkeypatch: pytest.MonkeyPatch) -> None:
    masking_window.turn_off(g, ADMIN, reason="r", hours=1)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(masking_window, "windows", boom)
    assert masking_window.current(g).on


def test_install_can_forbid_masking_off(g) -> None:
    g.cfg.privacy.allow_masking_off = False
    with pytest.raises(ValueError, match="can't be turned off"):
        masking_window.turn_off(g, ADMIN, reason="r")


def test_yaml_mask_pii_false_is_ignored_and_audited(g) -> None:
    g.cfg.privacy.mask_pii = False
    assert masking_window.ignored_overrides(g) == {"gaia.yaml": False}
    assert masking_window.ignored_overrides(g) == {"gaia.yaml": False}
    assert len(g.store.select("gaia_audit_log", {"action": "masking_override_ignored"})) == 1
    assert settings.effective(g.cfg, g.store).privacy.mask_pii is True


def test_only_admins_turn_masking_off(g) -> None:
    with pytest.raises(PermissionError):
        _model(g, ENGINEER).turn_masking_off("r", 1)
    assert g.store.select("gaia_audit_log", {"action": "denied:masking_off"})
    st = _model(g, ADMIN).turn_masking_off("look at real values", 1, "Dana")
    assert st["on"] is False
    assert _model(g, ENGINEER).masking_state()["on"] is False
    _model(g, ADMIN).turn_masking_on("done")
    assert _model(g, ADMIN).masking_state()["on"] is True


def test_fingerprint_names_the_window(g) -> None:
    before = config_fingerprint(g)
    st = masking_window.turn_off(g, ADMIN, reason="r", hours=1)
    masking_window.refresh(g, force=True)
    after = config_fingerprint(g)
    assert before != after
    assert st.masking_off_id in json.dumps(after, default=str)


def test_views_while_off_are_marked_even_after_an_earlier_view(g) -> None:
    from slice2_fakes import proposed_meaning

    prof = {"column_name": "ZIP", "data_type": "string", "top_values": [{"value": "30301", "count": 5}]}
    g.store.insert(
        "gaia_profiles",
        [{"asset_id": "gaia_demo.crm.mbr_mstr", "column_name": "ZIP", "data_type": "string",
          "profile_json": json.dumps(prof)}],
    )  # fmt: skip
    m = proposed_meaning(g.store, col="ZIP")
    model = _model(g, ADMIN)
    model.item("column_meaning", m["meaning_id"])
    (on,) = g.store.select("gaia_access_log", {"purpose": "column_samples"})
    assert on["masking_on"] == 1 and on["masking_off_id"] is None
    st = masking_window.turn_off(g, ADMIN, reason="check a mismatch", hours=1)
    model.item("column_meaning", m["meaning_id"])  # same session, same item: a new masking state, a new row
    rows = g.store.select("gaia_access_log", {"purpose": "column_samples"})
    off = [r for r in rows if r["masking_off_id"] == st.masking_off_id]
    assert len(rows) == 2 and len(off) == 1 and off[0]["masking_on"] == 0


def test_cache_never_outlives_the_window(g, monkeypatch: pytest.MonkeyPatch) -> None:
    masking_window.turn_off(g, ADMIN, reason="r", hours=1)
    assert not masking_window.refresh(g).on and g.cfg.privacy.mask_pii is False
    later = items.now() + timedelta(hours=2)
    monkeypatch.setattr(masking_window.items, "now", lambda: later)
    assert masking_window.refresh(g).on  # cached for 30 s, but not past expires_at
    assert g.cfg.privacy.mask_pii is True


def test_masking_comes_back_on_mid_job(g) -> None:
    import time

    masking_window.turn_off(g, ADMIN, reason="r", hours=0.0003)  # about a second
    masking_window.refresh(g, force=True)
    cfg = g.cfg
    assert cfg.privacy.mask_pii is False
    time.sleep(1.8)  # no further read: the timer turns it back on, in the cfg a job already holds
    assert cfg.privacy.mask_pii is True and g.cfg.privacy.mask_pii is True


def test_who_agreed_is_kept_and_listed_as_an_exception(g) -> None:
    from gaia.services import separation

    g.cfg.review.two_people = True  # a company that asks for two people
    with pytest.raises(ValueError, match="someone other than you"):
        _model(g, ADMIN).turn_masking_off("look", 1, ADMIN.name)
    with pytest.raises(ValueError, match="someone other than you"):
        _model(g, ADMIN).turn_masking_off("look", 1)
    with pytest.raises(ValueError, match="has a role in Gaia"):
        _model(g, ADMIN).turn_masking_off("look", 1, "Dana, privacy office")
    g.cfg.review.two_people = False
    _model(g, ADMIN).turn_masking_off("look at a mismatch", 1, "Dana, privacy office")
    (row,) = masking_window.windows(g.store)[:1]
    assert "Approved by Dana, privacy office" in row["reason"]
    assert [r["sod_exception"] for r in separation.exceptions(g.store) if r["action"] == "masking_off"] == [
        "masking_off"
    ]


def test_an_admin_alone_may_turn_masking_off_and_it_is_an_exception(g) -> None:
    from gaia.services import separation

    _model(g, ADMIN).turn_masking_off("look at a mismatch", 1)
    assert not masking_window.current(g).on
    assert [r["sod_exception"] for r in separation.exceptions(g.store) if r["action"] == "masking_off"] == [
        "masking_off"
    ]


def test_what_was_kept_while_masked_stays_masked(g) -> None:
    """D-262: the log said "Real values" for rows that Gaia had kept masked before masking was turned off."""
    before = "2020-01-01T00:00:00+00:00"
    assert not masking_window.was_off(g.store, before) and masking_window.was_off(g.store, None)
    now = items.now()
    row = masking_window._row(
        "off", "w1", "a", starts_at=now - timedelta(hours=1), expires_at=now + timedelta(hours=1)
    )
    g.store.insert("gaia_masking_windows", [row])
    assert masking_window.was_off(g.store, now)
    assert not masking_window.was_off(g.store, now - timedelta(hours=2))
    assert not masking_window.was_off(g.store, now + timedelta(hours=2))
