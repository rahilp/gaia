"""What a chat/embedding backend must provide to the gateway."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ChatResult:
    text: str
    input_tokens: int
    output_tokens: int
    model: str


@runtime_checkable
class ChatBackend(Protocol):
    name: str

    def chat(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int | None,
    ) -> ChatResult: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def estimate_tokens(text: str) -> int:
    """Rough token count (4 chars per token) for backends that don't report usage."""
    return max(1, len(text) // 4)
