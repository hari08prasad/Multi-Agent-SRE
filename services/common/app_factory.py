"""FastAPI factory that wires standard health, version, metrics, and trace middleware."""

from __future__ import annotations

import os
import time
from typing import Any, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from services.common.logging_utils import (
    get_logger,
    get_trace_id,
    reset_trace_id,
    set_trace_id,
)
from services.common.metrics import ServiceMetrics

TRACE_HEADER = "X-Trace-ID"
_QUIET_PATHS = {"/health", "/metrics"}


def trace_headers() -> dict[str, str]:
    """Return outgoing HTTP headers that propagate the active trace_id."""
    return {TRACE_HEADER: get_trace_id()}


def create_service_app(
    service_name: str,
    version: str | None = None,
    readiness_check: Callable[[], dict[str, Any]] | None = None,
    lifespan: Any = None,
) -> FastAPI:
    """Create a FastAPI app with built-in /health, /version, /metrics, and JSON logs."""
    resolved_version = version or os.getenv("SERVICE_VERSION", "v1.0.0")
    log_level = os.getenv("LOG_LEVEL", "INFO")

    app = FastAPI(title=f"shop-{service_name}", version=resolved_version, lifespan=lifespan)
    logger = get_logger(service_name, level=log_level)
    metrics = ServiceMetrics(service_name=service_name, version=resolved_version)

    app.state.service_name = service_name
    app.state.service_version = resolved_version
    app.state.logger = logger
    app.state.metrics = metrics

    @app.middleware("http")
    async def observability_middleware(request: Request, call_next: Callable[[Request], Any]) -> Response:
        # Reuse incoming trace ID from upstream callers or generate a fresh one.
        incoming_trace = request.headers.get(TRACE_HEADER)
        token = set_trace_id(incoming_trace)
        active_trace_id = get_trace_id()
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
        except Exception:
            duration = time.perf_counter() - start
            metrics.record_request(request.method, request.url.path, 500, duration)
            logger.exception(
                "Unhandled exception during request",
                extra={
                    "fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": 500,
                        "duration_ms": round(duration * 1000, 2),
                    }
                },
            )
            reset_trace_id(token)
            return JSONResponse(
                status_code=500,
                content={"error": "internal_server_error", "service": service_name},
            )

        duration = time.perf_counter() - start
        # Avoid recording /metrics scrapes in request latency histograms.
        if request.url.path != "/metrics":
            metrics.record_request(request.method, request.url.path, status_code, duration)

        if request.url.path not in _QUIET_PATHS or status_code >= 400:
            log_fn = logger.error if status_code >= 500 else logger.info
            log_fn(
                f"{request.method} {request.url.path} -> {status_code}",
                extra={
                    "fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": status_code,
                        "duration_ms": round(duration * 1000, 2),
                    }
                },
            )

        # Echo the trace ID back so callers and curl outputs can correlate logs.
        response.headers[TRACE_HEADER] = active_trace_id

        reset_trace_id(token)
        return response

    @app.get("/health")
    def health() -> JSONResponse:
        checks = readiness_check() if readiness_check else {"app": "ok"}
        healthy = all(
            value == "ok" or (isinstance(value, dict) and value.get("status") == "ok")
            for value in checks.values()
        )
        status_code = 200 if healthy else 503
        return JSONResponse(
            status_code=status_code,
            content={
                "status": "ok" if healthy else "degraded",
                "service": service_name,
                "version": resolved_version,
                "checks": checks,
            },
        )

    @app.get("/version")
    def get_version() -> dict[str, str]:
        return {"service": service_name, "version": resolved_version}

    @app.get("/metrics")
    def get_metrics() -> Response:
        payload, content_type = metrics.render()
        return Response(content=payload, media_type=content_type)

    return app
