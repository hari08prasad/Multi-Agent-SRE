"""LLM client interface and provider factory."""

from __future__ import annotations

import os
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel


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


def get_llm_client(provider: str | None = None) -> LLMClient:
    """Instantiate the configured LLM provider (defaults to deterministic mock)."""
    selected = (provider or os.getenv("LLM_PROVIDER", "mock")).strip().lower()
    if selected == "mock":
        from agentic_sre.llm.mock import MockLLMClient

        return MockLLMClient()
    if selected == "ollama":
        from agentic_sre.llm.ollama import OllamaLLMClient

        return OllamaLLMClient()
    raise ValueError(f"Unsupported LLM_PROVIDER '{selected}'. Use 'mock' or 'ollama'.")
