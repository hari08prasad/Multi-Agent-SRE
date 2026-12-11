"""LLM client interface, call telemetry records, and provider factory."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel


@dataclass(frozen=True)
class LLMCallRecord:
    """Per-attempt telemetry recorded by an LLM client."""

    provider: str
    model: str
    raw_text: str
    parse_result: str
    error_detail: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0.0
    load_duration_ms: float | None = None
    prompt_eval_duration_ms: float | None = None
    eval_duration_ms: float | None = None
    prompt_tokens_per_sec: float | None = None
    eval_tokens_per_sec: float | None = None
    done_reason: str | None = None


class LLMCallError(ValueError):
    """Raised when an LLM call fails (network, timeout, HTTP, or invalid JSON)."""

    def __init__(
        self,
        failure_type: str,
        message: str,
        *,
        record: LLMCallRecord | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_type = failure_type
        self.record = record


@runtime_checkable
class LLMClient(Protocol):
    """Minimal JSON-completion interface shared by mock and local Ollama clients."""

    def complete_json(
        self,
        system: str,
        prompt: str,
        schema: type[BaseModel],
    ) -> dict[str, Any]:
        """Return a JSON object (as a Python dict) matching `schema`."""
        ...


def get_llm_client(provider: str | None = None, model: str | None = None) -> LLMClient:
    """Instantiate the configured LLM provider (defaults to deterministic mock)."""
    selected = (provider or os.getenv("LLM_PROVIDER", "mock")).strip().lower()
    if selected == "mock":
        from agentic_sre.llm.mock import MockLLMClient

        return MockLLMClient()
    if selected == "ollama":
        from agentic_sre.llm.ollama import OllamaLLMClient

        return OllamaLLMClient(model=model)
    raise ValueError(f"Unsupported LLM_PROVIDER '{selected}'. Use 'mock' or 'ollama'.")
