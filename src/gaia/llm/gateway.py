"""LLM gateway (spec 8.6): structured output, validation with one retry, budgets and call logging."""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from gaia.adapters.base import StateStore
from gaia.domain import evidence
from gaia.domain.config import LLMConfig
from gaia.domain.scrub import scrub_error
from gaia.llm.backends.base import ChatBackend
from gaia.llm.templates import RenderedPrompt

T = TypeVar("T", bound=BaseModel)


class BudgetExceeded(RuntimeError):
    """The run or month token budget is spent. Callers record remaining items as ``pending_ai``."""


class AIFailed(RuntimeError):
    """The model did not return valid output after one retry. Callers mark items ``ai_failed``."""


class LLMGateway(Protocol):
    def complete_json(
        self, purpose: str, prompt: RenderedPrompt, schema: type[T], *, max_tokens: int | None = None
    ) -> T: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def parse_json_text(text: str) -> Any:
    s = _FENCE.sub("", text.strip()).strip()
    if not s.startswith(("{", "[")):
        start = min((i for i in (s.find("{"), s.find("[")) if i >= 0), default=-1)
        if start < 0:
            raise ValueError("no JSON object in model output")
        s = s[start:]
    end = max(s.rfind("}"), s.rfind("]"))
    return json.loads(s[: end + 1])


def month_tokens_used(store: StateStore, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    start = datetime(now.year, now.month, 1, tzinfo=UTC).isoformat()
    total = 0
    for r in store.select("gaia_llm_calls"):
        if str(r.get("called_at") or "") >= start:
            total += int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
    return total


class Gateway:
    def __init__(
        self,
        backend: ChatBackend,
        store: StateStore | None,
        cfg: LLMConfig,
        *,
        run_id: str | None = None,
        module: str = "core",
        month_used: int | None = None,
    ) -> None:
        self.backend = backend
        self.store = store
        self.cfg = cfg
        self.run_id = run_id
        self.module = module
        self.run_tokens = 0
        self.month_tokens = (
            month_used if month_used is not None else (month_tokens_used(store) if store else 0)
        )
        self.calls = 0

    # -- budget -----------------------------------------------------------------------------------
    def _check_budget(self) -> None:
        if self.run_tokens >= self.cfg.max_tokens_per_run:
            raise BudgetExceeded(
                f"run token budget reached ({self.run_tokens}/{self.cfg.max_tokens_per_run})"
            )
        if self.month_tokens >= self.cfg.max_tokens_per_month:
            raise BudgetExceeded(
                f"monthly token budget reached ({self.month_tokens}/{self.cfg.max_tokens_per_month})"
            )

    # -- main entry -------------------------------------------------------------------------------
    def complete_json(
        self, purpose: str, prompt: RenderedPrompt, schema: type[T], *, max_tokens: int | None = None
    ) -> T:
        json_schema = schema.model_json_schema()
        user = prompt.user
        last_error = ""
        for attempt in (1, 2):
            self._check_budget()
            started = time.monotonic()
            try:
                res = self.backend.chat(
                    purpose=purpose,
                    system=prompt.system,
                    user=user,
                    json_schema=json_schema,
                    max_tokens=max_tokens,
                )
            except Exception as e:  # backend/network failure: log and treat like an invalid answer
                self._log(
                    prompt, None, int((time.monotonic() - started) * 1000), "error", scrub_error(repr(e))
                )
                last_error = f"backend error: {scrub_error(e)}"
                continue
            latency = int((time.monotonic() - started) * 1000)
            self.run_tokens += res.input_tokens + res.output_tokens
            self.month_tokens += res.input_tokens + res.output_tokens
            try:
                parsed = schema.model_validate(parse_json_text(res.text))
            except (ValueError, ValidationError) as e:
                last_error = str(e)[:2000]
                self._log(
                    prompt, res, latency, "invalid", scrub_error(last_error)
                )  # raw text: retry prompt only
                user = (
                    prompt.user
                    + "\n\nYour previous answer was not valid for the schema. Fix it and answer with JSON only.\n"
                    + f"Validation error:\n{last_error}"
                )
                continue
            self._log(prompt, res, latency, "ok" if attempt == 1 else "ok_after_retry", None)
            return parsed
        raise AIFailed(f"{purpose}: no valid output after retry: {scrub_error(last_error)}")

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self.backend.embed(texts)

    # -- logging ----------------------------------------------------------------------------------
    def _log(self, prompt: RenderedPrompt, res: Any, latency: int, status: str, error: str | None) -> None:
        self.calls += 1
        if self.store is None:
            return
        in_t = res.input_tokens if res else 0
        out_t = res.output_tokens if res else 0
        cost = in_t / 1000 * self.cfg.cost_per_1k_input + out_t / 1000 * self.cfg.cost_per_1k_output
        row = evidence.stamp(
            self.store,
            "gaia_llm_calls",
            {
                "call_id": str(uuid.uuid4()),
                "run_id": self.run_id,
                "module": self.module,
                "purpose": prompt.purpose,
                "backend": self.backend.name,
                "model": res.model if res else None,
                "prompt_template": prompt.template,
                "prompt_version": str(prompt.version),
                "prompt_hash": prompt.hash,  # never the prompt itself: it can hold sample values
                "input_tokens": in_t,
                "output_tokens": out_t,
                "latency_ms": latency,
                "est_cost": round(cost, 6),
                "status": status,
                "error": error,
                "called_at": datetime.now(UTC),
            },
        )
        self.store.insert("gaia_llm_calls", [row])
