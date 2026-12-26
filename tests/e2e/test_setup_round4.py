"""What a new customer's admin ran into: an alarm nobody caused, owners for no table, and a job started twice."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_setup
from gaia.ui.model import AppModel


def admin(g: Any) -> AppModel:
    return AppModel(g, Actor(name=g.admin_principal()))


@pytest.fixture()
def chosen(gaia_local: Any) -> Any:
    """Tables are chosen and both approvals given; nothing is read yet."""
    cfg = gaia_local.cfg
    cfg.llm.models_approved = cfg.privacy.phi_store_acknowledged = True
    cfg.scope.include, cfg.scope.exclude, cfg.ownership.domains = (
        ["gaia_demo.crm.*", "gaia_demo.pos.*"],
        [],
        [],
    )
    gaia_local.extras["file_cfg"] = cfg  # saving any setting starts again from this
    job_setup(gaia_local, "core")
    return gaia_local


def area(name: str, tables: str) -> dict[str, Any]:
    return {"name": name, "tables": tables, "owner": "Dana Lee, VP", "stewards": "dana@acme.example"}


def step(m: AppModel, key: str) -> dict[str, Any]:
    return next(s for s in m.get_started() if s["key"] == key)


def test_a_short_name_becomes_the_one_place_it_fits(chosen: Any) -> None:
    m = admin(chosen)
    assert m.area_tables(["crm", "GAIA_DEMO.pos", "pos.*"]) == ["gaia_demo.crm.*", "gaia_demo.pos.*"]
    assert m.area_tables(["gaia_demo.*", "main.later.*"]) == ["gaia_demo.*", "main.later.*"]
    with pytest.raises(ValueError, match=r"no table called “sales”.*gaia_demo\.crm, gaia_demo\.pos\."):
        m.area_tables(["sales"])
    chosen.cfg.scope.include = ["one.crm.*", "two.crm.*"]
    with pytest.raises(ValueError, match=r"more than one place.*one\.crm, two\.crm\."):
        m.area_tables(["crm"])


def test_who_knows_the_data_is_done_when_every_table_has_someone(chosen: Any) -> None:
    m = admin(chosen)
    assert not step(m, "owners")["done"]
    m.save_ownership([area("Members", "crm")])
    assert m.ownership()["domains"][0]["tables"] == ["gaia_demo.crm.*"]
    said = step(m, "owners")
    assert not said["done"] and "Nobody yet for gaia_demo.pos" in said["detail"]
    m.save_ownership([area("Members", "crm"), area("Sales", "pos")])
    assert step(m, "owners")["done"]
    job_discover(chosen)
    m = admin(chosen)
    people = {s["key"]: s for s in m.journey(m.command())}["people"]
    assert people["state"] == "done" and people["line"] == "2 areas with someone to ask"
    m.save_ownership([area("Nowhere", "main.later.*")])
    m = admin(chosen)
    people = {s["key"]: s for s in m.journey(m.command())}["people"]
    assert people["state"] != "done" and people["line"].startswith("0 of ")
    assert m.ownership()["empty"] == {"main.later.*"}


def test_a_job_started_by_hand_is_not_started_again_before_it_is_recorded(chosen: Any) -> None:
    """On Databricks a run takes minutes to write its own record."""
    m = admin(chosen)
    chosen.runtime.triggered.clear()
    assert m.start_job("gaia-core-discover")
    assert m.start_due_drafts() == [] and len(chosen.runtime.triggered) == 1


def test_a_job_gaia_started_is_not_started_again_by_hand(chosen: Any) -> None:
    from gaia.services.job_state import AlreadyGoing

    m = admin(chosen)
    chosen.runtime.triggered.clear()
    assert m.start_due_drafts() == ["gaia-core-discover"]
    with pytest.raises(AlreadyGoing):
        m.start_job("gaia-core-discover")
    assert len(chosen.runtime.triggered) == 1


def test_nobody_is_told_of_an_outside_change_before_there_is_one(gaia_local: Any) -> None:
    from gaia.domain.assets import AssetRef
    from gaia.jobs.core import job_infer, job_profile
    from gaia.services.drift import detect_drift

    g = gaia_local
    g.cfg.scope.include, g.cfg.scope.exclude = ["gaia_demo.pos.*"], []
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    for t in ("column_meanings", "table_meanings", "table_descriptions", "table_keys"):
        g.store.update(f"gaia_{t}", {"status": "approved"}, {"is_current": True})
    from gaia.services.publish import publish_pending

    publish_pending(g)

    def sync(m: AppModel) -> Any:
        return next(s for s in m.steps("core") if s.key == "sync")

    m = admin(g)
    assert sync(m).done and sync(m).status == "Gaia checks this by itself"
    assert not [x for x in m.needs_you(m.command()) if "outside Gaia" in x["title"]]
    row = g.store.select("gaia_column_meanings", {"is_current": True, "status": "published"})[0]
    ref = AssetRef.parse(row["asset_id"])
    g.publisher.set_column_comment(ref, str(row["column_name"]), "Somebody else's words.")
    detect_drift(g)
    m = admin(g)
    assert not sync(m).done and sync(m).status == "1 changed outside Gaia"


def test_caught_up_still_says_what_gaia_can_do_next(gaia_local: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every meaning was approved and no module was on: Home had nothing more to say."""
    from gaia.ui import handoff, screens

    job_setup(gaia_local, "core")
    m, went = admin(gaia_local), list[Any]()
    monkeypatch.setattr(screens, "_pages", dict)
    monkeypatch.setattr(handoff, "go", lambda page, d, pages: went.append((page, d["section"])))
    real = screens.st.container

    class Row:
        def button(self, label: str, **_: Any) -> bool:
            return label == "Pick what you want help with"

    monkeypatch.setattr(
        screens.st, "container", lambda *a, **k: Row() if k.get("key") == "caught_go" else real(*a, **k)
    )
    monkeypatch.setattr(screens, "_genie_url", lambda _m: "")
    screens._caught_up(m, m.command())
    assert went == [("Settings", "modules")]
