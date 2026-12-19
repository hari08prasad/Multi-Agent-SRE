"""Protocol interfaces for read-only observability tools and action building.

Metric Name Mapping (Phase 3 file backend -> Phase 5 Prometheus / change_tracker):
----------------------------------------------------------------------------------
1. `http_requests_total`
   - Phase 3 (FakeBackend): requests recorded in each 15-second bucket.
   - Phase 5 (Prometheus):  sum(http_requests_total{job="shop-services",service="<svc>"})
     queried over [start-15s, end] and converted to reset-aware 15s deltas
     (matches capture_case.py without rate()[1m] 2-sample lag; [15s] range vectors return empty at 15s scrape_interval).

2. `http_request_errors_total`
   - Phase 3 (FakeBackend): HTTP 5xx error responses in each 15-second bucket.
   - Phase 5 (Prometheus):  sum(http_request_errors_total{job="shop-services",service="<svc>"})
     queried over [start-15s, end] and converted to reset-aware 15s deltas (missing healthy series filled with 0.0).

3. `http_request_duration_seconds`
   - Phase 3 (FakeBackend): p95 HTTP request latency in seconds per 15-second bucket.
   - Phase 5 (Prometheus):  histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="shop-services",service="<svc>"}[1m])))
     from `services/common/metrics.py` (NaN when zero traffic converted to 0.0).

4. `process_memory_bytes`
   - Phase 3 (FakeBackend): process resident memory (RSS) in bytes at each 15-second step.
   - Phase 5 (Prometheus):  max(process_memory_bytes{job="shop-services",service="<svc>"})
     from `services/common/metrics.py`.

5. `restart_count`
   - Phase 3 (FakeBackend): cumulative container restarts observed up to each 15-second step.
   - Phase 5 (Prometheus):  max by (service) (shop_container_restart_count{service="<svc>"})
     from `change_tracker` (Docker RestartCount; stays 0 on container recreate).

6. `memory_limit_bytes`
   - Phase 3 (FakeBackend): container memory limit in bytes (e.g. 256 MiB or 160 MiB).
   - Phase 5 (Prometheus):  max by (service) (shop_container_memory_limit_bytes{service="<svc>"})
     from `change_tracker`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from agentic_sre.models import (
    ActionType,
    ChangeEvent,
    LogEntry,
    MetricPoint,
    ProposedAction,
    RiskLevel,
    Service,
)

SUPPORTED_METRIC_NAMES: tuple[str, ...] = (
    "http_requests_total",
    "http_request_errors_total",
    "http_request_duration_seconds",
    "process_memory_bytes",
    "restart_count",
    "memory_limit_bytes",
)


@runtime_checkable
class MetricsReader(Protocol):
    """Read-only interface for querying service time-series metrics."""

    def list_services(self) -> list[Service]:
        """Return all monitored services."""
        ...

    def get_metric(
        self,
        service: Service | str,
        name: str,
        start: datetime,
        end: datetime,
    ) -> list[MetricPoint]:
        """Return timestamped metric samples for `service` and `name` within [start, end]."""
        ...


@runtime_checkable
class LogsReader(Protocol):
    """Read-only interface for querying structured service logs."""

    def list_services(self) -> list[Service]:
        """Return all monitored services."""
        ...

    def get_logs(
        self,
        service: Service | str,
        start: datetime,
        end: datetime,
        level: str | None = None,
        limit: int = 200,
    ) -> list[LogEntry]:
        """Return up to `limit` log entries for `service` within [start, end]."""
        ...


@runtime_checkable
class ChangesReader(Protocol):
    """Read-only interface for querying recent deployments, config, and limit changes."""

    def list_services(self) -> list[Service]:
        """Return all monitored services."""
        ...

    def get_recent_changes(
        self,
        start: datetime,
        end: datetime,
    ) -> list[ChangeEvent]:
        """Return operational change events within [start, end], sorted by timestamp."""
        ...


@runtime_checkable
class ObservabilityBackend(MetricsReader, LogsReader, ChangesReader, Protocol):
    """Combined read-only observability backend implemented by file and live adapters."""

    def get_time_range(self) -> tuple[datetime, datetime]:
        """Return the earliest and latest observation timestamps available."""
        ...


def propose_action(
    action: ActionType | str,
    target_service: Service | str,
    rationale: str,
    risk_level: RiskLevel | str = RiskLevel.MEDIUM,
    parameters: dict[str, Any] | None = None,
) -> ProposedAction:
    """Build and strictly validate a ProposedAction without executing anything."""
    return ProposedAction.model_validate(
        {
            "action": action,
            "target_service": target_service,
            "parameters": parameters or {},
            "risk_level": risk_level,
            "rationale": rationale,
        }
    )
