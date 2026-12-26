"""What a job writes while someone changes the item is recorded, and what was changed before isn't written (D-283).

An access change: the applier reads its list once. A change that was replaced since is not run, and one that was
replaced while its statements ran keeps the record that it is on the table. A correction: one whose approval is
undone while the corrected copy is written is taken out again by the same run."""

from __future__ import annotations

from typing import Any

import pytest
from test_corrections import STATES, World, drafts, rule
from test_governance_e2e import CUST, ENGINEER, SEC, _configure, _install, _live

from gaia.jobs.quality import job_run
from gaia.services import governance as gov
from gaia.services import items
from gaia.services.publish import publish_pending
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark


@pytest.fixture()
def g(gaia_local: Any) -> Any:
    _configure(gaia_local.cfg)
    return _install(gaia_local)


def _approved(g: Any) -> dict[str, Any]:
    r = AppModel(g, ENGINEER).propose_control("owner", CUST, {"group": "erp-stewards"}, "agreed with ERP")
    m = AppModel(g, SEC)
    m.review.on_approved = None  # approved, not applied yet
    m.approve("gov_control", r["control_id"])
    return items.get_current(g.store, "gov_control", r["control_id"])


def _asked_differently(g: Any, row: dict[str, Any]) -> None:
    """Someone puts the change back in the list as a draft, while the job works on the approved one."""
    waits = {"status": "proposed", "reviewer": None, "reviewed_at": None, "review_note": None}
    items.add_version(
        g.store,
        "gov_control",
        dict(row),
        {**row, **waits},
        actor=ENGINEER.name,
        actor_type="user",
        action="ask",
    )


def _versions(g: Any, cid: str) -> list[tuple[int, str, bool]]:
    hist = items.history(g.store, "gov_control", cid)
    return [(int(h["version"]), str(h["status"]), bool(h["is_current"])) for h in hist]


def test_a_change_replaced_while_gaia_reads_the_table_is_not_run(g, monkeypatch) -> None:
    row = _approved(g)
    was, placed, did = _live(g).owner, gov.placed, []

    def slow(*a: Any, **k: Any) -> Any:
        out = placed(*a, **k)
        if not did:
            did.append(_asked_differently(g, row))  # while the job reads the table
        return out

    monkeypatch.setattr(gov, "placed", slow)
    stats = gov.apply_approved(g)
    assert (stats.applied, stats.decided, stats.failed, stats.errors) == (0, 1, 0, [])
    assert _live(g).owner == was
    assert _versions(g, row["control_id"]) == [(1, "approved", False), (2, "proposed", True)]
    log = g.store.select("gaia_audit_log", {"entity_id": row["control_id"]})
    assert not [x for x in log if x["action"].startswith("platform:")]
    assert items.history(g.store, "gov_control", row["control_id"])[0]["publish_error"] is None


def test_a_change_replaced_while_gaia_reads_a_table_that_changed_isnt_sent_back_to_review(
    g, monkeypatch
) -> None:
    row = _approved(g)
    g.governance_ops.platform.set_governance(
        CUST, {"owner": "somebody-else"}, actor="x"
    )  # since the approval
    placed, did = gov.placed, []

    def slow(*a: Any, **k: Any) -> Any:
        out = placed(*a, **k)
        if not did:
            did.append(_asked_differently(g, row))  # while the job reads the table
        return out

    monkeypatch.setattr(gov, "placed", slow)
    stats = gov.apply_approved(g)
    assert (stats.applied, stats.decided, stats.back_to_review) == (0, 1, 0)
    assert (stats.failed, stats.errors) == (0, [])
    assert _live(g).owner == "somebody-else"
    # the person's own request is what waits, not a second one that Gaia made from the old version
    assert _versions(g, row["control_id"]) == [(1, "approved", False), (2, "proposed", True)]
    assert items.history(g.store, "gov_control", row["control_id"])[0]["publish_error"] is None


def test_a_change_replaced_while_gaia_runs_it_keeps_the_record_that_it_is_on_the_table(
    g, monkeypatch
) -> None:
    row = _approved(g)
    run, did = g.governance_ops.apply, []

    def apply(*a: Any, **k: Any) -> Any:
        out = run(*a, **k)
        if not did:
            did.append(_asked_differently(g, row))  # while the statements run
        return out

    monkeypatch.setattr(g.governance_ops, "apply", apply)
    stats = gov.apply_approved(g)
    assert (stats.applied, stats.failed, stats.errors) == (1, 0, [])
    assert _live(g).owner == "erp-stewards"
    assert _versions(g, row["control_id"]) == [(1, "published", False), (2, "proposed", True)]
    first, now = items.history(g.store, "gov_control", row["control_id"])
    assert first["published_hash"] and first["published_at"] and first["publish_error"] is None
    # the draft shows what is on the table now, and the next run finds nothing that changed behind its back
    assert gov.in_force(g, [now])[row["control_id"]]["version"] == 1
    again = gov.apply_approved(g)
    assert (again.applied, again.back_to_review, again.failed) == (0, 0, 0)


@pytest.fixture()
def world(tmp_path: Any) -> Any:
    from gaia.adapters.local.engine import get_spark

    yield World(tmp_path)
    spark = get_spark()
    for db in spark.catalog.listDatabases():
        if db.name.startswith("t_") or db.name == "fixed":
            spark.sql(f"DROP DATABASE IF EXISTS `{db.name}` CASCADE")


def test_a_correction_undone_while_its_copy_is_written_is_taken_out_by_the_same_run(
    world, monkeypatch
) -> None:
    t = world.table("t_w.orders", STATES)
    m = world.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    (d,) = drafts(m, rid)
    m.review.on_approved = None  # approved, and the job hasn't written it yet
    m.approve("dq_correction", d["correction_id"])
    row = items.get_current(m.g.store, "dq_correction", d["correction_id"])
    assert row["status"] == "approved"
    write, did = m.g.engine.write_view, []

    def slow(*a: Any, **k: Any) -> Any:
        out = write(*a, **k)
        if not did:  # the person takes the approval back while the copy is written
            did.append(m.review.undo("dq_correction", row["correction_id"], m.actor, version=row["version"]))
        return out

    monkeypatch.setattr(m.g.engine, "write_view", slow)
    stats = publish_pending(m.g, ["dq_correction"])
    assert (stats.failed, stats.errors, stats.withdrawn) == (0, [], 1)
    assert len(world.rows("SELECT * FROM fixed.t_w_orders")) == 100
    assert not world.rows("SELECT * FROM fixed.t_w_orders WHERE size(_gaia_original) > 0")
    hist = items.history(m.g.store, "dq_correction", row["correction_id"])
    assert [(int(h["version"]), h["status"], bool(h["is_current"])) for h in hist] == [
        (1, "published", False),
        (2, "proposed", True),
    ]
    assert hist[0]["publish_error"] is None and hist[0]["published_hash"] == row["fix_hash"]
