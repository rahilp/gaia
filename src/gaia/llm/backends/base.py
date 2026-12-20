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


class ModelsNotApproved(RuntimeError):
    """The customer hasn't approved the model endpoints yet (D-053, D-157)."""


class NotApprovedBackend:
    """Stands in until an admin approves the model endpoints in the app: nothing is sent to any model."""

    name = "not-approved"

    def __init__(self, chat_endpoint: str, embed_endpoint: str = "") -> None:
        self.endpoints = ", ".join(e for e in (chat_endpoint, embed_endpoint) if e) or "the model endpoints"

    def _refuse(self) -> ModelsNotApproved:
        return ModelsNotApproved(
            f"GAIA sends nothing to {self.endpoints} until an admin approves them (Home, Get started)"
        )

    def chat(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int | None,
    ) -> ChatResult:
        raise self._refuse()

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise self._refuse()
