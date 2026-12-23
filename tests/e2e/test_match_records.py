"""Matching records across systems, from the first look to the table and back (D-207).

The company here makes pumps. Nothing in it is a customer, its systems are named in three languages, and one of
the tables keeps its values inside another column.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from gaia.domain import Actor, AssetRef
from gaia.jobs.core import job_discover, job_infer, job_profile, job_publish, job_setup
from gaia.jobs.mapping import job_match
from gaia.llm.backends.fake import FakeBackend
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services import items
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
def g(cfg, world, seen):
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
    g = dataclasses.replace(build_local(cfg, world), llm_backend=backend)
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
    assert "already use the same ids" in why["Places"]
    assert "Nothing these tables share" in why["Pumps"]  # the same numbers, but nothing else agrees
    assert why["Readings"] == f"Only one system has them ({READINGS}), so there is nothing to match."
    assert not any(x in " ".join(seen) for x in ("SKF-6204", "Schraube M8", "einkauf@", "BALL BEARING"))

    # Nothing is written before a person approves
    sid, target = s["row"]["set_id"], s["row"]["target_object"]
    assert s["checks"]["groups"]["across"] == 2 and s["open"] == 1
    assert not g.engine.table_exists(AssetRef.parse(target))
    todo = m.needs_you(m.command())
    assert any((t["ctx"] or {}).get("match_set") == sid for t in todo), todo

    m.approve("match_set", sid)
    job_match(g, target=sid)
    ids = _table(g, target)
    assert len(ids) == 8 and ids["T1"] == ids["100"] and ids["T2"] == ids["101"] and ids["T3"] != ids["102"]
    assert items.get_current(g.store, "match_set", sid)["status"] == "published"

    # The pair the rules leave open, side by side, with the personal data masked
    (p,) = m.match_pairs(sid, "open")
    side = {f["name"]: f for f in m.match_pair_values(sid, p["pair_id"])["fields"]}
    assert (
        side["Description"]["left"] == ["Schraube M8 verzinkt"] and side["Description"]["verdict"] == "same"
    )
    assert side["Contact email"]["verdict"] == "different" and "wuerth" not in str(side["Contact email"])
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
    job_publish(g)
    assert items.get_current(g.store, "match_set", sid)["status"] == "published"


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
