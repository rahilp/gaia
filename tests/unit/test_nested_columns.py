"""D-215: a field inside a column is a source like any other, and a list can become rows."""

from __future__ import annotations

import pytest

from gaia.domain.nested import fields, item_type, leaves, table_and_column, written
from gaia.services.mapping.listrows import lists_in
from gaia.services.mapping.sqlbuild import ExprError, qualify_expr
from gaia.services.mapping.writer import _strongest_pii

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


def test_a_part_of_a_column_is_as_sensitive_as_the_column() -> None:
    known = {"c.s.o": {"name": {"pii": "likely"}, "id": {"pii": "none"}, "lines": {"pii": "possible"}}}

    def pii(refs: list[str], expr: str | None) -> str:
        return _strongest_pii(refs, expr, {"c.s.o": "o"}, lambda a: known.get(a, {}), {"lines_item": "lines"})

    assert pii(["c.s.o.name.common"], None) == "likely"
    assert pii([], "o.name.common") == "likely" and pii([], "o.name.a.b.c") == "likely"
    assert pii([], "name.common") == "likely"
    assert pii([], "o.lines_item.sku") == "possible" and pii([], "lines_item") == "possible"
    assert pii([], "o.id") == "none"
    assert table_and_column("c.s.o.name.common") == ("c.s.o", "name") and table_and_column("a.b") == ("", "")
