"""How many statements a save takes on a SQL warehouse, and how many of them wait for another. Each one takes a third
of a second to a second and a half, so they are what someone who clicks Approve waits for. The real Delta store sends
them here to a warehouse that SQLite plays. A limit that breaks: find the new read, don't raise the number."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_setup
from gaia.services import items, roles, snapshot
from gaia.services.snapshot import SnapshotStore
from gaia.ui.model import AppModel
from warehouse import Warehouse, delta

pytestmark = pytest.mark.spark
ASSET, HELPERS, NEW = "gaia_demo.erp.cust", "ops-stewards@crunchyfit.example", "kim@crunchyfit.example"


class Jobs:
    """Databricks' jobs, always free."""

    def __init__(self) -> None:
        self.started: list[str] = []

    def job_waiting(self, job: str) -> bool:
        return False

    def active_runs(self, *_: Any) -> list[Any]:
        return []

    def trigger_job(self, job: str, *_: Any, **__: Any) -> str:
        self.started.append(job)
        return "1"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: None


@pytest.fixture()
def g(cfg: Any, demo_data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from gaia.factory import build_local

    g = build_local(cfg, demo_data, tmp_path / "state.db")
    job_setup(g, "core")
    g.store.insert("gaia_assets", [{"asset_id": ASSET, "in_scope": True}])
    for i in range(6):
        items.add_version(
            g.store,
            "column_meaning",
            None,
            {
                "asset_id": ASSET,
                "column_name": f"C{i}",
                "data_type": "string",
                "business_name": f"Name {i}",
                "description": "What it holds.",
                "semantic_type": "text",
                "pii": "none",
                "confidence": 0.95,
                "status": "needs_owner",
                "assigned_role": "owner",
                "assigned_to": HELPERS,
            },
            actor="ai",
            actor_type="ai",
            action="propose",
        )
    store, g.warehouse = delta(tmp_path / "state.db", wait=0.002)
    g.runtime, g.cfg.adapter = Jobs(), "databricks"
    # what an approval sets off runs beside the page; here it is left out, so that only the page's own is counted
    monkeypatch.setattr(snapshot, "aside", lambda run, name: None)
    g.store = SnapshotStore(store)
    return g


def _admin(g: Any) -> AppModel:
    return AppModel(g, Actor(name=g.admin_principal()))


def _ids(g: Any) -> list[str]:
    rows = g.store.select("gaia_column_meanings", {"is_current": True}, order_by="column_name")
    return [str(r["meaning_id"]) for r in rows]


def _cost(m: AppModel, do: Any) -> tuple[int, int, Any]:
    """Statements the person waits for, and the longest row of them one after another. As in the app, the page the
    button is on has read who may do what."""
    w: Warehouse = m.g.warehouse  # type: ignore[attr-defined]
    with m.g.store.page("a page"):
        m.read_only()
        before = len(w.sent)
        out = do()
        return len(w.waited_for(before)), w.one_after_another(before), out


def _outcomes(g: Any, entity: str, action: str) -> list[str]:
    rows = g.store.select("gaia_audit_log", {"entity_id": entity, "action": action}, order_by="event_at")
    return sorted(json.loads(r["after_json"] or "{}").get("outcome") or str(r.get("outcome")) for r in rows)


def test_approving_writes_everything_down_and_reads_each_thing_once(g: Any) -> None:
    m = _admin(g)
    warm, iid, other, edited = _ids(g)[:4]
    m.approve("column_meaning", warm)  # the first one also learns the tables' columns
    n, row, out = _cost(m, lambda: m.approve("column_meaning", iid))
    assert out["status"] == "approved"
    assert (n, row) == (4, 3)  # who may, the item, the attempt, the change (the done row is beside it)
    assert _outcomes(g, iid, "status:approved") == ["attempt", "done"]  # there for whoever looks next
    assert m.item("column_meaning", iid)["row"]["status"] == "approved"

    n, row, new = _cost(m, lambda: m.approve("column_meaning", edited, edits={"business_name": "Better"}))
    assert new["version"] == 2 and (n, row) == (5, 4)
    kept = g.store.select("gaia_column_meanings", {"meaning_id": edited}, order_by="version")
    assert [(r["version"], bool(r["is_current"]), r["business_name"]) for r in kept] == [
        (1, False, "Name 3"),
        (2, True, "Better"),
    ]
    assert m.undo_decisions([("column_meaning", iid, 1)])
    assert m.item("column_meaning", iid)["row"]["status"] != "approved"
    assert m.item("column_meaning", other)["row"]["status"] == "needs_owner"


def test_what_someone_else_decided_in_between_stays(g: Any) -> None:
    """The item is read once for one approval, so the write itself has to notice."""
    m, iid = _admin(g), _ids(g)[0]
    real = g.store.inner.insert

    def meanwhile(table: str, rows: Any) -> None:
        real(table, rows)
        if table == "gaia_audit_log" and rows[0]["actor"] == m.actor.name:
            g.store.inner.insert = real
            g.store.inner.update("gaia_column_meanings", {"status": "rejected"}, {"meaning_id": iid})

    g.store.inner.insert = meanwhile
    with pytest.raises(items.ChangedMeanwhile):
        m.approve("column_meaning", iid)
    assert g.store.select("gaia_column_meanings", {"meaning_id": iid})[0]["status"] == "rejected"
    assert _outcomes(g, iid, "status:approved") == ["attempt", "failed"]


def test_a_role_taken_away_a_moment_ago_counts_at_the_next_decision(g: Any) -> None:
    from gaia.services.review import PermissionDenied

    who = Actor(name="sam@crunchyfit.example")
    roles.grant(g.store, who.name, "owner", "*", actor=g.admin_principal(), reason="covers")
    m, (first, second) = AppModel(g, who), _ids(g)[:2]
    assert m.approve("column_meaning", first)["status"] == "approved"
    g.store.inner.delete("gaia_roles", {"principal": who.name})  # in another session
    with pytest.raises(PermissionDenied):
        m.approve("column_meaning", second)


def test_saving_roles_reads_who_has_which_once(g: Any) -> None:
    m, who = _admin(g), "sam@crunchyfit.example"
    m.set_roles(who, [("owner", "*")], "starts")
    n, row, changed = _cost(m, lambda: m.set_roles(who, [("engineer", "*")], "moves"))
    assert changed == 2
    # taking one away and giving one: each an attempt, the change and its history, and what is read again after it
    assert n <= 10 and row <= 10
    held = g.store.select("gaia_roles", {"principal": who})
    assert [r["role"] for r in held] == ["engineer"]
    assert _outcomes(g, f"{who}:owner:*", "revoke") == ["attempt", "done"]
    assert _outcomes(g, f"{who}:engineer:*", "grant") == ["attempt", "done"]
    with pytest.raises(ValueError, match="only admin"):
        m.set_roles(g.admin_principal(), [("engineer", "*")], "leaves")


def _areas(helper: str) -> list[dict[str, Any]]:
    return [{"name": "Customers", "tables": "gaia_demo.erp.*", "owner": "Dana Lee", "stewards": helper}]


def test_a_new_area_moves_its_waiting_items_together(g: Any) -> None:
    m = _admin(g)
    m.save_ownership(_areas(HELPERS))
    n, row, moved = _cost(m, lambda: m.save_ownership(_areas(NEW), "Kim covers"))
    assert moved == 6
    assert n <= 13 and row <= 11  # as many for six items as for one
    for r in g.store.select("gaia_column_meanings", {"is_current": True}):
        assert (r["assigned_to"], r["assigned_role"]) == (NEW, "owner")
        assert f"To {NEW}: " in r["review_note"]
        assert _outcomes(g, r["meaning_id"], "reassign") == ["attempt", "done"]
    same, _, moved = _cost(m, lambda: m.save_ownership(_areas(NEW), "Again"))
    assert moved == 0 and same < n


def test_an_item_decided_while_an_area_is_saved_stays_decided(g: Any) -> None:
    m, iid = _admin(g), _ids(g)[0]
    rows = list(items.get_current_many(g.store, "column_meaning", _ids(g)).values())
    m.approve("column_meaning", iid)
    n = items.reassign_many(
        g.store, "column_meaning", [(r, NEW) for r in rows], role="owner", actor=m.actor.name
    )
    assert n == 5
    now = g.store.select("gaia_column_meanings", {"meaning_id": iid})[0]
    assert now["status"] == "approved" and now["assigned_to"] != NEW
    assert _outcomes(g, iid, "reassign") == ["attempt", "failed"]


def test_where_a_table_comes_from_is_asked_once_for_a_while(g: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.domain import Lineage

    asked: list[str] = []
    answer = Lineage(unread=True)

    def beside(ref: Any) -> Lineage:
        asked.append(ref.asset_id)
        return answer

    monkeypatch.setattr(g.collector, "tables_beside", beside, raising=False)
    m = _admin(g)
    assert "lineage" not in m.asset(ASSET, lineage=False) and not asked
    assert m.asset_lineage(ASSET)["unread"]
    answer = Lineage(upstream_tables=["a.b.c"])  # allowed since: seen at once
    assert m.asset_lineage(ASSET)["upstream"] == ["a.b.c"] == m.asset(ASSET)["lineage"]["upstream"]
    assert len(asked) == 2


def _main() -> None:
    from gaia.ui.screens import main

    main()


def test_approve_on_the_page_of_an_item(g: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The click, the decision and the page after it, which shows what was saved."""
    from streamlit.testing.v1 import AppTest
    from streamlit.util import calc_hash

    from gaia.ui import screens

    g.extras["workspace"] = SimpleNamespace(config=SimpleNamespace(host="https://x"))
    monkeypatch.setattr(screens, "_gaia", lambda: g)
    monkeypatch.setattr(screens, "_actor", lambda _: Actor(name=g.admin_principal()))
    first, second = _ids(g)[:2]
    for iid in (first, second):
        at = AppTest.from_function(_main, default_timeout=180)
        at.session_state["item"] = ("column_meaning", iid)
        at._page_hash = calc_hash("review-item")
        at.run()
        at.run()
        assert not at.exception, at.exception
        before = len(g.warehouse.sent)
        next(b for b in at.button if b.label == "Approve").click().run()
        assert not at.exception, at.exception
    n, row = len(g.warehouse.waited_for(before)), g.warehouse.one_after_another(before)
    assert g.store.select("gaia_column_meanings", {"meaning_id": second})[0]["status"] == "approved"
    assert n <= 43 and row <= 18
