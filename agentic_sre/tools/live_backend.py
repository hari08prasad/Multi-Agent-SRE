"""Read-only live observability backends backed by Prometheus and Loki HTTP APIs.

Implements the exact same `ObservabilityBackend` protocol as `FakeBackend`:
- `PrometheusBackend`: `MetricsReader` querying `/api/v1/query_range` and resampling
  to the 15-second bucket grid used by the Phase 3 detector.
- `LokiBackend`: `LogsReader` + `ChangesReader` querying `/loki/api/v1/query_range`
  for `job="shop"` service logs and `job="changes"` operational events.
- `LiveBackend`: combined `ObservabilityBackend` selected when `BACKEND=live`.

All data returned by Prometheus and Loki is treated as untrusted data and strictly
validated via Pydantic schemas without executing commands or importing Docker/subprocess.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from agentic_sre.models import ChangeEvent, LogEntry, MetricPoint, Service
from agentic_sre.tools.fake_backend import FakeBackend
from agentic_sre.tools.interfaces import SUPPORTED_METRIC_NAMES, ObservabilityBackend

DEFAULT_PROMETHEUS_URL = "http://127.0.0.1:9090"
DEFAULT_LOKI_URL = "http://127.0.0.1:3100"
DEFAULT_STEP_SECONDS = 15
DEFAULT_WINDOW_MINUTES = 10

# Exact PromQL queries used per supported metric name.
# Note: Prometheus scrape_interval is 15s, so a [15s] range vector only contains
# 1 sample and increase(...[15s]) returns empty; for counters we query raw cumulative
# sums across [start-15s, end] and compute counter-reset-aware 15s bucket deltas
# (matching scripts/capture_case.py without rate() 2-sample startup lag).
PROMQL_QUERIES: dict[str, str] = {
    "http_requests_total": 'sum(http_requests_total{job="shop-services",service="{service}"})',
    "http_request_errors_total": 'sum(http_request_errors_total{job="shop-services",service="{service}"})',
    "http_request_duration_seconds": (
        'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="shop-services",service="{service}"}[1m])))'
    ),
    "process_memory_bytes": 'max(process_memory_bytes{job="shop-services",service="{service}"})',
    "restart_count": 'max by (service) (shop_container_restart_count{service="{service}"})',
    "memory_limit_bytes": 'max by (service) (shop_container_memory_limit_bytes{service="{service}"})',
}

_COUNTER_METRICS = frozenset({"http_requests_total", "http_request_errors_total"})

# Exact LogQL selectors used for shop logs and change-tracker events.
LOGQL_QUERIES: dict[str, str] = {
    "logs_all": '{job="shop",service="{service}"}',
    "logs_errors_warnings": '{job="shop",service="{service}",level=~"ERROR|WARNING|CRITICAL"}',
    "logs_by_level": '{job="shop",service="{service}",level="{level}"}',
    "changes": '{job="changes"}',
}

# Change types matching recorded Phase 3 changes.json parity (`container_start` excluded).
_PARITY_CHANGE_TYPES = frozenset({"version", "resource_limit", "config"})

_DEFAULT_MEMORY_LIMITS_BYTES: dict[str, float] = {
    Service.FRONTEND.value: float(256 * 1024 * 1024),
    Service.INVENTORY.value: float(256 * 1024 * 1024),
    Service.PAYMENTS.value: float(256 * 1024 * 1024),
    Service.CHECKOUT.value: float(256 * 1024 * 1024),
    Service.LOADGEN.value: float(128 * 1024 * 1024),
}

# Strip ASCII control characters other than newline and tab from untrusted text.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _coerce_service(service: Service | str) -> Service:
    if isinstance(service, Service):
        return service
    return Service(service)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sanitize_text(raw: Any, max_len: int = 2000) -> str:
    """Clean untrusted Prometheus/Loki strings by dropping control chars and capping size."""
    text = _CONTROL_CHARS_RE.sub(" ", str(raw)).strip()
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


def _sanitize_json_value(value: Any, depth: int = 0) -> Any:
    """Recursively sanitize untrusted extra JSON fields stored in LogEntry.fields."""
    if depth >= 3:
        return _sanitize_text(value, max_len=200)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, str):
        return _sanitize_text(value, max_len=500)
    if isinstance(value, list):
        return [_sanitize_json_value(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {
            _sanitize_text(k, max_len=100): _sanitize_json_value(v, depth + 1)
            for k, v in list(value.items())[:25]
        }
    return _sanitize_text(value, max_len=200)


def sample_log_entries(
    entries: list[LogEntry],
    *,
    max_info_per_bucket: int = 2,
    bucket_seconds: int = DEFAULT_STEP_SECONDS,
) -> list[LogEntry]:
    """Keep all WARNING/ERROR/CRITICAL entries and at most 2 INFO entries per (service, 15s bucket).

    Matches the deterministic sampling rule in `scripts/capture_case.py` so live
    Loki queries produce the same log counts and `log_volume` findings as recorded cases.
    """
    ordered = sorted(
        entries,
        key=lambda item: (item.timestamp, item.service.value, item.level, item.message, item.trace_id),
    )
    kept: list[LogEntry] = []
    info_counts: dict[tuple[str, int], int] = {}
    for entry in ordered:
        lvl = entry.level.upper()
        if lvl in {"WARNING", "ERROR", "CRITICAL"}:
            kept.append(entry)
            continue
        bucket = int(entry.timestamp.timestamp()) // max(1, bucket_seconds)
        key = (entry.service.value, bucket)
        cnt = info_counts.get(key, 0)
        if cnt < max_info_per_bucket:
            info_counts[key] = cnt + 1
            kept.append(entry)
    return kept


def build_15s_grid(
    start: datetime,
    end: datetime,
    step_seconds: int = DEFAULT_STEP_SECONDS,
) -> list[datetime]:
    """Build an aligned 15-second timestamp grid across [start, end]."""
    utc_start = _ensure_utc(start)
    utc_end = _ensure_utc(end)
    if utc_end < utc_start or step_seconds <= 0:
        return []
    grid: list[datetime] = []
    cur = utc_start
    delta = timedelta(seconds=step_seconds)
    while cur <= utc_end:
        grid.append(cur)
        cur += delta
    return grid


def _resolve_default_window(
    start: datetime | None,
    end: datetime | None,
    window_minutes: int,
) -> tuple[datetime, datetime]:
    if end is not None:
        resolved_end = _ensure_utc(end)
    else:
        # Snap to whole seconds so Prometheus step timestamps stay clean.
        resolved_end = datetime.now(timezone.utc).replace(microsecond=0)
    if start is not None:
        resolved_start = _ensure_utc(start)
    else:
        resolved_start = resolved_end - timedelta(minutes=max(1, window_minutes))
    if resolved_end <= resolved_start:
        raise ValueError("Observation window end must be strictly after start")
    return resolved_start, resolved_end


def _get_json_with_retries(
    client: httpx.Client | None,
    url: str,
    params: dict[str, Any],
    *,
    timeout_seconds: float,
    max_retries: int,
    retry_backoff_seconds: float = 0.25,
) -> dict[str, Any]:
    """Perform a read-only HTTP GET with bounded retries on transient network or 5xx errors."""
    last_exc: Exception | None = None
    attempts = max(1, max_retries + 1)

    for attempt in range(attempts):
        try:
            if client is not None:
                resp = client.get(url, params=params, timeout=timeout_seconds)
            else:
                with httpx.Client(timeout=timeout_seconds) as tmp_client:
                    resp = tmp_client.get(url, params=params)
            if resp.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"Server returned HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError(f"Expected JSON object from {url}")
            return payload
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            # Never retry 4xx client errors (e.g., invalid query syntax).
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                raise
            last_exc = exc
            if attempt + 1 < attempts and retry_backoff_seconds > 0:
                time.sleep(retry_backoff_seconds * (attempt + 1))

    assert last_exc is not None
    raise last_exc


class PrometheusBackend:
    """Read-only MetricsReader querying Prometheus `/api/v1/query_range`."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        window_minutes: int = DEFAULT_WINDOW_MINUTES,
        step_seconds: int = DEFAULT_STEP_SECONDS,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        client: httpx.Client | None = None,
        services: list[Service] | None = None,
    ) -> None:
        raw_url = base_url or os.getenv("PROMETHEUS_URL") or DEFAULT_PROMETHEUS_URL
        self.base_url = raw_url.rstrip("/")
        self.step_seconds = step_seconds
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)
        self._services = list(services) if services is not None else list(Service)
        self._start, self._end = _resolve_default_window(start, end, window_minutes)

    def list_services(self) -> list[Service]:
        """Return all monitored shop services."""
        return list(self._services)

    def get_time_range(self) -> tuple[datetime, datetime]:
        """Return the explicit (start, end) window configured for this backend."""
        return self._start, self._end

    def _build_promql(self, metric_name: str, service: Service) -> str:
        if metric_name not in PROMQL_QUERIES:
            valid = ", ".join(SUPPORTED_METRIC_NAMES)
            raise ValueError(f"Unsupported metric '{metric_name}'. Expected one of: {valid}")
        return PROMQL_QUERIES[metric_name].replace("{service}", service.value)

    def get_metric(
        self,
        service: Service | str,
        name: str,
        start: datetime,
        end: datetime,
    ) -> list[MetricPoint]:
        """Query Prometheus range samples and resample onto the aligned 15s grid."""
        svc = _coerce_service(service)
        grid = build_15s_grid(start, end, step_seconds=self.step_seconds)
        if not grid:
            return []

        promql = self._build_promql(name, svc)
        is_counter = name in _COUNTER_METRICS
        # For cumulative counters, also fetch one pre-window step (start - 15s) so grid[0] gets a delta.
        query_start = (
            grid[0] - timedelta(seconds=self.step_seconds) if is_counter else grid[0]
        )
        params = {
            "query": promql,
            "start": f"{query_start.timestamp():.3f}",
            "end": f"{grid[-1].timestamp():.3f}",
            "step": f"{self.step_seconds}s",
        }
        payload = _get_json_with_retries(
            self._client,
            f"{self.base_url}/api/v1/query_range",
            params,
            timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
        )
        if payload.get("status") != "success":
            raise RuntimeError(f"Prometheus query failed for {name}: {payload.get('error', 'unknown')}")

        results = payload.get("data", {}).get("result", []) or []
        start_epoch = grid[0].timestamp()
        half_step = self.step_seconds / 2.0
        raw_slots: dict[int, float] = {}

        for series in results:
            for pair in series.get("values", []) or []:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                try:
                    ts_val = float(pair[0])
                    num_val = float(pair[1])
                except (TypeError, ValueError):
                    continue
                # Prometheus serializes empty histogram_quantile buckets as "NaN".
                if not math.isfinite(num_val):
                    continue
                idx = round((ts_val - start_epoch) / self.step_seconds)
                min_idx = -1 if is_counter else 0
                if min_idx <= idx < len(grid) and abs((ts_val - start_epoch) - idx * self.step_seconds) <= half_step:
                    if idx not in raw_slots:
                        raw_slots[idx] = max(0.0, num_val)
                    else:
                        raw_slots[idx] = max(raw_slots[idx], max(0.0, num_val))

        if is_counter:
            filled = self._counter_deltas(len(grid), raw_slots)
        else:
            filled = self._fill_grid(svc, name, len(grid), raw_slots)
        return [
            MetricPoint(
                timestamp=grid[i],
                value=round(filled[i], 4),
                labels={"service": svc.value},
            )
            for i in range(len(grid))
        ]

    @staticmethod
    def _counter_deltas(length: int, raw_slots: dict[int, float]) -> list[float]:
        """Convert cumulative counter samples into reset-aware per-15s bucket deltas."""
        out: list[float] = []
        # If pre-window index -1 is absent (e.g. brand-new error counter), baseline is 0.0.
        prev: float | None = raw_slots.get(-1)
        seen_any = prev is not None
        for i in range(length):
            if i not in raw_slots:
                out.append(0.0)
                continue
            curr = raw_slots[i]
            if prev is None:
                # Series appeared mid-window (e.g. first 5xx error after deploy): count curr.
                delta = curr if i > 0 or not seen_any else 0.0
                # If this is grid[0] with no -1 sample, treat grid[0] delta as 0.0 (parity with capture_case).
                if i == 0:
                    delta = 0.0
            elif curr < prev:
                # Container recreate/restart reset the Prometheus counter to 0.
                delta = curr
            else:
                delta = curr - prev
            prev = curr
            seen_any = True
            out.append(max(0.0, delta))
        return out

    @staticmethod
    def _fill_grid(
        svc: Service,
        metric_name: str,
        length: int,
        raw_slots: dict[int, float],
    ) -> list[float]:
        """Fill missing 15s buckets consistently with recorded cases."""
        if metric_name == "restart_count":
            # Forward-fill cumulative RestartCount so brief gaps never look like a negative drop.
            out: list[float] = []
            last = 0.0
            for i in range(length):
                if i in raw_slots:
                    last = raw_slots[i]
                out.append(last)
            return out

        if metric_name == "memory_limit_bytes":
            # Carry forward and backfill from the earliest known limit (or container default).
            first_known = next(
                (raw_slots[i] for i in range(length) if i in raw_slots and raw_slots[i] > 0),
                _DEFAULT_MEMORY_LIMITS_BYTES.get(svc.value, float(256 * 1024 * 1024)),
            )
            out = []
            last = first_known
            for i in range(length):
                if i in raw_slots and raw_slots[i] > 0:
                    last = raw_slots[i]
                out.append(last)
            return out

        if metric_name == "process_memory_bytes":
            # Bridge short (1-2 bucket) recreate scrape gaps so 0 -> 65 MiB doesn't look like a leak;
            # sustained downtime (crash_loop) with no subsequent recovery remains 0.0.
            out = []
            for i in range(length):
                if i in raw_slots:
                    out.append(raw_slots[i])
                else:
                    next_val = next(
                        (
                            raw_slots[j]
                            for j in range(i + 1, min(length, i + 3))
                            if j in raw_slots and raw_slots[j] > 0
                        ),
                        0.0,
                    )
                    out.append(next_val)
            return out

        return [raw_slots.get(i, 0.0) for i in range(length)]


class LokiBackend:
    """Read-only LogsReader and ChangesReader querying Loki `/loki/api/v1/query_range`."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        window_minutes: int = DEFAULT_WINDOW_MINUTES,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        client: httpx.Client | None = None,
        services: list[Service] | None = None,
    ) -> None:
        raw_url = base_url or os.getenv("LOKI_URL") or DEFAULT_LOKI_URL
        self.base_url = raw_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._client = client if client is not None else httpx.Client(timeout=timeout_seconds)
        self._services = list(services) if services is not None else list(Service)
        self._start, self._end = _resolve_default_window(start, end, window_minutes)

    def list_services(self) -> list[Service]:
        """Return all monitored shop services."""
        return list(self._services)

    def get_time_range(self) -> tuple[datetime, datetime]:
        """Return the explicit (start, end) window configured for this backend."""
        return self._start, self._end

    def _query_loki_range(
        self,
        logql: str,
        start: datetime,
        end: datetime,
        limit: int,
        direction: str = "FORWARD",
    ) -> list[tuple[dict[str, str], int, str]]:
        utc_start = _ensure_utc(start)
        utc_end = _ensure_utc(end)
        if utc_end < utc_start or limit <= 0:
            return []

        params = {
            "query": logql,
            "start": str(int(utc_start.timestamp() * 1_000_000_000)),
            "end": str(int(utc_end.timestamp() * 1_000_000_000)),
            "limit": str(limit),
            "direction": direction,
        }
        payload = _get_json_with_retries(
            self._client,
            f"{self.base_url}/loki/api/v1/query_range",
            params,
            timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
        )
        if payload.get("status") != "success":
            raise RuntimeError(f"Loki query failed: {payload}")

        streams = payload.get("data", {}).get("result", []) or []
        rows: list[tuple[dict[str, str], int, str]] = []
        for stream_obj in streams:
            labels = {
                str(k): _sanitize_text(v, max_len=128)
                for k, v in (stream_obj.get("stream") or {}).items()
            }
            for pair in stream_obj.get("values", []) or []:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                try:
                    ts_ns = int(pair[0])
                except (TypeError, ValueError):
                    continue
                rows.append((labels, ts_ns, str(pair[1])))
        return rows

    @staticmethod
    def _parse_log_entry(
        svc: Service,
        labels: dict[str, str],
        ts_ns: int,
        raw_line: str,
    ) -> LogEntry | None:
        loki_ts = datetime.fromtimestamp(ts_ns / 1_000_000_000.0, tz=timezone.utc)
        stream_level = (labels.get("level") or "INFO").upper()
        stripped = raw_line.strip()
        if not stripped:
            return None

        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, dict) and "message" in parsed:
            # Verify service matches if present; reject foreign untrusted service names.
            raw_svc = parsed.get("service")
            if raw_svc is not None:
                try:
                    parsed_svc = Service(str(raw_svc))
                except ValueError:
                    return None
                if parsed_svc != svc:
                    return None

            ts_val: Any = parsed.get("timestamp") or loki_ts
            lvl = _sanitize_text(parsed.get("level") or stream_level or "INFO", max_len=32).upper()
            msg = _sanitize_text(parsed.get("message") or "", max_len=2000)
            if not msg:
                return None

            candidate: dict[str, Any] = {
                "timestamp": ts_val,
                "service": svc.value,
                "level": lvl or "INFO",
                "message": msg,
                "trace_id": _sanitize_text(parsed.get("trace_id") or "-", max_len=128) or "-",
            }
            if parsed.get("status_code") is not None:
                try:
                    candidate["status_code"] = int(parsed["status_code"])
                except (TypeError, ValueError):
                    pass
            if parsed.get("method") is not None:
                candidate["method"] = _sanitize_text(parsed["method"], max_len=16)
            if parsed.get("path") is not None:
                candidate["path"] = _sanitize_text(parsed["path"], max_len=256)
            if parsed.get("duration_ms") is not None:
                try:
                    dur = float(parsed["duration_ms"])
                    if math.isfinite(dur):
                        candidate["duration_ms"] = dur
                except (TypeError, ValueError):
                    pass
            if parsed.get("exception") is not None:
                candidate["exception"] = _sanitize_text(parsed["exception"], max_len=2000)

            known = {
                "timestamp",
                "service",
                "level",
                "message",
                "trace_id",
                "status_code",
                "method",
                "path",
                "duration_ms",
                "exception",
                "fields",
            }
            extra_fields: dict[str, Any] = {}
            if isinstance(parsed.get("fields"), dict):
                extra_fields.update(_sanitize_json_value(parsed["fields"]))
            for k, v in parsed.items():
                if k not in known:
                    extra_fields[_sanitize_text(k, max_len=100)] = _sanitize_json_value(v)
            if extra_fields:
                candidate["fields"] = extra_fields

            try:
                return LogEntry.model_validate(candidate)
            except Exception:
                return None

        # Non-JSON line (e.g., raw Python traceback or uvicorn log).
        low = stripped.lower()
        inferred_level = stream_level
        if inferred_level == "INFO" and (
            "error" in low or "traceback" in low or "exception" in low or "critical" in low
        ):
            inferred_level = "ERROR"
        msg = _sanitize_text(stripped, max_len=1000)
        if not msg:
            return None
        try:
            return LogEntry(
                timestamp=loki_ts,
                service=svc,
                level=inferred_level or "INFO",
                message=msg,
                trace_id="-",
            )
        except Exception:
            return None

    def get_logs(
        self,
        service: Service | str,
        start: datetime,
        end: datetime,
        level: str | None = None,
        limit: int = 200,
    ) -> list[LogEntry]:
        """Return up to `limit` log entries matching capture_case sampling parity.

        Keeps all WARNING/ERROR/CRITICAL entries and samples INFO entries to at
        most 2 per service per 15s bucket across the full [start, end] window.
        """
        svc = _coerce_service(service)
        if limit <= 0:
            return []
        utc_start = _ensure_utc(start)
        utc_end = _ensure_utc(end)

        rows: list[tuple[dict[str, str], int, str]] = []
        if level is not None:
            target_level = level.upper()
            logql = (
                LOGQL_QUERIES["logs_by_level"]
                .replace("{service}", svc.value)
                .replace("{level}", target_level)
            )
            if target_level in {"WARNING", "ERROR", "CRITICAL"}:
                rows = self._query_loki_range(logql, utc_start, utc_end, limit=limit, direction="FORWARD")
            else:
                rows = self._query_sampled_info_rows(logql, utc_start, utc_end)
        else:
            # 1) Fetch WARNING/ERROR/CRITICAL first so high INFO volume never hides errors.
            priority_q = LOGQL_QUERIES["logs_errors_warnings"].replace("{service}", svc.value)
            rows = self._query_loki_range(
                priority_q, utc_start, utc_end, limit=max(limit, 500), direction="FORWARD"
            )
            # 2) Fetch INFO lines across the full window (skipping flooded 15s buckets if needed).
            info_q = (
                LOGQL_QUERIES["logs_by_level"]
                .replace("{service}", svc.value)
                .replace("{level}", "INFO")
            )
            info_rows = self._query_sampled_info_rows(info_q, utc_start, utc_end)
            if not info_rows:
                # Fallback for unit-test stubs or unlabelled streams that don't carry level="INFO".
                all_q = LOGQL_QUERIES["logs_all"].replace("{service}", svc.value)
                info_rows = self._query_sampled_info_rows(all_q, utc_start, utc_end)
            rows.extend(info_rows)
            target_level = None

        entries: list[LogEntry] = []
        seen: set[tuple[str, str, str, str]] = set()
        for labels, ts_ns, raw_line in rows:
            entry = self._parse_log_entry(svc, labels, ts_ns, raw_line)
            if entry is None:
                continue
            if not (utc_start <= entry.timestamp <= utc_end):
                continue
            if target_level is not None and entry.level.upper() != target_level:
                continue
            dedup_key = (
                entry.timestamp.isoformat(),
                entry.service.value,
                entry.message,
                entry.trace_id,
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            entries.append(entry)

        sampled = sample_log_entries(entries, max_info_per_bucket=2, bucket_seconds=DEFAULT_STEP_SECONDS)
        return sampled[:limit]

    def _query_sampled_info_rows(
        self,
        logql: str,
        utc_start: datetime,
        utc_end: datetime,
        *,
        batch_limit: int = 1000,
    ) -> list[tuple[dict[str, str], int, str]]:
        """Fetch INFO rows across [start, end], jumping past flooded 15s buckets on traffic spikes."""
        collected: list[tuple[dict[str, str], int, str]] = []
        cur_start = utc_start
        max_iters = 60
        for _ in range(max_iters):
            if cur_start > utc_end:
                break
            batch = self._query_loki_range(
                logql, cur_start, utc_end, limit=batch_limit, direction="FORWARD"
            )
            if not batch:
                break
            collected.extend(batch)
            if len(batch) < batch_limit:
                break
            # Batch hit limit (e.g., traffic_spike): advance past the last seen 15s bucket.
            last_ns = max(ts_ns for _, ts_ns, _ in batch)
            next_bucket_epoch = ((last_ns // 1_000_000_000) // DEFAULT_STEP_SECONDS + 1) * DEFAULT_STEP_SECONDS
            next_start = datetime.fromtimestamp(float(next_bucket_epoch), tz=timezone.utc)
            if next_start <= cur_start:
                next_start = cur_start + timedelta(seconds=DEFAULT_STEP_SECONDS)
            cur_start = next_start
        return collected

    def get_recent_changes(
        self,
        start: datetime,
        end: datetime,
        *,
        include_container_start: bool = False,
    ) -> list[ChangeEvent]:
        """Return operational ChangeEvents from Loki `job=changes` matching changes.json parity."""
        utc_start = _ensure_utc(start)
        utc_end = _ensure_utc(end)
        rows = self._query_loki_range(
            LOGQL_QUERIES["changes"],
            utc_start,
            utc_end,
            limit=500,
            direction="FORWARD",
        )

        events: list[ChangeEvent] = []
        seen: set[tuple[str, str, str, str]] = set()

        for _labels, ts_ns, raw_line in rows:
            try:
                parsed = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue

            change_type = _sanitize_text(parsed.get("change_type") or "", max_len=64)
            if not include_container_start and change_type not in _PARITY_CHANGE_TYPES:
                continue

            try:
                svc = Service(str(parsed.get("service", "")))
            except ValueError:
                continue

            loki_ts = datetime.fromtimestamp(ts_ns / 1_000_000_000.0, tz=timezone.utc)
            raw_before = parsed.get("before")
            raw_after = parsed.get("after")
            # Normalize legacy "unset" strings from Stage A to None to match changes.json.
            before = (
                None
                if raw_before is None or raw_before == "unset"
                else _sanitize_text(raw_before, max_len=500)
            )
            after = (
                None
                if raw_after is None or raw_after == "unset"
                else _sanitize_text(raw_after, max_len=500)
            )
            summary = _sanitize_text(parsed.get("summary") or "", max_len=500)
            if not summary:
                continue

            try:
                ev = ChangeEvent.model_validate(
                    {
                        "timestamp": parsed.get("timestamp") or loki_ts,
                        "service": svc.value,
                        "change_type": change_type,
                        "summary": summary,
                        "before": before,
                        "after": after,
                    }
                )
            except Exception:
                continue

            if not (utc_start <= ev.timestamp <= utc_end):
                continue
            dedup_key = (ev.timestamp.isoformat(), ev.service.value, ev.change_type, ev.summary)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            events.append(ev)

        type_order = {"version": 0, "resource_limit": 1, "config": 2}
        events.sort(key=lambda ev: (ev.timestamp, type_order.get(ev.change_type, 3), ev.summary))
        return events


class LiveBackend:
    """Combined read-only ObservabilityBackend backed by Prometheus + Loki."""

    def __init__(
        self,
        prometheus_url: str | None = None,
        loki_url: str | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        window_minutes: int | None = None,
        step_seconds: int = DEFAULT_STEP_SECONDS,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        prometheus_client: httpx.Client | None = None,
        loki_client: httpx.Client | None = None,
        services: list[Service] | None = None,
    ) -> None:
        resolved_win = (
            window_minutes
            if window_minutes is not None
            else int(os.getenv("LIVE_WINDOW_MINUTES", str(DEFAULT_WINDOW_MINUTES)))
        )
        resolved_start, resolved_end = _resolve_default_window(start, end, resolved_win)
        self._start = resolved_start
        self._end = resolved_end

        self.prometheus = PrometheusBackend(
            base_url=prometheus_url,
            start=resolved_start,
            end=resolved_end,
            window_minutes=resolved_win,
            step_seconds=step_seconds,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            client=prometheus_client,
            services=services,
        )
        self.loki = LokiBackend(
            base_url=loki_url,
            start=resolved_start,
            end=resolved_end,
            window_minutes=resolved_win,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            client=loki_client,
            services=services,
        )

    def list_services(self) -> list[Service]:
        return self.prometheus.list_services()

    def get_time_range(self) -> tuple[datetime, datetime]:
        return self._start, self._end

    def get_metric(
        self,
        service: Service | str,
        name: str,
        start: datetime,
        end: datetime,
    ) -> list[MetricPoint]:
        return self.prometheus.get_metric(service, name, start, end)

    def get_logs(
        self,
        service: Service | str,
        start: datetime,
        end: datetime,
        level: str | None = None,
        limit: int = 200,
    ) -> list[LogEntry]:
        return self.loki.get_logs(service, start, end, level=level, limit=limit)

    def get_recent_changes(
        self,
        start: datetime,
        end: datetime,
    ) -> list[ChangeEvent]:
        return self.loki.get_recent_changes(start, end)


def create_backend(
    backend_name: str | None = None,
    *,
    case_dir: Path | None = None,
    prometheus_url: str | None = None,
    loki_url: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    window_minutes: int | None = None,
) -> ObservabilityBackend:
    """Instantiate `FakeBackend` or `LiveBackend` selected by `BACKEND=fake|live`."""
    chosen = (backend_name or os.getenv("BACKEND") or "fake").strip().lower()
    if chosen == "fake":
        if case_dir is None:
            raise ValueError("case_dir is required when BACKEND=fake")
        return FakeBackend(case_dir)
    if chosen == "live":
        return LiveBackend(
            prometheus_url=prometheus_url,
            loki_url=loki_url,
            start=start,
            end=end,
            window_minutes=window_minutes,
        )
    raise ValueError(f"Unsupported BACKEND '{chosen}'. Choose 'fake' or 'live'.")
