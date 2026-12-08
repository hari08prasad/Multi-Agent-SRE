"""Optional HTTP client for a local Ollama server (used when LLM_PROVIDER=ollama)."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
from pydantic import BaseModel


def _strip_code_fences(raw_text: str) -> str:
    """Remove optional Markdown ```json fences around model output."""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class OllamaLLMClient:
    """Minimal synchronous client calling Ollama's /api/chat JSON mode."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.base_url = (base_url or os.getenv("OLLAMA_URL", "http://localhost:11434")).rstrip("/")
        self.model = model or os.getenv("OLLAMA_MODEL", "llama3.2:3b")
        self.timeout_seconds = timeout_seconds

    def complete_json(
        self,
        system: str,
        prompt: str,
        schema: type[BaseModel],
    ) -> dict[str, Any]:
        """Request JSON output conforming to `schema` from the local Ollama server."""
        schema_json = json.dumps(schema.model_json_schema(), indent=2)
        payload = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        f"{system}\n\nRespond ONLY with a valid JSON object matching this schema:\n"
                        f"{schema_json}"
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        resp = httpx.post(
            f"{self.base_url}/api/chat",
            json=payload,
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        body = resp.json()
        content = body.get("message", {}).get("content", "")
        cleaned = _strip_code_fences(content)
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            raise ValueError("Ollama response JSON must be an object")
        return parsed
