"""D-209: Gaia drafts corrections for bad values, a person approves them, and a corrected copy of the table shows
them. The loaded table never changes, every correction can be taken back, and when the right value isn't evident
Gaia says so. The tables here are made up per test: nothing in this feature may lean on one company's data."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gaia.domain import Actor
from gaia.domain.assets import AssetRef, ColumnEdge, Lineage
from gaia.domain.config import Domain, load_config
from gaia.factory import build_local
from gaia.jobs.core import job_discover, job_setup
from gaia.jobs.quality import job_run
from gaia.services import items
from gaia.services.leftout import LookFirst
from gaia.services.publish import publish_pending
from gaia.services.quality import correct, origin
from gaia.services.quality.correct import NotCorrectable
from gaia.ui.model import AppModel

DEMO_CONFIG = Path(__file__).resolve().parents[2] / "demo" / "gaia.local.yaml"
CAT = "acme"
VIEWER = Actor(name="viewer@acme.example")


# A clock time, a uuid or a hash can hold any four digits by chance ("49:59.678914" holds "6789")
BY_CHANCE = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|\b[0-9a-f]{64}\b"
)


class World:
    """A company with whatever tables a test gives it."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        (tmp / "data").mkdir()
        (tmp / "data" / "manifest.json").write_text(json.dumps({"catalog": CAT}))
        self.g: Any = None

    def table(self, name: str, select: str) -> str:
        """``name`` is schema.table; ``select`` is the Spark SQL that makes its rows."""
        from gaia.adapters.local.engine import get_spark

        sch, tab = name.split(".")
        path = self.tmp / "data" / sch / f"{tab}.parquet"
        get_spark().sql(select).coalesce(1).write.mode("overwrite").parquet(str(path))
        if self.g is not None:
            self.g.engine.refresh()
        return f"{CAT}.{name}"

    def start(self, schema: str = f"{CAT}.fixed") -> AppModel:
        cfg = load_config(DEMO_CONFIG)
        cfg.scope.include = [f"{CAT}.*"]
        cfg.quality.corrected_schema = schema
        self.g = build_local(cfg, self.tmp / "data", self.tmp / "state.db")
        job_setup(self.g, "core")
        job_discover(self.g)
        job_setup(self.g, "quality")
        return AppModel(self.g, Actor(name=self.g.admin_principal()))

    def rows(self, sql: str) -> list[dict[str, Any]]:
        return self.g.engine.sql(sql)


@pytest.fixture()
def world(tmp_path: Path) -> Any:
    from gaia.adapters.local.engine import get_spark

    yield World(tmp_path)
    spark = get_spark()
    for db in spark.catalog.listDatabases():
        if db.name.startswith("t_") or db.name == "fixed":
            spark.sql(f"DROP DATABASE IF EXISTS `{db.name}` CASCADE")


def not_personal(m: AppModel, asset: str) -> None:
    """A person said of every column that it isn't personal. Until then Gaia hides what it can't judge (D-210)."""
    have = {r["column_name"] for r in m.g.store.select("gaia_column_meanings", {"asset_id": asset})}
    for c in m.g.collector.describe(AssetRef.parse(asset)).columns:
        if c.name not in have:
            row = {"asset_id": asset, "column_name": c.name, "business_name": c.name, "description": c.name}
            row |= {"pii": "none", "status": "approved", "version": 1, "is_current": True}
            m.g.store.insert("gaia_column_meanings", [row])


def rule(
    m: AppModel, asset: str, kind: str, column: str, params: dict[str, Any], *, judged: bool = True
) -> str:
    if judged:
        not_personal(m, asset)
    old = {r["rule_id"] for r in m.g.store.select("gaia_dq_rules")}
    out = m.write_rule(asset, kind, column, params, "error", f"{column} {kind}")
    assert out["proposed"] == 1, out
    rid = next(r["rule_id"] for r in m.g.store.select("gaia_dq_rules") if r["rule_id"] not in old)
    m.approve("dq_rule", rid)
    return str(rid)


def drafts(m: AppModel, rid: str) -> list[dict[str, Any]]:
    return m.g.store.select(correct.TABLE, {"rule_id": rid, "is_current": True, "status": "proposed"})


def why(m: AppModel, rid: str) -> str:
    return str(origin.latest(m.g, [rid])[rid]["no_draft_reason"] or "")


def approve(m: AppModel, rid: str) -> dict[str, Any]:
    (d,) = drafts(m, rid)
    m.approve("dq_correction", d["correction_id"])
    out = items.get_current(m.g.store, "dq_correction", d["correction_id"])
    assert out and out["status"] == "published", out
    return out


STATES = """SELECT id, CASE WHEN id < 40 THEN 'CA' WHEN id < 80 THEN 'N-Y' WHEN id = 80 THEN ' ca' WHEN id = 81
  THEN 'Ca' WHEN id = 82 THEN 'NY' WHEN id = 83 THEN 'N/A' WHEN id = 84 THEN 'Calif' ELSE 'CA' END AS `st code`,
  id * 1.5 AS `Amount $` FROM range(100)"""


def test_another_spelling_is_corrected_in_a_copy_and_the_loaded_table_stays(world) -> None:
    t = world.table("t_a.Orders", STATES)
    m = world.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    assert job_run(m.g).corrections == 1
    (d,) = drafts(m, rid)
    assert dict(json.loads(d["params_json"])["map"]) == {" ca": "CA", "Ca": "CA", "NY": "N-Y", "N/A": None}
    assert (d["before_failed"], d["after_failed"]) == (5, 1)
    assert "Gaia can't tell what 'Calif' should be" in why(m, rid)
    before = world.rows("SELECT * FROM t_a.Orders ORDER BY id")
    approve(m, rid)
    assert world.rows("SELECT * FROM t_a.Orders ORDER BY id") == before
    got = {r["id"]: r for r in world.rows("SELECT * FROM fixed.t_a_orders")}
    assert len(got) == 100 and list(got[80])[:3] == ["id", "st code", "Amount $"]
    assert got[80]["st code"] == "CA" and got[80]["_gaia_original"] == {"st code": " ca"}
    assert got[83]["st code"] is None and got[83]["_gaia_original"] == {"st code": "N/A"}
    assert got[84]["st code"] == "Calif" and got[84]["_gaia_original"] == {}
    # the next check asks for nothing that is already corrected, and the copy isn't a table to work on
    job_run(m.g)
    assert drafts(m, rid) == []
    job_discover(m.g)
    found = {
        r["asset_id"].lower() for r in m.g.store.select("gaia_assets")
    }  # other tests' tables may be there
    assert t.lower() in found and not [x for x in found if x.startswith(f"{CAT}.fixed.")]


def test_it_can_be_undone_retired_and_what_was_turned_down_stays_down(world) -> None:
    t = world.table("t_a.orders", STATES)
    m = world.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    d = approve(m, rid)
    cid = d["correction_id"]
    assert m.undo_decisions([("dq_correction", cid, d["version"])])["undone"] == 1
    assert not world.rows("SELECT * FROM fixed.t_a_orders WHERE size(_gaia_original) > 0")
    approve(m, rid)
    assert len(world.rows("SELECT * FROM fixed.t_a_orders WHERE size(_gaia_original) > 0")) == 4
    m.retire_item("dq_correction", cid, "fixed at the source")
    assert len(world.rows("SELECT * FROM fixed.t_a_orders")) == 100  # what reads it keeps working
    assert not world.rows("SELECT * FROM fixed.t_a_orders WHERE size(_gaia_original) > 0")
    m.g.store.delete(origin.TABLE, {"rule_id": rid})
    job_run(m.g)
    assert drafts(m, rid) == []


def test_no_place_for_it_means_no_approval_and_someone_elses_table_is_never_taken(world) -> None:
    t = world.table("t_a.orders", STATES)
    m = world.start(schema="")
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    (d,) = drafts(m, rid)
    with pytest.raises(ValueError, match="Pick where corrected tables go"):
        m.approve("dq_correction", d["correction_id"])
    with pytest.raises(PermissionError):
        AppModel(m.g, VIEWER).approve("dq_correction", d["correction_id"])
    m.g.cfg.quality.corrected_schema = f"{CAT}.fixed"
    m.g.engine.spark.sql("CREATE DATABASE fixed")
    m.g.engine.spark.sql("CREATE VIEW fixed.t_a_orders AS SELECT 'theirs' AS x")
    approve(m, rid)
    assert world.rows("SELECT * FROM fixed.t_a_orders") == [{"x": "theirs"}]
    assert len(world.rows("SELECT * FROM fixed.acme_t_a_orders")) == 100


@pytest.mark.parametrize(
    ("values", "accepted", "expected"),
    [
        # signs carry meaning, and so do dots between digits
        (["BBB", "bbb-", "A+"], ["BBB-", "A"], {"bbb-": "BBB-"}),
        (["1.5", "15 "], ["15"], {"15 ": "15"}),
        (["007", "7.0", "70"], ["7"], {"007": "7", "7.0": "7"}),
        # two accepted values this close: nobody can say which one is meant
        (["yes"], ["Yes", "YES"], None),
        (["ÉTÉ", "  hiver "], ["été", "hiver"], {"ÉTÉ": "été", "  hiver ": "hiver"}),
        (["東京 ", "x"], ["東京"], {"東京 ": "東京"}),
        (["it's", "a\\b"], ["It's", "A\\B"], {"it's": "It's", "a\\b": "A\\B"}),
        (["${user.home}", "unknown", "none"], ["a"], None),
    ],
)
def test_only_an_evident_spelling_is_matched(world, values, accepted, expected) -> None:
    from gaia.services.profiling import _lit

    vals = ", ".join(f"({_lit(v)})" for v in values)
    t = world.table("t_v.t", f"SELECT v FROM VALUES {vals}, ({_lit(accepted[0])}) AS x(v)")
    m = world.start()
    rid = rule(m, t, "accepted_values", "v", {"values": accepted})
    job_run(m.g)
    got = drafts(m, rid)
    assert (dict(json.loads(got[0]["params_json"])["map"]) if got else None) == expected
    if got:
        approve(m, rid)
        now = {r["v"] for r in world.rows("SELECT v FROM fixed.t_v_t")}
        assert set(expected.values()) <= now and not set(expected) & now


@pytest.mark.parametrize(
    ("regex", "values", "steps", "expected"),
    [
        (r"^[A-Z]{2}\d{3}$", ["AB123", " ab123", "ab-124"], ["trim", "strip_separators", "upper"], ["AB123", "AB123", "AB124"]),
        (r"^\d{10}$", ["5551234567", "(555) 123-4567", "555.123.4568"], ["trim", "strip_separators"], ["5551234567", "5551234567", "5551234568"]),
        (r"^\d{4}-\d{2}-\d{2}$", ["2024-03-05", "2024/3/5", "20240306", "5 Mar 2024", "March 7, 2024"], ["trim", "date:ymd:iso"], ["2024-03-05", "2024-03-05", "2024-03-05", "2024-03-06", "2024-03-07"]),
        (r"^\d{4}-\d{2}-\d{2}$", ["2024-03-05", "25/03/2024", "03/04/2024"], ["trim", "date:dmy:iso"], ["2024-03-05", "2024-03-25", "2024-04-03"]),
        (r"^\d{4}-\d{2}-\d{2}$", ["2024-03-05", "03/25/2024", "03/04/2024"], ["trim", "date:mdy:iso"], ["2024-03-04", "2024-03-05", "2024-03-25"]),
    ],
)  # fmt: skip
def test_a_pattern_is_met_by_writing_the_same_value_differently(
    world, regex, values, steps, expected
) -> None:
    t = world.table("t_p.t", f"SELECT v FROM VALUES {', '.join(f'({v!r})' for v in values)} AS x(v)")
    m = world.start()
    rid = rule(m, t, "pattern", "v", {"regex": regex})
    job_run(m.g)
    (d,) = drafts(m, rid)
    assert json.loads(d["params_json"])["steps"] == steps and d["after_failed"] == 0
    approve(m, rid)
    assert sorted(r["v"] for r in world.rows("SELECT v FROM fixed.t_p_t")) == sorted(expected)


@pytest.mark.parametrize(
    ("regex", "values", "says"),
    [
        (r"^\d{4}-\d{2}-\d{2}$", ["2024-03-05", "03/04/2024", "05/06/2024"], "whether the day or the month"),
        (r"^\d{5}$", ["02139", "2139"], "Zeros in front may have been lost"),
        (r"^\d+$", ["15", "1.5", "-5", "(12)", "5-"], "doesn't make right"),
    ],
)
def test_when_the_right_value_isnt_evident_it_says_why_and_drafts_nothing(world, regex, values, says) -> None:
    t = world.table("t_p.t", f"SELECT v FROM VALUES {', '.join(f'({v!r})' for v in values)} AS x(v)")
    m = world.start()
    rid = rule(m, t, "pattern", "v", {"regex": regex})
    job_run(m.g)
    assert drafts(m, rid) == [] and says in why(m, rid)


def test_a_person_can_say_what_it_should_be(world) -> None:
    t = world.table("t_p.t", "SELECT v FROM VALUES ('02139'), ('2139'), ('x') AS x(v)")
    m = world.start()
    rid = rule(m, t, "pattern", "v", {"regex": r"^\d{5}$"})
    job_run(m.g)
    o = m.correction_options(rid)
    assert o["kinds"] == ["replace", "tidy", "blank"] and "pad_zeros:5" in o["steps"]
    with pytest.raises(PermissionError):
        AppModel(m.g, VIEWER).propose_correction(rid, "blank", {})
    with pytest.raises(NotCorrectable, match="wouldn't make any"):
        m.propose_correction(rid, "tidy", {"steps": ["upper"]})
    mine = m.propose_correction(rid, "tidy", {"steps": ["pad_zeros:5"]})
    job_run(m.g)  # Gaia doesn't replace it
    assert drafts(m, rid)[0]["correction_id"] == mine["correction_id"]
    approve(m, rid)
    assert m.dq_corrections([rid])[rid]["why_not"]  # 'x' is still wrong
    m.propose_correction(rid, "replace", {"map": {"x": None}})
    approve(m, rid)
    assert m.dq_corrections([rid])[rid]["why_not"] == ""  # before the next check, too
    got = world.rows("SELECT v, _gaia_original['v'] AS was FROM fixed.t_p_t ORDER BY v")
    assert [(r["v"], r["was"]) for r in got] == [(None, "x"), ("02139", None), ("02139", "2139")]


def test_a_blank_is_filled_only_from_a_column_that_always_agrees(world) -> None:
    t = world.table(
        "t_f.shops",
        """SELECT id, concat('z', id % 10) AS zip, id % 7 AS noise, IF(id % 25 = 3, NULL, concat('city', id % 5)) AS city,
        IF(id % 20 = 1, NULL, id * 3) AS total FROM range(200)""",
    )
    m = world.start()
    city = rule(m, t, "not_null", "city", {})
    total = rule(m, t, "not_null", "total", {})
    job_run(m.g)
    (d,) = drafts(m, city)
    assert json.loads(d["params_json"]) == {"from": "zip", "blank_text": False} and d["after_failed"] == 0
    assert drafts(m, total) == [] and "Nothing else in the table shows" in why(m, total)
    approve(m, city)
    bad = world.rows("SELECT * FROM fixed.t_f_shops WHERE city <> concat('city', id % 5) OR city IS NULL")
    assert bad == []


def test_exact_copies_are_dropped_and_rows_that_differ_are_left(world) -> None:
    t = world.table(
        "t_u.inv",
        """SELECT 1 AS no, 'a' AS x, array(1, 2) AS tags UNION ALL SELECT 1, 'a', array(1, 2) UNION ALL
        SELECT 2, 'b', NULL UNION ALL SELECT 2, 'c', NULL UNION ALL SELECT NULL, 'n', NULL UNION ALL SELECT NULL, 'n', NULL""",
    )
    m = world.start()
    rid = rule(m, t, "unique", "no", {})
    job_run(m.g)
    (d,) = drafts(m, rid)
    assert (d["kind"], d["before_failed"], d["after_failed"]) == ("drop_copies", 2, 1)
    assert "nothing in the table shows which one is right" in why(m, rid)
    with pytest.raises(LookFirst) as look:  # D-254: a person sees the row that goes before it goes
        approve(m, rid)
    (part,) = look.value.parts
    assert part.total == 1 and part.rows and len(part.rows) == 1 and not look.value.deletes
    assert not m.g.engine.spark.catalog.tableExists("fixed.t_u_inv")
    with look.value.agreed():
        approve(m, rid)
    assert len(world.rows("SELECT * FROM fixed.t_u_inv")) == 5


def test_a_reference_that_is_written_differently_is_matched_to_the_one_it_means(world) -> None:
    world.table("t_r.cust", "SELECT v AS id FROM VALUES ('C1'), ('C2'), ('7') AS x(v)")
    t = world.table("t_r.ord", "SELECT v AS cust FROM VALUES ('C1'), ('c1 '), ('007'), ('C9') AS x(v)")
    m = world.start()
    rid = rule(m, t, "referential", "cust", {"ref_asset": f"{CAT}.t_r.cust", "ref_column": "id"})
    job_run(m.g)
    (d,) = drafts(m, rid)
    assert dict(json.loads(d["params_json"])["map"]) == {"007": "7", "c1 ": "C1"} and d["after_failed"] == 1
    approve(m, rid)
    assert {r["cust"] for r in world.rows("SELECT * FROM fixed.t_r_ord")} == {"C1", "7", "C9"}


def test_a_correction_that_breaks_another_rule_isnt_offered(world) -> None:
    t = world.table("t_b.t", "SELECT v FROM VALUES ('A'), ('a'), ('n/a') AS x(v)")
    m = world.start()
    rid = rule(m, t, "accepted_values", "v", {"values": ["A"]})
    rule(m, t, "not_null", "v", {})
    job_run(m.g)
    (d,) = drafts(m, rid)
    assert dict(json.loads(d["params_json"])["map"]) == {"a": "A"}  # leaving 'n/a' blank would break not_null


def test_personal_data_never_gets_into_a_correction(world) -> None:
    t = world.table("t_s.t", "SELECT v AS ssn, v AS email FROM VALUES ('123-45-6789'), ('987654321') AS x(v)")
    m = world.start()
    rid = rule(m, t, "pattern", "ssn", {"regex": r"^\d{9}$"}, judged=False)
    lst = rule(m, t, "accepted_values", "email", {"values": ["x"]}, judged=False)
    job_run(m.g)
    (d,) = drafts(m, rid)
    kept = json.dumps([d, m.g.store.select(origin.TABLE), m.g.store.select("gaia_audit_log")], default=str)
    kept = BY_CHANCE.sub("", kept)
    assert "6789" not in kept and "4321" not in kept
    assert drafts(m, lst) == [] and "personal data" in why(m, lst)
    assert m.correction_options(lst)["values"] == []
    approve(m, rid)
    assert {r["ssn"] for r in world.rows("SELECT ssn FROM fixed.t_s_t")} == {"123456789", "987654321"}


def test_a_column_gaia_cant_judge_waits_for_a_person_and_is_then_corrected(world) -> None:
    from gaia.services.discovery import profile_assets

    t = world.table("t_h.t", "SELECT v AS wohnort FROM VALUES ('Köln'), ('köln '), ('Bonn') AS x(v)")
    m = world.start()
    profile_assets(m.g, [t])
    rid = rule(m, t, "accepted_values", "wohnort", {"values": ["Köln", "Bonn"]}, judged=False)
    job_run(m.g)
    assert drafts(m, rid) == [] and "can't tell whether this column holds personal data" in why(m, rid)
    assert m.correction_options(rid)["values"] == []
    kept = json.dumps(m.g.store.select(origin.TABLE), default=str)
    assert "köln" not in kept
    not_personal(m, t)
    m.g.store.update("gaia_assets", {"profile_signature": None}, {"asset_id": t})
    profile_assets(m.g, [t])
    job_run(m.g)  # the data is the same, the answer isn't
    (d,) = drafts(m, rid)
    assert dict(json.loads(d["params_json"])["map"]) == {"köln ": "Köln"}


def test_the_next_load_can_bring_anything(world) -> None:
    """New values, a new column, a changed type and a dropped column: the copy keeps up or says what is wrong."""
    t = world.table("t_n.t", "SELECT v, 1 AS keep FROM VALUES ('2024-03-05'), ('2024/3/6') AS x(v)")
    m = world.start()
    rid = rule(m, t, "pattern", "v", {"regex": r"^\d{4}-\d{2}-\d{2}$"})
    job_run(m.g)
    d = approve(m, rid)
    world.table("t_n.t", "SELECT v, 'now text' AS keep, map('a', 1) AS extra FROM VALUES ('2024/13/45'), (''), "
                "(NULL), ('9999999999999999'), ('2024/3/7') AS x(v)")  # fmt: skip
    job_discover(m.g)
    publish_pending(m.g)
    got = world.rows("SELECT * FROM fixed.t_n_t")
    assert {r["v"] for r in got} == {"2024/13/45", "", None, "9999999999999999", "2024-03-07"}
    assert got[0]["extra"] == {"a": 1} and got[0]["keep"] == "now text"
    world.table("t_n.t", "SELECT 1 AS other")
    job_discover(m.g)
    publish_pending(m.g)
    assert world.rows("SELECT * FROM fixed.t_n_t") == [{"other": 1, "_gaia_original": {}}]
    assert (
        "isn't in the table any more"
        in items.get_current(m.g.store, "dq_correction", d["correction_id"])["publish_error"]
    )


def _lineage(m: AppModel, edges: list[tuple[str, str]]) -> None:
    def of(asset: AssetRef, hops: int = 1) -> Lineage:
        out = []
        for a, b in edges:
            (sa, sc), (ta, tc) = a.rsplit(".", 1), b.rsplit(".", 1)
            out.append(ColumnEdge(source_asset=sa, source_column=sc, target_asset=ta, target_column=tc))
        return Lineage(column_edges=out)

    m.g.collector.lineage = of


def _chain(world: World, raw: str, clean: str) -> Callable[[], AppModel]:
    world.table("t_o.raw", f"SELECT v AS c FROM VALUES {raw} AS x(v)")
    world.table("t_o.mid", f"SELECT v AS c FROM VALUES {clean} AS x(v)")
    world.table("t_o.fin", "SELECT v AS c, 'web' AS ch FROM VALUES ('A'), ('b') AS x(v)")
    return world.start


@pytest.mark.parametrize(
    ("raw", "mid", "verdict", "at", "says"),
    [
        (
            "('A'), ('b')",
            "('A'), ('b')",
            "upstream",
            "raw",
            "already in t_o.raw.c, the first table Gaia can see",
        ),
        ("('A'), ('B')", "('A'), ('b')", "upstream", "mid", "starts when t_o.mid is loaded"),
        ("('A'), ('B')", "('A'), ('B')", "here", "fin", "appear when t_o.fin is loaded"),
    ],
)
def test_it_says_where_the_bad_values_started(world, raw, mid, verdict, at, says) -> None:
    m = _chain(world, raw, mid)()
    a = f"{CAT}.t_o"
    _lineage(m, [(f"{a}.raw.c", f"{a}.mid.c"), (f"{a}.mid.c", f"{a}.fin.c")])
    rid = rule(m, f"{a}.fin", "accepted_values", "c", {"values": ["A"]})
    job_run(m.g)
    o = origin.latest(m.g, [rid])[rid]
    assert (o["verdict"], o["started_at_asset"]) == (verdict, f"{a}.{at}") and says in o["summary"], o
    assert f"{a}.{at}.c" in origin.note(o, "c is A")


def test_it_says_when_it_cant_look_further_back(world) -> None:
    m = _chain(world, "('A')", "('A')")()
    rid = rule(m, f"{CAT}.t_o.fin", "accepted_values", "c", {"values": ["A"]})
    job_run(m.g)
    assert "no record of what t_o.fin.c is loaded from" in origin.latest(m.g, [rid])[rid]["summary"]
    _lineage(m, [("other.erp.items.c", f"{CAT}.t_o.fin.c")])
    m.g.store.delete(origin.TABLE, {"rule_id": rid})
    job_run(m.g)
    assert "erp.items, which Gaia can't read" in origin.latest(m.g, [rid])[rid]["summary"]


def test_it_says_which_rows_when_that_stands_out(world) -> None:
    t = world.table(
        "t_w.t",
        """SELECT id, IF(id % 4 = 0, 'app', IF(id % 4 = 1, 'web', 'store')) AS src, date_add('2024-01-01', CAST(id AS INT)) AS d,
        IF(id % 4 = 0 AND id >= 300, 'zz', 'A') AS c FROM range(400)""",
    )
    m = world.start()
    rid = rule(m, t, "accepted_values", "c", {"values": ["A"]})
    job_run(m.g)
    facts = json.loads(origin.latest(m.g, [rid])[rid]["detail_json"])["facts"]
    assert "All of the failing rows have src 'app'." in facts
    assert any(f.startswith("The failing rows have d from 2024-10-27 to") for f in facts)


# -- With a model -------------------------------------------------------------------------------------------
def test_a_model_may_only_pick_an_accepted_value_and_a_person_still_approves(world) -> None:
    """The practice model matches a one-letter code to the listed value it starts."""
    from gaia.jobs.quality import job_monitor

    t = world.table("t_m.t", "SELECT v FROM VALUES ('Open'), ('Closed'), ('o'), ('X'), (' open') AS x(v)")
    m = world.start()
    rid = rule(m, t, "accepted_values", "v", {"values": ["Open", "Closed"]})
    job_run(m.g)
    assert not m.g.store.select("gaia_llm_calls")  # the check itself asks no model
    assert job_monitor(m.g).corrections == 1
    (d,) = drafts(m, rid)
    assert dict(json.loads(d["params_json"])["map"]) == {" open": "Open", "o": "Open"}
    assert str(d["proposed_by"]).startswith("ai:") and d["after_failed"] == 1
    assert "'X'" in why(m, rid) and "'o'" not in why(m, rid)
    calls = len(m.g.store.select("gaia_llm_calls"))
    job_run(m.g)
    job_monitor(m.g)
    assert len(m.g.store.select("gaia_llm_calls")) == calls  # asked once for the same values


def test_no_values_go_to_a_model_when_samples_are_off(world) -> None:
    from gaia.jobs.quality import job_monitor

    t = world.table("t_m.t", "SELECT v FROM VALUES ('Open'), ('o') AS x(v)")
    m = world.start()
    m.g.cfg.privacy.send_samples = False
    rule(m, t, "accepted_values", "v", {"values": ["Open"]})
    job_run(m.g)
    assert job_monitor(m.g).corrections == 0


# -- In the app ---------------------------------------------------------------------------------------------
def _fix_screen() -> None:
    from gaia.ui import screens, steps

    steps.quality_fix(screens._model())


def _item_screen() -> None:
    from gaia.ui import screens

    screens.review_item()


def _app(m: AppModel, monkeypatch: Any, screen: Any = _fix_screen, item: Any = None, who: str = "") -> Any:
    from streamlit.testing.v1 import AppTest

    from gaia.ui import screens

    def get() -> Any:
        return m.g

    get.clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(screens, "_gaia", get)
    at = AppTest.from_function(screen, default_timeout=180)
    at.session_state["act_as"] = who or m.g.admin_principal()
    if item:
        at.session_state["item"] = item
    at.run()
    assert not at.exception, at.exception
    return at


def _words(at: Any) -> str:
    return " ".join(str(x.value) for x in [*at.markdown, *at.caption, *at.info])


def test_the_fix_step_shows_the_correction_and_approving_it_is_one_click(world, monkeypatch) -> None:
    t = world.table("t_a.orders", STATES)
    m = world.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    (d,) = drafts(m, rid)
    at = _app(m, monkeypatch)
    said = _words(at)
    assert "<b>Correction:</b> Write 3 values the way the rule expects" in said and "Where it started" in said
    assert "Calif" in said and "doesn&#x27;t change" in said
    next(b for b in at.button if b.key == f"cor_ok_{d['correction_id']}").click().run()
    assert not at.exception, at.exception
    assert items.get_current(m.g.store, "dq_correction", d["correction_id"])["status"] == "published"
    at = _app(m, monkeypatch)
    assert "In use in" in _words(at) and any(b.key == f"cor_off_{d['correction_id']}" for b in at.button)


def test_the_corrections_own_page_and_who_may_see_the_values(world, monkeypatch) -> None:
    t = world.table("t_a.orders", STATES)
    m = world.start()
    rid = rule(m, t, "accepted_values", "st code", {"values": ["CA", "N-Y"]})
    job_run(m.g)
    (d,) = drafts(m, rid)
    at = _app(m, monkeypatch, _item_screen, ("dq_correction", d["correction_id"]))
    assert "Everyone who can read that schema sees it" in _words(at) and not any(
        b.label == "Edit and approve" for b in at.button
    )
    # the person the table's own page names, not the group that helps with it
    area = Domain(name="Sales", tables=[t], stewards=["admins"], owner="Ana Diaz, CFO")
    monkeypatch.setattr(m.g.cfg.ownership, "domains", [area])
    assert m.dq_corrections([rid])[rid]["owner"] == "Ana Diaz, CFO"
    seen = AppModel(m.g, VIEWER).dq_corrections([rid])[rid]
    assert "Calif" not in json.dumps(seen, default=str) and seen["waiting"][0]["preview"] == []
    assert "Calif" in json.dumps(m.dq_corrections([rid]), default=str)
