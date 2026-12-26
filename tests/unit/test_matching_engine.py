"""Matching records across systems (D-211) on data of different shapes, subjects and scripts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gaia.domain.matching import MatchPlan, MatchRule, approval_problem
from gaia.services.matching.check import keep_apart, matcher, measure
from gaia.services.matching.paths import BadPath, leaves, resolve


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Six small companies' tables, none of them about customers."""
    from gaia.adapters.local.engine import get_spark

    out = tmp_path_factory.mktemp("match_data")
    (out / "manifest.json").write_text('{"catalog": "gaia_demo"}')
    spark = get_spark()

    def put(name: str, sql: str) -> None:
        spark.sql(sql).coalesce(1).write.parquet(str(out / f"{name.replace('.', '/')}.parquet"))

    # parts: a number typed with dashes and zeros in one system, as a decimal in another
    put(
        "m_plant.teile",
        """SELECT * FROM VALUES
        ('00-4711', 'Kugellager 6204', 'SKF'), ('00-4712', 'Dichtung Ø20', 'Trelleborg'),
        ('00-4713', 'Welle', 'Eigen'), ('00-9001', 'Schraube M8', 'Würth'),
        (NULL, 'ohne Nummer', 'x') AS t(teilenr, bezeichnung, hersteller)""",
    )
    put(
        "m_erp.items",
        """SELECT CAST(a AS DECIMAL(12,2)) AS `Item No.`, named_struct('text', b, 'maker', c) AS info FROM VALUES
        (4711, 'BALL BEARING 6204', 'skf'), (4712, 'Seal O20', 'TRELLEBORG'), (9002, 'SCHRAUBE M8', 'Wurth'),
        (5000, 'Gasket', 'Other') AS t(a, b, c)""",
    )
    # places in Japanese, written with and without spaces and in full-width digits
    put(
        "m_jp.kyoten",
        """SELECT * FROM VALUES ('A1', '東京 本社', '１００−０００１'), ('A2', '大阪支店', '530-0001'),
        ('A3', '名古屋工場', '450-0002') AS t(`コード`, `名称`, `郵便番号`)""",
    )
    put(
        "m_wms.sites",
        """SELECT * FROM VALUES (1, '東京本社', '1000001'), (2, '大阪支店', '5300001'),
        (3, '福岡倉庫', '8120011') AS t(id, site_name, zip)""",
    )
    # suppliers that exist only inside the lines of an order
    put(
        "m_orders.po",
        """SELECT id, array(named_struct('vendor', concat('V', id % 3), 'vat', concat('DE 10', id % 3)),
        named_struct('vendor', 'V9', 'vat', 'DE-999')) AS lines FROM range(9)""",
    )
    put(
        "m_fin.kreditoren",
        """SELECT * FROM VALUES (70001, 'DE100'), (70002, 'DE101'), (70003, 'de 999'),
        (70004, 'n/a') AS t(konto, ustid)""",
    )
    # two systems that both count from 1 and mean different things
    put("m_a.asset", "SELECT id, concat('pump ', id * 7) AS label FROM range(1, 60)")
    put("m_b.asset", "SELECT id, concat('valve number ', id * 13) AS label FROM range(1, 60)")
    # values that look alike and aren't
    put(
        "n_crm.acct",
        """SELECT * FROM VALUES
        ('c1', '(212) 555-0100', '001A000001abcDE', '1.5', '-7', CAST(42.10 AS DECIMAL(10,2))),
        ('c2', '138 1234 5678', '001A000001ABCde', '15', '8', CAST(7.00 AS DECIMAL(10,2))),
        ('c3', '030 1234567', '001C', 'AB-12-3', 'x', CAST(9 AS DECIMAL(10,2)))
        AS t(id, phone, sfid, code, num, amt)""",
    )
    put(
        "n_erp.cust",
        """SELECT * FROM VALUES
        ('e1', '+1 312 555 0100', '001A000001ABCde', '15', '7', CAST(42.1 AS DOUBLE)),
        ('e2', '158 1234 5678', '001a000001abcde', '1.5', '08', CAST(421 AS DOUBLE)),
        ('e3', '+49 30 1234567', '001c', 'ab123', '9', CAST(9.5 AS DOUBLE))
        AS t(id, phone, sfid, code, num, amt)""",
    )
    # a number carried over from the old system, and one that was given to somebody else
    put(
        "h_old.people",
        """SELECT id, concat('Member ', id * 7) AS name, concat('Town ', id % 9) AS town FROM range(1, 40)""",
    )
    put(
        "h_new.people",
        """SELECT 500 + id AS nr, id AS old_id, CASE WHEN id = 3 THEN 'Quite Another' ELSE concat('Member ', id * 7) END
        AS name, CASE WHEN id = 3 THEN 'Elsewhere' ELSE concat('Town ', id % 9) END AS town FROM range(1, 40)""",
    )
    # every record shares its email with one and its phone with the next: a chain of 60
    for name, step in (("c_a.p", 100), ("c_b.p", 101)):
        put(
            name,
            f"SELECT concat('{name[2]}', id) AS id, concat('e', id, '@x.example') AS email, "
            f"concat('0301234', {step} + id) AS phone FROM range(30)",
        )
    return out


@pytest.fixture()
def g(cfg, world):
    from gaia.factory import build_local

    return build_local(cfg, world)


def plan(sources, fields, rules) -> MatchPlan:
    return MatchPlan.model_validate(
        {
            "sources": [{"asset": f"gaia_demo.{a}", "system": a.split(".")[0], "key": k} for a, k in sources],
            "fields": [
                {"name": n, "kind": k, "columns": {f"gaia_demo.{a}": c for a, c in cols.items()}}
                for n, k, cols in fields
            ],
            "rules": [
                {"parts": [{"field": p.strip("~"), "how": "similar" if p[0] == "~" else "exact"} for p in ps], "outcome": o}
                for ps, o in rules
            ],
        }
    )  # fmt: skip


PARTS = plan(
    [("m_plant.teile", ["teilenr"]), ("m_erp.items", ["Item No."])],
    [
        ("number", "id", {"m_plant.teile": ["teilenr"], "m_erp.items": ["Item No."]}),
        ("description", "name", {"m_plant.teile": ["bezeichnung"], "m_erp.items": ["info.text"]}),
        ("maker", "name", {"m_plant.teile": ["hersteller"], "m_erp.items": ["info.maker"]}),
    ],
    [(["number"], "same"), (["maker", "~description"], "ask")],
)


def asked(r):
    return [p for p in r.unclear if p["kind"] == "ask"]


def test_parts_match_whatever_type_and_punctuation_each_system_uses(g):
    r = measure(g, "s1", PARTS)
    assert r.checks["problems"] == []
    assert r.checks["groups"]["across"] == 2 and r.checks["groups"]["records_across"] == 4
    assert r.checks["sources"][0]["blank"] == 1
    # "Würth / Schraube M8" has another number in the other system, so a person decides
    assert [p["verdicts"] for p in asked(r)] == [
        {"number": "different", "description": "same", "maker": "same"}
    ]
    assert "Schraube" not in json.dumps(r.checks) + json.dumps(r.unclear)  # no values leave the data


def test_a_persons_answer_joins_or_separates(g):
    first = measure(g, "s1", PARTS)
    p = asked(first)[0]
    pair = (p["left_rid"], p["right_rid"])
    assert measure(g, "s1", PARTS, same=[pair]).checks["groups"]["across"] == 3
    apart = measure(g, "s1", PARTS, apart=[pair])
    assert apart.checks["groups"]["across"] == 2 and asked(apart) == []
    # "different" also beats an approved rule
    m = matcher(g, "s1", PARTS)
    rows = g.engine.sql(
        f"{m.base(3)} SELECT lbl, collect_list(rid) AS r FROM lab GROUP BY lbl HAVING count(*) > 1"
    )
    a, b = rows[0]["r"]
    r = measure(g, "s1", PARTS, apart=[(a, b)])
    assert r.checks["groups"]["across"] == 1 and set(r.overrides) == {a, b}


def test_scripts_without_spaces(g):
    p = plan(
        [("m_jp.kyoten", ["コード"]), ("m_wms.sites", ["id"])],
        [
            ("name", "name", {"m_jp.kyoten": ["名称"], "m_wms.sites": ["site_name"]}),
            ("postcode", "id", {"m_jp.kyoten": ["郵便番号"], "m_wms.sites": ["zip"]}),
        ],
        [(["postcode", "name"], "same"), (["~name"], "ask")],
    )
    r = measure(g, "jp", p)
    assert r.checks["problems"] == [] and r.checks["groups"]["across"] == 2


def test_things_that_live_inside_a_list(g):
    p = plan(
        [("m_orders.po", ["lines.vendor"]), ("m_fin.kreditoren", ["konto"])],
        [("tax number", "id", {"m_orders.po": ["lines.vat"], "m_fin.kreditoren": ["ustid"]})],
        [(["tax number"], "same")],
    )
    r = measure(g, "po", p)
    assert r.checks["problems"] == []
    assert [s["records"] for s in r.checks["sources"]] == [4, 4]
    assert r.checks["sources"][1]["filled"]["tax number"] == 3  # "n/a" isn't a tax number
    assert r.checks["groups"]["across"] == 3


def test_numbers_that_two_systems_reuse_are_not_a_match(g):
    p = plan(
        [("m_a.asset", ["id"]), ("m_b.asset", ["id"])],
        [("id", "id", {"m_a.asset": ["id"], "m_b.asset": ["id"]}), ("label", "name", {"m_a.asset": ["label"], "m_b.asset": ["label"]})],
        [(["id"], "same")],
    )  # fmt: skip
    r = measure(g, "ab", p)
    assert "reuse" in r.checks["problems"][0]
    row = {"plan_json": p.model_dump_json(), "checks_json": json.dumps(r.checks)}
    assert "reuse" in approval_problem(row)


def test_two_that_share_only_a_number_wait_for_a_person(g):
    """39 numbers are the same and one of them is of somebody else: name and town both say so."""
    p = plan(
        [("h_old.people", ["id"]), ("h_new.people", ["nr"])],
        [
            ("number", "id", {"h_old.people": ["id"], "h_new.people": ["old_id"]}),
            ("name", "name", {"h_old.people": ["name"], "h_new.people": ["name"]}),
            ("town", "text", {"h_old.people": ["town"], "h_new.people": ["town"]}),
        ],
        [(["number"], "same")],
    )
    r = measure(g, "hp", p)
    assert r.checks["problems"] == [] and r.checks["groups"]["across"] == 38
    assert r.checks["unclear"] == 1 and r.checks["rules"][0]["set_aside"] == 1
    (one,) = asked(r)
    assert (
        one["verdicts"] == {"number": "same", "name": "different", "town": "different"} and one["score"] == 0
    )
    pair = (one["left_rid"], one["right_rid"])
    assert pair not in {(x["left_rid"], x["right_rid"]) for x in r.unclear if x["kind"] == "joined"}
    assert set(r.overrides) == set(pair)  # what the table is written with
    said = measure(g, "hp", p, same=[pair])
    assert said.checks["groups"]["across"] == 39 and asked(said) == []
    kept = measure(g, "hp", p, apart=[pair])
    assert kept.checks["groups"]["across"] == 38 and asked(kept) == []


def test_the_rows_of_sales_are_not_a_list_of_products():
    from types import SimpleNamespace

    from gaia.services.matching.fromdata import events_key

    ratios = {"item": 0.02, "line": 1.0, "old_no": 1.0}
    t: Any = SimpleNamespace(
        ratio=lambda aid, c: ratios.get(c), unique=lambda aid, c: ratios.get(c, 0) >= 0.9
    )
    sales = {"table": "c.s.sales", "by": ["item"], "list": False}
    assert events_key(t, sales, ["receipt", "line"], set()) == ["item"]
    assert events_key(t, sales, ["line"], set()) == ["item"]
    assert events_key(t, sales, ["item"], {"item"}) is None
    assert events_key(t, sales, ["old_no"], {"old_no"}) is None  # the tables are compared by it
    assert events_key(t, {**sales, "by": ["line"]}, ["old_no"], set()) is None  # a list of them
    assert events_key(t, {"table": "c.s.sales"}, ["line"], set()) is None  # nobody said what a row is about


def test_the_table_keeps_its_ids(g):
    from gaia.domain.assets import AssetRef

    target = AssetRef.parse("gaia_demo.m_out.same_part")
    r = measure(g, "s1", PARTS)
    m = matcher(g, "s1", PARTS)
    g.engine.write_target(target, m.result(r.rounds, r.overrides, "b1", None), "table", [])
    name = g.engine.table_name(target)
    one = {x["record_id"]: x for x in g.engine.sql(f"SELECT * FROM {name}")}
    assert len(one) == 8
    pair = asked(r)[0]
    m = matcher(g, "s1", PARTS, same=[(pair["left_rid"], pair["right_rid"])])
    g.engine.write_target(target, m.result(3, {}, "b2", name), "table", [])
    two = {x["record_id"]: x for x in g.engine.sql(f"SELECT * FROM {name}")}
    joined = two[pair["left_rid"]]
    assert joined["match_id"] == two[pair["right_rid"]]["match_id"]
    assert joined["matched_by"] == "decided by a person"
    kept = [k for k in one if one[k]["match_id"] == two[k]["match_id"]]
    assert len(kept) == 7  # only the record that joined another one got a new id
    assert {x["source_key"] for x in two.values() if x["matched_by"] == "number"} == {
        "00-4711",
        "4711",
        "00-4712",
        "4712",
    }


def test_keep_apart_uses_the_strongest_links():
    links = [
        {"rid": r, "tok": t, "rule": n}
        for r, t, n in [
            ("a", "x", 0),
            ("b", "x", 0),
            ("b", "y", 1),
            ("c", "y", 1),
            ("c", "p", -1),
            ("d", "p", -1),
        ]
    ]
    got = keep_apart(links, [("a", "c")])
    assert got["a"] == got["b"] and got["c"] == got["d"] and got["a"] != got["c"]


def test_keep_apart_splits_only_who_people_named():
    links = [{"rid": r, "tok": "x", "rule": 0} for r in "abc"]
    got = keep_apart(links, [("a", "b"), ("a", "c")])
    assert got["b"] == got["c"] != got["a"]


@pytest.mark.parametrize(
    ("column", "kind", "joined"),
    [
        ("phone", "phone", [["c3", "e3"]]),  # the same last nine digits aren't the same number
        ("sfid", "id", [["c2", "e1"], ["c3", "e3"]]),  # ids that only differ in case, in one table
        ("code", "id", [["c1", "e2"], ["c2", "e1"], ["c3", "e3"]]),  # 1.5 isn't 15
        ("num", "id", [["c2", "e2"]]),  # -7 isn't 7
        ("amt", "id", [["c1", "e1"]]),  # 42.10 is 42.1
    ],
)
def test_values_that_look_alike(g, column, kind, joined):
    p = plan(
        [("n_crm.acct", ["id"]), ("n_erp.cust", ["id"])],
        [("v", kind, {"n_crm.acct": [column], "n_erp.cust": [column]})],
        [(["v"], "same")],
    )
    r = measure(g, "n", p)
    rows = g.engine.sql(
        f"{matcher(g, 'n', p).base(r.rounds, r.overrides)} SELECT array_sort(collect_list(source_key)) AS k "
        "FROM lab GROUP BY lbl HAVING count(*) > 1"
    )
    assert sorted(list(x["k"]) for x in rows) == joined


def test_a_long_chain_of_records(g):
    p = plan(
        [("c_a.p", ["id"]), ("c_b.p", ["id"])],
        [
            ("email", "email", {"c_a.p": ["email"], "c_b.p": ["email"]}),
            ("phone", "phone", {"c_a.p": ["phone"], "c_b.p": ["phone"]}),
        ],
        [(["email"], "same"), (["phone"], "same")],
    )
    r = measure(g, "c", p)
    # one group of 60 is over the size limit, and that is the only thing wrong with it
    assert not any("chain" in x for x in r.checks["problems"])
    assert r.checks["groups"]["records_across"] == 60


def test_paths():
    cols = {
        "order.total": "int",
        "x": "struct<a:int,b:array<struct<c:string,`d,e`:decimal(10,2)>>>",
        "m": "map<string,int>",
    }
    assert dict(leaves(cols)) == {
        "order.total": "int",
        "x.a": "int",
        "x.b.c": "array<string>",
        "x.b.d,e": "array<decimal(10,2)>",
    }
    assert resolve(cols, "ORDER.total").row == ("order.total",)
    step = resolve(cols, "x.b.c")
    assert (step.row, step.item, step.listed) == (("x", "b"), ("c",), True)
    for bad in ("m", "x", "x.b", "nope", "x.zzz"):
        with pytest.raises(BadPath):
            resolve(cols, bad)


def test_a_plan_says_what_is_wrong_with_it():
    bad = PARTS.model_copy(deep=True)
    bad.rules = [
        MatchRule.model_validate({"parts": [{"field": "description", "how": "similar"}], "outcome": "same"})
    ]
    assert "a person has to decide" in bad.problems()[0]
    bad.rules = []
    assert bad.problems() == ["Add at least one rule."]


def _links(shared: int) -> list[dict]:
    """What the data says about three systems of customers: the second numbered everyone again and kept the old number."""
    a, b, c = "gaia_demo.s_erp.cust", "gaia_demo.s_new.cust", "gaia_demo.s_crm.member"
    base = {"codes": True, "running": True, "size": 6.0}
    return [
        {**base, "table_a": a, "column_a": "NO", "values_a": 1500, "table_b": b, "column_b": "OLD_NO", "values_b": 300, "shared": shared},
        {**base, "table_a": a, "column_a": "NO", "values_a": 1500, "table_b": c, "column_b": "CUST_NO", "values_b": 900, "shared": 900},
    ]  # fmt: skip


@pytest.mark.parametrize(("shared", "column"), [(300, "OLD_NO"), (100, "NO")])
def test_a_column_with_nothing_in_common_gives_way_to_the_one_that_holds_the_numbers(shared, column):
    from types import SimpleNamespace

    from gaia.services.matching.fromdata import Drafted, _wrong_column

    p = plan(
        [("s_erp.cust", ["NO"]), ("s_new.cust", ["NO"]), ("s_crm.member", ["CUST_NO"])],
        [("number", "id", {"s_erp.cust": ["NO"], "s_new.cust": ["NO"], "s_crm.member": ["CUST_NO"]})],
        [(["number"], "same")],
    )
    out = Drafted(p)
    _wrong_column(out, _links(shared), SimpleNamespace(ratio=lambda aid, path: 1.0))
    (f,) = out.plan.fields
    assert f.columns == {
        "gaia_demo.s_erp.cust": ["NO"],
        "gaia_demo.s_new.cust": [column],
        "gaia_demo.s_crm.member": ["CUST_NO"],
    }
    assert bool(out.notes) == (column == "OLD_NO")  # people are told what Gaia changed


def test_a_question_names_one_of_the_things():
    from gaia.domain.matching import one_of

    said = {"Members": "member", "store locations": "store location", "Companies": "company", "SKUs": "SKU"}
    said |= {
        "Addresses": "address",
        "people": "person",
        "Campus": "campus",
        "Stock": "stock",
        "": "thing",
        "BUS": "BUS",
    }
    assert {k: one_of(k) for k in said} == said


def test_a_table_of_something_else_that_names_each_thing_once_is_no_list_of_them():
    """Seen live: 170 incidents of 170 trips. Gaia wanted to match trips with incidents, because no trip was in the
    list of incidents twice."""
    from types import SimpleNamespace

    from gaia.services.matching.fromdata import is_list, mark_named

    keys = {"c.s.incidents": [["incident_id"]], "c.o.trips": [["trip_id"]], "c.b.accounts": [["id"]]}
    t: Any = SimpleNamespace(ratio=lambda aid, c: 1.0, known_keys=lambda aid: keys.get(aid, []))

    def entry(table: str, by: str) -> dict[str, Any]:
        return {"table": table, "by": [by], "list": True}

    def found() -> list[dict[str, Any]]:
        return [
            {"name": "trips", "tables": [entry("c.o.trips", "trip_id"), entry("c.s.incidents", "trip_id")]},
            {"name": "incidents", "tables": [entry("c.s.incidents", "incident_id")]},
            # its own number is not what another thing is known by, so it may well be a list of customers
            {"name": "customers", "tables": [entry("c.a.customers", "no"), entry("c.b.accounts", "tax_no")]},
        ]

    now = found()
    mark_named(t, now)
    assert [[x["list"] for x in thing["tables"]] for thing in now] == [[True, False], [True], [True, True]]
    assert not is_list(t, now[0]["tables"][1]) and is_list(t, now[1]["tables"][0])
    keys["c.s.incidents"] = [["trip_id"]]  # one row for each trip, by its own key
    now = found()
    mark_named(t, now)
    assert now[0]["tables"][1]["list"]
