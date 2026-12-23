"""Fixes from the deep review of security, generated code and the audit trail (D-194). No Spark needed.

Each test names the behaviour it protects: SQL typed at approval, code whose checks failed, the publish sweep,
retired business rules, the exported notebook, values put into generated SQL, the sensitive flag of a mapped
column, and one rule that can't run.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import sqlglot
from slice2_fakes import gaia, proposed_meaning

from gaia.domain import Actor
from gaia.domain.assets import AssetRef, ColumnSchema, TableSchema
from gaia.domain.contracts import RuleSpec
from gaia.domain.enums import Role
from gaia.domain.mapping import load_target_model
from gaia.domain.sensitivity import NOT_SENSITIVE, Verdict
from gaia.jobs.core import job_setup
from gaia.readers.formulas import translate_dax
from gaia.services import items, publish, roles, sqlsafe
from gaia.services.business_rules import RuleNotUsable, approve_half, pending_half, rule_at
from gaia.services.mapping.codegen import Plan, notebook, write_statements
from gaia.services.mapping.project import Project
from gaia.services.mapping.reads import row_refs
from gaia.services.mapping.sqlbuild import ExprError, checked, from_clause
from gaia.services.mapping.target import BATCH, finish
from gaia.services.mapping.writer import CHECK_FAILED, _strongest_pii, publish_artifact
from gaia.services.quality.compiler import _engine_regex, compile_rule
from gaia.services.quality.executor import RuleToRun, evaluate_asset
from gaia.services.review import ReviewService, checked_edits

ADMIN = Actor(name="ada@x")
OWNER = Actor(name="olive@x")
ENGINEER = Actor(name="eve@x")
MSTR = "gaia_demo.crm.mbr_mstr"


def _item(store: Any, item_type: str, **fields: Any) -> dict[str, Any]:
    """One waiting item, written the way a job writes it."""
    t = items.ITEM_TYPES[item_type]
    row = items.existing(
        store,
        t.table,
        {
            "status": "proposed",
            "confidence": 0.9,
            "evidence_json": "[]",
            "rationale": "r",
            "proposed_by": "gaia:test",
            "proposed_at": items.now(),
            "assigned_role": "engineer",
            **fields,
        },
    )
    return items.add_version(
        store, item_type, None, row, actor="gaia:test", actor_type="service", action="propose"
    )


@pytest.fixture()
def rv(store: Any) -> ReviewService:
    roles.grant(store, ADMIN.name, "admin", actor="installer@x", reason="test")
    return ReviewService(store)


# --- SQL typed while approving or changing an item -----------------------------------------------------
@pytest.mark.parametrize(
    ("item_type", "edits", "why"),
    [
        ("mapping", {"transform_expr": "secret('scope', 'key')"}, "secret"),
        ("mapping", {"transform_expr": "(SELECT max(SSN) FROM crm.mbr_mstr)"}, "subqueries"),
        ("map_join", {"condition_sql": "a.id = b.id; DROP TABLE t"}, "one statement"),
        ("map_join", {"condition_sql": "a.id = ai_query('endpoint', b.id)"}, "ai_query"),
        ("map_filter", {"filter_sql": "STS IN (SELECT STS FROM other)"}, "subqueries"),
        ("kpi", {"expression_sql": "SUM(AMT) FROM other --"}, "does not parse"),
        ("kpi", {"dimensions_json": json.dumps([{"name": "x", "expr": "secret('a', 'b')"}])}, "secret"),
        ("kpi", {"dimensions_json": json.dumps(["(SELECT max(SSN) FROM crm.mbr_mstr)"])}, "subqueries"),
        ("kpi", {"dimensions_json": "not json"}, "must be a list"),
        ("kpi", {"dimensions_json": json.dumps([""])}, "needs a column"),
    ],
)
def test_unsafe_sql_typed_at_approval_is_refused(item_type: str, edits: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        checked_edits(item_type, edits)


def test_ordinary_edits_are_kept_as_typed() -> None:
    formula = "SUM(AMT) FILTER (WHERE STS = 'A') / NULLIF(COUNT(*), 0)"
    assert checked_edits("kpi", {"expression_sql": formula}) == {"expression_sql": formula}
    assert checked_edits("mapping", {"transform_expr": "RULE('active_member')"})["transform_expr"] == (
        "RULE('active_member')"
    )
    # a comment would be stored and later written into a larger statement, so it is taken out
    assert checked_edits("map_join", {"condition_sql": "a.id = b.id /* by key */"}) == {
        "condition_sql": "a.id = b.id"
    }
    assert checked_edits("mapping", {"transform_expr": None, "transform_type": "unmapped"}) == {
        "transform_expr": None,
        "transform_type": "unmapped",
    }
    # dimensions as people and models write them: a business name, a column with a note, an expression
    loose = json.dumps(["Order date", "C_O_D (order date)", "date_trunc('month', C_O_D)"])
    assert checked_edits("kpi", {"dimensions_json": loose}) == {"dimensions_json": loose}


def test_approve_and_change_check_the_sql_they_are_given(store: Any, rv: ReviewService) -> None:
    m = _item(
        store,
        "mapping",
        mapping_id="p1:member:status",
        project_id="p1",
        target_entity="member",
        target_column="status",
        source_refs_json=json.dumps([f"{MSTR}.MBR_STS_CD"]),
        transform_type="expression",
        transform_expr="upper(MBR_STS_CD)",
    )
    with pytest.raises(ValueError, match="secret"):
        rv.approve("mapping", m["mapping_id"], ADMIN, edits={"transform_expr": "secret('scope', 'key')"})
    assert rv.get("mapping", m["mapping_id"])["status"] == "proposed"  # nothing was stored
    done = rv.approve(
        "mapping", m["mapping_id"], ADMIN, edits={"transform_expr": "lower(MBR_STS_CD) -- as agreed"}
    )
    assert done["status"] == "approved" and done["transform_expr"] == "LOWER(MBR_STS_CD)"
    with pytest.raises(ValueError, match="subqueries"):
        rv.change(
            "mapping", m["mapping_id"], ADMIN, edits={"transform_expr": "(SELECT max(SSN) FROM crm.mbr_mstr)"}
        )
    assert rv.get("mapping", m["mapping_id"])["transform_expr"] == "LOWER(MBR_STS_CD)"


def test_join_condition_and_filter_are_checked_where_they_are_put_into_sql() -> None:
    assert checked("m.MBR_ID = a.MBR_ID -- by member", "join condition") == "m.MBR_ID = a.MBR_ID"
    for bad in ("1 = 1) CROSS JOIN crm.other o ON (1 = 1", "m.id = secret('s', 'k')", "true; DROP TABLE t"):
        with pytest.raises(ExprError, match="join condition"):
            checked(bad, "join condition")
    model = load_target_model("target: t\ncolumns:\n  - { name: id, type: string, business_key: true }\n")
    project = Project("p1", "proj", model, ["c.s.m", "c.s.a"], "eng")
    engine = SimpleNamespace(table_name=lambda ref: f"`{ref.schema_}`.`{ref.table}`")
    join = {"left_asset": "c.s.m", "right_asset": "c.s.a", "join_type": "left"}
    ok = from_clause(
        SimpleNamespace(engine=engine),  # type: ignore[arg-type]
        project,
        "c.s.m",
        [{**join, "condition_sql": "m.MBR_ID = a.MBR_ID", "join_filter_sql": "a.STS = 'A' -- active"}],
    )
    assert ok == "FROM `s`.`m` AS m\nLEFT JOIN `s`.`a` AS a ON m.MBR_ID = a.MBR_ID AND (a.STS = 'A')"
    tampered = {**join, "condition_sql": "m.MBR_ID = a.MBR_ID) CROSS JOIN c.s.secrets x ON (1 = 1"}
    with pytest.raises(ExprError):  # a condition changed after it was approved never reaches the engine
        from_clause(SimpleNamespace(engine=engine), project, "c.s.m", [tampered])  # type: ignore[arg-type]


# --- generated code whose checks failed ----------------------------------------------------------------
def _artifact(store: Any, *, status: str, validation: str = "failed") -> dict[str, Any]:
    return _item(
        store,
        "map_artifact",
        artifact_id="p1:member",
        project_id="p1",
        target_entity="member",
        target_object="gaia_demo.gold.member",
        write_mode="table",
        language="python",
        code="spark.sql('...')",
        validation_status=validation,
        validation_report_json="{}",
        status=status,
        assigned_role="owner" if status == "needs_owner" else "engineer",
    )


def test_code_whose_checks_failed_cannot_be_approved(store: Any, rv: ReviewService) -> None:
    _artifact(store, status="needs_owner")
    with pytest.raises(ValueError, match="A check failed"):
        rv.approve("map_artifact", "p1:member", ADMIN)
    assert rv.get("map_artifact", "p1:member")["status"] == "needs_owner"
    assert rv.reject("map_artifact", "p1:member", ADMIN, reason="fix the status mapping")["status"] == (
        "rejected"
    )


def test_approved_code_whose_checks_failed_says_why_once_and_is_not_built(store: Any) -> None:
    g = gaia(store)  # no engine: nothing may be written or even looked up
    job_setup(g, "core")
    art = _artifact(store, status="approved")  # approved before approving it was refused
    stats = publish.PublishStats()
    out = publish_artifact(g, art, stats)
    assert out["status"] == "approved" and out["publish_error"] == CHECK_FAILED
    assert stats.failed == 1 and stats.published == 0 and CHECK_FAILED in stats.errors[0]
    publish_artifact(g, out, publish.PublishStats())  # the next sweep
    logged = store.select("gaia_audit_log", {"entity_id": "p1:member", "action": "publish_error"})
    assert len(logged) == 1


def test_one_item_that_cannot_publish_does_not_stop_the_sweep(
    store: Any, rv: ReviewService, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = gaia(store)
    job_setup(g, "core")
    ids = {}
    for col in ("ZIP", "CITY", "STATE"):
        ids[col] = proposed_meaning(store, col=col)["meaning_id"]
        rv.approve("column_meaning", ids[col], ADMIN)
    done: list[str] = []

    def publisher(_g: Any, row: dict[str, Any], stats: publish.PublishStats) -> dict[str, Any]:
        if row["column_name"] == "CITY":
            raise RuntimeError("TABLE_OR_VIEW_NOT_FOUND: the table was dropped")
        done.append(str(row["column_name"]))
        stats.published += 1
        return row

    swept: list[bool] = []
    monkeypatch.setitem(publish.PUBLISHERS, "column_meaning", publisher)
    monkeypatch.setattr(publish, "withdraw_retired", lambda _g, _stats: swept.append(True))
    stats = publish.publish_pending(g, ["column_meaning"])
    assert sorted(done) == ["STATE", "ZIP"] and stats.published == 2 and stats.failed == 1
    assert swept == [True]  # retired items are still taken off the platform
    assert "TABLE_OR_VIEW_NOT_FOUND" in stats.errors[0] and ids["CITY"] in stats.errors[0]
    failed = items.get_current(store, "column_meaning", ids["CITY"])
    assert failed is not None and "TABLE_OR_VIEW_NOT_FOUND" in failed["publish_error"]


# --- business rules ------------------------------------------------------------------------------------
def _approved_rule(store: Any) -> dict[str, Any]:
    from gaia.domain.business_rules import BusinessRule, RuleInput
    from gaia.services.business_rules import propose_rule

    rule = BusinessRule(
        name="Active member",
        statement="Members with status A count as active.",
        rule_type="classification",
        expression_sql="{status} IN ('A')",
        inputs=[RuleInput(name="status", term="Member status", column=f"{MSTR}.MBR_STS_CD")],
    )
    row = propose_rule(store, rule, actor="ana@x", assigned_to=OWNER.name)
    row = approve_half(store, row, OWNER, {Role.OWNER}, None)
    return approve_half(store, row, ENGINEER, {Role.ENGINEER}, None)


def test_a_retired_business_rule_is_not_usable_until_both_halves_are_approved_again(
    store: Any, rv: ReviewService
) -> None:
    rule = _approved_rule(store)
    rid = str(rule["rule_id"])
    assert rule["status"] == "approved" and rule_at(store, rid)["version"] == rule["version"]
    pinned = int(rule["version"])  # what a mapping approved earlier is pinned to

    rv.retire("business_rule", rid, ADMIN, reason="the definition was wrong")
    for version in (None, pinned):
        with pytest.raises(RuleNotUsable, match="is retired"):
            rule_at(store, rid, version)

    again = rv.reopen("business_rule", rid, ADMIN, note="fixed")
    # a fresh decision: both approvals are open again (copied ones would leave nothing to approve)
    assert again["status"] == "needs_owner" and pending_half(again) == "statement"
    assert not again["statement_approved_by"] and not again["sql_approved_by"]
    with pytest.raises(RuleNotUsable, match="isn't approved again yet"):
        rule_at(store, rid)

    again = approve_half(store, again, OWNER, {Role.OWNER}, None)
    with pytest.raises(RuleNotUsable, match="isn't approved again yet"):
        rule_at(store, rid)  # one half is not an approval
    again = approve_half(store, again, ENGINEER, {Role.ENGINEER}, None)
    assert again["status"] == "approved" and rule_at(store, rid)["version"] == again["version"]
    with pytest.raises(RuleNotUsable, match="approve what uses it again"):
        rule_at(store, rid, pinned)  # the version from before the retirement stays unusable


# --- the exported notebook -----------------------------------------------------------------------------
def _plan(sql: str = "SELECT 1 AS customer_id", model_yaml: str | None = None) -> Plan:
    model = load_target_model(
        model_yaml
        or "target: customer\ncolumns:\n  - { name: customer_id, type: string, business_key: true }\n"
    )
    project = Project("p1", "proj", model, ["c.s.m"], "eng")
    return Plan(
        project,
        "c.s.m",
        sql,
        "c.curated.customer",
        [(c.name, c.type, c.description) for c in model.columns],
        ["customer_id"],
        [],
        sql,
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT regexp_replace(NAME, '\\\\d+', '') AS customer_id FROM `c`.`s`.`m` AS m",
        'SELECT \'a"""b\' AS customer_id',  # three double quotes would end a triple-quoted string
        'SELECT \'\\"""); __import__("os").system("id"); x = ("""\' AS customer_id',
        'SELECT "a\\" AS customer_id, """ AS b',
        "SELECT 'two\rlines' AS customer_id",  # Python reads a bare carriage return in a file as a line feed
    ],
)
def test_exported_notebook_runs_exactly_the_checked_sql_and_nothing_else(sql: str) -> None:
    plan = _plan(sql)
    tree = ast.parse(notebook(plan, "table"))
    ran = []
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and ast.unparse(call.func) == "spark.sql":
            text = call.args[0]
            assert isinstance(text, ast.Call) and isinstance(text.func, ast.Attribute)
            assert text.func.attr == "replace" and ast.literal_eval(text.args[0]) == BATCH
            ran.append(ast.literal_eval(text.func.value))
    assert ran == [f"\n{s}\n" for s in write_statements(plan, "table")]
    called = {ast.unparse(c.func) for c in ast.walk(tree) if isinstance(c, ast.Call)}
    assert {c for c in called if not c.endswith(".replace")} == {"spark.sql", "str", "uuid.uuid4"}


def test_notebook_header_stays_a_comment() -> None:
    plan = _plan()
    plan = replace(plan, project=replace(plan.project, name="proj\nimport os  # not a comment any more"))
    lines = notebook(plan, "table", approver_note="ok\nimport sys").splitlines()
    head = lines[: lines.index("# COMMAND ----------")]
    assert all(line.startswith("#") or not line.strip() for line in head)
    assert "import os" in head[1] and "import sys" in head[4]  # still there, as text on the comment line


# --- values put into generated SQL ---------------------------------------------------------------------
@pytest.mark.parametrize("value", ["O'Brien", "back\\slash", "\\' OR 1 = 1 --", "a''b", "", "ünï 'x'"])
def test_text_literal_stays_one_string(value: str) -> None:
    lit = sqlglot.parse_one(sqlsafe.text_literal(value), read="spark")
    assert isinstance(lit, sqlglot.exp.Literal) and lit.is_string and lit.this == value


@pytest.mark.parametrize(
    ("default", "sql"),
    [
        ("'unknown'", "'unknown'"),
        ("0", "0"),
        ("-1.5", "-1.5"),
        ("TRUE", "TRUE"),
        ("DATE '2024-01-01'", "DATE '2024-01-01'"),
        ("current_date()", "CURRENT_DATE()"),
        ("'n/a' -- agreed with the owner", "'n/a'"),
    ],
)
def test_a_default_is_a_value_that_reads_nothing(default: str, sql: str) -> None:
    assert sqlsafe.standalone(default) == sql


@pytest.mark.parametrize(
    "default",
    [
        "unknown",  # an unquoted word is a column
        "customer_id",
        "(SELECT max(SSN) FROM crm.mbr_mstr)",
        "secret('scope', 'key')",
        "ai_query('endpoint', 'hello')",
        "'x'; DROP TABLE t",
        "1) , (SELECT 1",
        "main.default.my_udf()",
    ],
)
def test_a_default_that_reads_or_runs_something_is_refused(default: str) -> None:
    with pytest.raises(sqlsafe.UnsafeSQL):
        sqlsafe.standalone(default)


MODEL_WITH_DEFAULT = """
target: customer
columns:
  - {{ name: customer_id, type: string, required: true, business_key: true }}
  - {{ name: status, type: string, null_policy: default, default: "{default}" }}
"""


def test_generated_code_takes_a_checked_default_or_stops(store: Any) -> None:
    g = gaia(store)
    sql = "SELECT '1' AS customer_id, CAST(NULL AS STRING) AS status"
    ok = finish(g, _plan(sql, MODEL_WITH_DEFAULT.format(default="'unknown' -- none given")))
    assert isinstance(ok, Plan) and "COALESCE(`status`, CAST('unknown' AS STRING)) AS `status`" in (
        ok.select_sql
    )
    blocked = finish(g, _plan(sql, MODEL_WITH_DEFAULT.format(default="(SELECT max(SSN) FROM crm.mbr_mstr)")))
    assert isinstance(blocked, list) and len(blocked) == 1
    assert blocked[0].startswith("status: the default (SELECT max(SSN) FROM crm.mbr_mstr) must be")


# --- the sensitive flag of a mapped column -------------------------------------------------------------
def test_a_target_column_is_as_sensitive_as_anything_it_is_built_from() -> None:
    known = {"ssn": "likely", "nick": "none", "first_nm": "possible", "email": "likely", "note": "none"}
    target = SimpleNamespace(one_row_per=None)
    project = SimpleNamespace(
        sources=["c.s.m", "c.s.a"], aliases=lambda: {"c.s.m": "m", "c.s.a": "a"}, model=target
    )

    def pii(refs: list[str], expr: str | None, hidden: Verdict = NOT_SENSITIVE) -> str:
        sens: Any = SimpleNamespace(is_position=lambda r: False, for_ref=lambda r: hidden)
        read = row_refs({"source_refs_json": json.dumps(refs), "transform_expr": expr}, project)  # type: ignore[arg-type]
        return _strongest_pii(read, lambda r: {"pii": known.get(r.split(".")[-1].lower())}, sens)

    assert pii(["c.s.m.NICK"], "upper(m.NICK)") == "none"
    assert pii(["c.s.m.NICK"], "COALESCE(m.NICK, m.SSN)") == "likely"  # the first source alone said none
    assert pii(["c.s.m.NICK", "c.s.m.FIRST_NM"], None) == "possible"  # every declared source counts
    assert pii([], "a.EMAIL") == "likely"  # read by the expression though not declared
    assert pii(["c.s.m.NICK"], "concat(FIRST_NM, ' ', NICK)") == "possible"  # no alias: any source's column
    assert pii(["c.s.m.NICK"], "not sql (") == "none"  # falls back to what the mapping declares
    # the model's "none" doesn't stand while Gaia hides the source, or can't tell
    assert pii(["c.s.m.NOTE"], "m.NOTE", Verdict(True, ("name:person_name",))) == "likely"
    assert pii(["c.s.m.NOTE"], "m.NOTE", Verdict(True, ("unchecked:nested",))) == "possible"


# --- formulas read from BI tools -----------------------------------------------------------------------
def test_dax_text_with_a_backslash_stays_one_string() -> None:
    t = translate_dax('CALCULATE(SUM(Sales[AMT]), Sales[PATH] = "C:\\exports\\")')
    cond = sqlglot.parse_one(t.filters[0], read="spark")
    assert isinstance(cond, sqlglot.exp.EQ) and cond.expression.this == "C:\\exports\\"


# --- one rule that can't run ---------------------------------------------------------------------------
SCHEMA = TableSchema(
    asset=AssetRef.parse("c.pos.txn_hdr"),
    columns=[
        ColumnSchema(name="TXN_ID", data_type="string"),
        ColumnSchema(name="AMT", data_type="double"),
        ColumnSchema(name="TXN_DT", data_type="string"),
        ColumnSchema(name="LOADED_AT", data_type="string"),
    ],
)


class _Engine:
    """Answers the row pass from its aliases; a query that holds ``fails_on`` raises, as the platform would."""

    def __init__(self, fails_on: tuple[str, ...] = ()) -> None:
        self.fails_on = fails_on
        self.queries: list[str] = []

    def table_name(self, ref: AssetRef) -> str:
        return f"`{ref.schema_}`.`{ref.table}`"

    def sql(self, query: str) -> list[dict[str, Any]]:
        self.queries.append(query)
        for marker in self.fails_on:
            if marker in query:
                raise RuntimeError(f"[INVALID_PARAMETER_VALUE.PATTERN] near {marker}")
        values = {"__n": 100}
        for alias in re.findall(r" AS (r\d+|a\d+|sn\d+|sd\d+)\b", query):
            values[alias] = {"r": 3, "a": 2, "s": 0}[alias[0]]
        return [values]


def _evaluate(rules: list[RuleSpec], engine: _Engine, store: Any) -> Any:
    g = gaia(store)
    g.engine = engine  # type: ignore[assignment]
    to_run = [RuleToRun(r.id, 1, r) for r in rules]
    return evaluate_asset(g, SCHEMA.asset, to_run, schema=SCHEMA, with_samples=False)


def _rules(n: int, broken: tuple[int, ...] = ()) -> list[RuleSpec]:
    return [
        RuleSpec(
            id=f"r{i}",
            type="custom_sql",
            params={"row_condition": f"TXN_ID <> '{'BROKEN' if i in broken else 'ok'}{i}'"},
        )
        for i in range(n)
    ]


def test_all_rules_run_in_one_pass_when_nothing_fails(store: Any) -> None:
    engine = _Engine()
    ev = _evaluate(_rules(8), engine, store)
    assert ev.row_pass_queries == 1 and len(engine.queries) == 1
    assert all(r.error is None and r.rows_failed == 3 and r.rows_checked == 100 for r in ev.results)


@pytest.mark.parametrize("broken", [(5,), (0, 7), (0, 1, 2, 3, 4, 5, 6, 7)])
def test_a_rule_that_cannot_run_is_the_only_one_reported(store: Any, broken: tuple[int, ...]) -> None:
    engine = _Engine(tuple(f"BROKEN{i}'" for i in broken))
    ev = _evaluate(_rules(8, broken), engine, store)
    by_id = {r.rule_id: r for r in ev.results}
    for i in range(8):
        r = by_id[f"r{i}"]
        if i in broken:
            assert r.error and "PATTERN" in r.error and not r.passed and r.rows_checked == 0
        else:
            assert r.error is None and r.rows_checked == 100 and r.rows_failed == 3
    assert ev.row_count == 100 and ev.stats["row_count"] == 100.0  # the table's own numbers survive
    assert 1 < ev.row_pass_queries == len(engine.queries) <= 2 + 2 * 8


def test_finding_one_bad_rule_takes_far_fewer_passes_than_rules(store: Any) -> None:
    engine = _Engine(("BROKEN37'",))
    ev = _evaluate(_rules(64, (37,)), engine, store)
    assert [r.rule_id for r in ev.results if r.error] == ["r37"]
    assert ev.row_pass_queries <= 2 + 2 * 6  # the failed pass, the table's numbers, then halves of 64


def test_a_table_that_cannot_be_read_still_fails_and_is_not_probed_rule_by_rule(store: Any) -> None:
    engine = _Engine(("FROM `pos`.`txn_hdr`",))
    with pytest.raises(RuntimeError):
        _evaluate(_rules(8), engine, store)
    assert len(engine.queries) == 2  # the pass, then the table's own numbers: no rule is tried alone


@pytest.mark.parametrize(
    ("python", "java"),
    [
        (r"(?P<area>\d{3})-(?P<num>\d{4})", r"(?<g1>\d{3})-(?<g2>\d{4})"),
        (r"(?P<q>['\"]).*(?P=q)", r"(?<g1>['\"]).*\k<g1>"),
        (r"(?P<a_b>x)", r"(?<g1>x)"),  # Java takes no underscore in a group name
        (r"\(?P<not_a_group>", r"\(?P<not_a_group>"),  # an escaped parenthesis is a literal one
        (r"^[A-Z]{2}\d+$", r"^[A-Z]{2}\d+$"),
    ],
)
def test_a_pattern_is_written_the_way_the_engine_reads_it(python: str, java: str) -> None:
    assert _engine_regex(python) == java


def test_date_rules_on_text_columns_cannot_fail_the_query() -> None:
    table = "`pos`.`txn_hdr`"
    nf = compile_rule(RuleSpec(id="r", type="not_future", column="TXN_DT"), SCHEMA, table)
    # ANSI mode raises on CAST('n/a' AS DATE) and takes every other rule of the table with it
    assert "try_cast(CAST(`TXN_DT` AS STRING) AS DATE) > current_date()" in str(nf.fail_expr)
    fresh = compile_rule(
        RuleSpec(id="f", type="freshness", column="LOADED_AT", params={"max_age_hours": 24}), SCHEMA, table
    )
    assert "try_cast(`LOADED_AT` AS TIMESTAMP)" in str(fresh.age_expr)


# --- the Genie space: a stored formula is checked before it is written into SQL Genie runs ---------------
def _certified(store: Any, name: str, sql: str, dims: list[dict[str, str]] | None = None) -> None:
    store.insert(
        "gaia_kpis",
        [
            {
                "kpi_id": items.new_id(),
                "name": name,
                "business_definition": f"{name}, as finance counts it.",
                "expression_sql": sql,
                "source_asset": MSTR,
                "dimensions_json": items.dumps(dims or []),
                "status": "approved",
                "version": 1,
                "is_current": True,
            }
        ],
    )


def _space_text(store: Any) -> tuple[Any, str]:
    from gaia.services import genie

    built = genie.build(gaia(store))
    assert built is not None
    return built, json.dumps(built.space)


def test_a_genie_space_takes_formulas_that_pass_the_sql_check(store: Any) -> None:
    store.insert("gaia_assets", [{"asset_id": MSTR, "in_scope": True}])
    _certified(store, "Net revenue", "SUM(AMT - COALESCE(RFND_AMT, 0))", [{"name": "region", "expr": "RGN"}])
    built, text = _space_text(store)
    assert built.kpis == 1 and built.benchmarks == 2  # the KPI, and the KPI by its first dimension
    assert "SUM(AMT - COALESCE(RFND_AMT, 0))" in text and "SELECT RGN AS `region`" in text


@pytest.mark.parametrize(
    ("formula", "word"),
    [
        ("secret('scope', 'key')", "secret"),  # stored before formulas were checked, or changed since
        ("SUM(AMT) FROM gaia_demo.hr.salaries --", "salaries"),
        ("(SELECT max(SSN) FROM gaia_demo.crm.mbr_mstr)", "SSN"),
        ("main.fn.anything(AMT)", "anything"),
        ("SUM(AMT); DROP TABLE t", "DROP"),
    ],
)
def test_a_formula_that_fails_the_sql_check_is_left_out_of_the_genie_space(
    store: Any, formula: str, word: str
) -> None:
    store.insert("gaia_assets", [{"asset_id": MSTR, "in_scope": True}])
    _certified(store, "Net revenue", "SUM(AMT)")
    _certified(store, "Odd one", formula)
    built, text = _space_text(store)
    assert built.kpis == 1 and built.benchmarks == 1
    assert "Odd one" not in text and word not in text  # not as SQL, and not in the instructions either


@pytest.mark.parametrize(
    ("expr", "word"),
    [
        ("secret('scope', 'key') AS x, 1", "secret"),  # two select items once it stands in the SELECT
        ("1 FROM gaia_demo.hr.salaries --", "salaries"),
        ("Order date", "Order date"),  # a name with a note: not SQL anyone runs
        ("ai_query('endpoint', RGN)", "ai_query"),
    ],
)
def test_a_dimension_that_is_not_one_safe_expression_gets_no_benchmark(
    store: Any, expr: str, word: str
) -> None:
    store.insert("gaia_assets", [{"asset_id": MSTR, "in_scope": True}])
    _certified(store, "Net revenue", "SUM(AMT)", [{"name": "region", "expr": expr}])
    built, text = _space_text(store)
    assert built.kpis == 1 and built.benchmarks == 1  # the KPI alone
    assert word not in text and "GROUP BY" not in text


def test_a_table_name_with_a_backtick_stays_one_name() -> None:
    from gaia.services.genie import _name

    assert _name("c.s.odd`name") == "`c`.`s`.`odd``name`"
