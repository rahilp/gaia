"""What one drawing of a page reads from GAIA's tables: each thing once, and side by side (D-204).

On Databricks every read is a statement on a SQL warehouse, a tenth of a second or more each. A page asks the
same questions many times (who has which role, what is installed) and used to wait for one answer before asking
the next, which made Home take half a minute.

``SnapshotStore`` stands in front of the state store in the app. Inside :func:`page`, a read that was already
made is answered from memory, and the reads the same page made last time are fetched together before it asks.
The memory lives for one drawing of one page, for one person, and is never shared: nothing is shown from an
earlier visit. What is remembered between drawings is only *which* reads a page makes, never what they returned.

Any write empties it, and actions that change something read past it (:func:`fresh`), so a decision is always
checked against what is stored now. A review decision keeps what it read itself for a few seconds, so that one
decision doesn't ask four times who has which role; what a decision writes over is checked by the write itself.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from enum import Enum
from typing import Any, TypeVar

from gaia.adapters.base import Row, StateStore
from gaia.services import items

T = TypeVar("T")
REMEMBERED = 200  # pages (one per person and page) whose list of reads is kept
MOST_AHEAD = 120  # reads fetched ahead for one page
KEEP_S = 5.0  # seconds an action keeps what it read itself
# Another process changes these while an action looks at them: who runs what, and whether masking is on
NEVER_KEPT = frozenset({"gaia_runs", "gaia_run_events", "gaia_masking_windows"})
# Yes/no and text columns a wider answer can be narrowed by here, as the store would. Not times or numbers:
# the store may write those in another way than the question does.
NARROW = frozenset(
    {
        "is_current",
        "status",
        "reviewer",
        "module",
        "role",
        "item_type",
        "entity_type",
        "asset_id",
        "column_name",
        "project_id",
        "job",
        "section",
        "pair_id",
    }
    | {t.id_col for t in items.ITEM_TYPES.values()}
)

Read = tuple[str, str, Row | None, dict[str, Any]]  # method, table, where, the other arguments
Usual = Callable[[], Iterable[Read]]  # what a page reads, for the first time it is drawn


class _Page:
    """One drawing of a page: the answers so far, and which part of the page is asking."""

    def __init__(self) -> None:
        self.answers: dict[tuple[str, str], Any] = {}  # (table, the whole question) -> answer
        self.wide: dict[tuple[str, str], Read] = {}  # the answers that hold every row they asked for
        self.part: tuple[str, ...] | None = None
        self.asked: OrderedDict[tuple[str, str], Read] = OrderedDict()
        self.store: SnapshotStore | None = None


class _Action(_Page):
    """One review decision: what it read itself, for a moment, in its own thread only."""

    def __init__(self) -> None:
        super().__init__()
        self.thread = threading.get_ident()
        self.at = time.monotonic()

    def forget(self) -> None:
        self.answers.clear()
        self.wide.clear()
        self.at = time.monotonic()


_PAGE: ContextVar[_Page | None] = ContextVar("gaia_page_reads", default=None)
_ACTION: ContextVar[_Action | None] = ContextVar("gaia_action_reads", default=None)


def _action() -> _Action | None:
    a = _ACTION.get()
    if a is None or a.thread != threading.get_ident():
        return None
    if time.monotonic() - a.at > KEEP_S:
        a.forget()
    return a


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


def _rest(wide: Read, narrow: Read) -> Row | None:
    """What ``narrow`` asks on top of ``wide``, when the answer to ``wide`` holds the whole answer to it."""
    if wide[0] != "select" or narrow[0] != "select" or wide[1].lower() != narrow[1].lower():
        return None
    if wide[3].get("limit") is not None:
        return None
    w, n = wide[2] or {}, narrow[2] or {}
    if any(k not in n or repr(n[k]) != repr(v) for k, v in w.items()):
        return None
    rest = {k: v for k, v in n.items() if k not in w}
    return rest if set(rest) <= NARROW else None


class _Unsure(Exception):
    """Whether the store would answer the same can't be told here, so it is asked."""


def _is(v: Any, want: Any) -> bool:
    if isinstance(want, list | tuple | set | frozenset):
        return any(_is(v, x) for x in want)
    if isinstance(want, Enum):
        want = want.value
    if want is None or v is None:
        return want is None and v is None
    if isinstance(want, bool) and v in (0, 1):  # SQLite keeps yes and no as 1 and 0
        return bool(v) is want
    if isinstance(want, str) and isinstance(v, str):
        return v == want
    raise _Unsure


def _narrowed(rows: list[Row], rest: Row, more: dict[str, Any]) -> list[Row]:
    out = []
    for row in rows:
        if not rest.keys() <= row.keys():
            raise _Unsure
        if all(_is(row[k], v) for k, v in rest.items()):
            out.append(row)
    for part in reversed(str(more.get("order_by") or "").split(",")):
        if not (bits := part.split()):
            continue
        held = [row.get(bits[0]) for row in out]
        if any(not isinstance(v, str | None) for v in held):
            raise _Unsure
        # nothing comes before everything else, or last in descending order, in both stores
        col = bits[0]
        out.sort(key=lambda row: (row[col] is not None, row[col] or ""), reverse=bits[-1].upper() == "DESC")
    limit = more.get("limit")
    return out if limit is None else out[: int(limit)]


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
def fresh(*, keep: bool = False) -> Iterator[None]:
    """Read what is stored now, for an action that changes something. The page reads again afterwards.
    ``keep``: this action asks each thing once, as long as nothing it asked about was written since."""
    page = _PAGE.get()
    token = _PAGE.set(None)
    # an action inside another is part of it, and one that keeps nothing keeps nothing in between either
    mine = _ACTION.set((_action() or _Action()) if keep else None)
    try:
        yield
    finally:
        _ACTION.reset(mine)
        if not keep and (outer := _action()) is not None:
            outer.forget()
        _PAGE.reset(token)
        if page is not None:
            page.answers.clear()
            page.wide.clear()


def once(what: tuple[str, ...], ask: Callable[[], T]) -> T:
    """Something asked past the state store, such as a table's columns: once for one page or one decision."""
    page = _PAGE.get() or _action()
    if page is None:
        return ask()
    key = ("once", json.dumps(what))
    if key not in page.answers:
        page.answers[key] = ask()
    got: T = page.answers[key]
    return got


def aside(run: Callable[[], None], name: str) -> threading.Thread:
    """Do ``run`` beside the page, as the same person, reading what is stored now. The page doesn't wait for it,
    so it is for what a decision sets off, never for the decision itself."""

    def alone() -> None:
        _PAGE.set(None)
        _ACTION.set(None)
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
        self._writer = (
            ThreadPoolExecutor(2, thread_name_prefix="gaia-log") if self._pool is not None else None
        )
        self._going: dict[str, list[Future[None]]] = {}  # rows on their way into each table

    def __getattr__(self, name: str) -> Any:  # what isn't read through the page: history, properties, ...
        if name == "inner":  # not built yet (copy, pickle)
            raise AttributeError(name)
        if name in ("table_history", "runner"):  # these see a table's rows or commits too
            self._arrived()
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

    def ahead(self, *part: str, usual: Usual = tuple, then: tuple[str, ...] = ()) -> None:
        """This part of the page starts here: fetch together what it read last time, or for the same part and
        another person (``part`` ends with who), or ``usual`` the first time. ``then``: the part that most
        likely follows, whose reads needn't wait for this one's."""
        page = _PAGE.get()
        if page is None:
            return
        self._remember(page)
        page.store, page.part, page.asked = self, part, OrderedDict()
        if self._pool is None:
            return
        reads = self._last(part)
        next_ = (self._last(then) or []) if then else []
        self._fetch(page, [*(reads if reads is not None else usual()), *next_])

    def _last(self, part: tuple[str, ...]) -> list[Read] | None:
        with self._lock:
            reads = self._usual.get(part)
            if reads is None and len(part) > 1:
                same = (v for k, v in reversed(self._usual.items()) if len(k) > 1 and k[:-1] == part[:-1])
                reads = next(same, None)
            return reads

    def start(self, usual: Usual) -> None:
        """The app is starting: learn which tables exist and fetch ``usual``, all at the same time."""
        look = getattr(self.inner, "look_up_tables", None)
        looking = self._pool.submit(look) if self._pool is not None and callable(look) else None
        self.ahead("start", usual=usual)
        if looking is not None:
            with contextlib.suppress(Exception):  # before setup: each table is looked up when it is needed
                looking.result()

    def together(self, reads: Iterable[Read]) -> None:
        """Fetch these now, side by side: for a page, or a decision, that knows what it reads next."""
        page = _PAGE.get() or _action()
        if page is not None and not items.in_transaction():
            reads = list(reads)
            for r in reads:  # so the next drawing asks for these first, and not for each part of them
                page.asked.setdefault(_key(*r), r)
            self._fetch(page, reads)

    def _fetch(self, page: _Page, reads: Iterable[Read]) -> None:
        if self._pool is None:
            return
        todo = {k: r for r in list(reads)[:MOST_AHEAD] if (k := _key(*r)) not in page.answers}
        # What a wider one of them, or one that is here, holds is taken from it when it is asked for
        wide = list(page.wide.values())
        for k, r in sorted(
            todo.items(), key=lambda x: (len(x[1][2] or {}), x[1][3].get("limit") is not None)
        ):
            if any(_rest(w, r) is not None for w in wide):
                del todo[k]
            else:
                wide.append(r)
        # A failed read isn't kept: the page asks again itself and handles the error where it always did.
        for (k, r), got in zip(todo.items(), self._pool.map(self._try, todo.values()), strict=True):
            if got is not None:
                self._keep(page, k, r, got[0])

    @staticmethod
    def _keep(page: _Page, key: tuple[str, str], read: Read, answer: Any) -> None:
        page.answers[key] = answer
        if read[0] == "select" and read[3].get("limit") is None:
            page.wide[key] = read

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
        self._arrived(table)
        if method in ("table_exists", "column_types"):
            return getattr(self.inner, method)(table)
        if method == "select":
            return self.inner.select(table, where, **more)
        return getattr(self.inner, method)(table, where, **more)

    def _read(self, method: str, table: str, where: Row | None = None, **more: Any) -> Any:
        page = _PAGE.get()
        if page is None and table.lower() not in NEVER_KEPT:
            page = _action()
        if page is None or items.in_transaction():  # a rollback must not leave an answer behind
            return self._ask(method, table, where, more)
        key = _key(method, table, where, more)
        asks: Read = (method, table, dict(where) if where else where, more)
        page.asked.setdefault(key, asks)
        if key not in page.answers:
            answer = self._from_wider(page, asks)
            self._keep(page, key, asks, self._ask(method, table, where, more) if answer is None else answer)
        return _copy(page.answers[key])

    @staticmethod
    def _from_wider(page: _Page, asks: Read) -> list[Row] | None:
        """The answer out of one that is here already and holds it: the approved ones out of all of them."""
        for key, wide in page.wide.items():
            if (rest := _rest(wide, asks)) is not None:
                with contextlib.suppress(_Unsure):
                    return _narrowed(page.answers[key], rest, asks[3])
        return None

    def _changed(self, table: str | None = None) -> None:
        """Forget what a write may have changed: the table's own rows and every view, or everything."""
        page = _PAGE.get() or _ACTION.get()
        if page is None:
            return
        for key in list(page.answers):
            if table is None or key[0] == table.lower() or key[0].startswith("gaia_v_"):
                del page.answers[key]
                page.wide.pop(key, None)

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
        self._arrived(name)  # for SQL that reads the table past this store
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

    def insert_meanwhile(self, table: str, rows: Sequence[Row], failed: Callable[[Exception], None]) -> None:
        """An insert that the next step needn't wait for: the row that says a change is done. Every read of the
        table through this store waits for it, so nobody sees the log without it. ``failed`` gets the error."""
        if self._writer is None or items.in_transaction():
            try:
                self.insert(table, rows)
            except Exception as e:
                failed(e)
            return

        def go() -> None:
            try:
                self.inner.insert(table, rows)
            except Exception as e:
                failed(e)

        try:
            with self._lock:
                on = [f for f in self._going.get(table.lower(), []) if not f.done()]
                self._going[table.lower()] = [*on, self._writer.submit(go)]
        except RuntimeError:  # the app is shutting down and takes no new work: write it here
            go()
        self._changed(table)

    def _arrived(self, table: str | None = None) -> None:
        """Wait for the rows on their way into ``table``; into any table for a view, or without one."""
        with self._lock:
            whole = table is None or table.lower().startswith("gaia_v_")
            going = [f for t, fs in self._going.items() if whole or t == str(table).lower() for f in fs]
        for f in going:
            f.result()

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


def ahead(store: Any, *part: str, usual: Usual = tuple, then: tuple[str, ...] = ()) -> None:
    if isinstance(store, SnapshotStore):
        store.ahead(*part, usual=usual, then=then)


def together(store: Any, reads: Iterable[Read]) -> None:
    if isinstance(store, SnapshotStore):
        store.together(reads)
