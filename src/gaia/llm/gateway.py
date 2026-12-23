"""LLM gateway (spec 8.6): structured output, validation with one retry, budgets and call logging."""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Generic, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from gaia.adapters.base import StateStore
from gaia.domain import audit_context, evidence
from gaia.domain.ai_lineage import AICall
from gaia.domain.config import LLMConfig
from gaia.domain.scrub import scrub_error
from gaia.llm.backends.base import ChatBackend
from gaia.llm.templates import RenderedPrompt

T = TypeVar("T", bound=BaseModel)


class BudgetExceeded(RuntimeError):
    """The run or month token budget is spent. Callers record remaining items as ``pending_ai``."""


class AIFailed(RuntimeError):
    """The model did not return valid output after one retry. Callers mark items ``ai_failed``."""


@dataclass(frozen=True)
class Completion(Generic[T]):
    """A validated answer and the logged call that produced it (D-132)."""

    value: T
    call: AICall
    dropped: int = 0  # list items left out because they didn't fit the schema


class LLMGateway(Protocol):
    def complete_json(
        self, purpose: str, prompt: RenderedPrompt, schema: type[T], *, max_tokens: int | None = None
    ) -> T: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def embed_logged(
    gateway: Any, texts: list[str], *, purpose: str, manifest: dict[str, Any] | None = None
) -> list[list[float]]:
    """Embed through the gateway with its purpose logged; a gateway without logging embeds as before."""
    if isinstance(gateway, Gateway):
        return gateway.embed(texts, purpose=purpose, manifest=manifest)
    return list(gateway.embed(texts))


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


def keep_valid(schema: type[T], text: str) -> tuple[T, int] | None:
    """The answer without the list items that don't fit the schema, and how many were left out. Only for a
    schema that names its list in ``KEEP_VALID``, when nothing else is wrong and an item is left."""
    name = getattr(schema, "KEEP_VALID", None)
    try:
        data = parse_json_text(text)
        items = data.get(name) if name and isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        try:
            return schema.model_validate(data), 0
        except ValidationError as e:
            locs = [err["loc"] for err in e.errors()]
        if any(len(loc) < 2 or loc[0] != name for loc in locs):
            return None
        bad = {loc[1] for loc in locs}
        good = [x for i, x in enumerate(items) if i not in bad]
        return (schema.model_validate({**data, name: good}), len(bad)) if good else None
    except ValueError:  # not JSON, or still invalid
        return None


def month_tokens_used(store: StateStore, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    start = datetime(now.year, now.month, 1, tzinfo=UTC).isoformat()
    total = 0
    for r in store.select("gaia_llm_calls"):
        if r.get("call_kind") == "embed":  # embeddings are logged, not budgeted
            continue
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
        privacy_fingerprint: str | None = None,
        privacy_version: Callable[[], str | None] | str | None = None,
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
        self.last_call: AICall | None = None
        self.last_dropped = 0
        self.privacy_fingerprint = privacy_fingerprint
        self.privacy_version_of = privacy_version if callable(privacy_version) else None
        self._privacy_version: str | None = privacy_version if isinstance(privacy_version, str) else None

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
    def room_for_extras(self) -> bool:
        """Whether the month's budget still has more than the share kept for drafting (D-187). Second opinions
        and explanations of failed jobs are only asked for while it does."""
        kept = self.cfg.max_tokens_per_month * self.cfg.reserve_for_drafts
        return (
            self.run_tokens < self.cfg.max_tokens_per_run
            and self.month_tokens < self.cfg.max_tokens_per_month - kept
        )

    def complete(
        self,
        purpose: str,
        prompt: RenderedPrompt,
        schema: type[T],
        *,
        max_tokens: int | None = None,
        backend: ChatBackend | None = None,
    ) -> Completion[T]:
        """A validated answer plus its logged call. Each attempt is one row; a retry names the first.
        ``backend``: another model for this call (a second opinion); it spends from the same budgets."""
        json_schema = schema.model_json_schema()
        via = backend or self.backend
        user = prompt.user
        last_error = ""
        first: str | None = None
        for attempt in (1, 2):
            self._check_budget()
            started = time.monotonic()
            retry_of = first if attempt == 2 else None
            try:
                res = via.chat(
                    purpose=purpose,
                    system=prompt.system,
                    user=user,
                    json_schema=json_schema,
                    max_tokens=max_tokens,
                )
            except Exception as e:  # backend/network failure: log and treat like an invalid answer
                call = self._log(
                    prompt,
                    None,
                    int((time.monotonic() - started) * 1000),
                    "error",
                    scrub_error(repr(e)),
                    attempt=attempt,
                    retry_of=retry_of,
                    backend=via,
                )
                first = first or call.call_id
                last_error = f"backend error: {scrub_error(e)}"
                continue
            latency = int((time.monotonic() - started) * 1000)
            self.run_tokens += res.input_tokens + res.output_tokens
            self.month_tokens += res.input_tokens + res.output_tokens
            try:
                parsed = schema.model_validate(parse_json_text(res.text))
            except (ValueError, ValidationError) as e:
                last_error = str(e)[:2000]  # raw text: the retry prompt only, never stored
                # still wrong after the retry: one bad item doesn't cost the good ones
                if attempt == 2 and (kept := keep_valid(schema, res.text)) is not None:
                    call = self._log(
                        prompt,
                        res,
                        latency,
                        "ok_after_retry",
                        f"left out {kept[1]} items; {invalid_summary(e)}",
                        attempt=attempt,
                        retry_of=retry_of,
                        backend=via,
                    )
                    return Completion(kept[0], call, kept[1])
                call = self._log(
                    prompt,
                    res,
                    latency,
                    "invalid",
                    invalid_summary(e),
                    attempt=attempt,
                    retry_of=retry_of,
                    backend=via,
                )
                first = first or call.call_id
                user = (
                    prompt.user
                    + "\n\nYour previous answer was not valid for the schema. Fix it and answer with JSON only.\n"
                    + f"Validation error:\n{last_error}"
                )
                continue
            call = self._log(
                prompt,
                res,
                latency,
                "ok" if attempt == 1 else "ok_after_retry",
                None,
                attempt=attempt,
                retry_of=retry_of,
                backend=via,
            )
            return Completion(parsed, call)
        raise AIFailed(f"{purpose}: no valid output after retry: {scrub_error(last_error)}")

    def complete_json(
        self,
        purpose: str,
        prompt: RenderedPrompt,
        schema: type[T],
        *,
        max_tokens: int | None = None,
        backend: ChatBackend | None = None,
    ) -> T:
        c = self.complete(purpose, prompt, schema, max_tokens=max_tokens, backend=backend)
        self.last_call = c.call
        self.last_dropped = c.dropped
        return c.value

    def ping(self, *, purpose: str = "connection_test") -> AICall:
        """A tiny chat call that checks the endpoint answers; logged like any call. Raises on failure."""
        prompt = RenderedPrompt(purpose=purpose, version=1, system="Reply with {}", user="ping")
        started = time.monotonic()
        try:
            res = self.backend.chat(
                purpose=purpose, system=prompt.system, user=prompt.user, json_schema=None, max_tokens=8
            )
        except Exception as e:
            self._log(prompt, None, int((time.monotonic() - started) * 1000), "error", scrub_error(repr(e)))
            raise
        self.last_call = self._log(prompt, res, int((time.monotonic() - started) * 1000), "ok", None)
        return self.last_call

    def embed(
        self, texts: list[str], *, purpose: str = "embedding", manifest: dict[str, Any] | None = None
    ) -> list[list[float]]:
        """Embeddings, logged like a chat call (D-133): input count and fingerprints, never the texts. Not
        counted against the token budgets."""
        started = time.monotonic()
        prompt_hash = evidence.sha256("\x00".join(texts))
        try:
            vectors = self.backend.embed(texts)
        except Exception as e:
            self._log_embed(
                purpose, texts, prompt_hash, None, started, "error", scrub_error(repr(e)), manifest
            )
            raise
        self._log_embed(purpose, texts, prompt_hash, vectors, started, "ok", None, manifest)
        return vectors

    # -- logging ----------------------------------------------------------------------------------
    def _privacy(self) -> tuple[str | None, str | None]:
        if self._privacy_version is None and callable(self.privacy_version_of):
            try:
                self._privacy_version = str(self.privacy_version_of() or "config")
            except Exception:
                self._privacy_version = "config"
        return self.privacy_fingerprint, self._privacy_version

    def _context_fields(self) -> dict[str, Any]:
        ctx = audit_context.current()
        return {
            "actor": ctx.principal,
            "requested_by": ctx.requested_by,
            "channel": ctx.channel,
            "auth_method": ctx.auth_method,
            "session_id": ctx.session_id,
            "request_id": ctx.request_id,
            "correlation_id": ctx.correlation_id,
            "platform_run_id": ctx.platform_run_id,
        }

    def _endpoint(self, kind: str, backend: ChatBackend | None = None) -> str:
        b = backend or self.backend
        attr = "embed_endpoint" if kind == "embed" else "chat_endpoint"
        return str(getattr(b, attr, None) or getattr(b, "endpoint", None) or b.name)

    def _insert(self, row: dict[str, Any]) -> None:
        if self.store is None:
            return
        row = {k: v for k, v in row.items() if v is not None}
        row = evidence.known_columns(self.store, "gaia_llm_calls", row)
        self.store.insert("gaia_llm_calls", [evidence.stamp(self.store, "gaia_llm_calls", row)])

    def _log(
        self,
        prompt: RenderedPrompt,
        res: Any,
        latency: int,
        status: str,
        error: str | None,
        *,
        attempt: int = 1,
        retry_of: str | None = None,
        backend: ChatBackend | None = None,
    ) -> AICall:
        self.calls += 1
        via = backend or self.backend
        in_t = res.input_tokens if res else 0
        out_t = res.output_tokens if res else 0
        cost = in_t / 1000 * self.cfg.cost_per_1k_input + out_t / 1000 * self.cfg.cost_per_1k_output
        man = prompt.manifest or {}
        fp, ver = self._privacy()
        run_id = self.run_id or audit_context.current().run_id
        call = AICall(
            call_id=str(uuid.uuid4()),
            run_id=run_id,
            backend=via.name,
            model=res.model if res else None,
            endpoint=self._endpoint("chat", via),
            prompt_template=prompt.template,
            prompt_version=str(prompt.version),
            prompt_hash=prompt.hash,  # never the prompt itself: it can hold sample values
            response_hash=evidence.sha256(res.text) if res is not None and res.text is not None else None,
            called_at=datetime.now(UTC),
            manifest=man,
        )
        self._insert(
            {
                "call_id": call.call_id,
                "run_id": run_id,
                "module": self.module,
                "purpose": prompt.purpose,
                "backend": call.backend,
                "model": call.model,
                "prompt_template": call.prompt_template,
                "prompt_version": call.prompt_version,
                "prompt_hash": call.prompt_hash,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "latency_ms": latency,
                "est_cost": round(cost, 6),
                "status": status,
                "error": error,
                "called_at": call.called_at,
                "call_kind": "chat",
                "endpoint": call.endpoint,
                "attempt": attempt,
                "retry_of": retry_of,
                **self._context_fields(),
                **_manifest_fields(man),
                "privacy_fingerprint": fp,
                "privacy_version": ver,
                "response_hash": call.response_hash,
            }
        )
        return call

    def _log_embed(
        self,
        purpose: str,
        texts: list[str],
        prompt_hash: str,
        vectors: list[list[float]] | None,
        started: float,
        status: str,
        error: str | None,
        manifest: dict[str, Any] | None,
    ) -> None:
        fp, ver = self._privacy()
        man = manifest or {}
        self._insert(
            {
                "call_id": str(uuid.uuid4()),
                "run_id": self.run_id or audit_context.current().run_id,
                "module": self.module,
                "purpose": purpose,
                "backend": self.backend.name,
                "model": None,
                "prompt_template": None,
                "prompt_version": None,
                "prompt_hash": prompt_hash,
                "input_tokens": sum(len(t) for t in texts) // 4,  # an estimate; not budgeted
                "output_tokens": 0,
                "latency_ms": int((time.monotonic() - started) * 1000),
                "est_cost": 0.0,
                "status": status,
                "error": error,
                "called_at": datetime.now(UTC),
                "call_kind": "embed",
                "endpoint": self._endpoint("embed"),
                "attempt": 1,
                "input_count": len(texts),
                **self._context_fields(),
                **_manifest_fields(man),
                "privacy_fingerprint": fp,
                "privacy_version": ver,
                "response_hash": evidence.sha256(json.dumps(vectors)) if vectors is not None else None,
            }
        )


def _manifest_fields(man: dict[str, Any]) -> dict[str, Any]:
    if not man:
        return {}
    return {
        "tables_json": json.dumps(man.get("tables") or []),
        "columns_json": json.dumps(man.get("columns") or []),
        "sample_values_sent": int(man.get("sample_values_sent") or 0),
        "masked_columns_json": json.dumps(man.get("masked_columns") or []),
        "manifest_json": json.dumps(man, sort_keys=True, default=str),
    }


def invalid_summary(e: BaseException) -> str:
    """The invalid-output error as counts and field paths only: pydantic quotes the model's answer (D-133)."""
    if isinstance(e, ValidationError):
        paths = [".".join(str(p) for p in err.get("loc", ())) or "(root)" for err in e.errors()]
        return f"invalid output: {len(paths)} errors at {', '.join(paths)[:300]}"
    if "no JSON" in str(e):
        return "invalid output: no JSON object"
    return f"invalid output: {type(e).__name__}"
