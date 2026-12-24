"""Matching records across systems, from the first look to the table and back (D-211).

The company here makes pumps. Nothing in it is a customer, its systems are named in three languages, and one of
the tables keeps its values inside another column.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from gaia.domain import Actor, AssetRef
from gaia.domain.matching import doubt_question
from gaia.jobs.core import job_discover, job_infer, job_profile, job_publish, job_setup
from gaia.jobs.mapping import job_match
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items
from gaia.services.job_state import RUNNING, JobState
from gaia.services.matching import sets
from gaia.services.review import PermissionDenied
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
ENGINEER = Actor(name="dee@crunchyfit.example", groups=["data-engineers@crunchyfit.example"])
VIEWER = Actor(name="someone@crunchyfit.example", groups=[])
WERK, ERP, SITES, LAGER = (f"gaia_demo.{t}" for t in ("w_werk.teile", "w_erp.items", "w_erp.sites", "w_lager.orte"))  # fmt: skip
A, B, READINGS = "gaia_demo.w_old.pumps", "gaia_demo.w_new.pumps", "gaia_demo.w_iot.readings"

THINGS = [
    ("Parts", [(WERK, "Werk"), (ERP, "ERP")]),
    ("Places", [(SITES, "ERP"), (LAGER, "Lager")]),
    ("Pumps", [(A, "Old system"), (B, "New system")]),
    ("Readings", [(READINGS, "Sensors")]),
]
PLANS = {
    "Parts": {
        "sources": [(WERK, ["teilenr"]), (ERP, ["Item No."])],
        "fields": [
            ("Part number", "id", {WERK: ["hersteller_nr"], ERP: ["info.mpn"]}),
            ("Description", "name", {WERK: ["bezeichnung"], ERP: ["info.text"]}),
            ("Contact email", "email", {WERK: ["kontakt_email"], ERP: ["info.email"]}),
        ],
        "rules": [(["Part number"], "same"), (["~Description"], "ask")],
    },
    "Places": {  # both use the same ids
        "sources": [(SITES, ["site"]), (LAGER, ["ort"])],
        "fields": [("Place", "id", {SITES: ["site"], LAGER: ["ort"]}), ("Name", "name", {SITES: ["label"], LAGER: ["name"]})],
        "rules": [(["Place"], "same")],
    },
    "Pumps": {  # both count from 1, and the numbers mean different pumps
        "sources": [(A, ["id"]), (B, ["id"])],
        "fields": [("Number", "id", {A: ["id"], B: ["id"]}), ("Label", "name", {A: ["label"], B: ["label"]})],
        "rules": [(["Number"], "same")],
    },
}  # fmt: skip


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from gaia.adapters.local.engine import get_spark

    out = tmp_path_factory.mktemp("works")
    (out / "manifest.json").write_text('{"catalog": "gaia_demo"}')
    spark = get_spark()

    def put(asset: str, sql: str) -> None:
        name = asset.split(".", 1)[1].replace(".", "/")
        spark.sql(sql).coalesce(1).write.parquet(str(out / f"{name}.parquet"))

    put(
        WERK,
        """SELECT * FROM VALUES ('T1', 'SKF-6204', 'Kugellager 6204', 'einkauf@skf.example'),
        ('T2', 'TB-20', 'Dichtung Ø20', 'info@tb.example'), ('T3', NULL, 'Schraube M8 verzinkt', 'x@wuerth.example'),
        ('T4', 'EIG-1', 'Welle', NULL) AS t(teilenr, hersteller_nr, bezeichnung, kontakt_email)""",
    )
    put(
        ERP,
        """SELECT a AS `Item No.`, named_struct('mpn', b, 'text', c, 'email', d) AS info FROM VALUES
        (100, 'skf 6204', 'BALL BEARING', 'einkauf@skf.example'), (101, 'TB 20', 'Seal O20', 'info@tb.example'),
        (102, 'W-8', 'SCHRAUBE M8 VERZINKT', 'y@wuerth.example'), (103, 'G-5', 'Gasket', NULL) AS t(a, b, c, d)""",
    )
    put(SITES, "SELECT concat('S', id) AS site, concat('Halle ', id * 3) AS label FROM range(1, 40)")
    put(LAGER, "SELECT concat('s-', id) AS ort, concat('halle ', id * 3) AS name FROM range(1, 40)")
    put(A, "SELECT id, concat('pump ', id * 7) AS label FROM range(1, 60)")
    put(B, "SELECT id, concat('valve number ', id * 13) AS label FROM range(1, 60)")
    put(READINGS, "SELECT id AS n, id * 1.5D AS bar FROM range(30)")
    return out


def _answer(plan: dict) -> dict:
    return {
        "sources": [{"table": a, "system": "", "key_columns": k} for a, k in plan["sources"]],
        "fields": [
            {"name": n, "kind": k, "columns": [{"table": a, "columns": c} for a, c in cols.items()]}
            for n, k, cols in plan["fields"]
        ],
        "rules": [
            {"parts": [{"field": p.strip("~"), "how": "similar" if p[0] == "~" else "exact"} for p in ps], "outcome": o}
            for ps, o in plan["rules"]
        ],
        "confidence": 0.9,
        "evidence": ["the numbers have values in common"],
        "question_for_owner": None,
    }  # fmt: skip


@pytest.fixture()
def seen() -> list[str]:
    """Everything the model was shown."""
    return []


@pytest.fixture()
def g(cfg, world, seen, tmp_path):
    from gaia.factory import build_local

    cfg = cfg.model_copy(
        update={
            "scope": cfg.scope.model_copy(update={"include": ["gaia_demo.w_*.*"]}),
            "ownership": cfg.ownership.model_copy(update={"domains": []}),
        }
    )

    def things(ctx):
        seen.append(json.dumps(ctx, ensure_ascii=False, default=str))
        return {
            "tables": [
                {"table": t, "system": s, "tracks": [{"thing": n, "columns": [], "one_row_each": True}]}
                for n, ts in THINGS
                for t, s in ts
            ],
            "things": [{"name": n, "description": f"The {n.lower()} we have."} for n, _ in THINGS],
        }

    def plan(ctx):
        seen.append(json.dumps(ctx, ensure_ascii=False, default=str))
        return _answer(PLANS[ctx["thing"]])

    backend = FakeBackend(responders={**DEFAULT_RESPONDERS, "match_things": things, "match_plan": plan})
    g = dataclasses.replace(build_local(cfg, world, tmp_path / "state.db"), llm_backend=backend)
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    return g


def _table(g, target: str) -> dict[str, str]:
    """source key -> match ID"""
    return {
        r["source_key"]: r["match_id"]
        for r in g.engine.sql(f"SELECT * FROM {g.engine.table_name(AssetRef.parse(target))}")
    }


def test_from_the_first_look_to_the_table_and_a_persons_answers(g, seen):
    got = job_match(g)
    assert got.errors == [] and got.drafted == 1

    # What Gaia made of each: rules for one, and a plain reason for the rest
    m = AppModel(g, ADMIN)
    all_ = m.matches()
    (s,) = all_["sets"]
    why = {t["name"]: t["reason"] for t in all_["things"]}
    assert s["row"]["name"] == "Parts"
    assert "already use the same IDs" in why["Places"]
    assert "Nothing these tables share" in why["Pumps"]  # the same numbers, but nothing else agrees
    assert why["Readings"] == f"Only one system has them ({READINGS}), so there is nothing to match."
    assert not any(x in " ".join(seen) for x in ("SKF-6204", "Schraube M8", "einkauf@", "BALL BEARING"))

    # Nothing is written before a person approves
    sid, target = s["row"]["set_id"], s["row"]["target_object"]
    assert s["checks"]["groups"]["across"] == 2 and s["open"] == 1
    assert not g.engine.table_exists(AssetRef.parse(target))
    todo = m.needs_you(m.command())
    assert any((t["ctx"] or {}).get("match_set") == sid and t["ctx"]["match_step"] == 0 for t in todo), todo

    m.approve("match_set", sid)
    job_match(g, target=sid)
    ids = _table(g, target)
    assert len(ids) == 8 and ids["T1"] == ids["100"] and ids["T2"] == ids["101"] and ids["T3"] != ids["102"]
    assert items.get_current(g.store, "match_set", sid)["status"] == "published"

    # The pair the rules leave open, side by side, with the personal data masked
    (p,) = m.match_pairs(sid, "open")
    shown = m.match_pair_values(sid, p["pair_id"])
    # German column names say nothing to Gaia, so it hides them until a person says they aren't personal
    assert "Schraube" not in json.dumps(shown, ensure_ascii=False)
    unsure = {x["column"]: x["meaning_id"] for x in shown["unsure"]}
    assert "w_werk.teile.bezeichnung" in unsure
    for meaning in unsure.values():
        m.approve("column_meaning", meaning, edits={"pii": "none"})
    shown = m.match_pair_values(sid, p["pair_id"])
    assert shown["unsure"] == []
    side = {f["name"]: f for f in shown["fields"]}
    assert (
        side["Description"]["left"] == ["Schraube M8 verzinkt"] and side["Description"]["verdict"] == "same"
    )
    assert side["Contact email"]["verdict"] == "different" and "wuerth" not in str(side["Contact email"])
    assert side["Contact email"]["masked"]
    logged = g.store.select("gaia_access_log", {"entity_type": "match_pair", "entity_id": p["pair_id"]})
    assert {r["asset_id"] for r in logged} == {WERK, ERP}

    m.decide_match(p["pair_id"], "same")
    assert m.matches()["sets"][0]["undelivered"] == 1
    job_match(g, target=sid)
    after = _table(g, target)
    assert after["T3"] == after["102"] and {k: after[k] for k in ("T1", "T2", "T4")} == {k: ids[k] for k in ("T1", "T2", "T4")}  # fmt: skip
    assert m.matches()["sets"][0]["undelivered"] == 0

    # "Different" beats a rule people approved, and taking it back brings the rule's answer back
    joined = {str(x["left_rid"]): x for x in m.match_pairs(sid, "joined")}
    assert joined
    x = next(iter(joined.values()))
    m.decide_match(x["pair_id"], "different")
    job_match(g, target=sid)
    split = _table(g, target)
    assert len(set(split.values())) == len(set(after.values())) + 1

    # Its own output isn't something to match, and a second look asks the model nothing
    n = len(seen)
    job_discover(g)
    job_match(g)
    assert len(seen) == n


def test_changed_rules_wait_for_approval_and_the_table_stays(g):
    job_match(g)
    m = AppModel(g, ENGINEER)
    (s,) = m.matches()["sets"]
    sid, target = s["row"]["set_id"], s["row"]["target_object"]
    m.approve("match_set", sid)
    job_match(g, target=sid)
    before = _table(g, target)

    plan = json.loads(s["plan"].model_dump_json())
    plan["rules"] = [{"parts": [{"field": "Contact email", "how": "exact"}], "outcome": "same"}]
    m.save_match_plan(sid, plan)
    with pytest.raises(ValueError, match="hasn't checked"):
        m.approve("match_set", sid)
    job_match(g, target=sid)
    (s,) = m.matches()["sets"]
    assert s["row"]["status"] == "proposed" and s["in_use"]["version"] < s["row"]["version"]
    assert _table(g, target) == before
    m.approve("match_set", sid)
    job_publish(g)  # the publish job leaves matching to its own job, so that two runs never write one table
    assert _table(g, target) == before
    job_match(g)
    assert items.get_current(g.store, "match_set", sid)["status"] == "published"


def _published(g):
    job_match(g)
    m = AppModel(g, ADMIN)
    (s,) = m.matches()["sets"]
    sid, target = s["row"]["set_id"], s["row"]["target_object"]
    m.approve("match_set", sid)
    job_match(g, target=sid)
    return m, sid, target


def test_answers_that_are_not_in_the_table_are_counted(g, monkeypatch):
    m, sid, target = _published(g)
    x = m.match_pairs(sid, "joined")[0]
    real = sets.check

    def while_someone_answers(*a, **kw):
        out = real(*a, **kw)
        m.decide_match(x["pair_id"], "different")
        return out

    monkeypatch.setattr(sets, "check", while_someone_answers)
    job_match(g, target=sid)
    monkeypatch.setattr(sets, "check", real)
    assert m.matches()["sets"][0]["undelivered"] == 1  # it came too late for this run
    n = len(set(_table(g, target).values()))
    job_match(g, target=sid)
    assert len(set(_table(g, target).values())) == n + 1
    assert m.matches()["sets"][0]["undelivered"] == 0
    m.decide_match(x["pair_id"], "open")  # taking it back isn't in the table either
    assert m.matches()["sets"][0]["undelivered"] == 1
    job_match(g, target=sid)
    assert len(set(_table(g, target).values())) == n
    assert m.matches()["sets"][0]["undelivered"] == 0


def test_a_rejected_change_leaves_the_approved_rules_working(g):
    m, sid, _target = _published(g)
    (s,) = m.matches()["sets"]
    plan = json.loads(s["plan"].model_dump_json())
    plan["rules"] = [{"parts": [{"field": "Contact email", "how": "exact"}], "outcome": "same"}]
    m.save_match_plan(sid, plan)
    job_match(g, target=sid)
    waiting = m.matches()["sets"][0]["open"]
    job_match(g)  # the daily run updates the table and keeps the pairs of the rules people are looking at
    assert m.matches()["sets"][0]["open"] == waiting == 0
    m.reject("match_set", sid, "not this way")
    (s,) = m.matches()["sets"]
    assert s["row"]["status"] == "approved" and s["plan"].rules[0].parts[0].field == "Part number"
    got = job_match(g)
    assert got.errors == [] and got.published == 1
    assert items.get_current(g.store, "match_set", sid)["status"] == "published"


def test_a_run_that_stops_after_writing_is_finished_by_the_next(g, monkeypatch):
    job_match(g)
    m = AppModel(g, ADMIN)
    (s,) = m.matches()["sets"]
    sid, target = s["row"]["set_id"], s["row"]["target_object"]
    m.approve("match_set", sid)
    real = items.set_fields

    def stops(store, item_type, row, fields, **kw):
        if "written_at" in fields:
            raise RuntimeError("the warehouse went away")
        return real(store, item_type, row, fields, **kw)

    monkeypatch.setattr(items, "set_fields", stops)
    assert job_match(g, target=sid).failed == 1
    monkeypatch.setattr(items, "set_fields", real)
    assert g.engine.table_exists(AssetRef.parse(target))
    assert job_match(g, target=sid).errors == []
    row = items.get_current(g.store, "match_set", sid)
    assert row["status"] == "published" and row["publish_error"] is None
    assert len(g.store.select("gaia_column_meanings", {"asset_id": target, "is_current": True})) == 8


def test_who_may_decide_and_who_may_look(g):
    job_match(g)
    sid = AppModel(g, ADMIN).matches()["sets"][0]["row"]["set_id"]
    (p,) = sets.pairs(g, sid)
    m = AppModel(g, VIEWER)
    for act in (
        lambda: m.approve("match_set", sid),
        lambda: m.decide_match(p["pair_id"], "same"),
        lambda: m.save_match_plan(sid, json.loads(items.get_current(g.store, "match_set", sid)["plan_json"])),
    ):
        with pytest.raises((PermissionDenied, PermissionError)):
            act()
    shown = m.match_pair_values(sid, p["pair_id"])
    assert shown["withheld"] and "Schraube" not in json.dumps(shown, ensure_ascii=False)


def test_a_person_adds_what_gaia_missed(g):
    PLANS["Suppliers"] = {
        "sources": [(WERK, ["kontakt_email"]), (ERP, ["info.email"])],
        "fields": [("Email", "email", {WERK: ["kontakt_email"], ERP: ["info.email"]})],
        "rules": [(["Email"], "same")],
    }
    with pytest.raises((PermissionDenied, PermissionError)):
        AppModel(g, VIEWER).add_match("Suppliers", "", [WERK, ERP])
    m = AppModel(g, ENGINEER)
    with pytest.raises(ValueError, match="at least two"):
        m.add_match("Suppliers", "", [WERK])
    thing = m.add_match("Suppliers", "Who we buy from.", [WERK, ERP])
    job_match(g, target=thing)
    (s,) = m.matches()["sets"]
    assert s["row"]["name"] == "Suppliers" and s["checks"]["groups"]["across"] == 2
    job_match(g, force=True)  # a look at everything keeps what the person added
    assert {x["row"]["name"] for x in m.matches()["sets"]} == {"Suppliers", "Parts"}


def _match_page() -> None:
    from gaia.ui.screens import render

    render("Match records")


@pytest.fixture()
def page(g, world, tmp_path, monkeypatch):
    """The page of the one set of rules Gaia drafts, as an admin sees it."""
    import yaml
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    config = tmp_path / "gaia.yaml"
    config.write_text(yaml.safe_dump(g.cfg.model_dump(mode="json", by_alias=True)))
    monkeypatch.setenv("GAIA_CONFIG", str(config))
    monkeypatch.setenv("GAIA_DATA_DIR", str(world))
    monkeypatch.setenv("GAIA_STATE", str(tmp_path / "state.db"))
    screens._gaia.clear()
    job_match(g)
    at = AppTest.from_function(_match_page, default_timeout=300)
    at.session_state["match_set"] = AppModel(g, ADMIN).matches()["sets"][0]["row"]["set_id"]
    at.session_state["act_as"] = g.admin_principal()
    yield at.run()
    screens._gaia.clear()


def _main(at) -> list[str]:
    """The buttons that stand out: there is never more than one thing to do."""
    assert not at.exception, at.exception
    return [b.label for b in at.button if b.proto.type == "primary"]


def _says(at) -> str:
    return " ".join(x.value for x in at.markdown)


def test_the_page_asks_for_one_thing_at_a_time(g, page):
    # The rules first: what is wrong, what to decide, and one button. The pairs are another step's question.
    assert _main(page) == ["Approve the rules"]
    assert not {"Same", "Different"} & {b.label for b in page.button}
    assert "Werk and ERP each keep their own records of Parts" in _says(page)
    assert "The issue" in _says(page) and "What you decide" in _says(page)

    next(b for b in page.button if b.label == "Approve the rules").click().run()
    # Then the pair. Neither answer is suggested, and saying whether a hidden column is personal is optional.
    assert _main(page) == [] and "Look both records up in your systems" in _says(page)
    assert {"Same", "Different", "Say if Description in Werk is personal"} <= {b.label for b in page.button}
    assert "<b>Description</b> is the same, but <b>Contact email</b> is different" in _says(page)
    assert ">Hidden<" in _says(page) and "Aaaa" not in _says(page)

    m = AppModel(g, ADMIN)
    sid = page.session_state["match_set"]
    (p,) = m.match_pairs(sid, "open")
    for c in m.match_pair_values(sid, p["pair_id"])["unsure"]:
        m.approve("column_meaning", c["meaning_id"], edits={"pii": "none"})
    page.run()
    assert _main(page) == [] and "Schraube M8 verzinkt" in _says(page)

    # With nothing left to answer it moves on to the table, and says so while it isn't there
    next(b for b in page.button if b.label == "Same").click().run()
    assert "Gaia is writing the matches" in _says(page)
    assert "are in one table only" not in _says(page)
    job_match(g, target=sid)
    page.run()
    assert _main(page) == ["Combine them into one table"] and "Your matches are ready" in _says(page)


def test_the_page_asks_nothing_of_someone_who_may_not_decide(page):
    page.session_state["act_as"] = "crm-stewards@crunchyfit.example"  # owns other tables
    page.run()
    assert _main(page) == [] and "What you decide" not in _says(page)
    assert "Someone with the owner or engineer role on all of these tables decides" in _says(page)


def test_the_page_says_why_rules_cannot_be_approved(g, page):
    sid = page.session_state["match_set"]
    row = items.get_current(g.store, "match_set", sid)
    checks = json.loads(row["checks_json"]) | {"problems": ["These rules join 900 records into one."]}
    g.store.update("gaia_match_sets", {"checks_json": json.dumps(checks)}, {"set_id": sid})
    page.run()
    assert "Approve the rules" not in _main(page)
    assert "These rules need a change" in _says(page) and "join 900 records into one" in _says(page)


def test_a_long_record_id_is_shown_unless_it_is_an_email(g, monkeypatch):
    """Nobody can look a record up by "Hidden", and many systems number their records like 1234567890."""
    job_match(g)
    m = AppModel(g, ADMIN)
    sid = m.matches()["sets"][0]["row"]["set_id"]
    (p,) = m.match_pairs(sid, "open")
    real, key = g.engine.sql, "1234567890"

    def sql(q, *a, **k):
        return [{**r, "k0": key} if "k0" in r else r for r in real(q, *a, **k)]

    monkeypatch.setattr(g.engine, "sql", sql)
    shown = m.match_pair_values(sid, p["pair_id"])
    assert key in shown["keys"] and shown["keys_hidden"].count(True) < 2
    key = "info@tb.example"
    shown = m.match_pair_values(sid, p["pair_id"])
    assert shown["keys_hidden"] == [True, True] and key not in str(shown)


def test_a_button_elsewhere_opens_the_step_it_names(g, page):
    sid = page.session_state["match_set"]
    page.session_state[f"wizard_match_{sid}"] = 2
    page.run()
    assert "Nothing to use yet" in _says(page)
    page.session_state["_handoff"] = {
        "screen": "Match records",
        "kw": {"match_set": sid, "match_step": 1, "quiet": True},
    }
    page.run()
    assert "Are these two records the same part?" in _says(page)


def test_other_pairs_are_read_only_when_someone_looks(g, page):
    sid = page.session_state["match_set"]
    page.session_state[f"wizard_match_{sid}"] = 1

    (p,) = sets.pairs(g, sid, "open")
    before = {r["entity_id"] for r in g.store.select("gaia_access_log", {"entity_type": "match_pair"})}
    page.run()
    after = {r["entity_id"] for r in g.store.select("gaia_access_log", {"entity_type": "match_pair"})}
    assert after - before == {p["pair_id"]} and "Look at other pairs" in [x.label for x in page.expander]
    assert "Which pairs" not in [x.label for x in page.segmented_control]


def _doubt(g, sid: str, off: bool = False) -> None:
    """The draft as it is when nothing in the data confirms the rule on part numbers."""
    row = items.get_current(g.store, "match_set", sid)
    plan = json.loads(row["plan_json"])
    plan["rules"][0]["outcome"] = "ask"
    g.store.update(
        "gaia_match_sets",
        {"plan_json": json.dumps(plan), "question_for_owner": doubt_question("Part number", off)},
        {"set_id": sid},
    )
    sets.check(g, items.get_current(g.store, "match_set", sid))


def _press(page, label: str):
    return next(b for b in page.button if b.label == label).click().run()


def test_one_answer_settles_what_gaia_asks_about_a_rule(g, page):
    sid = page.session_state["match_set"]
    _doubt(g, sid)
    assert len(sets.pairs(g, sid)) == 3
    page.run()
    (ask,) = page.radio
    assert "Part number is the same" in ask.label and len(ask.options) == 3 and ask.value is None
    assert _main(page) == ["Save my answer"] and "nothing else in your tables confirms" in _says(page)

    # "Not sure" changes nothing, so the usual approval is there. "Yes" makes the rule match by itself
    ask.set_value("unsure").run()
    assert _main(page) == ["Approve the rules"]
    page.radio[0].set_value("yes").run()
    _press(page, "Save my answer")
    plan = json.loads(items.get_current(g.store, "match_set", sid)["plan_json"])
    assert [r["outcome"] for r in plan["rules"]] == ["same", "ask"]
    job_match(g, target=sid)
    page.run()
    assert not page.radio and _main(page) == ["Approve the rules"]
    assert len(sets.pairs(g, sid)) == 1


def _closed(monkeypatch, schema: str) -> None:
    """The app can't read one schema, as on Databricks when only the jobs' user was given access."""
    from gaia.adapters.local.context import LocalContextCollector as Local

    describe, listed = Local.describe, Local.list_assets

    def refuse(self, asset):
        if asset.schema_ == schema:
            raise PermissionError("INSUFFICIENT_PERMISSIONS: no USE SCHEMA")
        return describe(self, asset)

    monkeypatch.setattr(Local, "describe", refuse)
    monkeypatch.setattr(
        Local, "list_assets", lambda self, scope: [a for a in listed(self, scope) if a.schema_ != schema]
    )


def test_an_answer_is_saved_when_only_the_job_can_read_a_table(g, page, monkeypatch):
    sid = page.session_state["match_set"]
    _doubt(g, sid)
    table = AssetRef.parse(sets.plan_of(items.get_current(g.store, "match_set", sid)).sources[1].asset)
    with monkeypatch.context() as app:
        _closed(app, table.schema_)
        page.run()
        assert page.radio[0].label == "If Part number is the same, is it always the same part?"
        page.radio[0].set_value("yes").run()
        _press(page, "Save my answer")
        assert not page.exception and not page.error
        plan = json.loads(items.get_current(g.store, "match_set", sid)["plan_json"])
        assert [r["outcome"] for r in plan["rules"]] == ["same", "ask"]
        # whoever does have to read it says what is wrong and where the way out is
        (problem,) = sets.measure(g, sid, sets.plan_of(items.get_current(g.store, "match_set", sid))).checks[
            "problems"
        ]
        assert table.asset_id in problem and "Settings, Grants" in problem
        # Home says it before anyone runs into it, and so does the page with the script
        m = AppModel(g, ADMIN)
        where = f"{table.catalog}.{table.schema_}"
        assert m.settings()["waiting_grants"] == [where] == m.check_scope_grants()
        todo = [x for x in m.needs_you(m.command()) if "access" in x["title"]]
        assert [x["title"] for x in todo] == [f"Give Gaia's app access to {where}"]
    assert AppModel(g, ADMIN).check_scope_grants() == []  # the script has been run
    job_match(g, target=sid)
    page.run()
    assert _main(page) == ["Approve the rules"]


def test_a_no_leaves_the_rule_out_and_a_contradicted_rule_offers_no_yes(g, page):
    sid = page.session_state["match_set"]
    _doubt(g, sid, off=True)
    page.run()
    assert len(page.radio[0].options) == 2 and "differ in most other things" in _says(page)
    page.radio[0].set_value("no").run()
    _press(page, "Save my answer")
    plan = json.loads(items.get_current(g.store, "match_set", sid)["plan_json"])
    assert [r["parts"][0]["field"] for r in plan["rules"]] == ["Description"]


def test_pairs_with_one_reason_can_be_answered_at_once(g, page):
    sid = page.session_state["match_set"]
    _doubt(g, sid)
    page.session_state[f"wizard_match_{sid}"] = 1
    page.run()
    for _ in range(2):  # the pair of the other rule may come first
        if "They are always the same" not in [b.label for b in page.button]:
            _press(page, "Not sure, skip")
    assert "2 of these pairs are here for the same reason: Part number is the same" in _says(page)
    _press(page, "They are always the same")
    plan = json.loads(items.get_current(g.store, "match_set", sid)["plan_json"])
    assert plan["rules"][0]["outcome"] == "same"
    assert page.session_state[f"wizard_match_{sid}"] == 0  # the rules, which Gaia is counting again by now


def test_other_details_and_close_numbers_help_to_judge_a_pair(g):
    from gaia.services.matching.show import nearly

    assert nearly(["33.562942"], ["33.56290054"]) and nearly(["644"], ["650"])
    assert not nearly(["644"], ["700"]) and not nearly(["a"], ["b"]) and not nearly([], ["1"])
    job_match(g)
    m = AppModel(g, ADMIN)
    s = m.matches()["sets"][0]
    sid = s["row"]["set_id"]
    plan = json.loads(s["row"]["plan_json"])
    plan["fields"] = [f for f in plan["fields"] if f["name"] != "Contact email"]
    m.save_match_plan(sid, plan)
    job_match(g, target=sid)
    (p,) = m.match_pairs(sid, "open")
    # A column the rules don't use is shown to recognize the record by, unless it is or could be personal
    shown = m.match_pair_values(sid, p["pair_id"])
    assert "wuerth" not in str(shown) and all(c != "kontakt_email" for x in shown["more"] for c, _ in x)


def test_while_the_rules_are_checked_there_is_nothing_to_press(g, page, monkeypatch):
    sid = page.session_state["match_set"]
    g.store.update("gaia_match_sets", {"checks_json": "{}"}, {"set_id": sid})
    page.run()
    assert _main(page) == ["Check the rules now"] and "checked yet" in _says(page)
    monkeypatch.setattr(AppModel, "job_state", lambda self, job, params=None: JobState(job, RUNNING))
    page.run()
    assert _main(page) == [] and "Gaia is trying the rules on your data" in _says(page)
    assert "already running" not in _says(page) and "Press" not in _says(page)


def test_any_pair_can_be_opened_from_the_list(g, page):
    """Pairs came one after the other, and the only way to a later one was to skip those before it (D-227)."""
    sid = page.session_state["match_set"]
    _doubt(g, sid)
    page.session_state[f"wizard_match_{sid}"] = 1
    page.run()
    rows = AppModel(g, ADMIN).match_pairs(sid, "open")
    assert len(rows) == 3
    opens = [b for b in page.button if b.label.startswith("Open pair ")]
    assert [b.label for b in opens] == ["Open pair 1", "Open pair 2", "Open pair 3"]
    names = AppModel(g, ADMIN).match_pair_labels(sid, rows)
    assert {x for two in names.values() for x in two} <= {"T1", "T2", "T3", "100", "101", "102", ""}
    opens[2].click().run()
    assert "Pair 3 of 3" in _says(page)
    logged = g.store.select("gaia_access_log", {"purpose": "match_pair_list"})
    assert {r["asset_id"] for r in logged} == {WERK, ERP}
    _press(page, "Different")  # it is the one that was open that gets the answer
    assert [p["pair_id"] for p in sets.pairs(g, sid, "different")] == [rows[2]["pair_id"]]
    assert "Pair 2 of 2" in _says(page)
