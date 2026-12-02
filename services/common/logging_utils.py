"""Structured JSON logger with automatic trace_id propagation.

Every log line is written to stdout as a single JSON object containing:
- timestamp (UTC ISO-8601)
- service
- level
- message
- trace_id
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

# ContextVar keeps the active request's trace_id isolated per async task.
_trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")


def get_trace_id() -> str:
    """Return the current request's trace_id, or '-' outside a request."""
    return _trace_id_var.get()


def set_trace_id(trace_id: str | None = None) -> contextvars.Token[str]:
    """Bind a trace_id (or generate a new short one) to the current context."""
    value = trace_id or uuid.uuid4().hex[:16]
    return _trace_id_var.set(value)


def reset_trace_id(token: contextvars.Token[str]) -> None:
    """Restore the previous trace_id after a request finishes."""
    _trace_id_var.reset(token)


class JsonLogFormatter(logging.Formatter):
    """Format Python LogRecords into single-line JSON for Docker/Loki."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": self.service_name,
            "level": record.levelname,
            "message": record.getMessage(),
            "trace_id": getattr(record, "trace_id", None) or get_trace_id(),
        }

        # Include optional structured fields attached via `extra={"fields": {...}}`.
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def get_logger(service_name: str, level: str = "INFO") -> logging.Logger:
    """Create or return a JSON-formatted stdout logger for a service."""
    logger = logging.getLogger(f"shop.{service_name}")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False

    # Replace handlers so repeated imports in tests do not duplicate log lines.
    logger.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter(service_name))
    logger.addHandler(handler)
    return logger
