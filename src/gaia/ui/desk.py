"""Work done inside the app that takes a while: drafting with the model, trying fixes, approving many (D-202).

A page's script stops as soon as its person opens another page, and with it goes whatever it was about to show or
do next. So long work runs in a thread of the app and is kept here, by person: coming back to the page, or
reloading it, finds it still going or how it ended. It is kept in memory only. If the app restarts, what was
saved by then stays saved and the rest has to be asked for again.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import streamlit as st

from gaia.domain import audit_context
from gaia.domain.scrub import plain_error, scrub_error
from gaia.ui import redraw
from gaia.ui.model import AppModel

log = logging.getLogger(__name__)
KEEP = 24 * 3600.0  # seconds an ended piece of work waits for its person
SAID = 600.0  # seconds its outcome stays on the page once seen
QUICK = 0.8  # seconds the page waits for work that turns out to be short
LOOK = 2  # how often a page with work going looks again


@dataclass
class Work:
    key: str
    says: str  # what is going on, for the page: "Gaia is drafting rules…"
    page: str  # the title of the page it was asked for on
    started: float = field(default_factory=time.time)
    ended: float | None = None
    result: Any = None
    error: str | None = None
    part: float | None = None  # how far it is, 0 to 1, when that is known
    seen: bool = False  # its outcome was used on its page
    told: bool = False  # its end was mentioned on another page
    quiet: bool = False  # Gaia started it itself

    @property
    def going(self) -> bool:
        return self.ended is None


class Desk:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.work: dict[tuple[str, str], Work] = {}


_MAKING = threading.Lock()


def _desk(m: AppModel) -> Desk:
    with _MAKING:
        return cast(Desk, m.g.extras.setdefault("desk", Desk()))


def get(m: AppModel, key: str) -> Work | None:
    return _desk(m).work.get((m.actor.name, key))


def going(m: AppModel, key: str) -> bool:
    w = get(m, key)
    return w is not None and w.going


def mine(m: AppModel) -> list[Work]:
    """This person's work, going or ended and not seen yet."""
    d = _desk(m)
    with d.lock:
        for k in [k for k, w in d.work.items() if w.ended and time.time() - w.ended > KEEP]:
            del d.work[k]
        return [w for (who, _), w in d.work.items() if who == m.actor.name and (w.going or not w.seen)]


def start(m: AppModel, key: str, says: str, fn: Callable[[Callable[[str, float], None]], Any], *, quiet: bool = False) -> None:  # fmt: skip
    """Do ``fn`` in the background, unless the same is going already. ``fn`` gets a function to report how far it
    is, and must not draw. Then draws the page again. ``quiet``: Gaia started it itself, so other pages don't say
    that it ended, and the page goes on being drawn: drawing it again would lose the click it is answering."""
    d = _desk(m)
    with d.lock:
        old = d.work.get((m.actor.name, key))
        if old is not None and old.going:
            return
        w = d.work[(m.actor.name, key)] = Work(
            key, says, str(st.session_state.get("_at") or ""), told=quiet, quiet=quiet
        )
    ctx = audit_context.current()

    def report(text: str, part: float) -> None:
        w.says, w.part = text, min(max(part, 0.0), 1.0)

    def run() -> None:
        try:
            # a new thread has an empty context: bind who asked, and none of what the page had read
            with audit_context.bind(ctx):
                w.result = fn(report)
        except PermissionError as x:
            w.error = f"Not allowed: {plain_error(x)}"
        except (ValueError, KeyError) as x:
            w.error = plain_error(x)
        except Exception as x:
            log.warning("%s failed: %s", key, scrub_error(x, 300))
            w.error = f"That didn't work: {plain_error(x)}"
        finally:
            w.ended = time.time()

    t = threading.Thread(target=run, name=f"gaia-{key}", daemon=True)
    t.start()
    t.join(QUICK)
    if not quiet:
        st.rerun()


def show(
    m: AppModel, key: str, done: Callable[[Any], None] | None = None, *, taken: bool = False
) -> Work | None:
    """What the page says about this work: that it is going (and may be left), or how it ended. ``done`` gets the
    result once, and may draw the page again. ``taken``: ``take`` further up the page uses the result."""
    w = get(m, key)
    if w is None:
        return None
    if w.going:
        _watch(w)
        return w
    if taken and w.error is None and not w.seen:  # it ended while this page was being drawn
        st.rerun()
    first, w.seen = not w.seen, True
    if first:
        w.ended = time.time()
    if w.error is not None:
        if time.time() - (w.ended or 0) < SAID:
            st.error(w.error)
    elif first and done is not None:
        done(w.result)
    return w


def take(m: AppModel, key: str, done: Callable[[Any], None]) -> None:
    """Hand over the result once, before the fields it fills in are drawn. ``show``, called next to the button that
    started the work, says that it is going or why it failed: above the fields nobody would see it."""
    w = get(m, key)
    if w is not None and not w.going and w.error is None and not w.seen:
        w.seen, w.ended = True, time.time()
        done(w.result)


def asked(m: AppModel) -> bool:
    """Whether something this person asked for is still going."""
    return any(w.going and not w.quiet for w in mine(m))


def drop(m: AppModel, key: str) -> None:
    """Forget how this work ended."""
    d = _desk(m)
    with d.lock:
        if (w := d.work.get((m.actor.name, key))) is not None and not w.going:
            del d.work[m.actor.name, key]


def result(m: AppModel, key: str) -> Any:
    """The result of ended work, for as long as its page still says it."""
    w = get(m, key)
    if w is None or w.going or w.error is not None or time.time() - (w.ended or 0) > SAID:
        return None
    return w.result


def _watch(w: Work) -> None:
    redraw.listen(w.key)

    @st.fragment(run_every=LOOK)
    def look() -> None:
        if not w.going:
            if redraw.when_free(w.key, "Gaia is done with this." if w.error is None else "This didn't work."):
                st.rerun()
            return
        st.progress(w.part, text=w.says) if w.part is not None else st.markdown(
            f'<div class="gaia-meta"><span class="cc-spin"></span> {w.says}</div>', unsafe_allow_html=True
        )
        st.markdown(
            '<div class="gaia-meta">You can leave this page. Gaia keeps going, and the result is here when '
            "you come back.</div>",
            unsafe_allow_html=True,
        )

    look()


def tell(m: AppModel, here: str) -> None:
    """On any other page: say once that work asked for elsewhere has ended."""
    for w in mine(m):
        if w.going or w.told or w.page == here:
            continue
        w.told = True
        where = w.page or "the page where you asked"
        if w.error is None:
            st.toast(f"Gaia finished what you asked for. It's on {where}.", icon=":material/check_circle:")
        else:
            st.toast(f"Something you asked for didn't work. See {where}.", icon=":material/error:")
