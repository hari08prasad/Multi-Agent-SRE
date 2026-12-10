"""HTTP client for a local Ollama server (used when LLM_PROVIDER=ollama)."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import httpx
from pydantic import BaseModel

from agentic_sre.llm.base import LLMCallError, LLMCallRecord

logger = logging.getLogger(__name__)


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
    """Synchronous client calling Ollama's /api/chat with JSON-schema structured output."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        keep_alive: str | None = None,
        seed: int | None = None,
        num_ctx: int = 4096,
    ) -> None:
        self.base_url = (base_url or os.getenv("OLLAMA_URL", "http://localhost:11434")).rstrip("/")
        self.model = model or os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
        raw_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(os.getenv("OLLAMA_TIMEOUT", "120"))
        )
        self.timeout_seconds = float(raw_timeout)
        self.keep_alive = (
            keep_alive if keep_alive is not None else os.getenv("OLLAMA_KEEP_ALIVE", "5m")
        )
        raw_seed = seed if seed is not None else int(os.getenv("OLLAMA_SEED", "42"))
        self.seed = int(raw_seed)
        self.num_ctx = int(num_ctx)

        self.last_call: LLMCallRecord | None = None
        self.call_history: list[LLMCallRecord] = []

    def _record(self, rec: LLMCallRecord) -> LLMCallRecord:
        self.last_call = rec
        self.call_history.append(rec)
        return rec

    def complete_json(
        self,
        system: str,
        prompt: str,
        schema: type[BaseModel],
    ) -> dict[str, Any]:
        """Request structured JSON matching `schema` from the local Ollama server."""
        payload = {
            "model": self.model,
            "stream": False,
            "format": schema.model_json_schema(),
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": 0,
                "seed": self.seed,
                "num_ctx": self.num_ctx,
            },
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }

        t0 = time.perf_counter()
        try:
            resp = httpx.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
        except httpx.TimeoutException as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text="",
                    parse_result="timeout",
                    error_detail=f"Timeout after {self.timeout_seconds}s",
                    latency_ms=latency_ms,
                )
            )
            logger.warning("Ollama call failed: timeout (%sms)", latency_ms)
            raise LLMCallError("timeout", f"Ollama timeout: {exc}", record=rec) from exc
        except httpx.HTTPStatusError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            status = exc.response.status_code if exc.response is not None else "unknown"
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text="",
                    parse_result="http_error",
                    error_detail=f"HTTP {status}",
                    latency_ms=latency_ms,
                )
            )
            logger.warning("Ollama call failed: HTTP %s (%sms)", status, latency_ms)
            raise LLMCallError("http_error", f"Ollama HTTP {status}", record=rec) from exc
        except httpx.RequestError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text="",
                    parse_result="network_error",
                    error_detail=type(exc).__name__,
                    latency_ms=latency_ms,
                )
            )
            logger.warning("Ollama call failed: network_error (%s)", type(exc).__name__)
            raise LLMCallError("network_error", f"Ollama network error: {exc}", record=rec) from exc

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        try:
            body = resp.json()
        except (ValueError, TypeError) as exc:
            raw_body = getattr(resp, "text", "")
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text=str(raw_body),
                    parse_result="invalid_json",
                    error_detail="Response envelope is not valid JSON",
                    latency_ms=latency_ms,
                )
            )
            logger.warning("Ollama call failed: invalid JSON envelope")
            raise LLMCallError("invalid_json", f"Invalid JSON envelope: {exc}", record=rec) from exc

        content = str(body.get("message", {}).get("content", ""))
        prompt_tokens = body.get("prompt_eval_count")
        output_tokens = body.get("eval_count")
        cleaned = _strip_code_fences(content)

        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, TypeError) as exc:
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text=content,
                    parse_result="invalid_json",
                    error_detail=str(exc),
                    prompt_tokens=prompt_tokens,
                    output_tokens=output_tokens,
                    latency_ms=latency_ms,
                )
            )
            logger.warning("Ollama call failed: invalid_json content")
            raise LLMCallError("invalid_json", f"Invalid JSON from Ollama: {exc}", record=rec) from exc

        if not isinstance(parsed, dict):
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text=content,
                    parse_result="invalid_json",
                    error_detail="JSON root must be an object",
                    prompt_tokens=prompt_tokens,
                    output_tokens=output_tokens,
                    latency_ms=latency_ms,
                )
            )
            logger.warning("Ollama call failed: JSON root not an object")
            raise LLMCallError(
                "invalid_json", "Ollama response JSON must be an object", record=rec
            )

        self._record(
            LLMCallRecord(
                provider="ollama",
                model=self.model,
                raw_text=content,
                parse_result="ok",
                prompt_tokens=prompt_tokens,
                output_tokens=output_tokens,
                latency_ms=latency_ms,
            )
        )
        return parsed
