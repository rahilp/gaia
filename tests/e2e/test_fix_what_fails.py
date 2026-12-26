"""Fix what fails: two dates entered the wrong way round are put right after approval, the list can be worked
through, and a taken problem can be given back (live round 3). The tables are made up per test."""

from __future__ import annotations

import json
from typing import Any

from test_corrections import _app, _item_screen, _words, approve, drafts, rule, world  # noqa: F401

from gaia.domain.assets import AssetRef, ColumnEdge, Lineage
from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.services.quality import correct
from gaia.services.quality.drafting import tidy_waiting

# 10 of 200 shipped "before" they were ordered; in one the other way round makes no sense either
DATES = """SELECT id AS ORD_NO, IF(id < 9, b, a) AS DT1, CASE WHEN id < 9 THEN a WHEN id = 9 THEN date_sub(a, 400) ELSE b END AS DT2
  FROM (SELECT id, date_add(DATE'2026-01-01', CAST(id % 60 AS INT)) AS a,
        date_add(DATE'2026-01-01', CAST(id % 60 + 1 + id % 5 AS INT)) AS b FROM range(200))"""


def _dates(world: Any) -> tuple[Any, str, str]:  # noqa: F811
    t = world.table("t_sw.orders", DATES)
    m = world.start()
    rid = rule(m, t, "column_comparison", "", {"left": "DT2", "op": ">=", "right": "DT1"})
    for code, name in (("DT1", "Order Date"), ("DT2", "Ship Date")):
        m.g.store.update(
            "gaia_column_meanings", {"business_name": name}, {"asset_id": t, "column_name": code}
        )
    return m, t, rid


def test_swapped_dates_are_put_right_once_someone_approves_it(world, monkeypatch) -> None:  # noqa: F811
    m, t, rid = _dates(world)
    assert job_run(m.g).corrections == 1
    (d,) = drafts(m, rid)
    assert (d["kind"], d["before_failed"], d["after_failed"]) == ("swap", 10, 1)
    # who approves it sees which rows, both dates and what each becomes, under the names people use
    page = _app(m, monkeypatch, _item_screen, ("dq_correction", d["correction_id"]))
    heads = [c for f in page.dataframe for c in f.value.columns]
    assert {"ORD_NO", "Ship Date (DT2)", "Order Date (DT1)", "Ship Date (DT2) becomes"} <= set(heads), heads
    said = _words(_app(m, monkeypatch))
    assert "Swap Ship Date (DT2) and Order Date (DT1) in 9 rows" in said
    assert "Gaia can't tell which date is wrong" in said.replace("&#x27;", "'")
    # nothing changes before that, and the loaded table never does
    done = approve(m, rid)
    home = correct.corrected_row(m.g, t)
    assert done and home
    rows = m.g.engine.sql(
        f"SELECT * FROM {m.g.engine.table_name(AssetRef.parse(str(home['target_object'])))} WHERE ORD_NO < 10 ORDER BY ORD_NO"
    )
    assert all(r["DT2"] > r["DT1"] for r in rows[:9]) and rows[9]["DT2"] < rows[9]["DT1"]
    kept = dict(rows[0]["_gaia_original"])
    assert kept == {"DT1": str(rows[0]["DT2"]), "DT2": str(rows[0]["DT1"])}
    assert not rows[9]["_gaia_original"]
    raw = m.g.engine.sql(
        f"SELECT COUNT(*) AS n FROM {m.g.engine.table_name(AssetRef.parse(t))} WHERE DT2 < DT1"
    )
    assert raw[0]["n"] == 10


def test_dates_that_may_be_personal_are_not_swapped_and_nothing_is_promised(world) -> None:  # noqa: F811
    m, t, rid = _dates(world)
    m.g.store.update("gaia_column_meanings", {"pii": "likely"}, {"asset_id": t, "column_name": "DT1"})
    job_run(m.g)
    assert not drafts(m, rid)
    said = m.dq_corrections([rid])[rid]["why_not"]
    assert "hidden as personal data" in said and "Correct them where they are loaded" in said


def test_a_taken_problem_can_be_given_back(world, monkeypatch) -> None:  # noqa: F811
    m, t, rid = _dates(world)
    row = {"incident_id": "i1", "asset_id": t, "rule_id": rid, "run_id": "r", "kind": "rule_flip"}
    row |= {"status": "open", "opened_at": items.now(), "baseline_value": 0.0}
    row |= {"detected_value": 1.0, "summary": "0.0 baseline median fail_rate", "likely_cause": "ETL pipeline"}
    m.g.store.insert("gaia_dq_incidents", [row | {"suggested_action": "Check the upstream job"}])
    job_run(m.g)
    at = _app(m, monkeypatch)
    said = _words(at)
    assert "baseline" not in said and "ETL" not in said and "upstream" not in said
    assert "10 of 200 rows" in said and "Ask whoever loads it" in said
    at.button(key="i1_acknowledged").click().run()
    assert not at.exception and "You are looking into it" in _words(at)
    assert m.problems() == {"open": 0, "taken": 1}
    titles = [x["title"] for x in m.needs_you(m.command())]
    assert "Someone is looking into 1 data quality problem" in titles
    assert not [x for x in titles if "open data quality problem" in x]
    at.button(key="i1_open").click().run()
    assert not at.exception and m.problems() == {"open": 1, "taken": 0}


def test_a_waiting_draft_that_makes_no_sense_is_taken_back_by_the_next_check(world) -> None:  # noqa: F811
    t = world.table("t_q.orders_quarantine", "SELECT id, TIMESTAMP'2026-01-01' AS set_at FROM range(20)")
    m = world.start()
    out = m.write_rule(t, "freshness", "", {"timestamp_column": "set_at", "max_age_hours": 30}, "error", "x")
    rid = str(out["rule_id"])
    assert tidy_waiting(m.g) == 0  # a person wrote it: it is theirs
    m.g.store.update("gaia_dq_rules", {"origin": "ai", "proposed_by": "ai:x"}, {"rule_id": rid})
    assert tidy_waiting(m.g) == 1
    now = items.get_current(m.g.store, "dq_rule", rid)
    assert now and now["status"] not in items.WAITING and "good day" in str(now["review_note"])


def test_a_long_list_can_be_narrowed(world, monkeypatch) -> None:  # noqa: F811
    t = world.table(
        "t_l.orders",
        "SELECT id, "
        + ", ".join(f"IF(id < {n}, NULL, id) AS c{n}" for n in range(1, 13))
        + " FROM range(50)",
    )
    other = world.table("t_l.clients", "SELECT id, IF(id < 3, 'x y', 'ab') AS code FROM range(50)")
    m = world.start()
    for n in range(1, 13):
        rule(m, t, "not_null", f"c{n}", {})
    late = rule(m, other, "max_length", "code", {"max": 2})
    job_run(m.g)
    at = _app(m, monkeypatch)
    seen = [str(b.key) for b in at.button if str(b.key).startswith("see_")]
    assert len(seen) == 10 and "c12" in seen[0]  # the most rows first
    assert at.button(key="failing_next")
    at.selectbox(key="failing_table").select(other).run()
    assert not at.exception
    assert [str(b.key) for b in at.button if str(b.key).startswith("see_")] == [f"see_{late}"]
    assert json.dumps(at.session_state["failing_table"])


def test_tables_without_new_data_are_one_problem(world, monkeypatch) -> None:  # noqa: F811
    m, rids = None, []
    tables = [
        world.table(f"t_n.{n}", "SELECT id, TIMESTAMP'2026-01-05' AS set_at FROM range(20)")
        for n in ("trips", "loads")
    ]
    m = world.start()
    for n, t in enumerate(tables):
        rids.append(rule(m, t, "freshness", "", {"timestamp_column": "set_at", "max_age_hours": 30}))
        row = {"incident_id": f"l{n}", "asset_id": t, "rule_id": rids[-1], "run_id": "r", "kind": "rule_flip"}
        row |= {"status": "open", "opened_at": items.now(), "baseline_value": 0.0, "detected_value": 1.0}
        m.g.store.insert("gaia_dq_incidents", [row])
    job_run(m.g)
    at = _app(m, monkeypatch)
    said = _words(at)
    assert "2 tables have had no new data" in said and said.count("What to do") == 1
    assert "shown as the open problem at the top of this page" in said.replace("’", "'")
    assert not [b for b in at.button if str(b.key).startswith("see_")]
    at.button(key="late_acknowledged").click().run()
    assert not at.exception and m.problems() == {"open": 0, "taken": 2}
    at.button(key="late_open").click().run()
    assert m.problems() == {"open": 2, "taken": 0}
    next(x for x in at.text_input if x.label == "What fixed it").set_value("The job ran again").run()
    at.button(key="late_resolved").click().run()
    assert not at.exception and m.problems() == {"open": 0, "taken": 0}
    note = m.owner_note(rids[0])
    assert "no new data since Jan 5" in note and "whether its last load ran" in note


def test_filling_blanks_offers_only_columns_that_can_fill(world) -> None:  # noqa: F811
    sql = "SELECT id AS incident_id, id % 5 AS truck, IF(id = 7, NULL, concat('D', id % 5)) AS depot FROM range(40)"
    t = world.table("t_f.incidents", sql)
    m = world.start()
    rid = rule(m, t, "not_null", "depot", {})
    job_run(m.g)
    got = correct.options_for(m.g, rid)
    assert got["columns"] == ["truck"] and got["fills"] == {"truck": 1}


def test_where_it_started_is_never_not_there_unless_every_column_was_looked_at(world, monkeypatch) -> None:  # noqa: F811
    from types import SimpleNamespace

    from gaia.domain.contracts import RuleSpec
    from gaia.services.quality.origin import HERE, UPSTREAM, trace

    cols = "'d' AS open_dt, 'e' AS updated_ts, 'f' AS cust_name, 'g' AS city, 'h' AS zip, 'i' AS street, 'j' AS mail"
    up = world.table("t_o.cust_hdr", f"SELECT {cols}, IF(id < 3, 'X', 'A') AS STATUS_CD FROM range(20)")
    here = world.table("t_o.customers", "SELECT IF(id < 3, 'X', 'A') AS status_code FROM range(20)")
    m = world.start()

    def edges(names: list[str]) -> Any:
        return Lineage(
            column_edges=[
                ColumnEdge(source_asset=up, source_column=c, target_asset=here, target_column="status_code")
                for c in names
            ]
        )

    asset, spec = (
        AssetRef.parse(here),
        RuleSpec(id="r", type="accepted_values", column="status_code", params={"values": ["A"]}),
    )
    schema = m.g.collector.describe(asset)
    other = ["open_dt", "updated_ts", "cust_name", "city", "zip", "street", "mail"]
    g = SimpleNamespace(
        store=m.g.store,
        engine=m.g.engine,
        collector=SimpleNamespace(lineage=lambda a: edges([*other, "STATUS_CD"])),
    )
    got = trace(g, asset, schema, spec)  # type: ignore[arg-type]
    assert (got["verdict"], got["column"]) == (UPSTREAM, "STATUS_CD")
    g.collector.lineage = lambda a: edges(other)  # one was never looked at
    assert trace(g, asset, schema, spec)["verdict"] != HERE  # type: ignore[arg-type]


def test_filling_blanks_looks_at_every_column_of_a_wide_table(world) -> None:  # noqa: F811
    wide = ", ".join(f"id * 100 + {n} AS n{n}" for n in range(correct.MAX_FILL_OFFERED + 5))
    sql = f"SELECT id AS incident_id, {wide}, IF(id = 7, NULL, concat('D', id % 5)) AS depot, id % 5 AS truck"
    t = world.table("t_w.incidents", f"{sql} FROM range(40)")
    m = world.start()
    rid = rule(m, t, "not_null", "depot", {})
    job_run(m.g)
    assert correct.options_for(m.g, rid)["fills"] == {"truck": 1}
