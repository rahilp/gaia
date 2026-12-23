"""Rows without a business key (D-199), the parts that need no Spark.

A pipeline keeps these rows in so its key check can take them out. They are nobody's duplicate, so they pass
the ranking by key and the merge of several systems one by one. And "$$" in a KPI's words: the statement that
creates a metric view wraps its YAML in $$ ... $$, so the YAML itself may not hold one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from gaia.domain.assets import AssetRef
from gaia.domain.mapping import load_target_model
from gaia.services.mapping.project import Project
from gaia.services.mapping.union import _key_sql, _unkeyed
from gaia.services.pipelines.draft import expectations
from gaia.services.semantics.metricview import build_yaml, create_statement, entry_hash, measure_entry

ONE_KEY = load_target_model(
    "target: t\ncolumns:\n  - { name: id, type: string, business_key: true }\n  - { name: nm, type: string }\n"
)
TWO_KEYS = load_target_model(
    "target: t\ncolumns:\n  - { name: co, type: string, business_key: true }\n"
    "  - { name: id, type: string, business_key: true }\n  - { name: nm, type: string }\n"
)
COLS = "`id`, `nm`, _source_system"
ORDER = "_gaia_ts DESC NULLS LAST, `nm`"


def _project(model: Any = ONE_KEY, **kw: Any) -> Project:
    return Project("p1", "proj", model, ["c.a.x", "c.b.y"], "eng", **kw)


# --- a source's own key as one string ---------------------------------------------------------------------
def test_a_key_of_several_columns_is_empty_as_soon_as_one_part_is() -> None:
    assert _key_sql("x", ["ID"]) == "CAST(x.ID AS STRING)"
    two = _key_sql("x", ["CO", "ID"])
    assert two == "concat(CAST(x.CO AS STRING), '-', CAST(x.ID AS STRING))"
    assert _key_sql("x", ["A", "B", "C"]).count(", '-', ") == 2
    # concat_ws skipped an empty part: every row without an ID got its company code as the key
    assert "concat_ws" not in two


# --- several systems: who is merged by key, and who isn't ---------------------------------------------------
def test_reviewed_code_gets_no_extra_clause() -> None:
    assert _unkeyed(_project(), ["`id`"], COLS, ORDER) == ("", "")
    # a check is only told about when a pipeline keeps the rows in
    assert _unkeyed(_project(no_key=(("id", "`id` IS NULL"),)), ["`id`"], COLS, ORDER) == ("", "")


def test_rows_a_check_takes_out_pass_the_merge_one_by_one() -> None:
    p = _project(keep_null_keys=True, no_key=(("id", "`id` IS NULL"),))
    keyed, rest = _unkeyed(p, ["`id`"], COLS, ORDER)
    assert keyed == "\n  WHERE NOT (`id` IS NULL)"
    assert rest == f"\nUNION ALL\nSELECT {COLS} FROM u\nWHERE `id` IS NULL"


def test_rows_no_check_takes_out_stay_as_one_whole_row_for_a_key() -> None:
    keyed, rest = _unkeyed(_project(keep_null_keys=True), ["`id`"], COLS, ORDER)
    assert keyed == "\n  WHERE NOT (`id` IS NULL)"
    assert rest == (
        f"\nUNION ALL\nSELECT {COLS} FROM (\n  SELECT u.*, ROW_NUMBER() OVER (PARTITION BY `id` "
        f"ORDER BY {ORDER}) AS _gaia_rn\n  FROM u\n  WHERE (`id` IS NULL)\n) n WHERE _gaia_rn = 1"
    )


def test_two_keys_one_checked_and_a_rule_that_counts_blank_as_empty() -> None:
    blank = "COALESCE((`id` IS NULL OR trim(CAST(`id` AS STRING)) = ''), FALSE)"
    p = _project(TWO_KEYS, keep_null_keys=True, no_key=(("id", blank),))
    keyed, rest = _unkeyed(p, ["`co`", "`id`"], "`co`, `id`, `nm`, _source_system", ORDER)
    # a blank id has no key either, so it stays out of the merge as well
    assert keyed == f"\n  WHERE NOT (`co` IS NULL OR `id` IS NULL OR {blank})"
    one_by_one, whole = rest.split("\nUNION ALL\n")[1:]
    assert one_by_one == f"SELECT `co`, `id`, `nm`, _source_system FROM u\nWHERE {blank}"
    # no check takes out a row without a company code: one whole row for each (co, id) stays
    assert "PARTITION BY `co`, `id` ORDER BY" in whole
    assert f"WHERE (`co` IS NULL OR `id` IS NULL OR {blank}) AND NOT ({blank})" in whole


def test_every_key_checked_needs_no_whole_row_part() -> None:
    p = _project(TWO_KEYS, keep_null_keys=True, no_key=(("co", "`co` IS NULL"), ("id", "`id` IS NULL")))
    keyed, rest = _unkeyed(p, ["`co`", "`id`"], COLS, ORDER)
    assert keyed == "\n  WHERE NOT (`co` IS NULL OR `id` IS NULL)"
    assert rest == f"\nUNION ALL\nSELECT {COLS} FROM u\nWHERE `co` IS NULL OR `id` IS NULL"


def test_a_branch_of_a_union_knows_what_its_project_knows() -> None:
    p = _project(keep_null_keys=True, no_key=(("id", "`id` IS NULL"),))
    b = p.for_branch("erp", ["c.a.x"])
    assert (b.branch, b.sources, b.keep_null_keys, b.no_key) == ("erp", ["c.a.x"], True, p.no_key)
    assert _project().no_key == ()


# --- which rows a key check takes out -----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("action", "want"),
    [
        ("quarantine", [("co", "`co` IS NULL"), ("id", "`id` IS NULL")]),
        ("drop", [("co", "`co` IS NULL"), ("id", "`id` IS NULL")]),
        ("fail", [("co", "`co` IS NULL"), ("id", "`id` IS NULL")]),
        ("warn", []),  # the rows stay in the load, so they are not set apart
    ],
)
def test_the_key_check_says_which_rows_it_takes_out(action: str, want: list[tuple[str, str]]) -> None:
    g: Any = SimpleNamespace(
        cfg=SimpleNamespace(pipelines=SimpleNamespace(error_action=action)),
        store=SimpleNamespace(table_exists=lambda _t: False),
    )
    plan = SimpleNamespace(
        target_object="c.s.t",
        columns=[("co", "string", None), ("id", "string", None), ("nm", "string", None)],
    )
    t: Any = SimpleNamespace(plan=plan, project=_project(TWO_KEYS))
    exps, dataset_rules, no_key = expectations(g, t)
    assert [(e.name, e.action) for e in exps] == [("co_present", action), ("id_present", action)]
    assert dataset_rules == [] and no_key == want


# --- "$$" in a KPI's words ----------------------------------------------------------------------------------
KPI = {
    "kpi_id": "c.pos.txn:billed",
    "name": "Billed",
    "business_definition": "Total $$ billed, before refunds.",
    "expression_sql": "SUM(CASE WHEN NOTE <> '$$$' THEN AMT END)",
    "owner": "cfo",
    "certified_at": "2026-12-17T00:00:00",
    "dimensions_json": '[{"name": "tier", "expr": "TIER", "comment": "$ to $$$$"}]',
}
PLAIN = {**KPI, "kpi_id": "c.pos.txn:orders", "name": "Orders", "business_definition": "Orders: all of them.",
         "expression_sql": "COUNT(*)", "dimensions_json": "[]"}  # fmt: skip


def test_dollar_signs_in_a_kpi_are_written_so_the_metric_view_takes_them() -> None:
    text = build_yaml("c.pos.txn", [KPI, PLAIN])
    assert "$$" not in text
    stmt = create_statement(AssetRef.parse("c.m.v"), text)
    assert stmt.count("$$") == 2 and stmt.endswith("$$")  # only the two that wrap the YAML
    # and it reads back as the words that were certified, so nothing looks changed outside Gaia
    spec = yaml.safe_load(text)
    billed = next(m for m in spec["measures"] if m["name"] == "billed")
    assert billed["expr"] == KPI["expression_sql"]
    assert billed["comment"] == "Total $$ billed, before refunds. Certified 2026-12-17. Owner: cfo."
    assert entry_hash(billed) == entry_hash(measure_entry(KPI))
    assert spec["dimensions"] == [{"name": "tier", "expr": "TIER", "comment": "$ to $$$$"}]
    # the KPI next to it is written as it always was
    alone = build_yaml("c.pos.txn", [PLAIN])
    assert "comment: 'Orders: all of them. Certified 2026-12-17. Owner: cfo.'" in alone
    assert "comment: 'Orders: all of them. Certified 2026-12-17. Owner: cfo.'" in text


def test_a_metric_view_without_dollar_signs_is_byte_for_byte_what_it_was() -> None:
    kpis = [PLAIN, {**PLAIN, "name": "Refunds", "business_definition": "Costs $ 5 each.\nSecond line."}]
    spec = yaml.safe_load(build_yaml("c.pos.txn", kpis))
    assert build_yaml("c.pos.txn", kpis) == yaml.safe_dump(
        spec, sort_keys=False, allow_unicode=True, width=1000
    )
