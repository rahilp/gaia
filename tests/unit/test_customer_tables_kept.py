"""Gaia never replaces, empties or loads twice a table or view that is a customer's (or its own)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from types import SimpleNamespace as N
from typing import Any
from unittest import mock

import pytest

from gaia.adapters.databricks.engine import DatabricksEngine, NotLoaded
from gaia.adapters.databricks.sql import SparkRunner
from gaia.adapters.databricks.state import DeltaStateStore
from gaia.adapters.local.state import SQLiteStateStore
from gaia.domain.assets import AssetRef
from gaia.domain.config import GaiaConfig
from gaia.domain.enums import Status
from gaia.domain.scrub import scrub_error
from gaia.migrations import apply_migrations, current_version, list_migrations
from gaia.services import items
from gaia.services.mapping import target, writer
from gaia.services.platform_writes import platform_write
from gaia.services.publish import PublishStats
from gaia.services.semantics import metricview as mv

SALES, RETURNS = "c.sales.orders", "c.returns.orders"
USUAL = "c.metrics.orders_metrics"
THEIRS = (
    "version: 1.1\ncomment: Made by the finance team\nsource: c.x.y\nmeasures:\n- name: a\n  expr: sum(z)\n"
)
T = "c.s.orders"


# -- KPI views ------------------------------------------------------------------------------------------------
class Views:
    def __init__(self) -> None:
        self.live: dict[str, str] = {}

    def get_metric_view(self, v: AssetRef) -> str | None:
        return self.live.get(v.asset_id)

    def create_metric_view(self, v: AssetRef, text: str) -> None:
        self.live[v.asset_id] = text

    def drop_metric_view(self, v: AssetRef) -> None:
        self.live.pop(v.asset_id, None)

    def measure_value(self, v: AssetRef, m: str) -> int:
        return 1


@pytest.fixture()
def k(monkeypatch: pytest.MonkeyPatch) -> Any:
    st = SQLiteStateStore(":memory:")
    for m in ("core", "semantics"):
        apply_migrations(st, m)
    cfg = GaiaConfig()
    cfg.semantics.metric_view_schema = "c.metrics"
    monkeypatch.setattr(mv, "measure_value", lambda *a: 1)
    monkeypatch.setattr(mv, "read_from", lambda g, a: AssetRef.parse(a))
    monkeypatch.setattr("gaia.services.semantics.decide.clean_dimensions", lambda g, a, d: [])
    tables: set[str] = set()
    return N(
        cfg=cfg,
        store=st,
        publisher=Views(),
        engine=N(table_exists=lambda a: a.asset_id in tables, tables=tables),
        extras={},
    )


def _kpi(g: Any, kid: str, source: str, status: str = "approved") -> dict[str, Any]:
    row = items.existing(
        g.store,
        "gaia_kpis",
        dict(
            kpi_id=kid, version=1, is_current=True, status=status, name=kid, business_definition="d",
            expression_sql="sum(a)", source_asset=source, owner="o", dimensions_json="[]",
        ),
    )  # fmt: skip
    g.store.insert("gaia_kpis", [row])
    return row


def test_two_tables_of_one_name_get_two_views(k: Any) -> None:
    first = mv.publish_kpi(k, _kpi(k, "a", SALES))
    second = mv.publish_kpi(k, _kpi(k, "b", RETURNS))
    assert first["status"] == second["status"] == "published", second.get("publish_error")
    assert set(k.publisher.live) == {USUAL, "c.metrics.returns_orders_metrics"}
    assert f"source: {SALES}" in k.publisher.live[USUAL]
    assert mv.detect_drift(k) == []
    # what is published keeps its name, also when the setting changes
    k.cfg.semantics.view_name_template = "{table}_kpis"
    assert mv.view_ref(k, SALES).asset_id == USUAL
    assert mv.view_ref(k, "c.x.items").asset_id == "c.metrics.items_kpis"


def test_names_differ_before_either_is_published(k: Any) -> None:
    _kpi(k, "a", SALES), _kpi(k, "b", RETURNS)
    refs = mv.view_refs(k, [SALES, RETURNS])
    assert len({v.asset_id for v in refs.values()}) == 2


def test_a_view_that_was_overwritten_belongs_to_its_last_table(k: Any) -> None:
    """What earlier versions left behind: both published to one name, and the second one has it."""
    for i, (kid, source) in enumerate((("a", SALES), ("b", RETURNS))):
        _kpi(k, kid, source, "published")
        k.store.insert(
            "gaia_kpi_publications",
            [{"kpi_id": kid, "kpi_version": 1, "platform": "databricks", "object_type": "metric_view",
              "object_ref": f"{USUAL}#{kid}", "published_hash": "h", "published_at": f"2026-01-0{i + 1}"}],
        )  # fmt: skip
    assert mv.view_ref(k, RETURNS).asset_id == USUAL
    assert mv.view_ref(k, SALES).asset_id == "c.metrics.sales_orders_metrics"


@pytest.mark.parametrize("theirs", [THEIRS, "SELECT a FROM b", "a: [", None])
def test_a_customers_view_or_table_is_left_alone(k: Any, theirs: str | None) -> None:
    if theirs is None:
        k.engine.tables.add(USUAL)  # a table: it has no view text
    else:
        k.publisher.live[USUAL] = theirs
    was, stats = dict(k.publisher.live), PublishStats()
    out = mv.publish_kpi(k, _kpi(k, "a", SALES), stats)
    assert out["status"] == "approved" and k.publisher.live == was and stats.failed == 1
    assert "Gaia left it as it is. Rename or remove it" in out["publish_error"]
    k.publisher.live.clear(), k.engine.tables.clear()  # the person did
    assert mv.publish_kpi(k, out)["status"] == "published"


def test_a_view_put_in_place_of_gaias_is_not_dropped_with_the_last_kpi(k: Any) -> None:
    row = mv.publish_kpi(k, _kpi(k, "a", SALES))
    k.publisher.live[USUAL] = THEIRS  # with a measure of the same name
    k.store.update("gaia_kpis", {"status": Status.RETIRED.value}, {"kpi_id": row["kpi_id"]})
    mv.withdraw_kpis(k, N(withdrawn=0, errors=[]))
    assert k.publisher.live == {USUAL: THEIRS}


# -- mapped tables --------------------------------------------------------------------------------------------
class Engine:
    def __init__(self, exists: bool = True) -> None:
        self.exists, self.calls, self.batches = exists, [], []  # type: ignore[var-annotated]

    def table_exists(self, a: AssetRef) -> bool:
        return self.exists

    def write_target(self, a: AssetRef, sql: str, mode: str, keys: Any, **kw: Any) -> None:
        self.calls.append(mode)
        self.exists = True
        self.batches.append(kw.get("batch"))

    def load_started(self, a: AssetRef) -> dict[str, Any]:
        return {"table_version": 3, "marked": True}

    def load_finished(self, a: AssetRef, batch: str, started: dict[str, Any]) -> bool:
        assert started["table_version"] == 3 and started["at"]
        return batch in self.batches


@pytest.fixture()
def m(monkeypatch: pytest.MonkeyPatch) -> Any:
    st = SQLiteStateStore(":memory:")
    for mod in ("core", "mapping"):
        apply_migrations(st, mod)
    g = N(store=st, engine=Engine(), cfg=GaiaConfig(), publisher=None, extras={}, existing=None)
    g.admin_principal = lambda: "a"
    monkeypatch.setattr(
        writer, "load_project", lambda *a: N(model=N(description="", existing_table=g.existing))
    )
    return g


def _artifact(g: Any, mode: str, project: str = "p", **more: Any) -> dict[str, Any]:
    h = hashlib.sha256(json.dumps(["SELECT 1", mode, T]).encode()).hexdigest()
    row = dict(
        artifact_id=f"{project}:a", version=1, status="approved", write_mode=mode, target_object=T,
        project_id=project, validation_status="passed", is_current=True, assigned_role="engineer",
        validation_report_json=json.dumps({"select_sql": "SELECT 1", "inputs_hash": h}), **more,
    )  # fmt: skip
    g.store.insert("gaia_map_artifacts", [row])
    return row


def _publish(g: Any, row: dict[str, Any], dies: bool = True) -> dict[str, Any]:
    """``dies``: the job stops right after the write."""
    with mock.patch.object(writer, "register_asset", side_effect=SystemExit):
        try:
            return writer.publish_artifact(g, row)
        except SystemExit:
            assert dies
            return row


@pytest.mark.parametrize("mode", ["table", "view", "merge", "append"])
def test_no_mode_writes_to_a_table_gaia_did_not_build(m: Any, mode: str) -> None:
    _publish(m, _artifact(m, mode))
    (out,) = m.store.select("gaia_map_artifacts")
    assert m.engine.calls == [] and "was not built by Gaia" in out["publish_error"]
    m.existing = T.upper()  # the person chose to load it
    if mode in ("merge", "append"):
        _publish(m, out)
        assert m.engine.calls == [mode]
        # and that doesn't make it Gaia's to replace
        m.store.update("gaia_map_artifacts", {"published_at": items.now()}, {"artifact_id": "p:a"})
        assert "was not built by Gaia" in str(target.not_ours(m, T, "table", "p"))


@pytest.mark.parametrize("mode", ["table", "view", "merge", "append"])
def test_a_job_that_stopped_after_the_write_can_go_on(m: Any, mode: str) -> None:
    m.engine.exists = False
    row = _artifact(m, mode)
    _publish(m, row)
    _publish(m, row)
    assert m.engine.calls == ([mode] if mode == "append" else [mode] * 2)


def test_another_projects_table_is_not_replaced(m: Any) -> None:
    _artifact(m, "table", "other", published_at=items.now())
    m.store.update("gaia_map_artifacts", {"status": "published"}, {"project_id": "other"})
    assert "another mapping project" in str(target.not_ours(m, T, "table", "p"))
    assert target.not_ours(m, T, "table", "other") is None and target.not_ours(m, T, "merge", "p") is None


@pytest.mark.parametrize("landed", [True, False])
def test_an_append_without_an_outcome_is_looked_up_first(m: Any, landed: bool) -> None:
    m.existing = T
    row = _artifact(m, "append")

    def die(*a: Any, **kw: Any) -> None:
        if landed:
            m.engine.batches.append(kw["batch"])
        raise SystemExit

    real = items.audit
    with (
        mock.patch.object(m.engine, "write_target", die),
        mock.patch.object(
            items, "audit", lambda s, **kw: "x" if kw.get("outcome") == "failed" else real(s, **kw)
        ),
    ):
        _publish(m, row)
    _publish(m, row)
    assert m.engine.calls == ([] if landed else ["append"])
    (tried, *_) = m.store.select("gaia_audit_log", {"action": "platform:write_target"}, order_by="event_at")
    assert m.engine.batches == [json.loads(tried["after_json"])["intended"]["batch_id"]]  # the same one


# -- the Databricks statements --------------------------------------------------------------------------------
class Runner:
    """Answers by pattern and keeps what ran. ``fail``: statements that raise."""

    def __init__(self, history: list[dict[str, Any]], exists: bool = True, fail: str = "^$") -> None:
        self.history, self.exists, self.fail, self.log = history, exists, fail, []  # type: ignore[var-annotated]

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if sql.startswith("SHOW TABLES"):
            return [{"tableName": "orders"}] if self.exists else []
        if sql.startswith("DESCRIBE HISTORY"):
            return self.history[:1] if sql.endswith("LIMIT 1") else self.history
        if "current_user" in sql:
            return [{"me": "gaia-sp"}]
        return [{"n": 1}]

    def execute(self, sql: str, params: Any = None) -> int:
        self.log.append(sql)
        if re.search(self.fail, sql):
            raise RuntimeError("warehouse stopped")
        return -1


IDENT = dict(columns=["a"], create_columns=["sk BIGINT GENERATED ALWAYS AS IDENTITY", "a INT"])
REF = AssetRef.parse(T)


def _rebuild(r: Runner) -> str:
    with pytest.raises(NotLoaded) as e:
        DatabricksEngine(r).write_target(REF, "SELECT 1 a", "table", [], **IDENT)  # type: ignore[arg-type]
    return str(e.value)


def test_a_rebuild_that_fails_puts_the_table_back() -> None:
    r = Runner([{"version": "7"}], fail="^INSERT")
    said = _rebuild(r)
    assert r.log[-1] == "RESTORE TABLE `c`.`s`.`orders` TO VERSION AS OF 7"
    said = scrub_error(said)  # as it is kept
    assert "put back the table from before" in said and "warehouse stopped" in said
    said = scrub_error(_rebuild(Runner([{"version": "7"}], fail="^(INSERT|RESTORE)")))
    assert "it is empty now" in said and "TO VERSION AS OF 7" in said
    r = Runner([])  # no history, no way back: nothing is replaced
    assert "Nothing was changed" in _rebuild(r) and not any("REPLACE" in s for s in r.log)
    r = Runner([{"version": 0}], exists=False, fail="^INSERT")  # a new one: the empty table goes
    assert "removed the empty table" in _rebuild(r) and r.log[-1].startswith("DROP TABLE")


def test_an_append_carries_its_batch() -> None:
    did: dict[str, Any] = {}

    class Frame:
        def toDF(self, *cols: str) -> Any:
            return did.update(cols=cols) or self

        def __getattr__(self, name: str) -> Any:
            return self if name == "write" else lambda *a, **kw: did.update({name: a or kw}) or self

    r = Runner([{"version": 4}])
    spark = N(conf=N(set=lambda *a: None), sql=lambda sql: did.update(sql=sql) or Frame())
    r.append = SparkRunner(spark).append  # type: ignore[attr-defined]
    e = DatabricksEngine(r)
    assert e.load_started(REF) == {"table_version": 4, "marked": True}
    e.write_target(REF, "SELECT 1 a", "append", [], columns=["a"], batch="b1")
    assert did["saveAsTable"] == ("`c`.`s`.`orders`",) and did["mode"] == ("append",)
    assert did["cols"] == ("a",)
    assert did["options"] == {"userMetadata": "b1", "txnAppId": "gaia-b1", "txnVersion": "1"}
    assert not any(s.startswith("INSERT") for s in r.log)


@pytest.mark.parametrize(
    ("commit", "started", "found"),
    [
        ({"version": 5, "operation": "WRITE", "userMetadata": "b1"}, {"marked": True, "table_version": 4}, True),
        ({"version": 5, "operation": "WRITE", "userName": "gaia-sp"}, {"marked": True, "table_version": 4}, False),
        ({"version": 5, "operation": "WRITE", "userName": "gaia-sp"}, {"table_version": 4}, True),
        ({"version": 5, "operation": "WRITE", "userName": "ana"}, {"table_version": 4}, False),
        ({"version": 5, "operation": "OPTIMIZE", "userName": "gaia-sp"}, {"table_version": 4}, False),
        ({"version": 4, "operation": "WRITE", "userName": "gaia-sp"}, {"table_version": 4}, False),
        ({"version": 0, "operation": "CREATE TABLE AS SELECT"}, {"exists": False}, True),
        ({"version": 0, "operation": "CREATE TABLE"}, {"exists": False}, False),
        ({"version": 9, "operation": "WRITE", "timestamp": "2026-01-02T00:00:00+00:00"}, {"at": "2026-01-01T00:00:00+00:00"}, True),
        ({"version": 9, "operation": "WRITE", "timestamp": "2025-01-02T00:00:00+00:00"}, {"at": "2026-01-01T00:00:00+00:00"}, False),
    ],
)  # fmt: skip
def test_the_history_says_whether_a_load_is_in(
    commit: dict[str, Any], started: dict[str, Any], found: bool
) -> None:
    assert DatabricksEngine(Runner([commit])).load_finished(REF, "b1", started) is found


# -- migrations -----------------------------------------------------------------------------------------------
class Tables:
    """Knows its columns, as Delta does. ``stop_at``: the ALTER that doesn't run, once."""

    def __init__(self, stop_at: int, error: str = "warehouse stopped") -> None:
        self.cols: dict[str, dict[str, str]] = {}
        self.left, self.error = stop_at, error

    def execute(self, sql: str, params: Any = None) -> int:
        if alter := re.match(r"ALTER TABLE (\S+) ADD COLUMNS \((.*)\)", sql, re.S):
            self.left -= 1
            if self.left == 0:
                raise RuntimeError(self.error)
            new = dict(c.split() for c in alter.group(2).split(","))
            have = self.cols.setdefault(alter.group(1), {})
            if both := set(new) & set(have):
                raise RuntimeError(f"[FIELD_ALREADY_EXISTS] {both}")
            have |= new
        return -1

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        have = self.cols.get(sql.removeprefix("DESCRIBE TABLE "), {})
        return [{"col_name": c, "data_type": t.lower()} for c, t in have.items()]


def test_an_interrupted_migration_finishes_on_the_next_run() -> None:
    (mig,) = [x for x in list_migrations("databricks", "core") if x.number == 10]
    r, whole = Tables(2), Tables(0)
    with pytest.raises(RuntimeError, match="warehouse stopped"):
        DeltaStateStore(r, "c", "gaia").execute_script(mig.path.read_text())  # type: ignore[arg-type]
    DeltaStateStore(r, "c", "gaia").execute_script(mig.path.read_text())  # type: ignore[arg-type]
    DeltaStateStore(whole, "c", "gaia").execute_script(mig.path.read_text())  # type: ignore[arg-type]
    assert r.cols == whole.cols and len(whole.cols) == 3


def test_only_missing_columns_are_added_and_real_errors_stay() -> None:
    r = Tables(0)
    r.cols["`c`.`gaia`.`t`"] = {"a": "STRING"}
    st = DeltaStateStore(r, "c", "gaia")  # type: ignore[arg-type]
    add = "ALTER TABLE ${catalog}.${schema}.t ADD COLUMNS "
    st.execute_script(add + "(a STRING, b INT);")
    assert r.cols["`c`.`gaia`.`t`"] == {"a": "STRING", "b": "INT"}
    with pytest.raises(RuntimeError, match="FIELD_ALREADY_EXISTS"):  # another type isn't the same column
        st.execute_script(add + "(a INT);")
    r.left, r.error = 1, "PERMISSION_DENIED"
    with pytest.raises(RuntimeError, match="PERMISSION_DENIED"):
        st.execute_script(add + "(z INT);")


def test_a_local_migration_that_stopped_halfway_runs_again() -> None:
    st = SQLiteStateStore(":memory:")
    apply_migrations(st, "core")
    st.update("gaia_install", {"migration_version": 9}, {"module": "core"})  # everything after it is there
    apply_migrations(st, "core")
    assert current_version(st, "core") == list_migrations("sqlite", "core")[-1].number


def test_two_local_processes_can_add_the_same_column_at_once(tmp_path, monkeypatch) -> None:
    """The other one adds it after this one has looked and before its script runs."""
    st, other = (SQLiteStateStore(tmp_path / "state.db") for _ in range(2))
    st.execute_script("CREATE TABLE t (a TEXT);")
    look, looks = st._unless_there, []

    def slow(m):
        out = look(m)
        looks.append(m.group(2))
        if len(looks) == 1:
            other.execute_script("ALTER TABLE t ADD COLUMN b TEXT;")
        return out

    monkeypatch.setattr(st, "_unless_there", slow)
    st.execute_script("ALTER TABLE t ADD COLUMN b TEXT;\nALTER TABLE t ADD COLUMN c TEXT;")
    st.insert("t", [{"a": "1", "b": "2", "c": "3"}])
    assert other.select("t") == [{"a": "1", "b": "2", "c": "3"}]
    with pytest.raises(
        sqlite3.OperationalError, match="duplicate column"
    ):  # another type isn't the same column
        st.execute_script("ALTER TABLE t ADD COLUMN b INTEGER;")


def test_a_failed_write_that_left_nothing_is_no_claim(m: Any) -> None:
    with (
        pytest.raises(RuntimeError),
        platform_write(
            m.store, actor="gaia", entity_type="map_artifact", entity_id="p:a", op="write_target",
            target={"object": T}, before={"exists": False},
        ),
    ):  # fmt: skip
        raise RuntimeError("no")
    assert "was not built by Gaia" in str(target.not_ours(m, T, "table", "p"))
