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


def _ns_to_ms(ns: Any) -> float | None:
    if isinstance(ns, (int, float)) and ns >= 0:
        return round(float(ns) / 1_000_000.0, 2)
    return None


def _tokens_per_sec(count: Any, duration_ns: Any) -> float | None:
    if (
        isinstance(count, (int, float))
        and isinstance(duration_ns, (int, float))
        and count > 0
        and duration_ns > 0
    ):
        return round(float(count) / (float(duration_ns) / 1_000_000_000.0), 2)
    return None


def _extract_ollama_metrics(body: dict[str, Any]) -> dict[str, Any]:
    prompt_tokens = body.get("prompt_eval_count")
    output_tokens = body.get("eval_count")
    load_ns = body.get("load_duration")
    prompt_ns = body.get("prompt_eval_duration")
    eval_ns = body.get("eval_duration")
    return {
        "prompt_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "load_duration_ms": _ns_to_ms(load_ns),
        "prompt_eval_duration_ms": _ns_to_ms(prompt_ns),
        "eval_duration_ms": _ns_to_ms(eval_ns),
        "prompt_tokens_per_sec": _tokens_per_sec(prompt_tokens, prompt_ns),
        "eval_tokens_per_sec": _tokens_per_sec(output_tokens, eval_ns),
        "done_reason": body.get("done_reason"),
    }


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
        num_predict: int | None = None,
        repeat_penalty: float | None = None,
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
        raw_predict = (
            num_predict
            if num_predict is not None
            else int(os.getenv("OLLAMA_NUM_PREDICT", "400"))
        )
        self.num_predict = int(raw_predict)
        raw_penalty = (
            repeat_penalty
            if repeat_penalty is not None
            else (
                float(os.getenv("OLLAMA_REPEAT_PENALTY"))
                if os.getenv("OLLAMA_REPEAT_PENALTY")
                else None
            )
        )
        self.repeat_penalty = raw_penalty
        self.next_seed_offset: int = 0

        self.last_call: LLMCallRecord | None = None
        self.last_warmup: LLMCallRecord | None = None
        self.call_history: list[LLMCallRecord] = []

    def _record(self, rec: LLMCallRecord) -> LLMCallRecord:
        self.last_call = rec
        self.call_history.append(rec)
        return rec

    def _post_chat(self, payload: dict[str, Any]) -> tuple[dict[str, Any], float]:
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

        return body, latency_ms

    def warmup(self) -> LLMCallRecord:
        """Load the model into memory before timed investigation calls."""
        payload = {
            "model": self.model,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": 0,
                "seed": self.seed,
                "num_ctx": self.num_ctx,
                "num_predict": 1,
            },
            "messages": [{"role": "user", "content": "OK"}],
        }
        body, latency_ms = self._post_chat(payload)
        metrics = _extract_ollama_metrics(body)
        content = str(body.get("message", {}).get("content", ""))
        rec = LLMCallRecord(
            provider="ollama",
            model=self.model,
            raw_text=content,
            parse_result="warmup",
            latency_ms=latency_ms,
            **metrics,
        )
        self.last_warmup = rec
        return rec

    def complete_json(
        self,
        system: str,
        prompt: str,
        schema: type[BaseModel],
    ) -> dict[str, Any]:
        """Request structured JSON matching `schema` from the local Ollama server."""
        effective_seed = self.seed + self.next_seed_offset
        self.next_seed_offset = 0
        options: dict[str, Any] = {
            "temperature": 0,
            "seed": effective_seed,
            "num_ctx": self.num_ctx,
            "num_predict": self.num_predict,
        }
        if self.repeat_penalty is not None:
            options["repeat_penalty"] = self.repeat_penalty

        payload = {
            "model": self.model,
            "stream": False,
            "format": schema.model_json_schema(),
            "keep_alive": self.keep_alive,
            "options": options,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }

        body, latency_ms = self._post_chat(payload)
        metrics = _extract_ollama_metrics(body)
        content = str(body.get("message", {}).get("content", ""))

        prompt_tokens = metrics.get("prompt_tokens")
        if prompt_tokens is not None and (prompt_tokens + self.num_predict) > self.num_ctx:
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text=content,
                    parse_result="context_overflow",
                    error_detail=(
                        f"prompt_eval_count ({prompt_tokens}) + num_predict ({self.num_predict}) "
                        f"> num_ctx ({self.num_ctx})"
                    ),
                    latency_ms=latency_ms,
                    **metrics,
                )
            )
            logger.warning(
                "Ollama context budget exceeded: %s + %s > %s",
                prompt_tokens,
                self.num_predict,
                self.num_ctx,
            )
            raise LLMCallError(
                "context_overflow",
                f"prompt_eval_count ({prompt_tokens}) + num_predict ({self.num_predict}) > num_ctx ({self.num_ctx})",
                record=rec,
            )

        if metrics["done_reason"] == "length":
            rec = self._record(
                LLMCallRecord(
                    provider="ollama",
                    model=self.model,
                    raw_text=content,
                    parse_result="truncated",
                    error_detail=f"Reply truncated at num_predict={self.num_predict}",
                    latency_ms=latency_ms,
                    **metrics,
                )
            )
            logger.warning("Ollama call failed: truncated at num_predict=%s", self.num_predict)
            raise LLMCallError(
                "truncated",
                f"Ollama reply truncated at num_predict={self.num_predict}",
                record=rec,
            )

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
                    latency_ms=latency_ms,
                    **metrics,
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
                    latency_ms=latency_ms,
                    **metrics,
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
                latency_ms=latency_ms,
                **metrics,
            )
        )
        return parsed
