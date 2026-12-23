"""D-215: a field inside a column is a source like any other, and a list can become rows."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from gaia.domain.nested import (
    fields,
    inside_a_column,
    is_position,
    item_type,
    leaves,
    table_and_column,
    written,
)
from gaia.services.mapping.listrows import lists_in
from gaia.services.mapping.reads import canonical, read_refs, reads, settle
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr

COLS = {"o": {"id", "name", "a.b", "lines_item"}, "p": {"id", "o"}}


def test_reading_a_nested_type() -> None:
    kind = "struct<common:string,`a,b`:decimal(10,2),geo:struct<lat:double,tags:array<struct<k:string>>>>"
    assert [n for n, _ in fields(kind)] == ["common", "a,b", "geo"]
    assert list(leaves(kind)) == [
        (("common",), "string"),
        (("a,b",), "decimal(10,2)"),
        (("geo", "lat"), "double"),
        (("geo", "tags"), "array<struct<k:string>>"),
    ]
    assert item_type("array<struct<k:string>>") == "struct<k:string>" and item_type("string") is None
    assert lists_in({"x": kind, "y": "array<int>", "z": "int"}) == [("x", "geo", "tags"), ("y",)]
    assert fields("struct<a:int") == []  # cut short by the catalog: nothing is guessed
    assert written(("name", "the common", "a`b")) == "name.`the common`.`a``b`"


@pytest.mark.parametrize(
    ("typed", "read"),
    [
        ("o.name.common", "o.name.common"),
        ("upper(name.common)", "UPPER(o.name.common)"),
        ("O.NAME.x.y.z", "o.name.x.y.z"),
        ("o.`a.b`", "o.`a.b`"),
        ("o.name['common']", "o.name['common']"),
    ],
)
def test_a_field_is_read_through_its_column(typed: str, read: str) -> None:
    sql, used = qualify_expr(typed, COLS)
    assert sql.replace("`", "").lower() == read.replace("`", "").lower() and set(used) == {"o"}


@pytest.mark.parametrize("bad", ["o.nam.common", "x.y.z", "explode(o.name)", "posexplode(o.name)"])
def test_what_is_refused(bad: str) -> None:
    with pytest.raises(ExprError):
        qualify_expr(bad, COLS)


PROJECT: Any = SimpleNamespace(
    sources=["c.s.o", "c.s.p"],
    aliases=lambda: {"c.s.o": "o", "c.s.p": "p"},
    model=SimpleNamespace(one_row_per="c.s.o.box.lines"),
)


def test_the_sql_says_what_is_read() -> None:
    def refs(expr: str) -> list[str]:
        return read_refs(expr, PROJECT)

    assert refs("concat(o.name.common, p.id)") == ["c.s.o.name.common", "c.s.p.id"]
    assert refs("o.a.b.c.d.e.f") == ["c.s.o.a.b.c.d.e.f"]
    assert refs("o.a['b']['c d']") == ["c.s.o.a.b.c d"]
    assert refs("o.lines[0].who") == ["c.s.o.lines"]  # an item without a name: its list
    assert refs("o.lines_item.sku") == ["c.s.o.box.lines.item.sku"]
    assert refs("o.`acct.ref`") == ["c.s.o.`acct.ref`"]
    assert table_and_column("c.s.o.`acct.ref`") == ("c.s.o", "acct.ref")
    assert not inside_a_column("c.s.o.`acct.ref`") and inside_a_column("c.s.o.acct.ref")
    assert [r.copied for r in reads("o.a.b")] == [True] and [r.copied for r in reads("upper(o.a.b)")] == [
        False
    ]


def test_the_sql_decides_between_two_sources() -> None:
    known = {"c.s.o.name", "c.s.o.name.common", "c.s.o.name.zip", "c.s.o.id"}
    assert settle(["c.s.o.name"], ["c.s.o.name.common"], known) == (
        ["c.s.o.name.common"],
        [],
    )  # named less exactly
    assert settle(["c.s.o.name.common"], ["c.s.o.name.zip"], known)[1] == ["c.s.o.name.common"]
    assert settle(["c.s.o.id"], ["c.s.o.NAME.other"], known) == (["c.s.o.name", "c.s.o.id"], ["c.s.o.id"])
    assert canonical(["C.S.O.NAME.Common"], known) == (["c.s.o.name.common"], [])
    assert canonical(["c.s.o.acct.ref"], {"c.s.o.`acct.ref`"}) == (["c.s.o.`acct.ref`"], [])
    two = {"c.s.o.acct.ref", "c.s.o.`acct.ref`"}  # a field, and a column with a dot in its name: as written
    assert canonical(["c.s.o.acct.ref", "c.s.o.`acct.ref`"], two) == (
        ["c.s.o.acct.ref", "c.s.o.`acct.ref`"],
        [],
    )
    assert canonical(["c.s.o.made_up"], known) == ([], ["c.s.o.made_up"])


def test_a_type_written_another_way_is_read_or_left_alone() -> None:
    kind = "struct<a:struct<c:int NOT NULL,d:string COMMENT 'x, y: z'>,b:decimal(10,2) NOT NULL>"
    assert [".".join(p) for p, _ in leaves(kind)] == ["a.c", "a.d", "b"]
    assert fields("struct<a:int COMMENT 'x, y: z',b:int>") == [("a", "int"), ("b", "int")]
    assert fields("struct<a b:int>") == [] and fields("struct<a:struct<b:int>") == []


def test_the_place_in_a_list_is_not_personal() -> None:
    kind = "struct<lines:array<struct<sku:string>>,position:string>"
    assert is_position("c.s.o.box.lines.position", kind)
    assert not is_position("c.s.o.box.position", kind) and not is_position("c.s.o.box.lines.item.sku", kind)
    staff = "array<struct<position:string,email:string>>"  # a job title
    assert not is_position("c.s.o.staff.position", staff) and not is_position(
        "c.s.o.staff.item.position", staff
    )
    assert not is_position("c.s.o.box.lines.position", None)  # can't tell: stays as its column
