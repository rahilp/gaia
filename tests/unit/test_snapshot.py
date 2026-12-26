"""D-204: a page reads each thing once and side by side; actions always read what is stored now."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from gaia.adapters.databricks.sql import WarehouseRunner
from gaia.adapters.databricks.state import DeltaStateStore
from gaia.adapters.local.state import SQLiteStateStore
from gaia.services import items, snapshot
from gaia.services.snapshot import SnapshotStore, read


class Counting(SQLiteStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.asked: list[tuple[str, str]] = []
        self.execute_script("CREATE TABLE a (id TEXT, n INTEGER); CREATE TABLE b (id TEXT)")
        self.execute_script("CREATE VIEW gaia_v_a AS SELECT * FROM a")
        super().insert("a", [{"id": "x", "n": 1}])

    def select(self, table: str, where: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.asked.append((table, threading.current_thread().name))
        return super().select(table, where, **kw)

    def times(self, table: str) -> int:
        return sum(1 for t, _ in self.asked if t == table)


@pytest.fixture()
def inner() -> Counting:
    return Counting()


def test_a_page_asks_once_and_the_next_page_asks_again(inner: Counting) -> None:
    s = SnapshotStore(inner)
    with s.page("Home", "ann"):
        s.select("a")[0]["n"] = 99  # callers change their rows; the next caller gets the stored ones
        assert s.select("a") == [{"id": "x", "n": 1}]
        assert inner.times("a") == 1
        assert s.select("a", {"id": "x"}) and s.select("a", {"id": "y"}) == []  # another question
        assert inner.times("a") == 3
    with s.page("Home", "ann"):
        s.select("a")
    assert inner.times("a") == 4  # nothing is shown from the earlier visit
    s.select("a")
    s.select("a")
    assert inner.times("a") == 6  # outside a page every read is made


def test_a_write_forgets_the_table_and_the_views(inner: Counting) -> None:
    s = SnapshotStore(inner)
    with s.page("Home", "ann"):
        for t in ("a", "b", "gaia_v_a"):
            s.select(t)
        s.insert("a", [{"id": "y", "n": 2}])
        assert len(s.select("a")) == len(s.select("gaia_v_a")) == 2
        s.select("b")
        assert inner.times("b") == 1
        s.update("a", {"n": 5}, {"id": "y"})
        assert s.select("a", {"id": "y"})[0]["n"] == 5
        s.delete("a", {"id": "y"})
        assert len(s.select("a")) == 1
        # a row that goes in once (D-242) is a write too, and is told whether it went in
        assert s.insert_if_absent("a", {"id": "z", "n": 3}, ("id",)) is True
        assert len(s.select("a")) == len(s.select("gaia_v_a")) == 2
        assert s.insert_if_absent("a", {"id": "z", "n": 4}, ("id",)) is False
        assert s.select("a", {"id": "z"})[0]["n"] == 3


def test_an_action_reads_what_is_stored_now(inner: Counting) -> None:
    s = SnapshotStore(inner)
    with s.page("Home", "ann"):
        assert len(s.select("a")) == 1
        inner.insert("a", [{"id": "z", "n": 3}])  # someone else, meanwhile
        assert len(s.select("a")) == 1
        with snapshot.fresh():
            assert len(s.select("a")) == 2
        assert len(s.select("a")) == 2  # and the page draws the new state


def test_every_action_in_the_app_reads_past_the_page(store: Any, cfg: Any) -> None:
    from gaia.domain.review import Actor
    from gaia.ui.model import AppModel

    s = SnapshotStore(store)
    g = SimpleNamespace(cfg=cfg, store=s, runtime=None, extras={})
    m = AppModel(g, Actor(name="ann"))  # type: ignore[arg-type]
    seen: list[Any] = []
    m.review = SimpleNamespace(  # type: ignore[assignment]
        roles_for=lambda *a: set(), add_note=lambda *a, **k: seen.append(snapshot._PAGE.get())
    )
    with s.page("Home", "ann"):
        m.ask("column_meaning", "1", "why?")
        assert snapshot._PAGE.get() is not None
    assert seen == [None]


def test_a_rolled_back_change_leaves_no_answer_behind(inner: Counting) -> None:
    s = SnapshotStore(inner)
    with s.page("Home", "ann"):
        with pytest.raises(RuntimeError), items.atomic(s):  # type: ignore[arg-type]
            s.insert("a", [{"id": "y", "n": 2}])
            assert len(s.select("a")) == 2
            raise RuntimeError
        assert len(s.select("a")) == 1


def test_what_a_page_read_last_time_is_fetched_ahead(inner: Counting) -> None:
    s = SnapshotStore(inner, workers=4)

    def draw(who: str, **kw: Any) -> None:
        inner.asked.clear()
        with s.page("Home", who, **kw):
            assert len(s.select("a")) == 1
            s.select("b")

    draw("ann", usual=lambda: [read("a"), read("not_there")])  # a read that fails is left to the page
    assert [n.startswith("gaia-read") for t, n in inner.asked if t in "ab"] == [True, False]
    draw("ann")
    assert all(n.startswith("gaia-read") for _, n in inner.asked) and len(inner.asked) == 2
    draw("bob")  # the same page for someone else: the same questions, asked again
    assert all(n.startswith("gaia-read") for _, n in inner.asked) and len(inner.asked) == 2


def test_two_people_never_share_an_answer(inner: Counting) -> None:
    s = SnapshotStore(inner)
    got: dict[str, int] = {}
    first, second = threading.Event(), threading.Event()

    def ann() -> None:
        with s.page("Home", "ann"):
            s.select("a")
            first.set()
            second.wait(5)
            got["ann"] = len(s.select("a"))

    t = threading.Thread(target=ann)
    t.start()
    first.wait(5)
    inner.insert("a", [{"id": "y", "n": 2}])
    with s.page("Home", "bob"):
        got["bob"] = len(s.select("a"))
    second.set()
    t.join()
    assert got == {"ann": 1, "bob": 2}


def test_replaced_tables_are_read_again(inner: Counting) -> None:
    s = SnapshotStore(inner)
    forgot: list[bool] = []
    inner.forget_tables = lambda: forgot.append(True)  # type: ignore[attr-defined]
    with s.page("Home", "ann"):
        assert s.table_exists("a") and s.select("a")
        inner.execute_script("DROP VIEW gaia_v_a; DROP TABLE a")  # a demo reset, from another process
        assert s.table_exists("a")
        s.forget_tables()
        assert forgot and not s.table_exists("a")


# -- the connections ------------------------------------------------------------------------------------
class Conn:
    """A connection that fails when two statements run on it at once, or when its session has ended."""

    def __init__(self, gate: threading.Barrier | None = None) -> None:
        self.gate, self.busy, self.ended, self.closed = gate, False, False, False
        self.ran: list[str] = []

    def cursor(self) -> Any:
        conn = self

        class Cur:
            description = (("v",),)

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *a: Any) -> None:
                conn.busy = False

            def execute(self, sql: str, params: Any) -> None:
                assert not conn.busy
                conn.busy = True
                if conn.ended:
                    raise RuntimeError("Invalid SessionHandle: SessionHandle [01f0]")
                conn.ran.append(sql)
                if conn.gate and sql == "SELECT 1":
                    conn.gate.wait(5)

            def fetchall(self) -> list[tuple[int]]:
                return [(1,)]

        return Cur()

    def close(self) -> None:
        self.closed = True


def _runner(gate: threading.Barrier | None = None, **kw: Any) -> tuple[WarehouseRunner, list[Conn]]:
    opened: list[Conn] = []

    def connect(**_: Any) -> Conn:
        opened.append(Conn(gate))
        return opened[-1]

    return WarehouseRunner("h", "/p", "t", connect=connect, **kw), opened


def test_statements_run_side_by_side_up_to_the_limit() -> None:
    r, opened = _runner(threading.Barrier(3), max_connections=3)  # the barrier opens only for three at once
    ts = [threading.Thread(target=r.query, args=("SELECT 1",)) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert len(opened) == 3 and sum(c.ran.count("SELECT 1") for c in opened) == 6
    assert all(c.ran[0] == "SET TIME ZONE 'UTC'" for c in opened)  # D-149, on every one
    r.close()
    assert all(c.closed for c in opened)


def test_one_after_another_stays_on_one_session() -> None:
    r, opened = _runner()
    for _ in range(5):
        r.query("SELECT 1")
    assert len(opened) == 1


def test_an_ended_session_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    from gaia.adapters.databricks import sql

    r, opened = _runner()
    r.query("SELECT 1")
    opened[0].ended = True
    assert r.query("SELECT 2") == [{"v": 1}]
    assert opened[0].closed and opened[1].ran[-1] == "SELECT 2"
    monkeypatch.setattr(sql, "IDLE_S", -1.0)  # unused for long: replaced before it is tried
    r.query("SELECT 3")
    assert len(opened) == 3 and opened[1].closed


def test_a_failed_statement_is_not_run_again() -> None:
    r, _ = _runner()
    r.query("SELECT 1")
    ran: list[str] = []

    def fail(sql: str, params: Any) -> Any:
        ran.append(sql)
        raise RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] no such table")

    r._run_once = fail  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        r.query("INSERT INTO t VALUES (1)")
    assert len(ran) == 1


def test_tables_are_looked_up_with_one_statement_per_schema() -> None:
    asked: list[str] = []

    class R:
        def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            asked.append(sql)
            if "`audit`" in sql:
                return [{"tableName": "gaia_audit_log"}]
            return [{"tableName": "gaia_roles"}, {"tableName": "gaia_audit_log"}]

    s = DeltaStateStore(R(), "c", "s", audit_schema=("c", "audit"), routed=["gaia_audit_log"])  # type: ignore[arg-type]
    s.look_up_tables()
    assert len(asked) == 2
    assert s.table_exists("gaia_roles") and s.table_exists("gaia_audit_log")
    assert len(asked) == 2
    s.table_exists("gaia_goals")  # not there yet: asked each time, so setup is noticed
    assert len(asked) == 3


class Slow:
    """A warehouse where every statement takes a moment, and what ran while something else did."""

    max_connections = 8

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.now = self.most = 0
        self.lock = threading.Lock()

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        with self.lock:
            self.asked.append(sql)
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(0.05)
        with self.lock:
            self.now -= 1
        if sql.startswith("SHOW TABLES"):
            names = ("gaia_settings", "gaia_masking_windows", "gaia_roles", "gaia_install")
            return [{"tableName": t} for t in names]
        return [{"col_name": "status", "data_type": "string"}] if sql.startswith("DESCRIBE") else []

    execute = query


def test_starting_the_app_asks_side_by_side_and_its_page_does_not_ask_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gaia import factory
    from gaia.domain.config import load_config
    from gaia.llm.backends.fake import FakeBackend
    from gaia.ui import first_reads, session

    cfg = load_config("demo/gaia.local.yaml")
    cfg.adapter = "databricks"
    me = SimpleNamespace(me=lambda: SimpleNamespace(user_name="gaia-sp", groups=()))
    w = SimpleNamespace(config=SimpleNamespace(host="https://x.example"), current_user=me)
    runner, real = Slow(), factory.build_databricks
    monkeypatch.setattr(
        factory,
        "build_databricks",
        lambda c, **k: real(c, workspace=w, runner=runner, backend=FakeBackend(), **k),
    )
    with snapshot.drawing():
        g = session.build_app_gaia(cfg)
        snapshot.ahead(g.store, "frame", usual=first_reads.frame)
        g.store.select("gaia_roles")
        asked = len(runner.asked)
        snapshot.ahead(g.store, "Home", "ann", usual=lambda: first_reads.home(["core", "quality"]))
        assert len(runner.asked) == asked  # Home came with the start
    assert runner.most >= 6
    for t in ("gaia_settings", "gaia_masking_windows", "gaia_roles", "gaia_v_review_queue"):
        assert sum(q.startswith("SELECT") and f"`{t}`" in q for q in runner.asked) == 1, t
    assert sum(q.startswith("SHOW TABLES") for q in runner.asked) == 1
    asked = len(runner.asked)
    with g.store.page("frame", usual=first_reads.frame):  # the next page asks for itself
        assert len(runner.asked) > asked


def test_what_a_page_just_learned_it_needs_is_fetched_side_by_side(inner: Counting) -> None:
    s = SnapshotStore(inner, workers=2)
    s.together([read("a")])
    assert not inner.asked  # no page, nothing to keep it for
    with s.page("Meanings", "ann"):
        s.together([read("a", {"id": "x"}), read("b")])
        assert {n.startswith("gaia-read") for _, n in inner.asked} == {True} and len(inner.asked) == 2
        assert s.select("a", {"id": "x"}) and s.select("b") == []
        assert len(inner.asked) == 2


def test_what_was_fetched_side_by_side_comes_first_the_next_time() -> None:
    """One wide read instead of one for each pipeline: the next drawing asks for the wide one only."""
    inner = Wide()
    s = SnapshotStore(inner, workers=2)
    for asked in (1, 2):
        with s.page("Pipelines", "ann"):
            s.together([read("m", {"is_current": True})])
            assert s.select("m", {"is_current": True, "meaning_id": "a"})
            assert s.select("m", {"is_current": True, "meaning_id": "B"})
        assert inner.times("m") == asked


# -- a narrower question, what a decision keeps, and the log beside it --------------------------------------
class Wide(Counting):
    def __init__(self) -> None:
        super().__init__()
        self.execute_script("CREATE TABLE gaia_audit_log (id TEXT)")
        self.execute_script("CREATE TABLE gaia_runs (id TEXT)")
        self.execute_script("CREATE TABLE m (meaning_id TEXT, status TEXT, is_current INTEGER, n INTEGER)")
        super().insert(
            "m",
            [
                {"meaning_id": "a", "status": "approved", "is_current": 1, "n": 2},
                {"meaning_id": "B", "status": "proposed", "is_current": 1, "n": 1},
                {"meaning_id": "c", "status": None, "is_current": 1, "n": None},
                {"meaning_id": "a", "status": "proposed", "is_current": 0, "n": 0},
            ],
        )

    def inner_rows(self, where: Any, more: Any) -> list[dict[str, Any]]:
        return SQLiteStateStore.select(self, "m", where, **more)


def test_a_narrower_question_is_answered_from_a_wider_answer() -> None:
    inner = Wide()
    s = SnapshotStore(inner)
    asks: list[tuple[Any, dict[str, Any]]] = [
        ({"is_current": True, "status": "approved"}, {}),
        ({"is_current": True, "status": ["approved", "proposed"]}, {"order_by": "meaning_id"}),
        ({"is_current": True, "status": None}, {}),
        ({"is_current": True, "meaning_id": "a"}, {"limit": 1}),
        ({"is_current": True, "meaning_id": "A"}, {}),  # another item: capitals count
        ({"is_current": True}, {"order_by": "status DESC, meaning_id"}),
    ]
    with s.page("p"):
        s.select("m", {"is_current": True})
        for where, more in asks:
            assert s.select("m", where, **more) == inner.inner_rows(where, more), where
        assert inner.times("m") == 1
        assert [r["n"] for r in s.select("m", {"is_current": True}, order_by="n")] == [None, 1, 2]
        assert inner.times("m") == 2  # how a store sorts numbers is the store's to say
        assert (
            s.select("m", {"is_current": True, "n": 1}) and inner.times("m") == 3
        )  # and so is comparing them
        assert len(s.select("m", {"is_current": False})) == 1 and inner.times("m") == 4
    with s.page("q"):
        s.select("m", {"is_current": True}, limit=1)  # a part of the answer answers nothing else
        assert len(s.select("m", {"is_current": True, "status": "proposed"})) == 1
        assert inner.times("m") == 6


def test_a_decision_keeps_what_it_read_until_it_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    inner = Wide()
    s = SnapshotStore(inner)
    with s.page("p"):
        s.select("a")
        with snapshot.fresh(keep=True):
            s.select("a")  # past the page: asked again
            s.select("a")
            assert inner.times("a") == 2
            s.insert("b", [{"id": "z"}])
            s.select("a")
            assert inner.times("a") == 2
            s.insert("a", [{"id": "y", "n": 2}])
            assert len(s.select("a")) == 2 and inner.times("a") == 3
            for _ in range(2):  # another process changes these
                s.select("gaia_runs")
            assert inner.times("gaia_runs") == 2
            with snapshot.fresh():  # an action that keeps nothing, and nothing from before it afterwards
                s.select("a")
                s.select("a")
            assert inner.times("a") == 5
            s.select("a")
            assert inner.times("a") == 6
            clock = time.monotonic() + snapshot.KEEP_S + 1
            monkeypatch.setattr(snapshot.time, "monotonic", lambda: clock)
            s.select("a")
            assert inner.times("a") == 7  # too long ago
            other = threading.Thread(target=lambda: s.select("a"))
            snapshot.aside(lambda: s.select("a"), "beside").join()  # type: ignore[arg-type, func-returns-value]
            other.start()
            other.join()
            assert inner.times("a") == 9
        s.select("a")
        assert inner.times("a") == 10  # the page looks again after a decision
    with snapshot.fresh(keep=True):
        s.select("a")
    with snapshot.fresh(keep=True):
        s.select("a")
    assert inner.times("a") == 12  # every decision for itself


def test_whoever_reads_the_log_waits_for_the_row_on_its_way() -> None:
    inner = Wide()
    s = SnapshotStore(inner, workers=2)
    inner.execute_script("CREATE VIEW gaia_v_log AS SELECT * FROM gaia_audit_log")
    go, real, failed = threading.Event(), inner.insert, []

    def slow(table: str, rows: Any) -> None:
        assert go.wait(5)
        if rows[0]["id"] == "bad":
            raise RuntimeError("no")
        real(table, rows)

    inner.insert = slow  # type: ignore[method-assign]
    s.insert_meanwhile("gaia_audit_log", [{"id": "1"}], failed.append)
    assert inner.select("gaia_audit_log") == []  # not there yet, and nothing waited
    assert s.select("a")  # another table needn't wait
    threading.Timer(0.05, go.set).start()
    assert s.select("gaia_audit_log") == [{"id": "1"}] and s.select("gaia_v_log") == [{"id": "1"}]
    s.insert_meanwhile("gaia_audit_log", [{"id": "bad"}], failed.append)
    assert len(s.select("gaia_audit_log")) == 1 and [str(e) for e in failed] == ["no"]


def test_a_store_without_side_by_side_reads_writes_the_log_row_at_once() -> None:
    inner, failed = Wide(), []
    SnapshotStore(inner).insert_meanwhile("gaia_audit_log", [{"id": "1"}], failed.append)
    assert inner.select("gaia_audit_log") == [{"id": "1"}] and not failed
