"""Matching with a model that gets things wrong (D-211).

Customers run Gaia on whichever model their workspace has. Each case here is an answer such a model gives, and the
draft a person sees has to be right, or say what isn't, all the same.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.jobs.core import job_discover, job_infer, job_profile, job_setup
from gaia.jobs.mapping import job_match
from gaia.llm.backends.base import ChatResult
from gaia.llm.backends.fake import FakeBackend, extract_context
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS
from gaia.services.matching import sets
from gaia.ui.model import AppModel

pytestmark = pytest.mark.spark
ADMIN = Actor(name="admin@insightglobal.example", groups=["gaia-admin@insightglobal.example"])
# Two registers of the same turbines, a third with 73 columns, and two lists that only share running numbers.
REG, NETZ, WIDE, CREWS, TOOLS = (
    f"gaia_demo.{t}" for t in ("t_reg.turbines", "t_netz.anlagen", "t_wide.export", "t_reg.crews", "t_netz.tools")
)  # fmt: skip
PLACE = "element_at(array('Nord', 'Ost', 'West'), cast(id % 3 + 1 as int))"
SQL = {
    REG: f"SELECT id AS turbine_id, concat('Turbine ', id * 7) AS label, concat('EEG', 5000000 + id * 37) AS grid_code, {PLACE} AS region FROM range(1, 121)",
    NETZ: f"SELECT concat('A', lpad(id, 5, '0')) AS anlage_id, concat('TURBINE ', (id + 3) * 7) AS bezeichnung, concat('eeg-', 5000000 + (id + 3) * 37) AS schluessel, {PLACE} AS gebiet FROM range(1, 121)",
    WIDE: "SELECT "
    + ", ".join(f"cast(id % {i + 2} AS double) AS m{i:02d}" for i in range(70))
    + ", concat('W', id) AS unit_id, concat('EEG', 5000000 + id * 37) AS code, concat('Turbine ', id * 7) AS caption FROM range(1, 121)",
    CREWS: "SELECT id AS crew_id, concat('Crew ', id * 11) AS crew FROM range(1, 121)",
    TOOLS: "SELECT id AS tool_id, concat('Wrench ', id * 13) AS tool FROM range(1, 121)",
    # Different people with a postcode each, orders and the invoices that name them, two scripts, a key of two columns
    "gaia_demo.v_a.clients": "SELECT concat('K', 11000 + id * 19) AS client_id, concat('Client ', id * 3) AS fullname, cast(10000 + id * 37 AS string) AS postcode FROM range(1, 61)",
    "gaia_demo.v_b.members": "SELECT concat('M', 51000 + id * 23) AS member_id, concat('Member ', id * 5 + 1) AS member_name, cast(10000 + id * 37 AS string) AS plz FROM range(1, 61)",
    "gaia_demo.v_a.orders": "SELECT concat('SO', 5000000 + id * 7) AS order_ref, id * 3.5D AS amount FROM range(1, 121)",
    "gaia_demo.v_b.invoices": "SELECT concat('INV', 9000000 + id * 11) AS invoice_no, concat('SO', 5000000 + id * 7) AS order_ref, id * 3.5D AS total FROM range(1, 101)",
    "gaia_demo.v_a.torihiki": "SELECT concat('T', 60000 + id * 29) AS `コード`, concat('株式会社', id * 3) AS `名称`, cast(4000000000000 + id * 7919 AS string) AS `法人番号` FROM range(1, 81)",
    "gaia_demo.v_b.accounts": "SELECT concat('AC', 15000 + id * 31) AS acct, concat('Company ', id * 3, ' K.K.') AS acct_name, cast(4000000000000 + id * 7919 AS string) AS corp_no FROM range(1, 81)",
    "gaia_demo.v_a.stock": "SELECT concat('P', id div 50 + 1) AS plant, concat('M', 1000 + (id % 50) * 7) AS material, concat('bin ', id) AS bin FROM range(0, 200)",
    # An old number only half of the rows carry, and numbers that repeat from company to company
    "gaia_demo.w_a.buyers": "SELECT concat('C', 70000 + id * 13) AS cust_no, concat('Buyer ', id * 3) AS buyer FROM range(1, 81)",
    "gaia_demo.w_b.kunden": "SELECT concat('CO', id div 60 + 1) AS company, concat('N', 9000 + (id % 60) * 7) AS cust_no, if(id < 60, concat('C', 70000 + (id + 1) * 13), NULL) AS legacy_no, concat('BUYER ', (id % 60 + 1) * 3) AS kunde FROM range(0, 120)",
    "gaia_demo.v_b.inventory": "SELECT concat('P', id div 50 + 1) AS werk, concat('M', 1000 + (id % 50) * 7) AS matnr, concat('platz ', id * 3) AS platz FROM range(0, 180)",
}  # fmt: skip


def _things(*of: tuple[str, str, list[str], bool]) -> dict[str, Any]:
    return {
        "tables": [
            {"table": t, "system": "", "tracks": [{"thing": n, "columns": c, "one_row_each": one}]}
            for t, n, c, one in of
        ],
        "things": [{"name": n, "description": ""} for n in dict.fromkeys(x[1] for x in of)],
    }


def _plan(sources, fields, rules, **more) -> dict[str, Any]:
    return {
        "sources": [{"table": a, "system": "", "key_columns": k} for a, k in sources],
        "fields": [
            {"name": n, "kind": k, "columns": [{"table": a, "columns": c} for a, c in cols.items()]}
            for n, k, cols in fields
        ],
        "rules": [
            {"parts": [{"field": p.strip("~"), "how": "similar" if p[0] == "~" else "exact"} for p in ps], "outcome": o}
            for ps, o in rules
        ],
        "confidence": 0.99,
        "evidence": [],
        "question_for_owner": None,
        **more,
    }  # fmt: skip


BOTH = _things((REG, "Turbines", ["turbine_id"], True), (NETZ, "Turbines", ["anlage_id"], True))
KEYS = [(REG, ["turbine_id"]), (NETZ, ["anlage_id"])]
CODE = ("Grid code", "id", {REG: ["grid_code"], NETZ: ["schluessel"]})
LABEL = ("Label", "name", {REG: ["label"], NETZ: ["bezeichnung"]})
REGION = ("Region", "text", {REG: ["region"], NETZ: ["gebiet"]})
GOOD = _plan(KEYS, [CODE, LABEL, REGION], [(["Grid code"], "same"), (["~Label"], "ask")])


class Scripted(FakeBackend):
    """Answers with what the test says; a string goes out as it is, valid JSON or not."""

    def chat(self, *, purpose, system, user, json_schema, max_tokens):
        ctx = extract_context(user)
        self.calls.append({"purpose": purpose, "context": ctx, "user": user})
        said = self._answer(purpose, ctx, user)
        text = said if isinstance(said, str) else json.dumps(said)
        return ChatResult(text=text, input_tokens=1, output_tokens=1, model="fake")


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from gaia.adapters.local.engine import get_spark

    out = tmp_path_factory.mktemp("turbines")
    (out / "manifest.json").write_text('{"catalog": "gaia_demo"}')
    for asset, sql in SQL.items():
        path = out / f"{asset.split('.', 1)[1].replace('.', '/')}.parquet"
        get_spark().sql(sql).coalesce(1).write.parquet(str(path))
    return out


@pytest.fixture()
def g(cfg, world):
    return _gaia(cfg, world, "t")


@pytest.fixture()
def other(cfg, world):
    return _gaia(cfg, world, "v")


def _gaia(cfg, world, prefix):
    from gaia.factory import build_local

    cfg = cfg.model_copy(
        update={
            "scope": cfg.scope.model_copy(update={"include": [f"gaia_demo.{prefix}_*.*"]}),
            "ownership": cfg.ownership.model_copy(update={"domains": []}),
        }
    )
    g = dataclasses.replace(build_local(cfg, world), llm_backend=Scripted(responders={**DEFAULT_RESPONDERS}))
    job_setup(g, "core")
    job_discover(g)
    job_profile(g)
    job_infer(g)
    job_setup(g, "mapping")
    return g


def _look(g, things, plan, **kw) -> dict[str, Any]:
    """A first look with these answers, from a clean start."""
    for t, key in ((sets.THINGS, "thing_id"), (sets.TABLE, "set_id"), (sets.PAIRS, "set_id")):
        for r in g.store.select(t):
            g.store.delete(t, {key: r[key]})
    return _again(g, things, plan, **kw)


def _again(g, things, plan, **kw) -> dict[str, Any]:
    g.llm_backend.responders |= {"match_things": lambda c: things, "match_plan": lambda c: plan}
    job_match(g, **kw)
    return AppModel(g, ADMIN).matches()


def _joined(s: dict[str, Any]) -> int:
    return int(s["checks"]["groups"]["across"])


def _rules(s: dict[str, Any]) -> list[tuple[str, str]]:
    return [(r.label(), r.outcome) for r in s["plan"].rules]


def test_the_draft_is_right_whatever_the_model_says(g):
    """117 of the 120 turbines are in both registers, and the grid code says which. The wide export has them too,
    and Gaia finds that by itself."""
    cases = {
        "good": (BOTH, GOOD),
        "not JSON": (BOTH, "I think the turbines match."),
        "cut off": (BOTH, json.dumps(GOOD)[:200]),
        "no rules": (BOTH, {**GOOD, "rules": []}),
        "only the weak rule": (BOTH, _plan(KEYS, [LABEL], [(["~Label"], "ask")])),
        "code called a text": (BOTH, _plan(KEYS, [(*CODE[:1], "text", CODE[2]), LABEL], [(["Grid code"], "same")])),
        "code called a date": (BOTH, _plan(KEYS, [(*CODE[:1], "date", CODE[2]), LABEL], [(["Grid code"], "same")])),
        "rule on the region": (BOTH, _plan(KEYS, [CODE, LABEL, REGION], [(["Region"], "same")])),
        "key that repeats": (BOTH, _plan([(REG, ["region"]), (NETZ, ["gebiet"])], [CODE, LABEL], [(["Grid code"], "same")])),
        "code paired with a name": (BOTH, _plan(KEYS, [("Name", "name", {REG: ["label"], NETZ: ["schluessel"]})], [(["Name"], "same")])),
        "columns that don't exist": (BOTH, _plan(KEYS, [("Code", "id", {REG: ["eeg"], NETZ: ["nr"]})], [(["Code"], "same")])),
        "two names": (_things((REG, "Turbines", ["turbine_id"], True), (NETZ, "Anlagen", ["anlage_id"], True)), GOOD),
        "a table left out": (_things((REG, "Turbines", ["turbine_id"], True)), GOOD),
        "loose types": (BOTH, {**GOOD, "confidence": "high", "sources": [{"table": a, "key_columns": k[0]} for a, k in KEYS]}),
    }  # fmt: skip
    wrong = {}
    for name, (things, plan) in cases.items():
        got = _look(g, things, plan)
        s = next((s for s in got["sets"] if len(s["plan"].sources) > 1), None)
        if s is None:
            wrong[name] = [t["reason"] for t in got["things"]]
            continue
        by = {r.parts[0].field for r in s["plan"].rules if r.outcome == "same" and len(r.parts) == 1}
        codes = {f.name for f in s["plan"].fields if f.columns.get(NETZ) == ["schluessel"]}
        key = next((x.key for x in s["plan"].sources if x.asset == NETZ), [])
        if _joined(s) < 117 or not by & codes or by - codes or key != ["anlage_id"]:
            wrong[name] = [_joined(s), _rules(s), key]
    assert not wrong, json.dumps(wrong, indent=1)


def test_what_nothing_confirms_is_asked_and_what_the_data_contradicts_goes(g):
    # Running numbers of crews and tools, with names that differ: nothing to match, however sure the model is
    both = _things((CREWS, "Resources", ["crew_id"], True), (TOOLS, "Resources", ["tool_id"], True))
    keys = [(CREWS, ["crew_id"]), (TOOLS, ["tool_id"])]
    number = ("Number", "id", {CREWS: ["crew_id"], TOOLS: ["tool_id"]})
    name = ("Name", "name", {CREWS: ["crew"], TOOLS: ["tool"]})
    got = _look(g, both, _plan(keys, [number, name], [(["Number"], "same")]))
    assert not [s for s in got["sets"] if CREWS in {x.asset for x in s["plan"].sources}]
    assert "differ in everything else" in next(t["reason"] for t in got["things"] if t["name"] == "Resources")
    # Without the names there is nothing to tell by, so a person is asked and nothing is joined
    got = _look(g, both, _plan(keys, [number], [(["Number"], "same")]))
    (s,) = [s for s in got["sets"] if CREWS in {x.asset for x in s["plan"].sources}]
    assert _rules(s) == [("Number", "ask")] and _joined(s) == 0
    assert s["row"]["status"] == "needs_owner" and "Number" in s["row"]["question_for_owner"]
    assert s["row"]["confidence"] < 0.6


def test_a_wide_table_keeps_the_columns_that_matter(g):
    things = _things((REG, "Turbines", ["turbine_id"], True), (WIDE, "Turbines", ["unit_id"], True))
    _look(g, things, "no")
    asked = {c["purpose"]: c["context"] for c in g.llm_backend.calls}
    for purpose in ("match_things", "match_plan"):
        t = next(t for t in asked[purpose]["tables"] if t["table"] == WIDE)
        assert {"unit_id", "code"} <= {
            (c if isinstance(c, str) else c["column"]).split(" ")[0] for c in t["columns"]
        }, purpose
        assert t["columns_not_shown"] > 0


def test_another_look_keeps_one_set_and_peoples_answers(g):
    s = _look(g, BOTH, GOOD)["sets"][0]
    m, sid = AppModel(g, ADMIN), s["row"]["set_id"]
    for name in ("Anlagen", "Windräder"):
        renamed = _things((REG, name, ["turbine_id"], True), (NETZ, name, ["anlage_id"], True))
        got = _again(g, renamed, GOOD, force=True)
        assert [x["row"]["set_id"] for x in got["sets"] if len(x["plan"].sources) > 1] == [sid]
    pair = m.match_pairs(sid, "joined")[0]
    m.decide_match(pair["pair_id"], "different")
    _again(g, BOTH, GOOD, target=str(s["row"]["thing_id"]))
    (s,) = [x for x in m.matches()["sets"] if len(x["plan"].sources) > 1]
    assert s["row"]["set_id"] == sid
    assert [p["pair_id"] for p in m.match_pairs(sid, "different")] == [pair["pair_id"]]


def test_a_person_can_write_the_rules_when_gaia_finds_none(g):
    both = _things((CREWS, "Resources", ["crew_id"], True), (TOOLS, "Resources", ["tool_id"], True))
    got = _look(g, both, "no")
    thing = next(t for t in got["things"] if t["name"] == "Resources")
    m = AppModel(g, ADMIN)
    sid = m.start_match_by_hand(str(thing["thing_id"]))
    s = next(s for s in m.matches()["sets"] if s["row"]["set_id"] == sid)
    assert {x.asset for x in s["plan"].sources} == {CREWS, TOOLS} and s["plan"].rules == []
    with pytest.raises(ValueError):
        m.approve("match_set", sid)
    plan = json.loads(s["plan"].model_dump_json())
    plan["fields"] = [{"name": "Number", "kind": "id", "columns": {CREWS: ["crew_id"], TOOLS: ["tool_id"]}}]
    plan["rules"] = [{"parts": [{"field": "Number", "how": "exact"}], "outcome": "same"}]
    m.save_match_plan(sid, plan)
    job_match(g, target=sid)
    s = next(s for s in m.matches()["sets"] if s["row"]["set_id"] == sid)
    assert _joined(s) == 120 and s["checks"]["warnings"]  # the person's rule stands, with a warning


def test_a_model_that_never_answers_is_said_on_the_page(g):
    got = _look(g, "sorry", "sorry")
    assert got["sets"] or got["silent"]
    assert {t for t in SQL if ".t_" in t} - {x.asset for s in got["sets"] for x in s["plan"].sources} <= {
        *got["silent"],
        *(t["table"] for x in got["things"] for t in x["tables"]),
    }


def _sets(got: dict[str, Any]) -> list[tuple[set[str], list[tuple[str, str]]]]:
    return [({x.asset.split(".", 1)[1] for x in s["plan"].sources}, _rules(s)) for s in got["sets"]]


def test_the_data_alone_joins_only_what_cant_be_chance(other):
    """The same values don't make two records the same: people share postcodes, and an invoice names its order."""
    got = _look(other, {"tables": [], "things": []}, "no")
    sets_ = _sets(got)
    assert [t for t, _ in sets_] == [{"v_a.torihiki", "v_b.accounts"}], sets_
    assert _joined(got["sets"][0]) == 80


def test_a_good_answer_isnt_made_worse(other):
    a, b = "gaia_demo.v_a.torihiki", "gaia_demo.v_b.accounts"
    corp = ("Corporate number", "id", {a: ["法人番号"], b: ["corp_no"]})
    names = ("Name", "name", {a: ["名称"], b: ["acct_name"]})
    both = _things((a, "Accounts", ["コード"], True), (b, "Accounts", ["acct"], True))
    plan = _plan(
        [(a, ["コード"]), (b, ["acct"])], [corp, names], [(["Corporate number"], "same"), (["~Name"], "ask")]
    )
    (s,) = _look(other, both, plan)["sets"]  # names in two scripts can't speak against the number
    assert ("Corporate number", "same") in _rules(s) and _joined(s) == 80
    assert next(f for f in s["plan"].fields if f.name == "Name").kind == "name"

    a, b = "gaia_demo.v_a.stock", "gaia_demo.v_b.inventory"
    both = _things((a, "Stock", ["plant", "material"], True), (b, "Stock", ["werk", "matnr"], True))
    fields = [
        ("Plant", "id", {a: ["plant"], b: ["werk"]}),
        ("Material", "id", {a: ["material"], b: ["matnr"]}),
    ]
    plan = _plan(
        [(a, ["plant", "material"]), (b, ["werk", "matnr"])], fields, [(["Plant", "Material"], "same")]
    )
    s = next(s for s in _look(other, both, plan)["sets"] if a in {x.asset for x in s["plan"].sources})
    assert _joined(s) == 180

    a, b = "gaia_demo.v_a.clients", "gaia_demo.v_b.members"
    both = _things((a, "People", ["client_id"], True), (b, "People", ["member_id"], True))
    code = ("Postcode", "id", {a: ["postcode"], b: ["plz"]})
    plan = _plan([(a, ["client_id"]), (b, ["member_id"])], [code], [(["Postcode"], "same")])
    s = next(s for s in _look(other, both, plan)["sets"] if a in {x.asset for x in s["plan"].sources})
    assert _joined(s) == 0 and s["row"]["status"] == "needs_owner"


def test_a_key_that_is_blank_in_some_rows_leaves_nobody_out(cfg, world):
    """The model picked a number half of the customers don't have; the matches would have missed them (D-243)."""
    got = _gaia(cfg, world, "w")
    a, b = "gaia_demo.w_a.buyers", "gaia_demo.w_b.kunden"
    both = _things((a, "Customers", ["cust_no"], True), (b, "Customers", ["cust_no", "legacy_no"], True))
    code = ("Customer number", "id", {a: ["cust_no"], b: ["legacy_no"]})
    name = ("Customer name", "name", {a: ["buyer"], b: ["kunde"]})
    plan = _plan(
        [(a, ["cust_no"]), (b, ["cust_no", "legacy_no"])], [code, name], [(["Customer number"], "same")]
    )
    (s,) = _look(got, both, plan)["sets"]
    key = next(x.key for x in s["plan"].sources if x.asset == b)
    seen = next(x for x in s["checks"]["sources"] if x["asset"] == b)
    assert sorted(key) == ["company", "cust_no"], key
    assert (seen["records"], seen["blank"]) == (120, 0)
    assert _joined(s) == 60
