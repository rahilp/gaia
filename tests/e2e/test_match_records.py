"""Matching records across systems, from the first look to the table and back (D-211).

The company here makes pumps. Nothing in it is a customer, its systems are named in three languages, and one of
the tables keeps its values inside another column.
"""

from __future__ import annotations

import dataclasses
import json
import time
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
from gaia.services.matching import sets, writer
from gaia.services.review import PermissionDenied
from gaia.ui.matches import _goes_back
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
# outside what Gaia reads by itself, for one test
TRAILERS, TRIPS = "gaia_demo.x_fleet.trailers", "gaia_demo.x_operations.trips"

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
    put(
        TRAILERS,
        "SELECT concat('TRL', id) AS trailer_id, 'Dry Van' AS kind, concat('Town ', id) AS home FROM range(1, 60)",
    )
    put(
        TRIPS,
        "SELECT id AS trip_id, concat('TRL', 1 + id % 59) AS trailer_id, concat('Port ', id) AS left_from FROM range(300)",
    )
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

    # A new mapping project starts from what was found, and nothing is built by itself (D-268)
    (x,) = m.suggest_targets()
    assert (x["name"], x["target"], x["one"]) == ("Parts", "part", "One part")
    assert set(x["sources"]) == {WERK, ERP} and m.mapping_projects() == []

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

    # Taken back: one more unclear pair again, and step 3 says what happens to the two records
    unclear = m.matches()["sets"][0]["unclear"]
    m.decide_match(p["pair_id"], "open")
    s = m.matches()["sets"][0]
    assert s["unclear"] == unclear + 1
    said = _goes_back(m, sid, s["in_use"]["written_at"])
    assert "1 answer you took back no longer counts" in said and "separate IDs again" in said
    m.decide_match(p["pair_id"], "same")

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


def test_a_key_stays_when_gaia_writes_the_matches_again(g):
    """Replacing the table takes its key off. Gaia declares it again and asks nobody."""
    from gaia.services import table_keys as tk
    from gaia.services.drift import detect_drift

    m, sid, target = _published(g)
    job_profile(g, assets=[target])
    tk.propose_keys(g, asset_ids=[target], force=True)
    (key,) = [
        k
        for k in g.store.select(tk.TABLE, {"asset_id": target, "is_current": True})
        if k["kind"] == tk.PRIMARY
    ]
    m.approve("table_key", key["key_id"])
    job_publish(g)

    def there() -> bool:
        now = items.get_current(g.store, "table_key", key["key_id"])
        return now["status"] == "published" and tk.live_columns(g, now) == ["record_id"]

    assert there()
    writer.write(g, items.get_current(g.store, "match_set", sid))
    assert there()

    # a run that stopped before it put the key back: the check for outside changes does it
    old, writer_put_back = key["constraint_name"], "gaia.services.publish.put_back_texts"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(writer_put_back, lambda *_: 0)
        writer.write(g, items.get_current(g.store, "match_set", sid))
        g.publisher.platform.drop_constraint(target, old)
    detect_drift(g)
    assert there()

    # taken off by somebody afterwards: that is asked about
    g.publisher.platform.drop_constraint(target, old)
    detect_drift(g)
    assert items.get_current(g.store, "table_key", key["key_id"])["status"] == "proposed"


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
    never = next(p for p in m.match_pairs(sid, "joined") if p["pair_id"] != x["pair_id"])
    m.decide_match(never["pair_id"], "different")  # given and taken back since: the table never had it
    m.decide_match(never["pair_id"], "open")
    assert _goes_back(m, sid, m.matches()["sets"][0]["in_use"]["written_at"]) == ""
    m.decide_match(x["pair_id"], "open")  # taking it back isn't in the table either
    s = m.matches()["sets"][0]
    assert s["undelivered"] == 2
    written = s["in_use"]["written_at"]
    assert "1 pair you had separated will share one ID again" in _goes_back(m, sid, written)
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
    # Then the pair. Gaia says its guess, neither button stands out, and saying whether a hidden column is personal is optional.
    assert _main(page) == [] and "Look both records up in your systems" in _says(page)
    assert {"Same", "Different", "Say if Description in Werk is personal"} <= {b.label for b in page.button}
    assert "<b>Description</b> is the same, but <b>Contact email</b> is different" in _says(page)
    assert "Gaia’s best guess: <b>" in _says(page)
    assert ">Hidden<" in _says(page) and "Aaaa" not in _says(page)

    m = AppModel(g, ADMIN)
    sid = page.session_state["match_set"]
    (p,) = m.match_pairs(sid, "open")
    for c in m.match_pair_values(sid, p["pair_id"])["unsure"]:
        m.approve("column_meaning", c["meaning_id"], edits={"pii": "none"})
    page.run()
    assert _main(page) == [] and "Schraube M8 verzinkt" in _says(page)

    # With nothing left to answer it moves on to the table, and says so while it isn't there
    seen = len(g.store.select("gaia_access_log"))
    next(b for b in page.button if b.label == "Same").click().run()
    assert len(g.store.select("gaia_access_log")) == seen  # the answered pair isn't read once more
    assert m.match_pairs(sid, "same") and "Gaia is writing the matches" in _says(page)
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


def test_rules_that_were_turned_down_leave_nothing_to_answer(g, page):
    """Seen live: "170 to answer" after the only rules were rejected."""
    sid, m = page.session_state["match_set"], AppModel(g, ADMIN)
    page.session_state[f"wizard_match_{sid}"] = 1
    assert m.matches()["sets"][0]["open"] == 1
    m.reject("match_set", sid, "an incident is no trip")
    (s,) = m.matches()["sets"]
    assert (s["open"], s["unclear"], s["off"]) == (0, 0, True)
    page.run()
    assert "nobody has to answer" in _says(page) and "Are these two records" not in _says(page)
    assert ">Nothing to answer<" in _says(page) and "Same" not in [b.label for b in page.button]


def test_taking_back_an_answer_says_what_the_pair_goes_back_to(g, page, monkeypatch):
    from gaia.ui import matches

    said: list[str] = []
    monkeypatch.setattr(matches.st, "toast", lambda text, **_: said.append(text))
    monkeypatch.setattr(matches, "_refresh", lambda: None)
    sid, m = page.session_state["match_set"], AppModel(g, ADMIN)
    pair = m.match_pairs(sid, "joined")[0]["pair_id"]
    matches._answer(m, pair, "different")
    matches._answer(m, pair, "open", again=True)
    assert said[-1] == "The answer is taken back. The rules match these two again."
    assert pair in {p["pair_id"] for p in m.match_pairs(sid, "joined")}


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
    assert "Gaia recommends: <b>" in _says(page)  # said, and nothing is picked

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
    # without the email, two pairs share a part number and nothing else, so those are asked about too, and first
    *number, p = m.match_pairs(sid, "open")
    assert [x["reason"] for x in number] == ["Part number"] * 2 and p["reason"] == "similar Description"
    # A column the rules don't use is shown to recognize the record by, unless it is or could be personal
    shown = m.match_pair_values(sid, p["pair_id"])
    assert "wuerth" not in str(shown) and all(c != "kontakt_email" for x in shown["more"] for c, _ in x)
    # and the access log says the same of each column as the page: a value the page covers was not shown (Dec 25)
    logged = [
        c
        for r in g.store.select("gaia_access_log")
        for c in items.loads(r.get("columns_json"), []) or []
        if c.get("masked")
    ]
    assert {c["column"] for c in logged} >= set().union(*shown.get("covered", {}).values())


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


def test_of_two_lists_with_the_same_ids_the_one_that_says_more_stays(g, monkeypatch):
    """A company's list of addresses and its list of members have the same members: the match needs the second."""
    from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
    from gaia.services.matching import draft

    plan = MatchPlan(
        sources=[MatchSource(asset=a, system=s, key=[k]) for a, s, k in ((SITES, "ERP", "site"), (LAGER, "Lager", "ort"))],
        fields=[MatchField(name=n, kind=k, columns=c) for n, k, c in PLANS["Places"]["fields"]],
        rules=[MatchRule(parts=[RulePart(field="Place")], outcome="same")],
    )  # fmt: skip
    first, _ = draft.drop_lined_up(g, plan)
    assert [s.asset for s in first.sources] == [SITES]  # nothing between them: the first one named

    real = draft.SchemaCache.columns
    more = {f"c{i}": "string" for i in range(5)}
    monkeypatch.setattr(
        draft.SchemaCache, "columns", lambda self, aid: {**(real(self, aid) or {}), **(more if aid == LAGER else {})}
    )  # fmt: skip
    richer, notes = draft.drop_lined_up(g, plan)
    assert [s.asset for s in richer.sources] == [LAGER] and "w_erp.sites already uses" in notes[0]


def test_a_table_that_only_points_at_a_list_uses_its_ids(g):
    """Trips has each trailer's ID and nothing else about it: no person can say more than that (D-253)."""
    from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
    from gaia.services import table_keys as tk
    from gaia.services.matching import draft

    both = (TRAILERS, TRIPS)
    plan = MatchPlan(
        sources=[MatchSource(asset=a, system=a.split(".")[1], key=["trailer_id"]) for a in both],
        fields=[MatchField(name="Trailer", kind="id", columns={a: ["trailer_id"] for a in both})],
        rules=[MatchRule(parts=[RulePart(field="Trailer")], outcome="same")],
    )
    kept, _ = draft.drop_lined_up(g, plan)
    assert len(kept.sources) == 2  # two lists that both count from 1 may mean different trailers
    kept, notes = draft.drop_lined_up(g, plan, frozenset({TRIPS}))
    assert [s.asset for s in kept.sources] == [TRAILERS] and "x_operations.trips already uses" in notes[0]
    assert draft._declared(g, plan) == set()
    link = {
        "is_current": True, "kind": "foreign", "status": "approved", "asset_id": TRIPS, "ref_asset": TRAILERS,
        "columns_json": '["trailer_id"]', "ref_columns_json": '["trailer_id"]',
    }  # fmt: skip
    g.store.insert(tk.TABLE, [link])
    assert len(draft.drop_lined_up(g, plan)[0].sources) == 1  # a person said they are linked


def test_what_differs_each_time_says_nothing_about_the_thing(g, monkeypatch):
    """Trips start in another city each time. That a trailer is kept in one city and left from another doesn't
    make it another trailer, and an old draft that asks about it goes away by itself (D-271)."""
    from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
    from gaia.services.matching import draft, run, sets

    monkeypatch.setattr(draft, "discover", lambda *a, **k: None)
    both = (TRAILERS, TRIPS)
    plan = MatchPlan(
        sources=[MatchSource(asset=a, system=a.split(".")[1], key=["trailer_id"]) for a in both],
        fields=[
            MatchField(name="Trailer", kind="id", columns={a: ["trailer_id"] for a in both}),
            MatchField(name="City", kind="text", columns={TRAILERS: ["home"], TRIPS: ["left_from"]}),
        ],
        rules=[MatchRule(parts=[RulePart(field="Trailer")], outcome="ask")],
    )
    assert len(draft.drop_lined_up(g, plan)[0].sources) == 2
    assert len(draft.drop_lined_up(g, plan, frozenset({TRIPS}))[0].sources) == 1

    def drafted(name: str, by: str) -> str:
        sid = f"set-{name}"
        thing = {
            "thing_id": f"thing-{name}", "name": name, "description": "", "outcome": draft.DRAFTED, "reason": "",
            "tables_json": json.dumps([{"table": a, "system": "", "by": ["trailer_id"], "list": a == TRAILERS} for a in both]),
            "set_id": sid, "inputs_hash": "x", "added_by": None, "tries": 0, "updated_at": items.now(),
        }  # fmt: skip
        g.store.insert(sets.THINGS, [thing])
        row = {
            "set_id": sid, "thing_id": thing["thing_id"], "asset_id": TRAILERS, "name": name, "description": "",
            "plan_json": plan.model_dump_json(), "target_object": f"gaia_demo.curated.{name}", "status": "proposed",
            "confidence": 0.5, "proposed_by": by, "proposed_at": items.now(),
        }  # fmt: skip
        items.add_version(g.store, sets.ITEM, None, row, actor=by, actor_type="ai", action="propose:ai")
        return sid

    old, mine = drafted("trailers", "ai:fake:match_plan"), drafted("wagons", "user:Priya")
    stats = run.run(g)
    assert not stats.errors
    assert items.get_current(g.store, sets.ITEM, old)["status"] == "retired" and not sets.pairs(g, old)
    assert items.get_current(g.store, sets.ITEM, mine)["status"] == "proposed"  # a person wrote these rules
    seen = AppModel(g, ADMIN).matches()
    assert [s["row"]["name"] for s in seen["sets"]] == ["wagons"]
    assert [(t["name"], t["reason"]) for t in seen["things"]] == [("trailers", draft.LINED_UP_SAYS)]
    again = AppModel(g, ADMIN).start_match_by_hand("thing-trailers")  # a person may still know better
    assert again != old and again in {str(s["row"]["set_id"]) for s in AppModel(g, ADMIN).matches()["sets"]}


def test_a_draft_that_compares_sales_goes_away(g, monkeypatch):
    """Two systems' sales of the same products aren't two lists of products: their products have the same IDs."""
    from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
    from gaia.services.matching import draft, fromdata, run, sets

    monkeypatch.setattr(draft, "discover", lambda *a, **k: None)
    monkeypatch.setattr(fromdata.Tables, "ratio", lambda self, aid, c: 0.1 if c == "trailer_id" else 1.0)
    both = {TRIPS: "trip_id", TRAILERS: "home"}
    plan = MatchPlan(
        sources=[
            MatchSource(asset=a, system=a.split(".")[1], key=[k, "trailer_id"]) for a, k in both.items()
        ],
        fields=[MatchField(name="Trailer", kind="id", columns={a: ["trailer_id"] for a in both})],
        rules=[MatchRule(parts=[RulePart(field="Trailer")], outcome="ask")],
    )
    monkeypatch.setattr(draft, "running", lambda r, share=1: False)  # numbers that aren't counted from 1
    by: dict = {"system": "", "by": ["trailer_id"], "list": False}
    thing = {
        "thing_id": "t-sales", "name": "goods", "description": "", "outcome": draft.DRAFTED, "reason": "",
        "tables_json": json.dumps([{"table": a, **by} for a in both]), "set_id": "s-sales", "inputs_hash": "x",
        "added_by": None, "tries": 0, "updated_at": items.now(),
    }  # fmt: skip
    g.store.insert(sets.THINGS, [thing])
    row = {
        "set_id": "s-sales", "thing_id": "t-sales", "asset_id": TRIPS, "name": "goods", "description": "",
        "plan_json": plan.model_dump_json(), "target_object": "gaia_demo.curated.goods", "status": "needs_owner",
        "confidence": 0.5, "proposed_by": "ai:fake:match_plan", "proposed_at": items.now(),
    }  # fmt: skip
    items.add_version(
        g.store, sets.ITEM, None, row, actor="ai:fake:match_plan", actor_type="ai", action="propose:ai"
    )
    assert not run.run(g).errors
    assert items.get_current(g.store, sets.ITEM, "s-sales")["status"] == "retired"


def test_one_table_is_built_from_the_lists_not_from_what_refers_to_them(g):
    from gaia.services.matching.draft import to_combine
    from gaia.services.matching.sets import plan_of

    job_match(g)
    row = AppModel(g, ADMIN).matches()["sets"][0]["row"]
    plan = plan_of(row)
    assert to_combine(g, row, plan) == [WERK, ERP]
    told = [
        {"table": t, "system": "x", "by": [], "list": lists}
        for t, lists in ((WERK, True), (ERP, True), (SITES, True), (READINGS, False))
    ]
    g.store.update("gaia_match_things", {"tables_json": json.dumps(told)}, {"thing_id": row["thing_id"]})
    more = plan.model_copy(
        update={"sources": [*plan.sources, plan.sources[0].model_copy(update={"asset": READINGS})]}
    )
    assert to_combine(g, row, more) == [WERK, ERP]  # nobody matched the sites, and they share no ID


def test_a_list_left_out_for_its_ids_is_combined_too(g):
    """Two lists with the same IDs need no matching, but the one table has both."""
    from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
    from gaia.services.matching.draft import to_combine

    plan = MatchPlan(
        sources=[MatchSource(asset=SITES, key=["site"]), MatchSource(asset=WERK, key=["teilenr"])],
        fields=[MatchField(name="Name", kind="name", columns={SITES: ["label"], WERK: ["bezeichnung"]})],
        rules=[MatchRule(parts=[RulePart(field="Name")], outcome="same")],
    )
    told = [
        {"table": t, "system": "x", "by": [by], "list": True}
        for t, by in ((SITES, "site"), (WERK, "teilenr"), (LAGER, "ort"), (ERP, "Item No."))
    ]
    thing = {
        "thing_id": "t-places", "name": "places", "description": "", "outcome": "drafted", "reason": "",
        "tables_json": json.dumps(told), "set_id": "s-places", "inputs_hash": "x", "added_by": None, "tries": 0,
        "updated_at": items.now(),
    }  # fmt: skip
    g.store.insert(sets.THINGS, [thing])
    row = {
        "set_id": "s-places", "thing_id": "t-places", "asset_id": SITES, "name": "places", "description": "",
        "plan_json": plan.model_dump_json(), "target_object": "gaia_demo.curated.places", "status": "proposed",
        "evidence_json": json.dumps(["w_lager.orte already uses the ids of w_erp.sites (100% of them), so it needs no matching"]),
        "confidence": 0.5, "proposed_by": "ai:fake:match_plan", "proposed_at": items.now(),
    }  # fmt: skip
    row = items.add_version(g.store, sets.ITEM, None, row, actor="ai:x", actor_type="ai", action="propose:ai")
    assert to_combine(g, row, plan) == [SITES, WERK, LAGER]


def test_a_draft_with_tables_that_no_longer_list_them_goes_away(g, monkeypatch):
    """Trucks, and the trips they made: the last look said trips lists no trucks, so the old draft kept waiting."""
    from gaia.domain.matching import MatchField, MatchPlan, MatchRule, MatchSource, RulePart
    from gaia.services.matching import draft, fromdata

    monkeypatch.setattr(fromdata.Tables, "ratio", lambda self, aid, c: 0.2 if aid == TRIPS else 1.0)
    both = (TRAILERS, TRIPS)
    plan = MatchPlan(
        sources=[MatchSource(asset=a, key=["trailer_id"]) for a in both],
        fields=[MatchField(name="Trailer", kind="id", columns={a: ["trailer_id"] for a in both})],
        rules=[MatchRule(parts=[RulePart(field="Trailer")], outcome="ask")],
    )
    thing = {
        "thing_id": "t-tr", "name": "trailers", "description": "", "outcome": draft.DRAFTED, "reason": "",
        "tables_json": json.dumps([{"table": TRAILERS, "system": "", "by": ["trailer_id"], "list": True}]),
        "set_id": "s-tr", "inputs_hash": "x", "added_by": None, "tries": 0, "updated_at": items.now(),
    }  # fmt: skip
    g.store.insert(sets.THINGS, [thing])
    row = {
        "set_id": "s-tr", "thing_id": "t-tr", "asset_id": TRAILERS, "name": "trailers", "description": "",
        "plan_json": plan.model_dump_json(), "target_object": "gaia_demo.curated.trailers", "status": "needs_owner",
        "confidence": 0.5, "proposed_by": "ai:fake:match_plan", "proposed_at": items.now(),
    }  # fmt: skip
    row = items.add_version(g.store, sets.ITEM, None, row, actor="ai:x", actor_type="ai", action="propose:ai")
    assert draft.give_way(g, row, thing)
    assert items.get_current(g.store, sets.ITEM, "s-tr")["status"] == "retired"


def test_a_table_gaia_built_is_not_offered_to_be_matched(g, monkeypatch):
    """A table built from these customers would match them with their own result."""
    from types import SimpleNamespace

    from gaia.services import made_tables
    from gaia.services.matching import draft

    job_match(g)
    (thing,) = [t for t in g.store.select(sets.THINGS) if t["set_id"]]
    old = f"{SITES}{draft.MAY_LIST} To include it, change the rules and add the table."
    g.store.update(sets.THINGS, {"reason": old}, {"thing_id": thing["thing_id"]})
    asked: list[list[str]] = []
    real = draft.find_things
    monkeypatch.setattr(
        draft, "find_things", lambda g, gw, aids, s: (asked.append(aids), real(g, gw, aids, s))[1]
    )
    monkeypatch.setattr(made_tables, "made_tables", lambda g: SimpleNamespace(built={SITES.lower(): SITES}))
    job_match(g, force=True)
    assert asked and SITES not in asked[0] and WERK in asked[0]
    now = next(t for t in g.store.select(sets.THINGS) if t["thing_id"] == thing["thing_id"])
    assert now["reason"] == ""  # what the news named isn't one of them any more


def test_one_table_is_built_on_the_match_id(g):
    """D-232: each list is joined to its own rows of the match table on the key written there, and the records
    with one match ID become one row."""
    from gaia.services.mapping.codegen import _failing, build_plan, validate
    from gaia.services.mapping.joins import revise_join
    from gaia.services.mapping.project import create_project, load_project
    from gaia.services.mapping.propose import propose
    from gaia.services.review import ReviewService

    _, _, target = _published(g)
    lists = [WERK, ERP]
    # Mapping offers the matches to whoever picks the lists by hand (D-240)
    m = AppModel(g, ADMIN)
    assert m.matches_of(lists) == ("Parts", target)
    assert m.matches_of([WERK, SITES]) is None and m.matches_of([*lists, target]) is None
    model = """target: part
description: One row per part.
columns:
  - {name: part_key, type: string, required: true, business_key: true, description: "Which part it is"}
  - {name: part_name, type: string, description: "Name of the part"}
  - {name: records_matched, type: bigint, description: "How many records are this part"}
  - {name: contact_email, type: string, description: "Kontakt email"}
"""
    create_project(g, "One part", model, [*lists, target], "eng")
    stats = propose(g, ["One part"])
    assert not stats.errors
    project = load_project(g, "One part")
    keys = {
        r["branch_id"]: r
        for r in g.store.select("gaia_mappings", {"target_column": "part_key", "is_current": True})
    }
    assert len(keys) == 2
    assert all(r["transform_expr"].endswith(".match_id") for r in keys.values())
    joins = g.store.select("gaia_map_joins", {"project_id": project.project_id, "is_current": True})
    assert {j["left_asset"] for j in joins} == set(lists) and not any(j["fan_out"] for j in joins)
    assert all(j["expected_match_rate"] == 1 for j in joins)
    again = revise_join(g, project, joins[0]["join_id"], "eng", join_type="inner")
    assert again["condition_sql"] == joins[0]["condition_sql"] and again["expected_match_rate"] == 1
    rs = ReviewService(g.store)
    for table, kind, idc in (
        ("gaia_map_joins", "map_join", "join_id"),
        ("gaia_mappings", "mapping", "mapping_id"),
        ("gaia_map_branches", "map_branch", "branch_id"),
        ("gaia_map_precedence", "map_precedence", "precedence_id"),
    ):
        for r in g.store.select(table, {"is_current": True}):
            if r["status"] in ("proposed", "needs_owner") and r.get("transform_type") != "unmapped":
                rs.approve(kind, r[idc], ADMIN)
    plan = build_plan(g, project)
    assert not isinstance(plan, list), plan
    rows = g.engine.sql(plan.select_sql)
    ids = _table(g, target)
    assert sorted(r["part_key"] for r in rows) == sorted(set(ids.values()))
    assert max(r["records_matched"] for r in rows) == 2
    assert not _failing(validate(g, plan))
    # a person or the model may name only the match table as the key's source: the rows still come from the list
    only = json.dumps([f"{target}.match_id"])
    g.store.update(
        "gaia_mappings", {"source_refs_json": only}, {"target_column": "part_key", "is_current": True}
    )
    assert not isinstance(build_plan(g, project), list)


def _in_table(g, target: str) -> set[frozenset[str]]:
    """The records that share a match ID in the table, by their record ID."""
    by: dict[str, set[str]] = {}
    for r in g.engine.sql(f"SELECT * FROM {g.engine.table_name(AssetRef.parse(target))}"):
        by.setdefault(r["match_id"], set()).add(r["record_id"])
    return {frozenset(x) for x in by.values() if len(x) > 1}


def test_every_group_is_shown_before_anything_is_written(g, page):
    """Only totals and 20 example pairs could be seen before records became one."""
    m = AppModel(g, ADMIN)
    (s,) = m.matches()["sets"]
    sid, target = s["row"]["set_id"], s["row"]["target_object"]
    got = m.match_groups(sid, 20)
    assert not g.engine.table_exists(AssetRef.parse(target))
    assert got["total"] == 2 and all(len(x["records"]) == 2 for x in got["groups"])
    one = next(x for x in got["groups"] if {r["key"] for r in x["records"]} == {"T1", "100"})
    assert {f["name"]: f["verdict"] for f in one["fields"]} == {
        "Part number": "same", "Description": "different", "Contact email": "same",
    }  # fmt: skip
    assert one["rules"] == ["Part number"] and not one["by_person"]
    assert "einkauf" not in json.dumps(got) and "SKF" not in json.dumps(got).upper()
    # a page at a time gives the same groups, each once
    pages = [m.match_groups(sid, 1, n)["groups"] for n in range(3)]
    assert [len(x) for x in pages] == [1, 1, 0]
    shown = {frozenset(r["rid"] for r in x["records"]) for p in pages for x in p}
    assert shown == {frozenset(r["rid"] for r in x["records"]) for x in got["groups"]}

    _press(page, "Show every group")
    for _ in range(120):  # Gaia puts them together in the background, and the page looks again by itself
        if "putting the groups together" not in _says(page):
            break
        time.sleep(1)
        page.run()
    assert not page.exception, page.exception
    assert "Group 1 to 2 of 2" in _says(page) and "2 records become one" in _says(page)

    # and they are what the table then has, also after people answered
    m.approve("match_set", sid)
    job_match(g, target=sid)
    assert _in_table(g, target) == shown
    (p,) = m.match_pairs(sid, "open")
    m.decide_match(p["pair_id"], "same")
    m.decide_match(m.match_pairs(sid, "joined")[0]["pair_id"], "different")
    now = m.match_groups(sid, 20)
    assert now["total"] == 2 and [x["by_person"] for x in now["groups"]].count(True) == 1
    job_match(g, target=sid)
    assert _in_table(g, target) == {frozenset(r["rid"] for r in x["records"]) for x in now["groups"]}


def test_ids_that_are_private_stay_hidden_in_the_groups(g, monkeypatch):
    job_match(g)
    m = AppModel(g, ADMIN)
    sid = m.matches()["sets"][0]["row"]["set_id"]
    monkeypatch.setattr(AppModel, "can_view_values", lambda self, asset=None: False)
    got = m.match_groups(sid, 20)
    assert got["total"] == 2 and not any(r["key"] for x in got["groups"] for r in x["records"])


def test_what_a_rule_matches_adds_up_with_the_total(g):
    """The rule said 600 records match this way, and the total under it said 580: the pairs people keep apart."""
    m, sid, _target = _published(g)
    checks = m.matches()["sets"][0]["checks"]
    assert checks["rules"][0]["records"] == checks["groups"]["records_across"] == 4
    m.decide_match(m.match_pairs(sid, "joined")[0]["pair_id"], "different")
    job_match(g, target=sid)
    checks = m.matches()["sets"][0]["checks"]
    assert checks["rules"][0]["records"] == checks["groups"]["records_across"] == 2


def test_the_table_page_says_what_gaia_built_it_from(g, monkeypatch):
    """Databricks' log says nothing yet about a table Gaia just wrote, and the page said None found."""
    from gaia.domain import Lineage

    m, _sid, target = _published(g)
    made = m.asset_lineage(target)
    assert made["upstream"] == [ERP, WERK] and made["downstream"] == [] == made["kpis"]
    assert m.asset_lineage(WERK)["downstream"] == [target]
    # what Databricks says too is listed once, and a log Gaia can't read hides nothing it knows itself
    m.g.extras.pop("asset_lineage", None)
    monkeypatch.setattr(
        g.collector, "tables_beside", lambda a: Lineage(upstream_tables=[WERK.upper()]), raising=False
    )
    assert m.asset_lineage(target)["upstream"] == [WERK.upper(), ERP]
    m.g.extras.pop("asset_lineage", None)
    monkeypatch.setattr(g.collector, "tables_beside", lambda a: Lineage(unread=True), raising=False)
    got = m.asset_lineage(target)
    assert got["unread"] and got["upstream"] == [ERP, WERK]
