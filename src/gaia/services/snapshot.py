"""What one drawing of a page reads from GAIA's tables: each thing once, and side by side (D-204).

On Databricks every read is a statement on a SQL warehouse, a tenth of a second or more each. A page asks the
same questions many times (who has which role, what is installed) and used to wait for one answer before asking
the next, which made Home take half a minute.

``SnapshotStore`` stands in front of the state store in the app. Inside :func:`page`, a read that was already
made is answered from memory, and the reads the same page made last time are fetched together before it asks.
The memory lives for one drawing of one page, for one person, and is never shared: nothing is shown from an
earlier visit. What is remembered between drawings is only *which* reads a page makes, never what they returned.

Any write empties it, and actions that change something read past it (:func:`fresh`), so a decision is always
checked against what is stored now.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Any

from gaia.adapters.base import Row, StateStore
from gaia.services import items

REMEMBERED = 200  # pages (one per person and page) whose list of reads is kept
MOST_AHEAD = 120  # reads fetched ahead for one page

Read = tuple[str, str, Row | None, dict[str, Any]]  # method, table, where, the other arguments
Usual = Callable[[], Iterable[Read]]  # what a page reads, for the first time it is drawn


class _Page:
    """One drawing of a page: the answers so far, and which part of the page is asking."""

    def __init__(self) -> None:
        self.answers: dict[tuple[str, str], Any] = {}  # (table, the whole question) -> answer
        self.part: tuple[str, ...] | None = None
        self.asked: OrderedDict[tuple[str, str], Read] = OrderedDict()
        self.store: SnapshotStore | None = None


_PAGE: ContextVar[_Page | None] = ContextVar("gaia_page_reads", default=None)


def read(
    table: str, where: Row | None = None, *, order_by: str | None = None, limit: int | None = None
) -> Read:
    """A ``select`` written down, for ``usual``."""
    return "select", table, where, {"order_by": order_by, "limit": limit}


def _key(method: str, table: str, where: Row | None, more: dict[str, Any]) -> tuple[str, str]:
    """Values keep their type: ``True`` and ``"True"`` are different questions."""

    def plain(v: Any) -> Any:
        if isinstance(v, set | frozenset):
            return ["set", sorted(map(repr, v))]
        return repr(v)

    return table.lower(), json.dumps(
        [method, sorted((where or {}).items()), sorted(more.items())], default=plain
    )


def _copy(answer: Any) -> Any:
    """Callers change the rows they get, so each gets its own."""
    return [dict(r) for r in answer] if isinstance(answer, list) else answer


@contextlib.contextmanager
def drawing() -> Iterator[None]:
    """One drawing, or one pass, on its own snapshot. Inside another one this is part of that one. It can start
    before there is a store, so what starting the app reads isn't read again by the page that waits for it."""
    if _PAGE.get() is not None:
        yield
        return
    page = _Page()
    token = _PAGE.set(page)
    try:
        yield
        if page.store is not None:  # not after an error or a rerun halfway: that list would be short
            page.store._remember(page)
    finally:
        _PAGE.reset(token)


@contextlib.contextmanager
def fresh() -> Iterator[None]:
    """Read what is stored now, for an action that changes something. The page reads again afterwards."""
    page = _PAGE.get()
    if page is None:
        yield
        return
    token = _PAGE.set(None)
    try:
        yield
    finally:
        _PAGE.reset(token)
        page.answers.clear()


def aside(run: Callable[[], None], name: str) -> threading.Thread:
    """Do ``run`` beside the page, as the same person, reading what is stored now. The page doesn't wait for it,
    so it is for what a decision sets off, never for the decision itself."""

    def alone() -> None:
        _PAGE.set(None)
        run()

    t = threading.Thread(target=contextvars.copy_context().run, args=(alone,), name=name)
    t.start()
    return t


class SnapshotStore:
    """A state store that answers a repeated read from memory while a page is being drawn."""

    def __init__(self, store: StateStore, workers: int | None = None) -> None:
        self.inner = store
        self.dialect = store.dialect
        # How many reads may run side by side. 1 (the local store) means nothing is fetched ahead.
        self.workers = int(getattr(store, "parallel_reads", 1)) if workers is None else workers
        self._pool = (
            ThreadPoolExecutor(self.workers, thread_name_prefix="gaia-read") if self.workers > 1 else None
        )
        self._usual: OrderedDict[tuple[str, ...], list[Read]] = OrderedDict()
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:  # what isn't read through the page: history, properties, ...
        if name == "inner":  # not built yet (copy, pickle)
            raise AttributeError(name)
        return getattr(self.inner, name)

    # -- one page ----------------------------------------------------------------------------------
    @contextlib.contextmanager
    def page(self, *part: str, usual: Usual = tuple) -> Iterator[None]:
        """Draw one page (or run one pass) on its own snapshot. Inside another page this is part of that one."""
        if _PAGE.get() is not None:
            yield
            return
        with drawing():
            self.ahead(*part, usual=usual)
            yield

    def ahead(self, *part: str, usual: Usual = tuple) -> None:
        """This part of the page starts here: fetch together what it read last time, or for the same part and
        another person (``part`` ends with who), or ``usual`` the first time."""
        page = _PAGE.get()
        if page is None:
            return
        self._remember(page)
        page.store, page.part, page.asked = self, part, OrderedDict()
        if self._pool is None:
            return
        with self._lock:
            reads = self._usual.get(part)
            if reads is None and len(part) > 1:
                same = (v for k, v in reversed(self._usual.items()) if len(k) > 1 and k[:-1] == part[:-1])
                reads = next(same, None)
        self._fetch(page, reads if reads is not None else usual())

    def start(self, usual: Usual) -> None:
        """The app is starting: learn which tables exist and fetch ``usual``, all at the same time."""
        look = getattr(self.inner, "look_up_tables", None)
        looking = self._pool.submit(look) if self._pool is not None and callable(look) else None
        self.ahead("start", usual=usual)
        if looking is not None:
            with contextlib.suppress(Exception):  # before setup: each table is looked up when it is needed
                looking.result()

    def together(self, reads: Iterable[Read]) -> None:
        """Fetch these now, side by side: for a page that has just learned what it reads next."""
        page = _PAGE.get()
        if page is not None and not items.in_transaction():
            self._fetch(page, reads)

    def _fetch(self, page: _Page, reads: Iterable[Read]) -> None:
        if self._pool is None:
            return
        todo = {k: r for r in list(reads)[:MOST_AHEAD] if (k := _key(*r)) not in page.answers}
        # A failed read isn't kept: the page asks again itself and handles the error where it always did.
        for k, got in zip(todo, self._pool.map(self._try, todo.values()), strict=True):
            if got is not None:
                page.answers[k] = got[0]

    def _try(self, read: Read) -> tuple[Any] | None:
        try:
            return (self._ask(*read),)
        except Exception:
            return None

    def _remember(self, page: _Page) -> None:
        if page.part is None or not page.asked:
            return
        with self._lock:
            self._usual[page.part] = list(page.asked.values())
            self._usual.move_to_end(page.part)
            while len(self._usual) > REMEMBERED:
                self._usual.popitem(last=False)

    def _ask(self, method: str, table: str, where: Row | None, more: dict[str, Any]) -> Any:
        if method == "table_exists":
            return self.inner.table_exists(table)
        if method == "select":
            return self.inner.select(table, where, **more)
        return getattr(self.inner, method)(table, where, **more)

    def _read(self, method: str, table: str, where: Row | None = None, **more: Any) -> Any:
        page = _PAGE.get()
        if page is None or items.in_transaction():  # a rollback must not leave an answer behind
            return self._ask(method, table, where, more)
        key = _key(method, table, where, more)
        page.asked.setdefault(key, (method, table, dict(where) if where else where, more))
        if key not in page.answers:
            page.answers[key] = self._ask(method, table, where, more)
        return _copy(page.answers[key])

    def _changed(self, table: str | None = None) -> None:
        """Forget what a write may have changed: the table's own rows and every view, or everything."""
        page = _PAGE.get()
        if page is None:
            return
        for key in list(page.answers):
            if table is None or key[0] == table.lower() or key[0].startswith("gaia_v_"):
                del page.answers[key]

    # -- reads -------------------------------------------------------------------------------------
    def select(
        self,
        table: str,
        where: Row | None = None,
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[Row]:
        rows: list[Row] = self._read("select", table, where, order_by=order_by, limit=limit)
        return rows

    def select_window(self, table: str, where: Row | None = None, **more: Any) -> list[Row]:
        rows: list[Row] = self._read("select_window", table, where, **more)
        return rows

    def table_exists(self, name: str) -> bool:
        return bool(self._read("table_exists", name))

    def qualified(self, name: str) -> str:
        return self.inner.qualified(name)

    def forget_tables(self) -> None:
        """The tables were replaced while the app was running (a demo reset): nothing read before counts."""
        if callable(forget := getattr(self.inner, "forget_tables", None)):
            forget()
        self._changed()

    # -- writes ------------------------------------------------------------------------------------
    def execute_script(self, sql: str) -> None:
        try:
            self.inner.execute_script(sql)
        finally:
            self._changed()

    def insert(self, table: str, rows: Sequence[Row]) -> None:
        try:
            self.inner.insert(table, rows)
        finally:
            self._changed(table)

    def insert_if_absent(self, table: str, row: Row, key: Sequence[str]) -> bool:
        try:
            return bool(self.inner.insert_if_absent(table, row, key))
        finally:
            self._changed(table)

    def insert_absent(self, table: str, rows: Sequence[Row], key: Sequence[str]) -> list[bool]:
        try:
            return list(self.inner.insert_absent(table, rows, key))
        finally:
            self._changed(table)

    def update(self, table: str, values: Row, where: Row) -> int:
        try:
            return self.inner.update(table, values, where)
        finally:
            self._changed(table)

    def delete(self, table: str, where: Row) -> int:
        try:
            return self.inner.delete(table, where)
        finally:
            self._changed(table)

    def create_or_replace_view(self, name: str, select_sql: str) -> None:
        try:
            self.inner.create_or_replace_view(name, select_sql)
        finally:
            self._changed()


def page(store: Any, *part: str, usual: Usual = tuple) -> Any:
    """``store.page(...)`` where the store has snapshots, and nothing special for any other store."""
    return store.page(*part, usual=usual) if isinstance(store, SnapshotStore) else contextlib.nullcontext()


def ahead(store: Any, *part: str, usual: Usual = tuple) -> None:
    if isinstance(store, SnapshotStore):
        store.ahead(*part, usual=usual)


def together(store: Any, reads: Iterable[Read]) -> None:
    if isinstance(store, SnapshotStore):
        store.together(reads)
