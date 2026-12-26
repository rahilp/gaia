"""What Mapping, Pipelines and KPIs say to a person: words and not scores, each thing once, and the real names."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gaia.services import leftout
from gaia.services.mapping.propose import counts_rows
from gaia.ui import asks, evidence_words


@pytest.mark.parametrize(
    ("name", "table", "keys", "sure"),
    [
        ("order_count", "orders", ["order_id"], True),
        ("load_count", "loads", ["load_id"], True),
        ("num_customer_orders", "customer_orders", ["order_id"], True),
        ("order_count", "customer_orders", ["order_id"], True),
        ("late_load_count", "loads", ["load_id"], False),
        ("cancelled_order_count", "orders", ["order_id"], False),
        ("customer_count", "customer_orders", ["order_id"], False),
        ("customer_count", "customer_orders", ["customer_order_id"], False),
        ("order_count", "order_lines", ["order_id", "line_no"], False),
        ("count", "orders", ["order_id"], False),
    ],
)
def test_a_count_is_sure_only_when_its_name_says_just_what_a_row_is(name, table, keys, sure) -> None:
    assert counts_rows(name, table, keys) is sure


def test_evidence_is_said_in_words_and_once() -> None:
    got = evidence_words.lines(
        [
            "name match 0.95, description similarity 0.40",
            "candidate score 0.53 (rank 1 of 5)",
            "sample of 1,000 rows: 0.0% null, type string",
            "model: It holds the pickup date.",
        ],
        "It holds the pickup date.",
    )
    assert got == [
        "Its name fits the new column's name or description.",
        "It fits best of the 5 closest source columns.",
        "Gaia tried it on 1,000 rows, and it was filled in all of them.",
    ]
    assert evidence_words.lines(["sample of 1 rows: 0.0% null, type string"], "") == [
        "Gaia tried it on your data, and it works."
    ]
    old = "Already a Unity Catalog table: the staging view reads it directly."
    assert len(evidence_words.lines([old, old], None)) == 1 and evidence_words.lines([old], old) == []


def test_rows_left_out_say_what_they_share() -> None:
    rows = [{"stop_type": "PU", "n": i} for i in range(5)]
    assert leftout.in_common(rows, ["stop_type"], 5) == "All of them have PU in stop_type."
    assert leftout.in_common(rows, ["stop_type"], 900) == "The first 5 of 900 all have PU in stop_type."
    assert leftout.in_common(rows, ["n"], 5) == ""
    assert leftout.in_common([{"a": None}, {"a": ""}], ["a"], 2) == "All of them have no value in a."


def test_a_grouped_count_isnt_called_the_sources_rows() -> None:
    from gaia.ui.build import _compared

    rc = {"ok": True, "driving_rows": 7200, "target_rows": 7200}
    assert _compared({"row_count": rc})[0][0] == "Rows"
    assert _compared({"row_count": rc}, True)[0][0] == "Rows after grouping"
    got = _compared({"row_count": {**rc, "source_rows": 85410}})
    assert got[0][:2] == ("Rows before grouping", "85,410") and got[1][0] == "Rows after grouping"


def test_a_table_already_in_the_catalog_has_nothing_to_load() -> None:
    row = {"ingestion_path": "unity_catalog", "asset_id": "c.s.orders", "status": "proposed"}
    ask = asks.ask_for("pipeline_source", row)
    assert ask and "nothing has to be loaded" in ask.why


def test_only_clear_sources_need_no_decision() -> None:
    from gaia.ui import control

    m = SimpleNamespace(
        g=SimpleNamespace(cfg=SimpleNamespace(review=SimpleNamespace(bulk_approve_min_confidence=0.9)))
    )
    row = {
        "ingestion_path": "unity_catalog",
        "status": "proposed",
        "assigned_role": "engineer",
        "confidence": 0.95,
        "gaps_json": "[]",
    }
    others = [
        {**row, "gaps_json": '["no key"]'},
        {**row, "ingestion_path": "auto_loader"},
        {**row, "confidence": 0.5},
    ]
    assert control._clear(m, [row, *others]) == [row]
    assert "Nothing needs deciding here" in control._nothing_to_decide(2, 2)
    assert "Nothing needs deciding here" not in control._nothing_to_decide(1, 2)


def test_a_formula_gaia_wrote_is_said_to_be_gaias() -> None:
    from gaia.ui.screens import KIND_LABEL, _sure_chip

    row = {"item_type": "kpi", "proposed_by": "user:ana", "status": "proposed"}
    by = json.dumps(["Gaia wrote the formula from what ana said it should be"])
    assert "Formula written by Gaia" in _sure_chip({**row, "evidence_json": by})
    assert "Written by a person" in _sure_chip({**row, "evidence_json": '["written by hand by ana"]'})
    assert "ertified" not in KIND_LABEL["kpi"]


def test_a_step_opens_on_the_pipeline_with_something_to_do(monkeypatch) -> None:
    from gaia.ui import control

    def pipe(art: str, waits: int, schedule: str = "approved") -> dict:
        return {
            "artifact": {"status": art, "code_hash": "h"},
            "sources": [{"status": "proposed"}] * waits,
            "expectations": [],
            "row": {"status": schedule},
            "deployed": {},
            "deployments": [],
            "out_of_step": False,
        }

    every = {"a": pipe("approved", 0), "b": pipe("proposed", 2)}
    monkeypatch.setattr(control, "_all", lambda m, pls: every)
    pls = [{"pipeline_id": "a"}, {"pipeline_id": "b"}]
    assert control.with_work(None, pls, "build", "a") == "b"
    assert control.with_work(None, pls, "review", "a") == "b"
    assert control.with_work(None, pls, "dev", "b") == "a"
    assert control.with_work(None, pls, "watch", "b") == "b"
    assert control.with_work(None, pls, "release", "b") == "b"


def test_a_general_pipeline_is_shown_by_its_tables_and_a_named_one_as_it_is() -> None:
    from gaia.domain.pipelines import NO_AREA, area_name

    assert area_name({"subject_area": "Billing", "name": "gaia_billing"}) == "Billing"
    spec = json.dumps({"datasets": [{"name": "loads", "target": "c.s.truck_loads"}]})
    row = {"subject_area": NO_AREA, "name": "gaia_general", "spec_json": spec}
    assert area_name(row) == "Truck loads" and row["name"] == "gaia_general"


def test_code_waits_when_a_check_approved_with_it_couldnt_be() -> None:
    from gaia.ui.model import AppModel

    done: list[tuple] = []

    def approve_checks(checks):
        done.append(("checks", [x for x, _ in checks]))
        return SimpleNamespace(skipped=skipped)

    m = SimpleNamespace(approve_checks=approve_checks, approve=lambda t, i, note=None: done.append((t, i)))
    skipped: dict[str, str] = {}
    AppModel.approve_code_and.__wrapped__(m, "art", ["x1"], "pl")
    assert done == [("checks", ["x1"]), ("pipeline", "pl"), ("pipeline_artifact", "art")]
    done.clear()
    skipped = {"x1": "it changed"}
    with pytest.raises(ValueError, match="code isn't approved yet"):
        AppModel.approve_code_and.__wrapped__(m, "art", ["x1"], "pl")
    assert done == [("checks", ["x1"])]


def test_the_window_before_production_counts_the_rows_each_check_sets_aside(monkeypatch) -> None:
    import streamlit as st

    from gaia.ui import control

    monkeypatch.setattr(st, "session_state", {})
    asked: list[str] = []
    seen = {
        "none": [leftout.Seen("a", 0, [])],
        "one": [leftout.Seen("a", 1, [{"x": 1}])],
        "many": [leftout.Seen("a", 1200, [{"x": 1}])],
        "hidden": [leftout.Seen("you may not see them", 0, None)],
    }

    def rows_left_out(kind: str, xid: str):
        asked.append(xid)
        return seen[xid]

    m = SimpleNamespace(rows_left_out=rows_left_out)
    checks = [{"expectation_id": x, "status": "approved", "action": "quarantine", "version": 1} for x in seen]
    checks += [
        {"expectation_id": "counted", "status": "approved", "action": "warn", "version": 1},
        {"expectation_id": "waits", "status": "proposed", "action": "quarantine", "version": 1},
    ]
    d = {"expectations": checks, "artifact": {"code_hash": "h"}}
    got = {k: control._fails_words(v) for k, v in control._fail_today(m, d).items()}
    assert got == {
        "none": "No row fails this today.",
        "one": "1 row fails this today.",
        "many": "1,200 rows fail this today.",
        "hidden": "Gaia can't say how many rows fail this today.",
    }
    control._fail_today(m, d)
    assert asked == list(seen)  # read once


def _live(**more):
    return {
        "requests": [],
        "runs": [],
        "deployed": {"prod": object()},
        "paused": False,
        "row": {"schedule": "0 0 0 * * ?", "timezone": "UTC"},
        **more,
    }


def test_a_run_someone_started_is_said_until_its_result_is_in(monkeypatch) -> None:
    import datetime as dt

    from gaia.services import items
    from gaia.ui import control, job_status

    monkeypatch.setattr(job_status, "state", lambda *a: SimpleNamespace(busy=False))
    monkeypatch.setattr(job_status, "zone", lambda: dt.UTC)
    m = SimpleNamespace(is_me=lambda who: who == "ana")
    asked = {"kind": "run", "status": "pending", "requested_by": "ana", "requested_at": items.now()}
    said = control._running(m, _live(requests=[asked]), "p")
    assert said.startswith("Running since ") and said.endswith("UTC, started by you")
    assert "started by ben" in control._running(m, _live(requests=[{**asked, "requested_by": "ben"}]), "p")
    old = {**asked, "requested_at": items.now() - dt.timedelta(hours=3)}
    assert "hasn't started" in control._running(m, _live(requests=[old]), "p")
    assert control._running(m, _live(requests=[{**asked, "status": "done"}]), "p") == ""


def test_after_a_release_it_says_when_the_first_run_is_and_offers_it(monkeypatch) -> None:
    from gaia.ui import control

    said: list[str] = []
    buttons: list[str] = []
    monkeypatch.setattr(control, "text", said.append)
    monkeypatch.setattr(control.st, "button", lambda label, **k: buttons.append(label))
    m = SimpleNamespace(can_run_jobs=lambda: True)
    control._first_run(m, _live(), "p")
    assert "empty until the first run: " in said[0] and buttons == ["Run it now"]
    control._first_run(m, _live(runs=[{"env": "prod"}]), "p")
    assert len(said) == 1  # it has run, so there is nothing to say
    control._first_run(m, _live(runs=[{"env": "dev"}]), "p")
    assert len(said) == 2
    ran = [{"env": "prod", "started_at": "2026-12-25T05:00:00Z"}]
    put = [{"env": "prod", "result": "deployed", "deployed_at": "2026-12-26T04:01:00Z"}]
    control._first_run(
        m, _live(runs=ran, deployments=put), "p"
    )  # new code since: its new table isn't there yet
    assert "the next run does: " in said[2] and len(buttons) == 3
    ran[0]["started_at"] = "2026-12-26T05:00:00Z"
    control._first_run(m, _live(runs=ran, deployments=put), "p")
    assert len(said) == 3


def test_the_window_before_production_names_what_the_mapping_leaves_out(monkeypatch) -> None:
    import streamlit as st

    from gaia.ui import control

    monkeypatch.setattr(st, "session_state", {})
    rows = [
        {"item_type": "map_filter", "item_id": "f", "asset_id": "c.s.customers", "filter_sql": "x <> 'Y'"},
        {"item_type": "map_join", "item_id": "j", "left_asset": "c.s.orders", "right_asset": "c.s.stores"},
    ]
    seen = {"f": [leftout.Seen("a", 25, [{"x": "Y"}])], "j": [leftout.Seen("b", 0, [])]}
    m = SimpleNamespace(pipeline_narrows=lambda pid: rows, rows_left_out=lambda kind, iid: seen[iid])
    (one, a), (two, b) = control._mapping_leaves_out(m, "p")
    assert "customers" in one and "x &lt;&gt; &#x27;Y&#x27;" in one
    assert control._out_words(a) == "It leaves out 25 rows today."
    assert "orders" in two and "stores" in two and control._out_words(b) == "It leaves out no row today."


def test_a_pipelines_filters_and_joins_come_from_the_mappings_it_loads(monkeypatch) -> None:
    from gaia.services.pipelines import draft
    from gaia.ui.model import AppModel

    row = {"is_current": True, "status": "approved", "version": 1}
    tables = {
        "gaia_map_artifacts": [
            {"project_id": "a", "target_object": "c.s.Cust"},
            {"project_id": "b", "target_object": "c.s.other"},
        ],
        "gaia_map_filters": [
            {**row, "filter_id": "f1", "project_id": "a"},
            {**row, "filter_id": "f2", "project_id": "b"},
            {**row, "filter_id": "f3", "project_id": "a", "status": "rejected"},
        ],
        "gaia_map_joins": [
            {**row, "join_id": "j1", "project_id": "a", "join_type": "inner"},
            {**row, "join_id": "j2", "project_id": "a", "join_type": "left"},
        ],
    }
    store = SimpleNamespace(table_exists=lambda t: True, select=lambda t, where: tables[t])
    spec = SimpleNamespace(datasets=[SimpleNamespace(target="c.s.cust"), SimpleNamespace(target=None)])
    monkeypatch.setattr(draft, "load_spec", lambda g, pid: spec)
    got = AppModel.pipeline_narrows.__wrapped__(
        SimpleNamespace(
            g=SimpleNamespace(store=store), _only_blanks=lambda _r: None, _takes_from=lambda _r: None
        ),
        "p",
    )
    assert [r["item_id"] for r in got] == ["f1", "j1"]


@pytest.mark.parametrize("path", ["unity_catalog", "autoloader"])
def test_a_source_says_what_really_stops_a_release(path) -> None:
    from gaia.services.pipelines import release

    row = {"asset_id": "c.s.orders", "ingestion_path": path, "status": "draft"}
    said = asks.ask_for("pipeline_source", row)
    assert said is not None
    assert "until this is settled" not in said.reject
    assert "reopen this" in said.reject and "only waiting, a release isn't stopped" in said.reject

    # and the release agrees: it refuses a rejected source the code still has, and never a waiting one
    def refused(status: str) -> str | None:
        sources = [{**row, "status": status, "pipeline_id": "p"}]
        select = lambda t, where: [  # noqa: E731
            r for r in sources if t == "gaia_pipeline_sources" and r["status"] == where["status"]
        ]
        return release._refused(
            SimpleNamespace(store=SimpleNamespace(select=select)), "p", {"a": "FROM c.s.orders"}
        )

    assert refused("rejected") == "how a source is loaded"
    assert refused("draft") is None


def test_a_score_the_model_quotes_is_left_out() -> None:
    from gaia.ui.evidence_words import said

    line = "model: load_id counts the loads (score 0.7433), one per row."
    assert said(line) == "load_id counts the loads, one per row."
    assert said("It is the best match with a score of 1.0.") == "It is the best match."
    assert said("Rank (score: 0.9) fits (score of a game).") == "Rank fits (score of a game)."


def _aside_page() -> None:
    from types import SimpleNamespace

    from gaia.services.leftout import Seen
    from gaia.ui import control

    seen = Seen("Rows of c.s.cust set aside in c.s.cust_quarantine", 13, [{"status": "X"}], "SELECT 1")
    got = [
        {"table": "c.s.cust_quarantine", "of": "c.s.cust", "seen": seen, "checks": {"Status is known": 13}}
    ]
    control._aside(SimpleNamespace(rows_aside=lambda pid, env: got), "p", "dev", 13)


def test_the_rows_kept_aside_open_with_their_table_and_check() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_aside_page, default_timeout=60).run()
    at.button[0].click().run()
    said = " ".join(x.value for x in at.markdown)
    assert not at.exception and not at.error
    assert "c.s.cust_quarantine" in said and "Status is known" in said and "13 rows" in said
    assert "Personal data is masked." in said and len(at.dataframe) == 1
