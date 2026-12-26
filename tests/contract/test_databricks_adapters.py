"""Databricks adapters against recorded responses (no workspace) and against local Delta (engine, publisher).

What these cannot prove, and the live checklist in docs/INSTALL_DATABRICKS.md covers: the exact output of
``system`` tables and ``DESCRIBE ... AS JSON`` on a real workspace, and model endpoint behaviour.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from gaia.adapters.base import ContextCollector, Engine, Publisher, Runtime, StateStore
from gaia.adapters.databricks import (
    DatabricksContextCollector,
    DatabricksEngine,
    DatabricksPublisher,
    DatabricksRuntime,
    DeltaStateStore,
    WarehouseRunner,
)
from gaia.adapters.databricks.sql import split_statements, string_literal
from gaia.domain import AssetRef, Scope
from gaia.llm.backends.databricks import DatabricksBackend


class FakeRunner:
    """Answers SQL by the first matching regex; records every statement and its parameters."""

    def __init__(self, answers: list[tuple[str, Any]] | None = None) -> None:
        self.answers = answers or []
        self.log: list[tuple[str, dict[str, Any] | None]] = []

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.log.append((sql, dict(params) if params else None))
        for pattern, answer in self.answers:
            if re.search(pattern, sql, re.S):
                if isinstance(answer, Exception):
                    raise answer
                return answer(sql, params) if callable(answer) else answer
        return []

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> int:
        self.query(sql, params)
        return 1


ASSET = AssetRef.parse("main.crm.mbr_mstr")

DESCRIBE_ROWS = [
    {"col_name": "MBR_ID", "data_type": "string", "comment": "Member ID: the member's key"},
    {"col_name": "ZIP", "data_type": "string", "comment": None},
    {"col_name": "", "data_type": "", "comment": ""},
    {"col_name": "# Detailed Table Information", "data_type": "", "comment": ""},
    {"col_name": "Owner", "data_type": "crm-stewards@x.example", "comment": ""},
    {"col_name": "Comment", "data_type": "Members", "comment": ""},
]


def test_protocols() -> None:
    r = FakeRunner()
    assert isinstance(DeltaStateStore(r, "c", "s"), StateStore)
    assert isinstance(DatabricksEngine(r), Engine)
    assert isinstance(DatabricksContextCollector(r), ContextCollector)
    assert isinstance(DatabricksPublisher(r), Publisher)
    assert isinstance(DatabricksRuntime(SimpleNamespace()), Runtime)


def test_split_statements_and_literals() -> None:
    script = "CREATE TABLE a (x STRING); -- c;omment\nINSERT INTO a VALUES ('a;b', \"c;d\");\nSELECT $$x;y$$"
    assert list(split_statements(script)) == [
        "CREATE TABLE a (x STRING)",
        "INSERT INTO a VALUES ('a;b', \"c;d\")",
        "SELECT $$x;y$$",
    ]
    assert string_literal("it's a \\ test") == "'it\\'s a \\\\ test'"


def test_list_assets_filters_scope_and_gaia_schema() -> None:
    rows = [
        {"table_catalog": "main", "table_schema": "crm", "table_name": "mbr_mstr"},
        {"table_catalog": "main", "table_schema": "gaia", "table_name": "gaia_runs"},
        {"table_catalog": "main", "table_schema": "tmp", "table_name": "scratch"},
        {"table_catalog": "main", "table_schema": "crm", "table_name": "__staging_1_mbr_key_check"},
    ]
    r = FakeRunner([(r"information_schema\.tables", rows)])
    c = DatabricksContextCollector(r, exclude_schemas=["main.gaia"])
    got = c.list_assets(Scope(include=["main.*"], exclude=["main.tmp.*"]))
    assert [a.asset_id for a in got] == ["main.crm.mbr_mstr"]
    assert "lower(table_catalog) IN ('main')" in r.log[0][0]


def test_describe_reads_columns_owner_comment_and_tags() -> None:
    r = FakeRunner(
        [
            (r"DESCRIBE TABLE EXTENDED", DESCRIBE_ROWS),
            (r"table_tags", [{"tag_name": "domain", "tag_value": "crm"}]),
            (r"column_tags", [{"column_name": "ZIP", "tag_name": "pii", "tag_value": ""}]),
        ]
    )
    s = DatabricksContextCollector(r).describe(ASSET)
    assert [c.name for c in s.columns] == ["MBR_ID", "ZIP"]
    assert s.owner == "crm-stewards@x.example" and s.comment == "Members"
    assert s.column("ZIP").tags == {"pii": ""} and s.tags == {"domain": "crm"}
    assert s.column("MBR_ID").comment == "Member ID: the member's key"


def test_query_history_drops_redacted_and_own_statements() -> None:
    rows = [
        {
            "statement_text": "SELECT sum(amt) AS revenue FROM main.crm.mbr_mstr",
            "executed_by": "a@x",
            "start_time": "t",
        },
        {"statement_text": "<REDACTED>", "executed_by": "b@x", "start_time": "t"},
    ]
    r = FakeRunner([(r"system\.query\.history", rows)])
    got = DatabricksContextCollector(r, exclude_principals=["gaia-sp"]).query_history(ASSET, 30)
    assert [q.executed_by for q in got] == ["a@x"]
    sql, params = r.log[0]
    assert "executed_by NOT IN (:x0)" in sql and params["x0"] == "gaia-sp"
    assert params["needle"] == "crm.mbr_mstr"


def test_query_history_from_a_stand_in_table_and_it_is_not_an_asset() -> None:
    hist = [{"statement_text": "SELECT 1 FROM crm.mbr_mstr", "executed_by": "a", "start_time": None}]
    tables = [
        {"table_catalog": "dev_demo", "table_schema": "crm", "table_name": "mbr_mstr"},
        {"table_catalog": "dev_demo", "table_schema": "raw", "table_name": "query_history"},
    ]
    r = FakeRunner(
        [(r"FROM `dev_demo`\.`raw`\.`query_history`", hist), (r"information_schema\.tables", tables)]
    )
    c = DatabricksContextCollector(r, history_table="dev_demo.raw.query_history")
    assert [q.statement_text for q in c.query_history(ASSET, 30)] == ["SELECT 1 FROM crm.mbr_mstr"]
    assert all("system.query.history" not in sql for sql, _ in r.log)
    assert [a.asset_id for a in c.list_assets(Scope(include=["dev_demo.*"]))] == ["dev_demo.crm.mbr_mstr"]


def test_query_history_unreadable_is_empty() -> None:
    r = FakeRunner([(r"system\.query\.history", PermissionError("INSUFFICIENT_PERMISSIONS"))])
    assert DatabricksContextCollector(r).query_history(ASSET, 30) == []


def test_lineage_walks_hops_and_reads_column_edges() -> None:
    def tables(sql: str, _p: Any) -> list[dict[str, str]]:
        edges = [("main.raw.m", "main.crm.mbr_mstr"), ("main.crm.mbr_mstr", "main.gold.members")]
        return [{"s": s, "t": t} for s, t in edges]

    cols = [{"sa": "main.raw.m", "sc": "id", "ta": "main.crm.mbr_mstr", "tc": "MBR_ID"}]
    r = FakeRunner([(r"table_lineage", tables), (r"column_lineage", cols)])
    lin = DatabricksContextCollector(r).lineage(ASSET, hops=2)
    assert lin.upstream_tables == ["main.raw.m"] and lin.downstream_tables == ["main.gold.members"]
    assert lin.column_edges[0].target_column == "MBR_ID"


def test_a_page_asks_for_the_tables_beside_it_in_one_statement() -> None:
    edges = [
        ("main.raw.m", "main.crm.mbr_mstr"),
        ("main.crm.mbr_mstr", "main.gold.members"),
        ("x.y.z", "x.y.w"),
    ]
    r = FakeRunner([(r"table_lineage", [{"s": s, "t": t} for s, t in edges])])
    c = DatabricksContextCollector(r)
    lin, full = c.tables_beside(ASSET), c.lineage(ASSET)
    assert (lin.upstream_tables, lin.downstream_tables) == (["main.raw.m"], ["main.gold.members"])
    assert (full.upstream_tables, full.downstream_tables) == (lin.upstream_tables, lin.downstream_tables)
    assert sum("column_lineage" in sql for sql, _ in r.log) == 1 and len(r.log) == 3  # the page's was one
    assert (
        DatabricksContextCollector(FakeRunner([(r"table_lineage", Exception("no"))]))
        .tables_beside(ASSET)
        .unread
    )


def test_columns_are_one_statement() -> None:
    r = FakeRunner([(r"DESCRIBE", DESCRIBE_ROWS)])
    assert DatabricksContextCollector(r).columns(ASSET) == {"MBR_ID": "string", "ZIP": "string"}
    assert len(r.log) == 1


def test_publisher_comment_sql_is_escaped_and_view_fallback() -> None:
    r = FakeRunner([(r"ALTER TABLE .* ALTER COLUMN", Exception("[EXPECT_TABLE_NOT_VIEW] is a view"))])
    DatabricksPublisher(r).set_column_comment(ASSET, "ZIP", "Member's ZIP")
    assert r.log[-1][0] == "COMMENT ON COLUMN `main`.`crm`.`mbr_mstr`.`ZIP` IS 'Member\\'s ZIP'"


def test_publisher_metric_view_roundtrip() -> None:
    yaml_text = "version: 1.1\nsource: main.pos.txn\nmeasures:\n  - name: revenue\n    expr: SUM(AMT)\n"
    doc = {"table_name": "txn_metrics", "type": "METRIC_VIEW", "view_text": yaml_text}
    r = FakeRunner(
        [
            (r"DESCRIBE TABLE EXTENDED .* AS JSON", [{"json_metadata": json.dumps(doc)}]),
            (r"SELECT MEASURE\(`revenue`\)", [{"v": 12.5}]),
            (
                r"METRIC_VIEW",
                [{"table_catalog": "main", "table_schema": "metrics", "table_name": "txn_metrics"}],
            ),
        ]
    )
    p = DatabricksPublisher(r, metric_view_schemas=["main.metrics"])
    view = AssetRef.parse("main.metrics.txn_metrics")
    p.create_metric_view(view, yaml_text)
    assert r.log[0][0].startswith(
        "CREATE OR REPLACE VIEW `main`.`metrics`.`txn_metrics` WITH METRICS LANGUAGE YAML"
    )
    assert p.get_metric_view(view) == yaml_text.strip()
    assert p.measure_value(view, "revenue") == 12.5
    assert [v.asset_id for v in p.list_metric_views()] == ["main.metrics.txn_metrics"]
    with pytest.raises(ValueError):
        p.create_metric_view(view, "x: $$")


def test_publisher_takes_a_metric_view_whose_kpi_text_has_dollar_signs() -> None:
    """D-199: "$$" in a KPI's definition stopped every KPI on its table, with "metric view YAML cannot contain
    $$". Gaia now writes it so the YAML holds none, and it reads back as the same words."""
    import yaml

    from gaia.services.semantics.metricview import build_yaml

    kpi = {
        "kpi_id": "main.pos.txn:billed",
        "name": "Billed",
        "business_definition": "Total $$ billed.",
        "expression_sql": "SUM(AMT)",
        "owner": "cfo",
        "certified_at": "2026-12-17T00:00:00",
        "dimensions_json": "[]",
    }
    r = FakeRunner()
    view = AssetRef.parse("main.metrics.txn_metrics")
    DatabricksPublisher(r, metric_view_schemas=["main.metrics"]).create_metric_view(
        view, build_yaml("main.pos.txn", [kpi])
    )
    stmt = r.log[0][0]
    assert stmt.count("$$") == 2 and stmt.rstrip().endswith("$$")
    assert list(split_statements(stmt + ";\nSELECT 1")) == [stmt, "SELECT 1"]  # one statement in a script
    measure = yaml.safe_load(stmt.split("$$")[1])["measures"][0]
    assert measure["comment"] == "Total $$ billed. Certified 2026-12-17. Owner: cfo."


def test_publisher_missing_metric_view_is_none() -> None:
    r = FakeRunner([(r"AS JSON", Exception("[TABLE_OR_VIEW_NOT_FOUND] no such view"))])
    assert DatabricksPublisher(r).get_metric_view(AssetRef.parse("main.m.v")) is None


def test_runtime_triggers_job_by_name() -> None:
    calls: list[Any] = []
    jobs = SimpleNamespace(
        list=lambda name=None: (
            [SimpleNamespace(job_id=7)]
            if name == "gaia-core-publish"
            else [SimpleNamespace(job_id=8, settings=SimpleNamespace(name="[dev ana] gaia-dq-draft"))]
            if name is None
            else []
        ),
        run_now=lambda job_id, job_parameters: (
            calls.append((job_id, job_parameters)) or SimpleNamespace(run_id=99)
        ),
    )
    me = SimpleNamespace(
        user_name="sp-123", display_name="GAIA", id="1", groups=[SimpleNamespace(display="admins")]
    )
    w = SimpleNamespace(jobs=jobs, current_user=SimpleNamespace(me=lambda: me))
    rt = DatabricksRuntime(w)
    assert rt.current_principal() == "sp-123" and rt.current_groups() == ["admins"]
    assert rt.trigger_job("gaia-core-publish", {"x": "1"}) == "99" and calls == [(7, {"x": "1"})]
    assert rt.trigger_job("gaia-dq-draft") == "99" and calls[-1] == (8, None)  # dev-mode prefix
    assert rt.trigger_job("missing") is None


def test_runtime_sees_a_run_that_is_waiting_to_start() -> None:
    from enum import Enum

    class Life(Enum):
        QUEUED = "QUEUED"
        RUNNING = "RUNNING"

    active: list[Any] = []
    jobs = SimpleNamespace(
        list=lambda name=None: [SimpleNamespace(job_id=7)] if name == "gaia-core-publish" else [],
        list_runs=lambda job_id, active_only: iter(active),
    )
    rt = DatabricksRuntime(SimpleNamespace(jobs=jobs))
    assert rt.job_waiting("gaia-core-publish") is False and rt.job_waiting("missing") is False
    active.append(SimpleNamespace(state=SimpleNamespace(life_cycle_state=Life.RUNNING)))
    assert rt.job_waiting("gaia-core-publish") is False  # it may have read already
    active.append(SimpleNamespace(state=SimpleNamespace(life_cycle_state=Life.QUEUED)))
    assert rt.job_waiting("gaia-core-publish") is True
    active[:] = [SimpleNamespace(state=SimpleNamespace(life_cycle_state="PENDING"))]
    assert rt.job_waiting("gaia-core-publish") is True


class FakeApi:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.bodies: list[tuple[str, dict[str, Any]]] = []

    def do(self, method: str, path: str, body: dict[str, Any]) -> Any:
        self.bodies.append((path, body))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_llm_backend_chat_retries_rate_limit_and_reads_usage() -> None:
    api = FakeApi(
        [
            Exception("429 REQUEST_LIMIT_EXCEEDED"),
            {
                "choices": [{"message": {"content": '{"a": 1}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                "model": "m",
            },
        ]
    )
    b = DatabricksBackend(
        SimpleNamespace(api_client=api), "chat-ep", "emb-ep", response_format="json_schema", backoff_s=0
    )
    res = b.chat(
        purpose="column_meanings", system="s", user="u", json_schema={"type": "object"}, max_tokens=100
    )
    assert (res.text, res.input_tokens, res.output_tokens, res.model) == ('{"a": 1}', 10, 3, "m")
    path, body = api.bodies[-1]
    assert path == "/serving-endpoints/chat-ep/invocations"
    assert body["response_format"]["type"] == "json_schema" and body["temperature"] == 0.0


def test_llm_backend_embeddings_batched_in_order() -> None:
    texts = [f"t{i}" for i in range(18)]

    def answer(n: int, offset: int) -> dict[str, Any]:
        return {"data": [{"index": i, "embedding": [float(offset + i)]} for i in reversed(range(n))]}

    api = FakeApi(
        [answer(8, 0), answer(8, 8), answer(2, 16)]
    )  # small requests: a bigger one is refused (D-251)
    vecs = DatabricksBackend(SimpleNamespace(api_client=api), "c", "e").embed(texts)
    assert [v[0] for v in vecs] == [float(i) for i in range(18)]


def test_llm_backend_needs_endpoints() -> None:
    with pytest.raises(ValueError):
        DatabricksBackend(SimpleNamespace(), "")
    with pytest.raises(RuntimeError):
        DatabricksBackend(SimpleNamespace(), "c").embed(["x"])


def test_warehouse_runner_uses_user_token() -> None:
    seen: dict[str, Any] = {}

    class Cur:
        description = (("v",),)

        def __enter__(self) -> Cur:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def execute(self, sql: str, params: Any) -> None:
            seen["sql"], seen["params"] = sql, params

        def fetchall(self) -> list[tuple[int]]:
            return [(1,)]

    def connect(**kw: Any) -> Any:
        seen.update(kw)
        return SimpleNamespace(cursor=Cur, close=lambda: None)

    r = WarehouseRunner(
        "https://adb-1.azuredatabricks.net/", "/sql/1.0/warehouses/abc", "user-tok", connect=connect
    )
    assert r.query("SELECT :x AS v", {"x": 1}) == [{"v": 1}]
    assert seen["server_hostname"] == "adb-1.azuredatabricks.net" and seen["access_token"] == "user-tok"
    assert seen["params"] == {"x": 1}


def test_maps_and_lists_from_the_warehouse_are_as_in_spark() -> None:
    """The connector returns a MAP as a list of pairs and an ARRAY as a numpy array. DESCRIBE HISTORY has one, read after every table Gaia writes."""

    class Cur:
        description = (
            ("operation", "string"),
            ("operationMetrics", "map"),
            ("tags", "array"),
            ("s", "struct"),
        )

        def __enter__(self) -> Cur:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def execute(self, sql: str, params: Any) -> None:
            return None

        def fetchall(self) -> list[Any]:
            def arr(*x: Any) -> Any:
                return np.array(x, dtype=object)

            return [
                ("CTAS", [("numOutputRows", "7")], arr("a", None, date(2024, 1, 2)), {"in": arr("x", "y")}),
                ("CTAS", None, None, None),
            ]

    r = WarehouseRunner(
        "h", "/p", "tok", connect=lambda **kw: SimpleNamespace(cursor=Cur, close=lambda: None)
    )
    assert r.query("DESCRIBE HISTORY t") == [
        {
            "operation": "CTAS",
            "operationMetrics": {"numOutputRows": "7"},
            "tags": ["a", None, "2024-01-02"],
            "s": {"in": ["x", "y"]},
        },
        {"operation": "CTAS", "operationMetrics": None, "tags": None, "s": None},
    ]


# --- local Delta ---------------------------------------------------------------------------------------
class LocalDeltaRunner:
    """SparkRunner for open-source Delta, which can't ``CREATE OR REPLACE TABLE ... AS`` with Spark's in-memory
    catalog ("does not support truncate in batch mode"); Databricks can. Only that statement is translated."""

    _REPLACE = re.compile(r"^CREATE OR REPLACE TABLE (\S+) AS ", re.S)

    def __init__(self, spark: Any) -> None:
        from gaia.adapters.databricks import SparkRunner

        self.inner = SparkRunner(spark)

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        m = self._REPLACE.match(sql)
        if m:
            self.inner.query(f"DROP TABLE IF EXISTS {m.group(1)}")
            sql = f"CREATE TABLE {m.group(1)} AS " + sql[m.end() :]
        return self.inner.query(sql, params)

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> int:
        rows = self.query(sql, params)
        return int(rows[0]["num_affected_rows"]) if rows and "num_affected_rows" in rows[0] else -1


@pytest.fixture()
def delta_runner():
    from gaia.adapters.local.engine import delta_jars, get_spark

    if not delta_jars():
        pytest.skip("Delta jars not downloaded (make jars)")
    return LocalDeltaRunner(get_spark())


@pytest.mark.spark
def test_engine_write_modes_on_delta(delta_runner) -> None:
    schema = f"gaia_tgt_{uuid.uuid4().hex[:6]}"
    eng = DatabricksEngine(delta_runner)
    tgt = AssetRef(catalog="spark_catalog", schema_=schema, table="member")
    assert not eng.table_exists(tgt)
    eng.write_target(tgt, "SELECT 1 AS id, 'a' AS name UNION ALL SELECT 2, 'b'", "merge", ["id"])
    assert eng.table_exists(tgt)
    eng.write_target(tgt, "SELECT 2 AS id, 'B' AS name UNION ALL SELECT 3, 'c'", "merge", ["id"])
    got = eng.sql(f"SELECT id, name FROM {eng.table_name(tgt)} ORDER BY id")
    assert got == [{"id": 1, "name": "a"}, {"id": 2, "name": "B"}, {"id": 3, "name": "c"}]
    eng.write_target(tgt, "SELECT 9 AS id, 'z' AS name", "table", [])
    assert eng.sql(f"SELECT count(*) AS n FROM {eng.table_name(tgt)}") == [{"n": 1}]
    view = AssetRef(catalog="spark_catalog", schema_=schema, table="member_v")
    eng.write_target(view, f"SELECT * FROM {eng.table_name(tgt)}", "view", [])
    assert eng.table_exists(view)
    # a corrected copy is altered in place: replacing it would drop who may read it (D-209)
    copy = AssetRef(catalog="spark_catalog", schema_=schema, table="member_c")
    assert eng.write_view(copy, f"SELECT id FROM {eng.table_name(tgt)}", comment="it's Gaia's") is True
    assert eng.write_view(copy, f"SELECT id, name FROM {eng.table_name(tgt)}") is False
    assert eng.sql(f"SELECT * FROM {eng.table_name(copy)}") == [{"id": 9, "name": "z"}]


@pytest.mark.spark
def test_publisher_comments_on_delta(delta_runner) -> None:
    schema = f"gaia_pub_{uuid.uuid4().hex[:6]}"
    delta_runner.execute(f"CREATE SCHEMA spark_catalog.{schema}")
    delta_runner.execute(f"CREATE TABLE spark_catalog.{schema}.t (ZIP STRING, AMT DOUBLE)")
    t = AssetRef(catalog="spark_catalog", schema_=schema, table="t")
    p = DatabricksPublisher(delta_runner)
    assert p.get_column_comment(t, "ZIP") is None
    p.set_column_comment(t, "ZIP", "ZIP Code: the member's postal code; it's 5 digits \\ text")
    assert p.get_column_comment(t, "zip") == "ZIP Code: the member's postal code; it's 5 digits \\ text"
    p.set_table_comment(t, "Members")
    assert p.get_table_comment(t) == "Members"
    assert p.get_column_tags(t, "ZIP") == {}  # no information_schema locally: tags read as none
    p.last_changed_by(t, "ZIP")  # Delta history is readable (user name is empty locally)
    c = DatabricksContextCollector(delta_runner).describe(t)
    assert c.column("ZIP").comment.startswith("ZIP Code") and c.comment == "Members"


def test_keys_sql() -> None:
    fk = {"name": "fk1", "rc": "main", "rs": "erp", "rt": "cust"}
    r = FakeRunner(
        [
            (
                r"referential_constraints",
                [{**fk, "col": "CO", "rcol": "CO"}, {**fk, "col": "CUST_NO", "rcol": "NO"}],
            ),
            (r"PRIMARY KEY' ", [{"name": "pk1", "col": "MBR_ID"}]),
            (
                r"is_nullable",
                [
                    {"column_name": "MBR_ID", "is_nullable": "YES"},
                    {"column_name": "CO", "is_nullable": "NO"},
                ],
            ),
        ]
    )
    assert DatabricksContextCollector(r).foreign_keys(ASSET) == [
        ("fk1", ["CO", "CUST_NO"], "main.erp.cust", ["CO", "NO"])
    ]
    p = DatabricksPublisher(r)
    assert p.get_primary_key(ASSET) == ("pk1", ["MBR_ID"])
    assert p.nullable_columns(ASSET, ["MBR_ID", "CO"]) == ["MBR_ID"]
    r.log.clear()
    p.set_not_null(ASSET, "MBR_ID", True)
    p.add_primary_key(ASSET, "gaia_pk_mbr_mstr", ["MBR_ID"])
    p.add_foreign_key(ASSET, "gaia_fk_x", ["CUST_NO"], AssetRef.parse("main.erp.cust"), ["NO"])
    p.drop_constraint(ASSET, "gaia_fk_x")
    t = "ALTER TABLE `main`.`crm`.`mbr_mstr`"
    assert [s for s, _ in r.log] == [
        f"{t} ALTER COLUMN `MBR_ID` SET NOT NULL",
        f"{t} ADD CONSTRAINT `gaia_pk_mbr_mstr` PRIMARY KEY (`MBR_ID`)",
        f"{t} ADD CONSTRAINT `gaia_fk_x` FOREIGN KEY (`CUST_NO`) REFERENCES `main`.`erp`.`cust` (`NO`)",
        f"{t} DROP CONSTRAINT IF EXISTS `gaia_fk_x` RESTRICT",
    ]


def test_last_run_prefers_the_run_that_is_going(monkeypatch) -> None:
    from types import SimpleNamespace as NS

    from gaia.adapters.databricks.runtime import DatabricksRuntime

    monkeypatch.setenv("GAIA_JOB_GAIA_CORE_SETUP", "5")

    def run(i: int, life: str, result: str | None = None) -> Any:
        state = NS(
            life_cycle_state=NS(value=life), result_state=result and NS(value=result), state_message="why"
        )
        return NS(run_id=i, state=state, start_time=1_700_000_000_000)

    runs = [run(9, "SKIPPED"), run(8, "RUNNING")]
    w = NS(
        jobs=NS(
            list_runs=lambda job_id, active_only=False, limit=None: iter(
                [r for r in runs if not active_only or r.state.life_cycle_state.value == "RUNNING"]
            ),
            get_run=lambda run_id: next(r for r in runs if r.run_id == run_id),
        )
    )
    now = DatabricksRuntime(w).last_run("gaia-core-setup")
    assert now is not None and (now["run_id"], now["state"]) == ("8", "running")
    assert now["started_at"].year == 2023
    runs[:] = [run(8, "TERMINATED", "FAILED")]
    now = DatabricksRuntime(w).last_run("gaia-core-setup")
    assert now is not None and (now["state"], now["detail"]) == ("failed", "why")
    runs.clear()
    assert DatabricksRuntime(w).last_run("gaia-core-setup") is None


def test_a_paused_account_says_so_when_a_job_is_started() -> None:
    def run_now(**_: object) -> None:
        raise RuntimeError("Triggering new runs for organization 123 is currently disabled temporarily.")

    jobs = SimpleNamespace(list=lambda name=None: [SimpleNamespace(job_id=7, settings=None)], run_now=run_now)
    from gaia.adapters.databricks.runtime import JobsPaused

    with pytest.raises(JobsPaused, match="isn't starting new jobs"):
        DatabricksRuntime(SimpleNamespace(jobs=jobs)).trigger_job("gaia-dq-run")


def test_column_comments_go_in_one_statement_and_one_by_one_where_databricks_refuses_that() -> None:
    from gaia.adapters.databricks.catalog import DatabricksPublisher

    asset = AssetRef.parse("c.s.t")
    r = FakeRunner()
    assert DatabricksPublisher(r).set_column_comments(asset, {"a": "One", "b": "It's two"}) == {}
    ((sql, _),) = r.log
    assert sql.startswith("ALTER TABLE `c`.`s`.`t` ALTER COLUMN `a` COMMENT ") and ", `b` COMMENT " in sql
    r = FakeRunner(
        [
            (r", `b` COMMENT", RuntimeError("expects a table but c.s.t is a view")),
            (r"`b`", RuntimeError("no")),
        ]
    )
    failed = DatabricksPublisher(r).set_column_comments(asset, {"a": "One", "b": "Two"})
    assert list(failed) == ["b"] and len(r.log) == 3


def test_tags_are_taken_off_by_name() -> None:
    r = FakeRunner()
    p = DatabricksPublisher(r)
    p.unset_column_tags(ASSET, "ZIP", ["gaia_pii", "gaia_semantic_type"])
    p.unset_column_tags(ASSET, "ZIP", [])
    (one,) = [sql for sql, *_ in r.log]
    assert one.endswith("ALTER COLUMN `ZIP` UNSET TAGS ('gaia_pii', 'gaia_semantic_type')")


def test_a_rebuild_asks_for_the_table_and_the_one_with_its_failing_rows() -> None:
    """The request itself, as the SDK sends it: plain table names, like "full_refresh_selection": ["sales_orders"]."""
    from databricks.sdk.service.pipelines import PipelinesAPI

    from gaia.adapters.databricks.pipelines import DatabricksPipelineOps
    from gaia.domain.pipelines import Dataset, DeployedRef, Expectation, Flow, PipelineSpec

    sent: list[Any] = []

    def do(method: str, path: str, **kw: Any) -> dict[str, Any]:
        sent.append((method, path.split("/api/")[-1], kw.get("body")))
        return {"update_id": "u1"}

    check = Expectation(name="there", expr="a IS NOT NULL", action="quarantine")
    flow = [Flow(name="f", sql="SELECT * FROM {{stream:stg_b}}")]
    spec = PipelineSpec(
        pipeline_id="pl:x", name="x", subject_area="X", catalog="c", schema="s",
        datasets=[
            Dataset(name="a", layer="silver", kind="streaming_table", sql="SELECT 1 AS a", expectations=[check]),
            # a table filled by AUTO CDC has its checks on the view it reads
            Dataset(name="stg_b", layer="staging", kind="temp_view", sql="SELECT 1", expectations=[check],
                    quarantine="b_quarantine"),
            Dataset(name="b", layer="silver", kind="auto_cdc", keys=["a"], sequence_by="a", flows=flow),
            Dataset(name="plain", layer="silver", kind="streaming_table", sql="SELECT 1 AS a FROM {{a}}"),
        ],
    )  # fmt: skip
    client = SimpleNamespace(do=do, _cfg=SimpleNamespace(workspace_id=None))
    ops = DatabricksPipelineOps(SimpleNamespace(pipelines=PipelinesAPI(client)), "/x")
    ops.current_spec = lambda ref: (spec, {})  # type: ignore[method-assign]
    ref = DeployedRef(pipeline_id="pl:x", env="prod", platform_id="p1")
    for picked in (["a"], ["b"], ["plain"], ["*"]):
        assert ops.start_update(ref, full_refresh=picked) == "u1"
    assert [m for m, *_ in sent] == ["POST"] * 4 and sent[0][1].endswith("pipelines/p1/updates")
    assert [b["full_refresh_selection"] for *_, b in sent] == [
        ["a", "a_quarantine"],
        ["b", "b_quarantine"],
        ["plain"],
        ["a", "b", "plain", "a_quarantine", "b_quarantine"],
    ]


def test_the_files_of_a_folder_are_listed_with_the_ones_below_it() -> None:
    from gaia.adapters.databricks.pipelines import DatabricksPipelineOps

    def entry(path: str, folder: bool = False) -> Any:
        return SimpleNamespace(path=path, is_directory=folder)

    there = {
        "/Volumes/c/s/v": [entry("/Volumes/c/s/v/a.csv"), entry("/Volumes/c/s/v/old", True)],
        "/Volumes/c/s/v/old": [entry("/Volumes/c/s/v/old/b.csv")],
    }
    files = SimpleNamespace(list_directory_contents=lambda p: there[p])
    ops = DatabricksPipelineOps(SimpleNamespace(files=files), "/x")
    assert ops.files("/Volumes/c/s/v/") == ["a.csv", "old/b.csv"]
