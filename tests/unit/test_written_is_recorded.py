"""What Gaia writes to the platform is recorded, also when the item changes while Gaia writes (D-283).

Found on the test workspace on Dec 26: a KPI was certified, the publish run read it as approved, and the KPI was
retired. The run still replaced the metric view, 50 seconds after the retirement, and its last step, marking the KPI
published, was refused because that version was no longer the current one. The refusal was right, but nothing on the
KPI said that Gaia had written the measure. Four minutes later the next run found the measure, took it for an edit made
outside Gaia by "unknown", and put a question to the owner in place of the version that had just been certified again.

Every publisher wrote first and recorded last. Now each looks again right before it writes, and the record of a write
is always kept."""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace as N
from typing import Any
from unittest import mock

import pytest
from slice2_fakes import gaia, proposed_meaning
from test_customer_tables_kept import SALES, USUAL, T, Views, _artifact, m  # noqa: F401
from test_one_row_a_version import NoTx, _nothing_to_report

from gaia.adapters.local.context import LocalPublisher
from gaia.adapters.local.platform import LocalPlatform
from gaia.domain.assets import AssetRef
from gaia.domain.config import GaiaConfig
from gaia.domain.enums import Status
from gaia.services import items, publish, table_keys
from gaia.services.mapping import target, writer
from gaia.services.publish import PublishStats
from gaia.services.semantics import metricview as mv

PAT = "pat@example.com"
MBR = "gaia_demo.crm.mbr_mstr"
STAGING = USUAL + mv.STAGING_SUFFIX


class Meanwhile:
    """The platform, on which something else happens while Gaia works: ``after[name]`` runs right after that call."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.after: dict[str, Callable[..., Any]] = {}

    def __getattr__(self, name: str) -> Any:
        got = getattr(self._inner, name)
        if not callable(got):
            return got

        def call(*a: Any, **kw: Any) -> Any:
            out = got(*a, **kw)
            if name in self.after:
                self.after[name](*a, **kw)
            return out

        return call


def once(fn: Callable[[], Any], when: Callable[..., bool] = lambda *a, **kw: True) -> Callable[..., None]:
    """``fn``, the first time ``when`` holds for the call it follows."""
    did: list[bool] = []

    def run(*a: Any, **kw: Any) -> None:
        if not did and when(*a, **kw):
            did.append(True)
            fn()

    return run


def _next(store: Any, item_type: str, row: dict[str, Any], action: str, **changes: Any) -> dict[str, Any]:
    """What a person's click does: the next version of the item, made from the one they saw."""
    return items.add_version(
        store, item_type, dict(row), {**row, **changes}, actor=PAT, actor_type="user", action=action
    )


def _retire(store: Any, item_type: str, row: dict[str, Any]) -> dict[str, Any]:
    more = {"reviewer": PAT, "reviewed_at": items.now(), "review_note": "not used any more"}
    return _next(store, item_type, row, "retire", status="retired", **more)


def _undo(store: Any, item_type: str, row: dict[str, Any]) -> dict[str, Any]:
    """As ``ReviewService.undo`` writes it: the draft waits again, and holds nothing of a publication."""
    back = {"status": "proposed", "reviewer": None, "reviewed_at": None, "review_note": items.UNDONE}
    return _next(
        store, item_type, row, "undo", **back, published_at=None, published_hash=None, publish_error=None
    )


def _versions(store: Any, item_type: str, item_id: str) -> list[tuple[int, str, bool]]:
    return [
        (int(h["version"]), str(h["status"]), bool(h["is_current"]))
        for h in items.history(store, item_type, item_id)
    ]


def _log(store: Any, item_id: str, action: str) -> list[str]:
    rows = store.select("gaia_audit_log", {"entity_id": item_id, "action": action}, order_by="event_at")
    return [str(r["outcome"]) for r in rows]


# --- the record itself -------------------------------------------------------------------------------------
@pytest.fixture(params=["sqlite", "no transactions"])
def g(request: pytest.FixtureRequest, store: Any, tmp_path: Path) -> Any:
    gg = gaia(store, descriptions__write_to_catalog=True, descriptions__overwrite_existing=True)
    gg.publisher = Meanwhile(LocalPublisher(LocalPlatform(tmp_path), principal="gaia-sp"))
    if request.param != "sqlite":
        gg.store = NoTx(store)  # as Delta is: the audit row first, then the change
    return gg


def _approved(g: Any, col: str = "ZIP") -> dict[str, Any]:
    row = proposed_meaning(g.store, col=col)
    more = {"reviewer": PAT, "reviewed_at": items.now()}
    return items.set_status(g.store, "column_meaning", row, Status.APPROVED, actor=PAT, extra=more)


WROTE = {"published_at": "2026-12-26T02:56:41+00:00", "published_hash": "h1", "publish_error": None}


def test_a_write_is_recorded_as_usual_when_nothing_changed(g: Any) -> None:
    row = _approved(g)
    out = items.set_published(g.store, "column_meaning", row, actor=publish.PUBLISHER, extra=dict(WROTE))
    assert out["status"] == "published" and out["published_hash"] == "h1"
    assert _versions(g.store, "column_meaning", row["meaning_id"]) == [(1, "published", True)]
    assert _nothing_to_report(g)


def test_a_write_is_recorded_on_the_version_that_was_replaced_meanwhile(g: Any) -> None:
    row = _approved(g)
    _undo(g.store, "column_meaning", row)  # while the job was writing version 1
    out = items.set_published(g.store, "column_meaning", row, actor=publish.PUBLISHER, extra=dict(WROTE))
    assert (out["version"], out["status"], out["published_hash"]) == (1, "published", "h1")
    assert _versions(g.store, "column_meaning", row["meaning_id"]) == [
        (1, "published", False),
        (2, "proposed", True),
    ]
    now = items.get_current(g.store, "column_meaning", row["meaning_id"])
    assert now["review_note"] == items.UNDONE and now["published_hash"] is None  # as the person left it
    assert _nothing_to_report(g)


def test_the_log_says_why_a_version_that_is_history_was_marked_published(g: Any) -> None:
    row = _approved(g)
    _undo(g.store, "column_meaning", row)
    items.set_published(g.store, "column_meaning", row, actor=publish.PUBLISHER, extra=dict(WROTE))
    log = g.store.select(
        "gaia_audit_log", {"entity_id": row["meaning_id"], "action": "status:published"}, order_by="event_at"
    )
    if items.transactional(g.store):  # the refused change left nothing
        assert [(r["outcome"], r["reason"]) for r in log] == [(None, items.WRITTEN_BEFORE)]
        return
    assert [r["outcome"] for r in log] == ["attempt", "failed", "attempt", "done"]
    assert "Someone else just changed this one" in json.loads(log[1]["after_json"])["error"]
    assert log[0]["reason"] is None and log[2]["reason"] == items.WRITTEN_BEFORE


def test_a_version_that_a_job_marked_as_replaced_keeps_what_was_written(g: Any) -> None:
    row = _approved(g)
    items.set_status(g.store, "column_meaning", dict(row), Status.SUPERSEDED, actor="gaia:job", check=False)
    out = items.set_published(g.store, "column_meaning", row, actor=publish.PUBLISHER, extra=dict(WROTE))
    assert (out["status"], out["published_hash"], out["published_at"]) == (
        "superseded",
        "h1",
        WROTE["published_at"],
    )
    (said, *rest) = g.store.select("gaia_audit_log", {"action": "written_before_change"}, order_by="event_at")
    assert said["reason"] == items.WRITTEN_BEFORE and json.loads(said["after_json"])["published_hash"] == "h1"
    assert [r["outcome"] for r in rest] == ([] if items.transactional(g.store) else ["done"])
    assert _nothing_to_report(g)


def test_the_audit_page_says_it_in_words() -> None:
    from gaia.ui import audit_page

    row = {"action": "written_before_change", "entity_type": "kpi", "reason": items.WRITTEN_BEFORE}
    assert audit_page.said(row).startswith("Recorded what Gaia had already written for ")
    assert "written_before" not in audit_page.said(row)


def test_two_runs_that_wrote_the_same_version_record_it_once(g: Any) -> None:
    row = _approved(g)
    first = items.set_published(g.store, "column_meaning", row, actor=publish.PUBLISHER, extra=dict(WROTE))
    second = items.set_published(
        g.store, "column_meaning", row, actor=publish.PUBLISHER, extra={**WROTE, "published_hash": "h2"}
    )
    assert second["published_hash"] == first["published_hash"] == "h1"
    assert _versions(g.store, "column_meaning", row["meaning_id"]) == [(1, "published", True)]
    assert _nothing_to_report(g)


def test_a_version_that_is_gone_can_hold_no_record(g: Any) -> None:
    row = _approved(g)
    with pytest.raises(items.ChangedMeanwhile):
        items.set_published(
            g.store, "column_meaning", {**row, "version": 7}, actor=publish.PUBLISHER, extra=dict(WROTE)
        )


def test_many_written_together_are_all_recorded(g: Any) -> None:
    rows = [_approved(g, c) for c in ("ZIP", "CITY", "STATE")]
    _retire(g.store, "column_meaning", rows[1])
    done = items.set_published_many(
        g.store,
        "column_meaning",
        rows,
        actor=publish.PUBLISHER,
        extra={"published_at": WROTE["published_at"], "publish_error": None},
        each={str(r["meaning_id"]): {"published_hash": f"h-{r['column_name']}"} for r in rows},
    )
    assert sorted(d["published_hash"] for d in done) == ["h-CITY", "h-STATE", "h-ZIP"]
    assert {d["status"] for d in done} == {"published"}
    assert _versions(g.store, "column_meaning", rows[1]["meaning_id"]) == [
        (1, "published", False),
        (2, "retired", True),
    ]
    assert _nothing_to_report(g)


def test_unchanged_is_the_current_version_with_the_status_that_was_read(g: Any) -> None:
    a, b, c = (_approved(g, col) for col in ("ZIP", "CITY", "STATE"))
    assert items.unchanged(g.store, "column_meaning", a)
    _undo(g.store, "column_meaning", a)  # replaced
    items.set_status(g.store, "column_meaning", dict(b), Status.SUPERSEDED, actor="gaia:job", check=False)
    assert not items.unchanged(g.store, "column_meaning", a)
    assert not items.unchanged(g.store, "column_meaning", b)  # decided in place
    assert items.unchanged_many(g.store, "column_meaning", [a, b, c]) == [c]
    assert items.unchanged_many(g.store, "column_meaning", []) == []


def test_many_are_looked_at_again_in_one_read(g: Any) -> None:
    rows = [_approved(g, col) for col in ("ZIP", "CITY", "STATE")]
    with mock.patch.object(g.store, "select", wraps=g.store.select) as read:
        assert len(items.unchanged_many(g.store, "column_meaning", rows)) == 3
    assert read.call_count == 1


# --- column descriptions -----------------------------------------------------------------------------------
def _comment(g: Any, col: str = "ZIP") -> str | None:
    return g.publisher.get_column_comment(AssetRef.parse(MBR), col) or None


def _sweep_withdraws(g: Any, stats: PublishStats) -> None:
    for r in publish._to_withdraw(g, "column_meaning"):
        publish._withdraw_column_comment(g, r, stats)


def test_a_comment_whose_approval_is_undone_while_it_is_written_is_taken_out_again(g: Any) -> None:
    row = _approved(g)
    g.publisher.after["set_column_comment"] = once(lambda: _undo(g.store, "column_meaning", row))
    stats = PublishStats()
    publish._publish_one(g, "column_meaning", publish.publish_column_meaning, row, stats)
    assert (stats.published, stats.failed, stats.errors) == (1, 0, [])
    assert _comment(g)  # it was written, and Gaia knows that it wrote it
    assert _versions(g.store, "column_meaning", row["meaning_id"]) == [
        (1, "published", False),
        (2, "proposed", True),
    ]
    _sweep_withdraws(g, stats)
    assert _comment(g) is None and stats.withdrawn == 1
    assert _nothing_to_report(g)


def test_approving_it_again_writes_over_gaias_own_comment(g: Any) -> None:
    row = _approved(g)
    g.publisher.after["set_column_comment"] = once(
        lambda: _next(g.store, "column_meaning", row, "edit", description="Where the member gets post")
    )
    stats = PublishStats()
    publish._publish_one(g, "column_meaning", publish.publish_column_meaning, row, stats)
    first = _comment(g)
    again = items.get_current(g.store, "column_meaning", row["meaning_id"])
    out = publish.publish_column_meaning(g, again, stats)
    assert out["status"] == "published" and out["publish_error"] is None
    assert _comment(g) != first and "gets post" in str(_comment(g))
    assert (stats.kept_existing, stats.blocked_by_drift, stats.failed) == (0, 0, 0)
    assert g.store.select("gaia_drift_events") == []
    assert _versions(g.store, "column_meaning", row["meaning_id"]) == [
        (1, "superseded", False),
        (2, "published", True),
    ]


def test_a_comment_whose_approval_was_undone_before_the_write_is_not_written(g: Any) -> None:
    row = _approved(g)
    g.publisher.after["get_column_comment"] = once(lambda: _undo(g.store, "column_meaning", row))
    stats = PublishStats()
    publish._publish_one(g, "column_meaning", publish.publish_column_meaning, row, stats)
    assert _comment(g) is None
    assert (stats.published, stats.failed, stats.errors) == (0, 0, [])
    assert _log(g.store, row["meaning_id"], "platform:set_column_comment") == []
    assert _versions(g.store, "column_meaning", row["meaning_id"]) == [
        (1, "approved", False),
        (2, "proposed", True),
    ]
    assert items.history(g.store, "column_meaning", row["meaning_id"])[0]["publish_error"] is None


def test_columns_written_together_are_all_recorded(g: Any) -> None:
    if items.transactional(g.store):
        pytest.skip("columns go together only on a store without transactions (D-236)")
    rows = [_approved(g, c) for c in ("ZIP", "CITY", "STATE")]
    g.publisher.after["set_column_comments"] = once(lambda: _undo(g.store, "column_meaning", rows[0]))
    stats = PublishStats()
    assert publish._publish_columns_together(g, rows, stats) == []
    assert (stats.published, stats.failed, stats.errors) == (3, 0, [])
    assert all(_comment(g, c) for c in ("ZIP", "CITY", "STATE"))
    assert _versions(g.store, "column_meaning", rows[0]["meaning_id"]) == [
        (1, "published", False),
        (2, "proposed", True),
    ]
    _sweep_withdraws(g, stats)
    assert _comment(g, "ZIP") is None and _comment(g, "CITY") and stats.withdrawn == 1
    assert _nothing_to_report(g)


def test_a_column_decided_before_the_others_are_written_is_left_out(g: Any) -> None:
    if items.transactional(g.store):
        pytest.skip("columns go together only on a store without transactions (D-236)")
    rows = [_approved(g, c) for c in ("ZIP", "CITY", "STATE")]
    g.publisher.after["get_column_comments"] = once(lambda: _undo(g.store, "column_meaning", rows[0]))
    stats = PublishStats()
    assert publish._publish_columns_together(g, rows, stats) == []
    assert _comment(g, "ZIP") is None and _comment(g, "CITY") and _comment(g, "STATE")
    assert (stats.published, stats.failed) == (2, 0)
    assert _log(g.store, rows[0]["meaning_id"], "platform:set_column_comment") == []


# --- table descriptions ------------------------------------------------------------------------------------
def _description(g: Any) -> dict[str, Any]:
    row = {
        "asset_id": MBR, "description": "One row for each member.", "status": "approved", "confidence": 0.9,
        "evidence_json": "[]", "rationale": "r", "proposed_by": "ai:test", "proposed_at": items.now(),
        "assigned_role": "engineer", "assigned_to": None, "reviewer": PAT, "reviewed_at": items.now(),
    }  # fmt: skip
    return items.add_version(
        g.store, "table_description", None, row, actor="gaia-job", actor_type="service", action="propose"
    )


def test_a_description_retired_while_it_is_written_gives_the_table_its_own_comment_back(g: Any) -> None:
    table = AssetRef.parse(MBR)
    g.publisher.set_table_comment(table, "Members, kept by the CRM team")
    row = _description(g)
    g.publisher.after["set_table_comment"] = once(lambda: _retire(g.store, "table_description", row))
    stats = PublishStats()
    publish._publish_one(g, "table_description", publish.publish_table_description, row, stats)
    assert (stats.published, stats.failed) == (1, 0)
    assert g.publisher.get_table_comment(table) == "One row for each member."
    first = items.history(g.store, "table_description", row["description_id"])[0]
    assert (first["status"], first["comment_before"]) == ("published", "Members, kept by the CRM team")
    for r in publish._to_withdraw(g, "table_description"):
        publish._withdraw_table_comment(g, r, stats)
    assert g.publisher.get_table_comment(table) == "Members, kept by the CRM team"


def test_a_description_retired_before_the_write_is_not_written(g: Any) -> None:
    table = AssetRef.parse(MBR)
    g.publisher.set_table_comment(table, "Members, kept by the CRM team")
    row = _description(g)
    g.publisher.after["get_table_comment"] = once(lambda: _retire(g.store, "table_description", row))
    stats = PublishStats()
    publish._publish_one(g, "table_description", publish.publish_table_description, row, stats)
    assert g.publisher.get_table_comment(table) == "Members, kept by the CRM team"
    assert (stats.published, stats.failed) == (0, 0)
    assert _log(g.store, row["description_id"], "platform:set_table_comment") == []


# --- KPIs --------------------------------------------------------------------------------------------------
@pytest.fixture(params=["sqlite", "no transactions"])
def kg(request: pytest.FixtureRequest, store: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    cfg = GaiaConfig()
    cfg.semantics.metric_view_schema = "c.metrics"
    monkeypatch.setattr(mv, "measure_value", lambda *a: 1)
    monkeypatch.setattr(mv, "read_from", lambda g, a: AssetRef.parse(a))
    monkeypatch.setattr("gaia.services.semantics.decide.clean_dimensions", lambda g, a, d: [])
    return N(
        cfg=cfg,
        store=store if request.param == "sqlite" else NoTx(store),
        publisher=Meanwhile(Views()),
        engine=N(table_exists=lambda a: False),
        extras={},
    )


def _kpi(g: Any, kid: str = "active_members", **more: Any) -> dict[str, Any]:
    row = {
        "kpi_id": kid, "name": kid, "business_definition": "Members who are active.",
        "expression_sql": "count(a)", "source_asset": SALES, "owner": "o", "dimensions_json": "[]",
        "certified_at": "2026-12-26T02:55:43+00:00", "status": "approved", "confidence": 1.0,
        "evidence_json": "[]", "rationale": "r", "proposed_by": "candidate:x", "proposed_at": items.now(),
        "assigned_role": "owner", "assigned_to": None, "reviewer": PAT, "reviewed_at": items.now(), **more,
    }  # fmt: skip
    row = items.existing(g.store, "gaia_kpis", row)
    return items.add_version(g.store, "kpi", None, row, actor=PAT, actor_type="user", action="certify")


def _certify_again(g: Any, kid: str, **more: Any) -> dict[str, Any]:
    now = items.get_current(g.store, "kpi", kid)
    fresh = {"status": "approved", "published_at": None, "published_hash": None, "publish_error": None}
    return _next(g.store, "kpi", now, "certify", **fresh, reviewed_at=items.now(), **more)


def _live_view(to: Callable[[], Any]) -> Callable[..., None]:
    return once(to, lambda view, text: view.asset_id == USUAL)


def _no_talk_of_an_outside_edit(g: Any, kid: str) -> bool:
    by = [str(h["proposed_by"]) for h in items.history(g.store, "kpi", kid)]
    return g.store.select("gaia_drift_events") == [] and not any(b.startswith("drift:") for b in by)


def test_a_kpi_retired_while_its_view_is_written_is_taken_out_and_can_be_certified_again(kg: Any) -> None:
    row = _kpi(kg)
    kg.publisher.after["create_metric_view"] = _live_view(lambda: _retire(kg.store, "kpi", row))
    stats = PublishStats()
    publish._publish_one(kg, "kpi", publish.publish_kpi, row, stats)
    assert (stats.published, stats.failed, stats.errors) == (1, 0, [])
    assert "active_members" in kg.publisher.live[USUAL]  # written, and the KPI says so
    first = items.history(kg.store, "kpi", row["kpi_id"])[0]
    assert first["status"] == "published" and first["published_hash"] and first["publish_error"] is None
    mv.withdraw_kpis(kg, stats)  # the same run, after its list
    assert USUAL not in kg.publisher.live and stats.withdrawn == 1
    out = mv.publish_kpi(kg, _certify_again(kg, row["kpi_id"]), stats)
    assert out["status"] == "published" and "active_members" in kg.publisher.live[USUAL]
    assert _no_talk_of_an_outside_edit(kg, row["kpi_id"])
    assert _versions(kg.store, "kpi", row["kpi_id"]) == [
        (1, "superseded", False),
        (2, "retired", False),
        (3, "published", True),
    ]


def test_what_happened_on_dec_26_no_longer_ends_in_a_question_about_an_outside_edit(kg: Any) -> None:
    """Published the day before, retired, certified again, and retired once more while the run was at work."""
    v1 = mv.publish_kpi(kg, _kpi(kg, certified_at="2026-12-25T06:32:03+00:00"))
    assert v1["status"] == "published"
    yesterday = kg.publisher.live[USUAL]
    _retire(kg.store, "kpi", v1)
    v3 = _certify_again(kg, v1["kpi_id"], certified_at="2026-12-26T02:55:43+00:00")
    # the run has read version 3 as approved, and checks the new view on staging when the KPI is retired again
    kg.publisher.after["create_metric_view"] = once(
        lambda: _retire(kg.store, "kpi", v3), lambda view, text: view.asset_id == STAGING
    )
    stats = PublishStats()
    publish._publish_one(kg, "kpi", publish.publish_kpi, v3, stats)
    assert kg.publisher.live[USUAL] == yesterday  # nothing was written for a KPI that is retired
    assert (stats.published, stats.failed, stats.errors) == (0, 0, [])
    assert _log(kg.store, v1["kpi_id"], "platform:replace_metric_view").count("attempt") == 1  # yesterday's
    mv.withdraw_kpis(kg, stats)
    assert USUAL not in kg.publisher.live
    out = mv.publish_kpi(kg, _certify_again(kg, v1["kpi_id"]), stats)  # as the tester did, at 02:57
    assert out["status"] == "published" and out["version"] == 5
    assert _no_talk_of_an_outside_edit(kg, v1["kpi_id"])


def test_a_write_that_could_not_be_recorded_is_not_taken_for_an_outside_edit(kg: Any) -> None:
    v1 = mv.publish_kpi(kg, _kpi(kg))
    v2 = _next(kg.store, "kpi", v1, "edit", status="approved", expression_sql="count(distinct a)")
    with (
        mock.patch.object(items, "set_published", side_effect=RuntimeError("warehouse stopped")),
        pytest.raises(RuntimeError),
    ):
        mv.publish_kpi(kg, v2)
    assert "count(distinct a)" in kg.publisher.live[USUAL]  # written, and the run died before it could say so
    out = mv.publish_kpi(kg, v2, stats := PublishStats())
    assert out["status"] == "published" and stats.blocked_by_drift == 0
    assert _no_talk_of_an_outside_edit(kg, v1["kpi_id"])


def test_a_formula_changed_while_the_view_is_written_is_published_next(kg: Any) -> None:
    row = _kpi(kg)
    kg.publisher.after["create_metric_view"] = _live_view(
        lambda: _next(kg.store, "kpi", row, "edit", expression_sql="count(distinct a)")
    )
    publish._publish_one(kg, "kpi", publish.publish_kpi, row, stats := PublishStats())
    assert stats.failed == 0 and "count(a)" in kg.publisher.live[USUAL]
    out = mv.publish_kpi(kg, items.get_current(kg.store, "kpi", row["kpi_id"]), stats)
    assert out["status"] == "published" and "count(distinct a)" in kg.publisher.live[USUAL]
    assert _no_talk_of_an_outside_edit(kg, row["kpi_id"])
    assert _versions(kg.store, "kpi", row["kpi_id"]) == [(1, "superseded", False), (2, "published", True)]


def test_a_real_outside_edit_is_still_found(kg: Any) -> None:
    v1 = mv.publish_kpi(kg, _kpi(kg))
    kg.publisher.live[USUAL] = kg.publisher.live[USUAL].replace("count(a)", "count(b)")  # by hand
    v2 = _next(kg.store, "kpi", v1, "edit", status="approved", expression_sql="count(distinct a)")
    mv.publish_kpi(kg, v2, stats := PublishStats())
    assert stats.blocked_by_drift == 1 and "count(b)" in kg.publisher.live[USUAL]
    (event,) = kg.store.select("gaia_drift_events")
    assert "count(b)" in event["platform_value"]


# --- mapped tables -----------------------------------------------------------------------------------------
def _build(g: Any, row: dict[str, Any]) -> dict[str, Any]:
    with (
        mock.patch.object(writer, "register_asset"),
        mock.patch.object(writer, "flow_back_meanings", return_value=[]),
    ):
        return writer.publish_artifact(g, row)


def test_a_table_built_while_its_code_was_replaced_is_still_gaias_own(m: Any) -> None:  # noqa: F811
    m.engine.exists = False
    row = _artifact(m, "table")
    built = m.engine.write_target

    def write(*a: Any, **kw: Any) -> None:
        built(*a, **kw)
        _next(m.store, "map_artifact", row, "regenerate", status="proposed")

    with mock.patch.object(m.engine, "write_target", write):
        _build(m, row)
    assert m.engine.calls == ["table"]
    first, second = items.history(m.store, "map_artifact", row["artifact_id"])
    assert (first["status"], bool(first["is_current"])) == ("published", False) and first["published_at"]
    assert first["published_hash"] == json.loads(row["validation_report_json"])["inputs_hash"]
    assert (second["status"], bool(second["is_current"])) == ("proposed", True)
    assert target.not_ours(m, T, "table", "p") is None


def test_code_that_was_replaced_before_the_build_is_not_built(m: Any) -> None:  # noqa: F811
    m.engine.exists = False
    row = _artifact(m, "table")
    _next(m.store, "map_artifact", row, "regenerate", status="proposed")
    out = _build(m, row)
    assert m.engine.calls == [] and out["status"] == "approved"
    assert m.store.select("gaia_audit_log", {"action": "platform:write_target"}) == []


def test_rows_a_stopped_run_had_added_are_recorded_after_a_replacement_too(m: Any) -> None:  # noqa: F811
    m.engine.exists = False
    row = _artifact(m, "append")
    with mock.patch.object(writer, "register_asset", side_effect=SystemExit), pytest.raises(SystemExit):
        writer.publish_artifact(m, row)  # the rows are in, and the job stops before the version says so
    _next(m.store, "map_artifact", row, "regenerate", status="proposed")
    _build(m, row)  # the next run had read version 1 as approved
    assert m.engine.calls == ["append"]  # and adds nothing twice
    first, second = items.history(m.store, "map_artifact", row["artifact_id"])
    assert (first["status"], bool(first["is_current"])) == ("published", False) and first["published_at"]
    assert (second["status"], bool(second["is_current"])) == ("proposed", True)
    said = m.store.select("gaia_audit_log", {"action": "publish:already_loaded"})
    assert len(said) == 1 and target.not_ours(m, T, "append", "p") is None


# --- keys ---------------------------------------------------------------------------------------------------
def _key(g: Any, version: int, status: str, **more: Any) -> dict[str, Any]:
    row = {
        "key_id": "k1", "asset_id": MBR, "kind": table_keys.PRIMARY, "columns_json": '["MBR_ID"]',
        "constraint_name": "gaia_pk_mbr_mstr", "status": status, "version": version, "is_current": False,
        "not_null_set_json": None, **more,
    }  # fmt: skip
    g.store.insert("gaia_table_keys", [row])
    return row


def test_a_key_undone_while_it_is_declared_gives_back_the_columns_gaia_made_required(g: Any) -> None:
    table = AssetRef.parse(MBR)
    g.publisher.set_not_null(table, "MBR_ID", True)
    g.publisher.add_primary_key(table, "gaia_pk_mbr_mstr", ["MBR_ID"])
    # the approval was undone while Gaia declared the key, so version 2 was made before version 1 said what it did
    _key(g, 1, "published", not_null_set_json='["MBR_ID"]', published_hash="h")
    _key(g, 2, "proposed", is_current=True, review_note=items.UNDONE)
    table_keys.withdraw_keys(g, stats := PublishStats())
    assert stats.withdrawn == 1 and stats.errors == []
    assert g.publisher.get_primary_key(table) == (None, [])
    assert g.publisher.nullable_columns(table, ["MBR_ID"]) == ["MBR_ID"]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (("published", '["A"]'), ("retired", '["A", "B"]'), ["A", "B"]),  # its own, as always
        (("published", '["A"]'), ("retired", None), ["A"]),
        (("published", None), ("retired", None), []),
        (("superseded", '["A"]'), ("retired", None), []),  # an older publication says nothing about now
    ],
)
def test_the_columns_gaia_made_required_come_from_the_key_or_the_version_just_before(
    g: Any, first: tuple[str, Any], second: tuple[str, Any], expected: list[str]
) -> None:
    _key(g, 1, first[0], not_null_set_json=first[1])
    now = _key(g, 2, second[0], not_null_set_json=second[1], is_current=True)
    assert table_keys._made_not_null(g, now) == expected


# --- every publisher --------------------------------------------------------------------------------------
def test_no_publisher_marks_an_item_published_without_keeping_the_record() -> None:
    """Outside ``items``, an item becomes published only through ``set_published``: a plain ``set_status`` is
    refused when the item changed meanwhile, and what was written would have no record."""
    src = Path(items.__file__).resolve().parents[1]
    plain: list[str] = []
    for path in sorted(src.rglob("*.py")):
        if path.name == "items.py" and path.parent.name == "services":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in ("set_status", "set_status_many") and any(
                ast.unparse(a) == "Status.PUBLISHED" for a in node.args
            ):
                plain.append(f"{path.relative_to(src)}:{node.lineno}")
    assert plain == []


# --- an approval that is undone, on every run after it ------------------------------------------------------
def _written_twice(g: Any, item_type: str, row: dict[str, Any], fn: Any) -> dict[str, Any]:
    """Two versions, each approved and written."""
    fn(g, row, PublishStats())
    cur = items.get_current(g.store, item_type, row[items.ITEM_TYPES[item_type].id_col])
    assert cur is not None
    new = {"status": "approved", "description": "A newer text", "published_hash": None, "published_at": None}
    fn(g, _next(g.store, item_type, cur, "approve", **new), PublishStats())
    out = items.get_current(g.store, item_type, row[items.ITEM_TYPES[item_type].id_col])
    assert out is not None and out["status"] == "published"
    return out


def test_the_text_put_back_after_an_undo_stays_on_every_later_run(g: Any) -> None:
    row = _approved(g)
    publish.publish_column_meaning(g, row, PublishStats())
    first = _comment(g)
    cur = items.get_current(g.store, "column_meaning", row["meaning_id"])
    new = {"status": "approved", "description": "A newer text", "published_hash": None, "published_at": None}
    publish.publish_column_meaning(g, _next(g.store, "column_meaning", cur, "approve", **new), PublishStats())
    assert "A newer text" in str(_comment(g))
    _undo(g.store, "column_meaning", items.get_current(g.store, "column_meaning", row["meaning_id"]))
    for _ in range(3):
        publish.withdraw_retired(g)
        assert _comment(g) == first


def test_undoing_an_approval_that_was_never_written_leaves_the_text_before_it(g: Any) -> None:
    row = _approved(g)
    publish.publish_column_meaning(g, row, PublishStats())
    first = _comment(g)
    cur = items.get_current(g.store, "column_meaning", row["meaning_id"])
    new = {"status": "approved", "description": "A newer text", "published_hash": None, "published_at": None}
    _undo(g.store, "column_meaning", _next(g.store, "column_meaning", cur, "approve", **new))
    publish.withdraw_retired(g)
    assert _comment(g) == first


def test_a_table_description_can_be_approved_again_after_an_undo(g: Any) -> None:
    g.cfg.descriptions.overwrite_existing = False
    asset = AssetRef.parse(MBR)
    row = {
        "description_id": MBR,
        "asset_id": MBR,
        "description": "One row for each member",
        "status": "approved",
        "confidence": 0.9,
        "evidence_json": "[]",
        "proposed_by": "ai:test",
        "proposed_at": items.now(),
        "assigned_role": "engineer",
    }
    items.add_version(
        g.store, "table_description", None, row, actor="gaia-job", actor_type="service", action="propose"
    )
    before = g.publisher.get_table_comment(asset) or ""
    now = _written_twice(g, "table_description", row, publish.publish_table_description)
    undone = _undo(g.store, "table_description", now)
    for _ in range(3):
        publish.withdraw_retired(g)
        assert g.publisher.get_table_comment(asset) == "One row for each member"
    undone = items.get_current(g.store, "table_description", MBR) or undone
    again = items.set_status(g.store, "table_description", undone, Status.APPROVED, actor=PAT)
    out = publish.publish_table_description(g, again, PublishStats())
    assert out["status"] == "published" and not out.get("publish_error")
    assert g.publisher.get_table_comment(asset) == "A newer text"
    _retire(g.store, "table_description", out)
    publish.withdraw_retired(g)
    assert (g.publisher.get_table_comment(asset) or "") == before


# --- the tags Gaia set itself ------------------------------------------------------------------------------
ZIP = (AssetRef.parse(MBR), "ZIP")


def _tagged(g: Any, **more: Any) -> dict[str, Any]:
    g.cfg.publish.write_tags = True
    row = items.set_fields(
        g.store,
        "column_meaning",
        _approved(g),
        {"semantic_type": "postal_code", "pii": "possible", **more},
        actor="t",
        action="edit",
    )
    publish.publish_column_meaning(g, row, PublishStats())
    return items.get_current(g.store, "column_meaning", row["meaning_id"]) or {}


def test_retiring_a_meaning_takes_back_only_the_tags_gaia_set(g: Any) -> None:
    g.publisher.set_column_tags(*ZIP, {"team": "crm", "gaia_semantic_type": "zip"})  # somebody else's
    row = _tagged(g)
    assert g.publisher.get_column_tags(*ZIP) == {
        "team": "crm",
        "gaia_semantic_type": "postal_code",
        "gaia_pii": "possible",
    }
    _retire(g.store, "column_meaning", row)
    for _ in range(3):  # every run after it leaves it like that
        publish.withdraw_retired(g)
        assert g.publisher.get_column_tags(*ZIP) == {"team": "crm", "gaia_semantic_type": "zip"}
    assert _log(g.store, row["meaning_id"], "platform:take_back_column_tags") == ["attempt", "done"]


def test_a_tag_somebody_changed_or_set_themselves_stays_when_the_meaning_is_retired(g: Any) -> None:
    row = _tagged(g, semantic_type=None)
    g.publisher.set_column_tags(*ZIP, {"gaia_pii": "none", "gaia_semantic_type": "zip"})
    _retire(g.store, "column_meaning", row)
    publish.withdraw_retired(g)
    assert g.publisher.get_column_tags(*ZIP) == {"gaia_pii": "none", "gaia_semantic_type": "zip"}


def test_tags_stay_when_the_meaning_is_decided_on_again_just_before_they_are_taken_back(g: Any) -> None:
    row = _retire(g.store, "column_meaning", _tagged(g))
    g.publisher.after["get_column_tags"] = once(
        lambda: _next(g.store, "column_meaning", row, "reopen", status="proposed", review_note=None)
    )
    publish.withdraw_retired(g)
    assert g.publisher.get_column_tags(*ZIP)["gaia_pii"] == "possible"


def test_tags_that_could_not_be_taken_back_are_taken_back_by_the_next_run(g: Any) -> None:
    row = _retire(g.store, "column_meaning", _tagged(g))
    with mock.patch.object(LocalPublisher, "unset_column_tags", side_effect=RuntimeError("no APPLY TAG")):
        stats = publish.withdraw_retired(g)
    assert any("no APPLY TAG" in e for e in stats.errors)
    publish.withdraw_retired(g)
    assert g.publisher.get_column_tags(*ZIP) == {}
    outcomes = _log(g.store, row["meaning_id"], "platform:take_back_column_tags")
    assert sorted(outcomes) == ["attempt", "attempt", "done", "failed"]


def test_an_undone_approval_gives_the_column_the_tags_of_the_version_before(g: Any) -> None:
    row = _tagged(g)
    new = {"status": "approved", "pii": "likely", "description": "New", "published_hash": None}
    publish.publish_column_meaning(g, _next(g.store, "column_meaning", row, "approve", **new), PublishStats())
    assert g.publisher.get_column_tags(*ZIP)["gaia_pii"] == "likely"
    _undo(g.store, "column_meaning", items.get_current(g.store, "column_meaning", row["meaning_id"]) or {})
    for _ in range(2):
        publish.withdraw_retired(g)
        assert g.publisher.get_column_tags(*ZIP) == {
            "gaia_semantic_type": "postal_code",
            "gaia_pii": "possible",
        }


def test_a_version_that_leaves_a_tag_empty_takes_gaias_old_one_off(g: Any) -> None:
    row = _tagged(g)
    new = {"status": "approved", "pii": None, "description": "New", "published_hash": None}
    publish.publish_column_meaning(g, _next(g.store, "column_meaning", row, "approve", **new), PublishStats())
    assert g.publisher.get_column_tags(*ZIP) == {"gaia_semantic_type": "postal_code"}
