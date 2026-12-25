"""The Delta store when two writers meet (D-242): a row that goes in once, and a statement that lost to
another writer's commit is run again. What Delta itself does with two such statements at the same moment is
tested on real Delta in ``tests/contract/test_adapter_contract.py``."""

from __future__ import annotations

from typing import Any

import pytest

from gaia.adapters.databricks import state
from gaia.adapters.databricks.state import CONFLICT_TRIES, DeltaStateStore

COLUMNS = [
    {"col_name": "id", "data_type": "string"},
    {"col_name": "version", "data_type": "int"},
    {"col_name": "body", "data_type": "string"},
]
ONE, NONE = (
    [{"num_affected_rows": 1, "num_inserted_rows": 1}],
    [{"num_affected_rows": 0, "num_inserted_rows": 0}],
)
# What a SQL warehouse and open-source Delta say when another writer's commit came first
LOST = [
    "[DELTA_CONCURRENT_APPEND.WITHOUT_HINT] Transaction conflict detected. A concurrent MERGE added data to "
    "table `c`.`s`.`t` committed at version 12. SQLSTATE: 2D521",
    "[DELTA_CONCURRENT_APPEND.ROW_LEVEL_CHANGES] The concurrent operation modified the same rows that this "
    "transaction attempted to modify. SQLSTATE: 2D521",
    "[DELTA_CONCURRENT_DELETE_READ] Transaction conflict detected, a concurrent UPDATE deleted data from table",
    "[DELTA_CONCURRENT_WRITE] ConcurrentWriteException: A concurrent transaction has written new data since",
    "[DELTA_METADATA_CHANGED] MetadataChangedException: The metadata of the Delta table has been changed",
    "io.delta.exceptions.ConcurrentAppendException: Files were added to the root of the table by a concurrent",
]


class Runner:
    """Answers each statement with the next answer it was given; an exception is raised."""

    def __init__(self, *answers: Any) -> None:
        self.answers, self.sent = list(answers), []

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if sql.startswith("DESCRIBE TABLE"):
            return COLUMNS
        self.sent.append((sql, dict(params or {})))
        answer = self.answers.pop(0) if self.answers else []
        if isinstance(answer, Exception):
            raise answer
        return list(answer)

    def execute(self, sql: str, params: Any = None) -> int:
        rows = self.query(sql, params)
        return int(rows[0]["num_affected_rows"]) if rows and "num_affected_rows" in rows[0] else -1


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "CONFLICT_WAIT_S", 0.0)


def _store(*answers: Any) -> tuple[DeltaStateStore, Runner]:
    r = Runner(*answers)
    return DeltaStateStore(r, "c", "s"), r  # type: ignore[arg-type]


ROW = {"id": "a:not_null_x", "version": 1, "body": None}


def test_a_row_goes_in_with_one_statement_that_looks_and_inserts() -> None:
    s, r = _store(ONE)
    assert s.insert_if_absent("t", dict(ROW), ("id", "version")) is True
    ((sql, params),) = r.sent
    assert sql == (
        "INSERT INTO `c`.`s`.`t` (id, version, body) "
        "SELECT CAST(:p0 AS STRING), CAST(:p1 AS int), CAST(:p2 AS STRING) "
        "WHERE NOT EXISTS (SELECT 1 FROM `c`.`s`.`t` WHERE id = CAST(:w3 AS STRING) AND version = CAST(:w4 AS int))"
    )
    assert params == {"p0": "a:not_null_x", "p1": 1, "p2": None, "w3": "a:not_null_x", "w4": 1}


def test_a_row_that_is_there_already_is_not_ours() -> None:
    s, r = _store(NONE)
    assert s.insert_if_absent("t", dict(ROW), ("id", "version")) is False
    assert len(r.sent) == 1


@pytest.mark.parametrize("message", LOST)
def test_the_one_who_lost_looks_again_and_finds_the_others_row(message: str) -> None:
    s, r = _store(RuntimeError(message), NONE)
    assert s.insert_if_absent("t", dict(ROW), ("id", "version")) is False
    assert len(r.sent) == 2 and r.sent[0] == r.sent[1]


def test_where_the_engine_does_not_count_the_row_is_read_back() -> None:
    """Spark outside Databricks answers an INSERT with nothing."""
    s, r = _store([], [{"1": 1}])
    assert s.insert_if_absent("t", dict(ROW), ("id", "version")) is True
    sql, params = r.sent[1]
    assert sql == (
        "SELECT 1 FROM `c`.`s`.`t` WHERE id <=> CAST(:s0 AS STRING) AND version <=> CAST(:s1 AS int) "
        "AND body <=> CAST(:s2 AS STRING) LIMIT 1"
    )
    assert params == {"s0": "a:not_null_x", "s1": 1, "s2": None}
    s, r = _store([], [])  # someone else's row is there: nothing holds what this call wrote
    assert s.insert_if_absent("t", dict(ROW), ("id", "version")) is False


def test_a_key_without_a_value_is_refused() -> None:
    s, r = _store(ONE)
    with pytest.raises(ValueError, match="key column"):
        s.insert_if_absent("t", {**ROW, "version": None}, ("id", "version"))
    assert not r.sent


@pytest.mark.parametrize("message", LOST)
def test_a_change_that_lost_to_another_writer_is_run_again(message: str) -> None:
    """Now that a new version is inserted by a statement that reads the table, an UPDATE of another row at the
    same moment can be the one Delta refuses (on a table without row-level concurrency)."""
    s, r = _store(RuntimeError(message), RuntimeError(message), ONE)
    assert s.update("t", {"body": "x"}, {"id": "a", "version": 1}) == 1
    assert len(r.sent) == 3 and r.sent[0] == r.sent[2]
    s, r = _store(RuntimeError(message), ONE)
    assert s.delete("t", {"id": "a"}) == 1
    assert len(r.sent) == 2


@pytest.mark.parametrize(
    "message",
    [
        "[TABLE_OR_VIEW_NOT_FOUND] The table or view `c`.`s`.`t` cannot be found. SQLSTATE: 42P01",
        "[DELTA_CONCURRENT_TRANSACTION] ConcurrentTransactionException: multiple streaming queries",
        "java.util.ConcurrentModificationException",
        "[DELTA_DUPLICATE_ACTIONS_FOUND] File operation was specified twice. SQLSTATE: 2D521",
    ],
)
def test_any_other_failure_is_not_run_again(message: str) -> None:
    s, r = _store(RuntimeError(message), ONE)
    with pytest.raises(RuntimeError):
        s.update("t", {"body": "x"}, {"id": "a"})
    assert len(r.sent) == 1


def test_it_stops_trying_after_a_few_times() -> None:
    s, r = _store(*[RuntimeError(LOST[0])] * (CONFLICT_TRIES + 2))
    with pytest.raises(RuntimeError, match="DELTA_CONCURRENT_APPEND"):
        s.insert_if_absent("t", dict(ROW), ("id", "version"))
    assert len(r.sent) == CONFLICT_TRIES


def test_each_wait_is_longer_than_the_last_up_to_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(state, "CONFLICT_WAIT_S", 0.1)
    monkeypatch.setattr(state.random, "uniform", lambda low, high: high)
    monkeypatch.setattr(state.time, "sleep", waits.append)
    s, _ = _store(*[RuntimeError(LOST[0])] * CONFLICT_TRIES)
    with pytest.raises(RuntimeError, match="DELTA_CONCURRENT_APPEND"):
        s.update("t", {"body": "x"}, {"id": "a"})
    assert waits[:6] == [0.1, 0.2, 0.4, 0.8, 1.6, 2.0] and set(waits[5:]) == {2.0}
    assert len(waits) == CONFLICT_TRIES - 1 and sum(waits) < 16  # about a quarter of a minute at most


def test_a_plain_insert_is_never_sent_twice() -> None:
    """It can't lose to another writer, and one that failed after it was committed would be there twice."""
    s, r = _store(RuntimeError(LOST[0]))
    with pytest.raises(RuntimeError):
        s.insert("t", [dict(ROW)])
    assert len(r.sent) == 1
