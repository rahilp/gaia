"""Chat and embeddings through Databricks Model Serving endpoints (spec 8.6).

Uses the endpoint's OpenAI-compatible ``/serving-endpoints/<name>/invocations`` API through the SDK's
authenticated client, so the job's or app's own identity is used and no key is stored anywhere.
"""

from __future__ import annotations

import contextvars
import logging
import queue
import threading
import time
from collections.abc import Callable
from functools import partial
from typing import Any

from gaia.llm.backends.base import ChatResult, estimate_tokens

log = logging.getLogger(__name__)

RETRY_STATUS = ("429", "503", "504", "REQUEST_LIMIT_EXCEEDED", "TEMPORARILY_UNAVAILABLE")
# Databricks refuses a larger request outright on a small workspace (16 to 32 texts, whatever the wait), and takes
# small ones one after another (D-251).
EMBED_BATCH = 8


# Embeddings only help rank: every caller carries on without them, so a job doesn't wait out the SDK's own five
# minutes of retries for an endpoint that doesn't answer (D-228).
EMBED_WAIT_S = 60.0


def _within(seconds: float, call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """The call's answer, or ``TimeoutError``. The call itself can't be stopped, so it is left behind."""
    got: queue.Queue[tuple[bool, Any]] = queue.Queue()
    ctx = contextvars.copy_context()

    def run() -> None:
        try:
            got.put((True, ctx.run(call)))
        except Exception as e:
            got.put((False, e))

    threading.Thread(target=run, daemon=True, name="gaia-embed").start()
    try:
        ok, value = got.get(timeout=seconds)
    except queue.Empty:
        raise TimeoutError(f"no answer in {seconds:.0f} seconds") from None
    if not ok:
        raise value
    return dict(value)


class DatabricksBackend:
    name = "databricks"

    def __init__(
        self,
        workspace: Any,
        chat_endpoint: str,
        embed_endpoint: str = "",
        *,
        response_format: str = "none",
        temperature: float = 0.0,
        attempts: int = 4,
        backoff_s: float = 2.0,
    ) -> None:
        if not chat_endpoint:
            raise ValueError("llm.chat_endpoint is not set (see docs/INSTALL_DATABRICKS.md)")
        self.w = workspace
        self.chat_endpoint = chat_endpoint
        self.embed_endpoint = embed_endpoint
        self.response_format = response_format
        self.temperature = temperature
        self.attempts = attempts
        self.backoff_s = backoff_s

    def with_chat_endpoint(self, endpoint: str) -> DatabricksBackend:
        """The same workspace and settings on another chat endpoint (a second opinion, D-187)."""
        return DatabricksBackend(
            self.w,
            endpoint,
            self.embed_endpoint,
            response_format=self.response_format,
            temperature=self.temperature,
            attempts=self.attempts,
            backoff_s=self.backoff_s,
        )

    def _invoke(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(1, self.attempts + 1):
            try:
                res = self.w.api_client.do("POST", f"/serving-endpoints/{endpoint}/invocations", body=body)
                return dict(res or {})
            except Exception as e:  # rate limits and brief outages: back off and retry
                if attempt == self.attempts or not any(code in str(e) for code in RETRY_STATUS):
                    raise
                wait = self.backoff_s * 2 ** (attempt - 1)
                log.info("endpoint %s busy (%s); retrying in %.0fs", endpoint, e, wait)
                time.sleep(wait)
        raise AssertionError("unreachable")

    def chat(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int | None,
    ) -> ChatResult:
        body: dict[str, Any] = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": self.temperature,
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if self.response_format == "json_object":
            body["response_format"] = {"type": "json_object"}
        elif self.response_format == "json_schema" and json_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": purpose.replace(".", "_")[:64],
                    "schema": json_schema,
                    "strict": False,
                },
            }
        res = self._invoke(self.chat_endpoint, body)
        choices = res.get("choices") or []
        if not choices:
            raise RuntimeError(f"{self.chat_endpoint} returned no choices")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):  # some models return content parts
            content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        text = str(content or "")
        usage = res.get("usage") or {}
        return ChatResult(
            text=text,
            input_tokens=int(usage.get("prompt_tokens") or estimate_tokens(system + user)),
            output_tokens=int(usage.get("completion_tokens") or estimate_tokens(text)),
            model=str(res.get("model") or self.chat_endpoint),
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not self.embed_endpoint:
            raise RuntimeError("llm.embed_endpoint is not set")
        out: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start : start + EMBED_BATCH]
            res = _within(EMBED_WAIT_S, partial(self._invoke, self.embed_endpoint, {"input": batch}))
            data = sorted(res.get("data") or [], key=lambda d: int(d.get("index", 0)))
            if len(data) != len(batch):
                raise RuntimeError(
                    f"{self.embed_endpoint} returned {len(data)} embeddings for {len(batch)} texts"
                )
            out.extend([float(x) for x in d["embedding"]] for d in data)
        return out
