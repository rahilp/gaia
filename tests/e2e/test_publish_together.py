"""D-236: on a store without transactions, a table's first column descriptions are published together, with the
same record per column as one at a time."""

from __future__ import annotations

from typing import Any

import pytest
from test_core_e2e import run_core

from gaia.domain import AssetRef
from gaia.domain.enums import Status
from gaia.services import items
from gaia.services.publish import KEPT_COLUMN_COMMENT, publish_pending

MBR = "gaia_demo.crm.mbr_mstr"


class Warehouse:
    """The store without transactions, as Delta is, counting the statements sent to it."""

    def __init__(self, store: Any) -> None:
        self._store, self.sent = store, 0

    def __getattr__(self, name: str) -> Any:
        if name == "transaction":
            raise AttributeError(name)
        got = getattr(self._store, name)
        if name not in ("select", "insert", "update"):
            return got

        def call(*a: Any, **kw: Any) -> Any:
            self.sent += 1
            return got(*a, **kw)

        return call


@pytest.fixture()
def g(gaia_local: Any) -> Any:
    run_core(gaia_local)
    for r in gaia_local.store.select("gaia_column_meanings", {"is_current": True}):
        gaia_local.store.update(
            "gaia_column_meanings",
            {"status": "approved" if r["asset_id"] == MBR else "proposed"},
            {"meaning_id": r["meaning_id"], "version": r["version"]},
        )
    gaia_local.store = Warehouse(gaia_local.store)
    return gaia_local


def _rows(g: Any) -> dict[str, Any]:
    return {
        r["column_name"]: r
        for r in g.store.select("gaia_column_meanings", {"asset_id": MBR, "is_current": True})
    }


def _writes(g: Any, r: Any) -> list[str]:
    log = g.store.select(
        "gaia_audit_log", {"entity_id": r["meaning_id"], "action": "platform:set_column_comment"}
    )
    return sorted(x["outcome"] for x in log)


def test_a_tables_columns_are_published_together(g: Any) -> None:
    n = len(_rows(g))
    assert n > 5
    before = g.store.sent
    stats = publish_pending(g, ["column_meaning"])
    assert stats.published == n and not stats.failed
    assert g.store.sent - before < 3 * n  # one at a time takes nine or more for each
    for name, r in _rows(g).items():
        text = g.publisher.get_column_comment(AssetRef.parse(MBR), name)
        assert text and r["status"] == Status.PUBLISHED.value and r["published_at"]
        assert _writes(g, r) == ["attempt", "done"]
        log = g.store.select("gaia_audit_log", {"entity_id": r["meaning_id"], "action": "status:published"})
        assert {x["outcome"]: x["actor_type"] for x in log} == {"attempt": "service", "done": "service"}
    assert len({r["published_hash"] for r in _rows(g).values()}) > 1  # each its own
    again = publish_pending(g, ["column_meaning"])
    assert not again.published and not again.failed


def test_a_column_someone_else_described_and_one_that_fails_stay_out_of_it(g: Any) -> None:
    kept, broken = sorted(_rows(g))[:2]
    g.publisher.platform.set_comment(f"{MBR}.{kept}", "Ours, thank you.", actor="someone@x.example")
    real = g.publisher.set_column_comment

    def refuse(asset: AssetRef, column: str, text: str) -> None:
        if column == broken:
            raise RuntimeError("column is locked")
        real(asset, column, text)

    g.publisher.set_column_comment = refuse
    stats = publish_pending(g, ["column_meaning"])
    rows = _rows(g)
    assert (stats.published, stats.failed, stats.kept_existing) == (len(rows) - 2, 1, 1)
    assert g.publisher.get_column_comment(AssetRef.parse(MBR), kept) == "Ours, thank you."
    assert rows[kept]["publish_error"] == KEPT_COLUMN_COMMENT
    assert rows[broken]["status"] == "approved" and "locked" in rows[broken]["publish_error"]
    assert _writes(g, rows[broken]) == ["attempt", "failed"]
    g.publisher.set_column_comment = real
    assert publish_pending(g, ["column_meaning"]).published == 1  # the next run publishes it
    assert not _rows(g)[broken]["publish_error"]


def test_a_changed_description_still_goes_through_the_drift_check(g: Any) -> None:
    publish_pending(g, ["column_meaning"])
    names = sorted(_rows(g))[:3]
    for name in names:
        r = _rows(g)[name]
        items.add_version(
            g.store,
            "column_meaning",
            r,
            {**r, "description": "New words.", "status": "approved"},
            actor="data-engineers@crunchyfit.example",
            actor_type="user",
            action="edit",
        )
    g.publisher.platform.set_comment(f"{MBR}.{names[0]}", "Changed outside.", actor="someone@x.example")
    stats = publish_pending(g, ["column_meaning"])
    assert stats.blocked_by_drift == 1 and stats.published == 2
    assert g.publisher.get_column_comment(AssetRef.parse(MBR), names[0]) == "Changed outside."
