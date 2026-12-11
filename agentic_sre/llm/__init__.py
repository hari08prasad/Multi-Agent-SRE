"""LLM abstraction layer (mock deterministic reasoner + optional Ollama client)."""

from agentic_sre.llm.base import LLMCallError, LLMCallRecord, LLMClient, get_llm_client
from agentic_sre.llm.mock import MockLLMClient
from agentic_sre.llm.ollama import OllamaLLMClient

__all__ = [
    "LLMCallError",
    "LLMCallRecord",
    "LLMClient",
    "MockLLMClient",
    "OllamaLLMClient",
    "get_llm_client",
]
