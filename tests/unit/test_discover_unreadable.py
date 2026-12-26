"""Finding tables goes on past one it can't read, and a failed run says what went wrong (D-232)."""

from __future__ import annotations

import traceback

import pytest

from gaia.domain.assets import AssetRef, is_pipeline_own
from gaia.jobs.core import _error_text
from gaia.services.discovery import discover
from gaia.services.discovery import setup_module as install

STAGING = "__staging_cde621cc_5ae6_4b23_8a82_2de7117a034b_daily_sales_key_check"


@pytest.mark.parametrize(
    "name",
    [STAGING, "event_log_1485da83_2ecb_4e44_a14d_f5b3d9ee3359", "__materialization_mat_1_orders_1"],
)
def test_databricks_own_tables_are_known(name: str) -> None:
    assert is_pipeline_own(name)


@pytest.mark.parametrize("name", ["orders", "event_log", "event_log_2024", "staging_orders", "__orders"])
def test_a_companys_tables_are_not_taken_for_databricks_own(name: str) -> None:
    assert not is_pipeline_own(name)


def test_one_unreadable_table_does_not_stop_the_others(gaia_local) -> None:
    g = gaia_local
    install(g, "core")
    first = discover(g)
    assert len(first.new) > 2 and not first.errors
    bad, read = first.new[0], g.collector.describe

    def describe(asset: AssetRef):
        if asset.asset_id == bad:
            raise RuntimeError("[CANNOT_QUERY_TABLE] Cannot query it during initialization.")
        return read(asset)

    g.collector.describe = describe
    again = discover(g)
    assert [e.split(":")[0] for e in again.errors] == [bad]
    assert again.unchanged == len(first.new) - 1
    assert again.removed == []  # it is still there: unreadable is not gone
    assert g.store.select("gaia_assets", {"asset_id": bad})[0]["in_scope"]


def test_drafts_wait_only_while_gaia_reads_their_table(gaia_local) -> None:
    """A table that was taken out left 88 drafts to review, in every count. They wait again when it is back."""
    from gaia.services import items

    g = gaia_local
    install(g, "core")
    gone, stays = discover(g).new[:2]
    for asset, col in ((gone, "A"), (gone, "B"), (stays, "C")):
        items.add_version(
            g.store,
            "column_meaning",
            None,
            {
                "meaning_id": f"{asset}:{col}",
                "asset_id": asset,
                "column_name": col,
                "business_name": col,
                "status": "needs_owner" if col == "B" else "proposed",
            },
            actor="gaia:test",
            actor_type="service",
            action="propose",
        )

    def waiting() -> list[str]:
        return sorted(str(r["title"]) for r in g.store.select(items.QUEUE_VIEW))

    assert waiting() == ["A", "B", "C"]
    keep = g.cfg.scope.exclude
    g.cfg.scope.exclude = [*keep, gone]
    assert discover(g).removed == [gone]
    assert waiting() == ["C"]
    g.cfg.scope.exclude = keep
    discover(g)
    assert waiting() == ["A", "B", "C"]
    assert items.get_current(g.store, "column_meaning", f"{gone}:B")["status"] == "needs_owner"


def test_a_mask_for_what_a_pipeline_builds_goes_on_waiting(gaia_local) -> None:
    from gaia.services import items

    g = gaia_local
    install(g, "core")
    install(g, "governance")
    for cid, params in (("of_a_pipeline", {"pipeline": {"id": "p", "table": "t"}}), ("other", {})):
        items.add_version(
            g.store,
            "gov_control",
            None,
            {"control_id": cid, "asset_id": "c.prod.t", "kind": "mask", "status": "proposed",
             "params_json": items.dumps(params)},
            actor="gaia:test", actor_type="service", action="propose",
        )  # fmt: skip
    items.follow_scope(g.store, set())
    now = {c: items.get_current(g.store, "gov_control", c)["status"] for c in ("of_a_pipeline", "other")}
    assert now == {"of_a_pipeline": "proposed", "other": "paused"}


def test_no_readable_table_is_a_failure(gaia_local) -> None:
    install(gaia_local, "core")

    def describe(asset: AssetRef):
        raise RuntimeError("warehouse is gone")

    gaia_local.collector.describe = describe
    with pytest.raises(RuntimeError, match="warehouse is gone"):
        discover(gaia_local)


def test_a_failed_run_keeps_the_message_not_sparks_own_trace() -> None:
    jvm = (
        "\n\nJVM stacktrace:\norg.x.AnalysisException\n" + "\tat org.x.JobArtifactState.y(Z.scala:1)\n" * 400
    )
    try:
        raise RuntimeError("[CANNOT_QUERY_TABLE] Cannot query it. SQLSTATE: 55019" + jvm)
    except RuntimeError as e:
        text = _error_text("".join(traceback.format_exception(e)))
    assert "Cannot query it." in text
    assert "JobArtifactState" not in text


def test_a_chained_error_keeps_the_last_one_too() -> None:
    trace = "Error: first\n\nJVM stacktrace:\n\tat a\n\nDuring handling of the above exception, x:\n\nError: second"
    assert _error_text(trace).endswith("Error: second") and "\tat a" not in _error_text(trace)
