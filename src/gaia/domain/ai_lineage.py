"""AI lineage (D-132): which AI call drafted an item version, and which version it was derived from.

Pure: ``services.items`` imports it without the LLM package. The gateway builds an ``AICall`` per logged call;
call sites wrap the writes for that call in ``drafted_by(call)``, so ``items.add_version`` stamps the creation
audit row with the call without each writer passing it.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
R = TypeVar("R")


@dataclass(frozen=True)
class AICall:
    call_id: str
    run_id: str | None = None
    backend: str | None = None
    model: str | None = None
    endpoint: str | None = None
    prompt_template: str | None = None
    prompt_version: str | None = None
    prompt_hash: str | None = None
    response_hash: str | None = None
    called_at: Any = None
    manifest: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)


@dataclass(frozen=True)
class Lineage:
    call: AICall | None = None
    derived_from: str | None = None  # "<item_type>:<id>:v<n>" (or another entity)

    def audit_fields(self) -> dict[str, str | None]:
        c = self.call
        return {
            "ai_call_id": c.call_id if c else None,
            "ai_run_id": c.run_id if c else None,
            "ai_model": c.model if c else None,
            "ai_endpoint": c.endpoint if c else None,
            "prompt_template": c.prompt_template if c else None,
            "prompt_version": c.prompt_version if c else None,
            "prompt_hash": c.prompt_hash if c else None,
            "derived_from": self.derived_from,
        }


_CALL: ContextVar[AICall | None] = ContextVar("gaia_ai_call", default=None)


def current() -> AICall | None:
    return _CALL.get()


@contextmanager
def drafted_by(call: AICall | None) -> Iterator[AICall | None]:
    """Items written in this block were drafted by ``call`` (None: nothing changes)."""
    if call is None:
        yield None
        return
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)


def scoped(fn: Callable[P, R]) -> Callable[P, R]:
    """A call adopted inside ``fn`` (see ``adopt``) stops applying when ``fn`` returns."""

    @functools.wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _CALL.set(_CALL.get())
        try:
            return fn(*args, **kwargs)
        finally:
            _CALL.reset(token)

    return run


def adopt(call: AICall | None) -> None:
    """Items written from here to the end of the enclosing ``scoped`` function were drafted by ``call``."""
    if call is not None:
        _CALL.set(call)


_DERIVED: ContextVar[str | None] = ContextVar("gaia_derived_from", default=None)


def derived_source() -> str | None:
    return _DERIVED.get()


@contextmanager
def derived_from(source: str | None) -> Iterator[None]:
    """New items written in this block derive from ``source`` (an item version or other entity)."""
    token = _DERIVED.set(source)
    try:
        yield
    finally:
        _DERIVED.reset(token)


def ref(item_type: str, item_id: str, version: Any) -> str:
    return f"{item_type}:{item_id}:v{version}"
