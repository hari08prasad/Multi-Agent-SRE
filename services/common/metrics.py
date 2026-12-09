"""Prometheus metrics wrapper for shop microservices.

Each service creates its own CollectorRegistry so multiple FastAPI apps can be
instantiated in the same Python process during pytest runs without collisions.
"""

from __future__ import annotations

import os
import tracemalloc
from pathlib import Path

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)


def get_process_memory_bytes() -> int:
    """Return current process resident memory (RSS) in bytes."""
    # Inside Linux Docker containers, /proc/self/statm gives exact RSS pages.
    statm_path = Path("/proc/self/statm")
    if statm_path.exists():
        try:
            parts = statm_path.read_text(encoding="utf-8").split()
            rss_pages = int(parts[1])
            return rss_pages * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass

    # Cross-platform fallback (e.g., local Windows/macOS pytest runs).
    if not tracemalloc.is_tracing():
        tracemalloc.start()
    current, _ = tracemalloc.get_traced_memory()
    return max(current, 1)


class ServiceMetrics:
    """Holds Prometheus counters, latency histogram, memory gauge, and service info."""

    def __init__(self, service_name: str, version: str) -> None:
        self.service_name = service_name
        self.version = version
        self.registry = CollectorRegistry()

        self.requests_total = Counter(
            "http_requests_total",
            "Total HTTP requests processed by the service",
            ["service", "method", "path", "status"],
            registry=self.registry,
        )
        self.errors_total = Counter(
            "http_request_errors_total",
            "Total HTTP 5xx error responses returned by the service",
            ["service", "method", "path", "status"],
            registry=self.registry,
        )
        self.request_duration_seconds = Histogram(
            "http_request_duration_seconds",
            "HTTP request latency in seconds",
            ["service", "method", "path"],
            buckets=(
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                1.5,
                2.0,
                2.5,
                3.0,
                4.0,
                5.0,
                7.5,
                10.0,
            ),
            registry=self.registry,
        )
        self.memory_bytes = Gauge(
            "process_memory_bytes",
            "Current process resident memory usage in bytes",
            ["service"],
            registry=self.registry,
        )
        self.service_info = Gauge(
            "service_info",
            "Static service metadata label (always 1)",
            ["service", "version"],
            registry=self.registry,
        )
        self.service_info.labels(service=service_name, version=version).set(1)
        self.memory_bytes.labels(service=service_name).set(get_process_memory_bytes())

    def record_request(
        self, method: str, path: str, status_code: int, duration_seconds: float
    ) -> None:
        """Record count, latency, and error count (for 5xx) for one HTTP request."""
        status_str = str(status_code)
        self.requests_total.labels(
            service=self.service_name,
            method=method,
            path=path,
            status=status_str,
        ).inc()
        self.request_duration_seconds.labels(
            service=self.service_name,
            method=method,
            path=path,
        ).observe(duration_seconds)
        if status_code >= 500:
            self.errors_total.labels(
                service=self.service_name,
                method=method,
                path=path,
                status=status_str,
            ).inc()

    def render(self) -> tuple[bytes, str]:
        """Refresh memory usage and serialize metrics in Prometheus text format."""
        self.memory_bytes.labels(service=self.service_name).set(get_process_memory_bytes())
        return generate_latest(self.registry), CONTENT_TYPE_LATEST
