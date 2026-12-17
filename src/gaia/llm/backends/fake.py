"""Deterministic fake backend for tests and local demos (spec 15.2).

Order of answers for a call:
1. A canned response file ``<responses_dir>/<purpose>/<key>.json`` (``key`` = the context's ``table`` or
   ``name``, else the prompt hash). ``RecordingBackend`` writes these from a real dev run.
2. A heuristic responder for the purpose (``fake_heuristics``). It reads only the ``<context>`` block,
   exactly what a real model would see, so e2e tests also prove the context carries the evidence.

``fail_first`` makes the next N calls return invalid JSON, to exercise the gateway's retry path.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gaia.llm.backends.base import ChatBackend, ChatResult, estimate_tokens
from gaia.llm.templates import extract_context

Responder = Callable[[dict[str, Any]], dict[str, Any]]


def _key(ctx: dict[str, Any], user: str) -> str:
    raw = str(ctx.get("table") or ctx.get("name") or ctx.get("target_entity") or "")
    if raw:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)
    return hashlib.sha256(user.encode()).hexdigest()[:16]


class FakeBackend:
    name = "fake"

    def __init__(
        self,
        responses_dir: str | Path | None = None,
        responders: dict[str, Responder] | None = None,
        *,
        fail_first: int = 0,
    ) -> None:
        self.responses_dir = Path(responses_dir) if responses_dir else None
        from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS

        self.responders: dict[str, Responder] = DEFAULT_RESPONDERS if responders is None else responders
        self.fail_first = fail_first
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int | None,
    ) -> ChatResult:
        ctx = extract_context(user)
        self.calls.append({"purpose": purpose, "context": ctx})
        if self.fail_first > 0:
            self.fail_first -= 1
            text = '{"oops": "not the schema"'
        else:
            text = json.dumps(self._answer(purpose, ctx, user))
        return ChatResult(
            text=text,
            input_tokens=estimate_tokens(system) + estimate_tokens(user),
            output_tokens=estimate_tokens(text),
            model="fake-heuristic-v1",
        )

    def _answer(self, purpose: str, ctx: dict[str, Any], user: str) -> dict[str, Any]:
        if self.responses_dir:
            path = self.responses_dir / purpose / f"{_key(ctx, user)}.json"
            if path.exists():
                data: dict[str, Any] = json.loads(path.read_text())
                return data
        fn = self.responders.get(purpose)
        if fn is None:
            raise KeyError(f"fake backend has no canned response or responder for purpose {purpose!r}")
        return fn(ctx)

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [hash_embedding(t) for t in texts]


def hash_embedding(text: str, dims: int = 128) -> list[float]:
    """Deterministic bag-of-tokens embedding (character trigrams + words), L2-normalized."""
    vec = [0.0] * dims
    t = re.sub(r"[^a-z0-9 ]", " ", text.lower())
    feats = t.split() + [t[i : i + 3] for i in range(max(0, len(t) - 2))]
    for f in feats:
        h = int(hashlib.md5(f.encode()).hexdigest(), 16)
        vec[h % dims] += 1.0 if (h >> 8) & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class RecordingBackend:
    """Wraps a real backend and saves each answer as a canned response for the fake backend."""

    def __init__(self, inner: ChatBackend, out_dir: str | Path) -> None:
        self.inner = inner
        self.out_dir = Path(out_dir)
        self.name = f"record:{inner.name}"

    def chat(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int | None,
    ) -> ChatResult:
        res = self.inner.chat(
            purpose=purpose, system=system, user=user, json_schema=json_schema, max_tokens=max_tokens
        )
        try:
            data = json.loads(res.text)
        except ValueError:
            return res
        path = self.out_dir / purpose / f"{_key(extract_context(user), user)}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1))
        return res

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self.inner.embed(texts)
