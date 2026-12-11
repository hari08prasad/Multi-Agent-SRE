"""Post-action Verifier: polls /health and /metrics and compares against healthy baselines."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Protocol

import httpx

from approval_service.config import (
    DEFAULT_SERVICE_PORTS,
    DEFAULT_VERIFICATION_POLL_SECONDS,
    DEFAULT_VERIFICATION_WINDOW_SECONDS,
    SERVICE_CALLERS,
)
from approval_service.models import (
    ServiceBaseline,
    VerificationOutcome,
    VerificationReport,
)

_MIB = 1024.0 * 1024.0


@dataclass
class ServicePollSnapshot:
    """Single point-in-time poll of one service's /health and /metrics endpoints."""

    timestamp: datetime
    service: str
    health_ok: bool
    health_status_code: int | None
    metrics_ok: bool
    requests_total: float = 0.0
    errors_total: float = 0.0
    memory_bytes: float = 0.0
    buckets: dict[str, float] = field(default_factory=dict)
    restart_count: int | None = None


class TelemetryProbe(Protocol):
    """Pluggable probe returning a ServicePollSnapshot for a service."""

    def poll(self, service: str) -> ServicePollSnapshot:
        """Poll /health and /metrics (and optional container restarts) for `service`."""
        ...


def parse_prometheus_metrics(text: str) -> dict[str, object]:
    """Parse Prometheus text exposition from services/common/metrics.py."""
    requests_total = 0.0
    errors_total = 0.0
    memory_bytes = 0.0
    buckets: dict[str, float] = {}

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.rsplit(" ", 1)
        if len(parts) != 2:
            continue
        metric_part, val_str = parts
        try:
            val = float(val_str)
        except ValueError:
            continue

        if metric_part.startswith("http_requests_total"):
            requests_total += val
        elif metric_part.startswith("http_request_errors_total"):
            errors_total += val
        elif metric_part.startswith("process_memory_bytes"):
            memory_bytes = val
        elif metric_part.startswith("http_request_duration_seconds_bucket"):
            le_match = re.search(r'le="([^"]+)"', metric_part)
            if le_match:
                le = le_match.group(1)
                buckets[le] = buckets.get(le, 0.0) + val

    return {
        "requests_total": requests_total,
        "errors_total": errors_total,
        "memory_bytes": memory_bytes,
        "buckets": buckets,
    }


def histogram_quantile_p95(
    curr_buckets: dict[str, float],
    prev_buckets: dict[str, float] | None,
) -> float:
    """Estimate p95 latency in seconds from cumulative Prometheus histogram buckets."""
    if not curr_buckets:
        return 0.0

    curr_inf = curr_buckets.get("+Inf", 0.0)
    prev_inf = prev_buckets.get("+Inf", 0.0) if prev_buckets else 0.0
    reset = prev_buckets is None or curr_inf < prev_inf

    numeric_les = sorted((float(k), k) for k in curr_buckets if k != "+Inf")
    delta_buckets: list[tuple[float, float]] = []
    for bound, key in numeric_les:
        c_val = curr_buckets.get(key, 0.0)
        p_val = 0.0 if reset else prev_buckets.get(key, 0.0)  # type: ignore[union-attr]
        delta_buckets.append((bound, max(0.0, c_val - p_val)))

    total_delta = curr_inf if reset else max(0.0, curr_inf - prev_inf)
    if total_delta <= 0.0:
        return 0.0

    target = 0.95 * total_delta
    prev_bound = 0.0
    prev_count = 0.0
    for bound, cum_count in delta_buckets:
        if cum_count >= target:
            bucket_span = cum_count - prev_count
            if bucket_span <= 0.0:
                return bound
            frac = (target - prev_count) / bucket_span
            return prev_bound + (bound - prev_bound) * frac
        prev_bound = bound
        prev_count = cum_count

    return numeric_les[-1][0] if numeric_les else 10.0


def compute_memory_slope_mib_per_min(samples: list[tuple[datetime, float]]) -> float:
    """Ordinary least-squares memory slope in MiB/minute across (timestamp, bytes) samples."""
    if len(samples) < 2:
        return 0.0
    t0 = samples[0][0]
    xs = [(ts - t0).total_seconds() / 60.0 for ts, _ in samples]
    ys = [val / _MIB for _, val in samples]

    n = float(len(samples))
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0.0:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


class HttpTelemetryProbe:
    """Real HTTP probe polling localhost /health and /metrics for Phase 4 verification."""

    def __init__(
        self,
        service_urls: dict[str, dict[str, str]] | None = None,
        restart_count_fn: Callable[[str], int | None] | None = None,
        timeout_seconds: float = 2.5,
    ) -> None:
        self.service_urls = service_urls or {
            svc: {
                "health": f"http://127.0.0.1:{port}/health",
                "metrics": f"http://127.0.0.1:{port}/metrics",
            }
            for svc, port in DEFAULT_SERVICE_PORTS.items()
        }
        self.restart_count_fn = restart_count_fn
        self.timeout_seconds = timeout_seconds

    def poll(self, service: str) -> ServicePollSnapshot:
        ts = datetime.now(timezone.utc)
        urls = self.service_urls.get(service, {})
        health_ok = False
        health_code: int | None = None
        if "health" in urls:
            try:
                resp = httpx.get(urls["health"], timeout=self.timeout_seconds)
                health_code = resp.status_code
                health_ok = resp.status_code == 200
            except httpx.RequestError:
                health_ok = False

        metrics_ok = False
        parsed: dict[str, object] = {}
        if "metrics" in urls:
            try:
                resp = httpx.get(urls["metrics"], timeout=self.timeout_seconds)
                if resp.status_code == 200:
                    parsed = parse_prometheus_metrics(resp.text)
                    metrics_ok = True
            except httpx.RequestError:
                metrics_ok = False

        restarts = self.restart_count_fn(service) if self.restart_count_fn else None

        return ServicePollSnapshot(
            timestamp=ts,
            service=service,
            health_ok=health_ok,
            health_status_code=health_code,
            metrics_ok=metrics_ok,
            requests_total=float(parsed.get("requests_total", 0.0)),  # type: ignore[arg-type]
            errors_total=float(parsed.get("errors_total", 0.0)),  # type: ignore[arg-type]
            memory_bytes=float(parsed.get("memory_bytes", 0.0)),  # type: ignore[arg-type]
            buckets=dict(parsed.get("buckets", {})),  # type: ignore[arg-type]
            restart_count=restarts,
        )


def _summarize_service_series(
    snaps: list[ServicePollSnapshot],
) -> dict[str, float]:
    """Compute steady-state error rate, p95 latency, restarts, and memory trend from polls."""
    if not snaps:
        return {
            "polls": 0.0,
            "healthy_polls": 0.0,
            "final_health_ok": 0.0,
            "requests_delta": 0.0,
            "errors_delta": 0.0,
            "error_rate": 0.0,
            "steady_error_rate": 0.0,
            "max_p95_latency_s": 0.0,
            "steady_p95_latency_s": 0.0,
            "restarts_delta": 0.0,
            "memory_start_bytes": 0.0,
            "memory_end_bytes": 0.0,
            "memory_growth_mib": 0.0,
            "memory_slope_mib_per_min": 0.0,
        }

    healthy_polls = sum(1 for s in snaps if s.health_ok)
    tail_health = snaps[-min(2, len(snaps)) :]
    final_health_ok = 1.0 if all(s.health_ok for s in tail_health) else 0.0

    metrics_snaps = [s for s in snaps if s.metrics_ok]
    interval_reqs: list[float] = []
    interval_errs: list[float] = []
    interval_p95s: list[float] = []
    counter_resets = 0

    for idx in range(1, len(metrics_snaps)):
        prev = metrics_snaps[idx - 1]
        curr = metrics_snaps[idx]
        if curr.requests_total < prev.requests_total:
            counter_resets += 1
            req_d = max(0.0, curr.requests_total)
            err_d = max(0.0, curr.errors_total)
            p95 = histogram_quantile_p95(curr.buckets, None)
        else:
            req_d = max(0.0, curr.requests_total - prev.requests_total)
            err_d = max(0.0, curr.errors_total - prev.errors_total)
            p95 = histogram_quantile_p95(curr.buckets, prev.buckets)
        interval_reqs.append(req_d)
        interval_errs.append(err_d)
        interval_p95s.append(p95)

    total_reqs = sum(interval_reqs)
    total_errs = sum(interval_errs)
    overall_err_rate = (total_errs / total_reqs) if total_reqs > 0 else 0.0

    # Steady-state window ignores the first interval if there are >= 3 intervals,
    # so a single startup blip right after restart/rollback doesn't mask real recovery.
    if len(interval_reqs) >= 3:
        steady_reqs_list = interval_reqs[len(interval_reqs) // 2 :]
        steady_errs_list = interval_errs[len(interval_errs) // 2 :]
        steady_p95_list = interval_p95s[len(interval_p95s) // 2 :]
    else:
        steady_reqs_list = interval_reqs
        steady_errs_list = interval_errs
        steady_p95_list = interval_p95s

    steady_reqs = sum(steady_reqs_list)
    steady_errs = sum(steady_errs_list)
    steady_err_rate = (steady_errs / steady_reqs) if steady_reqs > 0 else overall_err_rate
    steady_p95 = max(steady_p95_list) if steady_p95_list else 0.0
    max_p95 = max(interval_p95s) if interval_p95s else 0.0

    restart_counts = [s.restart_count for s in snaps if s.restart_count is not None]
    if len(restart_counts) >= 2:
        restarts_delta = float(max(0, restart_counts[-1] - restart_counts[0]))
    else:
        restarts_delta = float(counter_resets)

    mem_samples = [(s.timestamp, s.memory_bytes) for s in metrics_snaps if s.memory_bytes > 0]
    if mem_samples:
        mem_start = mem_samples[0][1]
        mem_end = mem_samples[-1][1]
        mem_growth_mib = (mem_end - mem_start) / _MIB
        mem_slope = compute_memory_slope_mib_per_min(mem_samples)
    else:
        mem_start = 0.0
        mem_end = 0.0
        mem_growth_mib = 0.0
        mem_slope = 0.0

    return {
        "polls": float(len(snaps)),
        "healthy_polls": float(healthy_polls),
        "final_health_ok": final_health_ok,
        "requests_delta": round(total_reqs, 4),
        "errors_delta": round(total_errs, 4),
        "error_rate": round(overall_err_rate, 4),
        "steady_error_rate": round(steady_err_rate, 4),
        "max_p95_latency_s": round(max_p95, 4),
        "steady_p95_latency_s": round(steady_p95, 4),
        "restarts_delta": restarts_delta,
        "memory_start_bytes": round(mem_start, 2),
        "memory_end_bytes": round(mem_end, 2),
        "memory_growth_mib": round(mem_growth_mib, 3),
        "memory_slope_mib_per_min": round(mem_slope, 3),
    }


class Verifier:
    """Polls affected service and upstream callers after remediation to judge recovery."""

    def __init__(
        self,
        probe: TelemetryProbe | None = None,
        window_seconds: int = DEFAULT_VERIFICATION_WINDOW_SECONDS,
        poll_interval_seconds: int = DEFAULT_VERIFICATION_POLL_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.probe = probe or HttpTelemetryProbe()
        self.window_seconds = window_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.sleep_fn = sleep_fn

    def verify(
        self,
        target_service: str,
        baselines: dict[str, ServiceBaseline] | None = None,
    ) -> VerificationReport:
        """Poll target_service and its callers, returning recovered/not_recovered/inconclusive."""
        callers = SERVICE_CALLERS.get(target_service, ())
        checked_services = [target_service, *callers]
        baseline_map = baselines or {}
        target_base = baseline_map.get(target_service, ServiceBaseline())

        num_polls = max(2, (self.window_seconds // max(1, self.poll_interval_seconds)) + 1)
        series: dict[str, list[ServicePollSnapshot]] = {svc: [] for svc in checked_services}

        t_start = time.monotonic()
        for idx in range(num_polls):
            for svc in checked_services:
                series[svc].append(self.probe.poll(svc))
            if idx < num_polls - 1:
                self.sleep_fn(float(self.poll_interval_seconds))
        elapsed = round(max(0.0, time.monotonic() - t_start), 2)

        return self.evaluate_series(
            target_service=target_service,
            series=series,
            baselines=baseline_map,
            window_seconds=elapsed if elapsed > 0 else float(self.window_seconds),
            target_base=target_base,
        )

    def evaluate_series(
        self,
        target_service: str,
        series: dict[str, list[ServicePollSnapshot]],
        baselines: dict[str, ServiceBaseline] | None = None,
        window_seconds: float | None = None,
        target_base: ServiceBaseline | None = None,
    ) -> VerificationReport:
        """Evaluate already-collected poll series (also usable directly on recorded metrics)."""
        baseline_map = baselines or {}
        t_base = target_base or baseline_map.get(target_service, ServiceBaseline())
        checked_services = list(series.keys())
        target_snaps = series.get(target_service, [])
        target_summary = _summarize_service_series(target_snaps)

        caller_summary: dict[str, dict[str, float]] = {}
        for svc in checked_services:
            if svc != target_service:
                caller_summary[svc] = _summarize_service_series(series.get(svc, []))

        metrics_polls = sum(1 for s in target_snaps if s.metrics_ok)
        reasons: list[str] = []
        not_recovered_flags: list[str] = []

        # 1. Check target health first: a failing /health endpoint is an unambiguous non-recovery.
        if target_snaps and target_summary["final_health_ok"] < 1.0:
            not_recovered_flags.append(
                f"{target_service} /health failed at end of window "
                f"({int(target_summary['healthy_polls'])}/{int(target_summary['polls'])} healthy polls)."
            )

        # 2. Check restarts during verification window.
        if target_summary["restarts_delta"] > 0:
            not_recovered_flags.append(
                f"{target_service} restarted {int(target_summary['restarts_delta'])} time(s) "
                "during verification."
            )

        # 3. Check steady-state error rate vs earlier healthy baseline.
        err_limit = max(0.05, t_base.error_rate + 0.03)
        if target_summary["requests_delta"] >= 3 and target_summary["steady_error_rate"] > err_limit:
            not_recovered_flags.append(
                f"{target_service} error rate {target_summary['steady_error_rate']:.1%} "
                f"exceeds healthy limit {err_limit:.1%} (baseline {t_base.error_rate:.1%})."
            )

        # 4. Check steady-state p95 latency vs earlier healthy baseline.
        p95_limit = max(1.0, t_base.p95_latency_s * 3.0)
        if target_summary["requests_delta"] >= 3 and target_summary["steady_p95_latency_s"] > p95_limit:
            not_recovered_flags.append(
                f"{target_service} p95 latency {target_summary['steady_p95_latency_s']:.3f}s "
                f"exceeds healthy limit {p95_limit:.3f}s (baseline {t_base.p95_latency_s:.3f}s)."
            )

        # 5. Check memory trend: catches leaking services where restart only cleared memory briefly.
        mem_pct = (
            target_summary["memory_end_bytes"] / t_base.memory_limit_bytes
            if t_base.memory_limit_bytes > 0
            else 0.0
        )
        if (
            target_summary["memory_slope_mib_per_min"] >= 5.0
            and target_summary["memory_growth_mib"] >= 2.0
        ) or (mem_pct >= 0.75 and target_summary["memory_slope_mib_per_min"] >= 2.0):
            not_recovered_flags.append(
                f"{target_service} memory is still climbing at "
                f"{target_summary['memory_slope_mib_per_min']:.2f} MiB/min "
                f"(+{target_summary['memory_growth_mib']:.2f} MiB, {mem_pct:.0%} of limit)."
            )

        # 6. Check upstream callers (/health, error rate, latency).
        for caller, c_sum in caller_summary.items():
            c_base = baseline_map.get(caller, ServiceBaseline())
            c_err_limit = max(0.05, c_base.error_rate + 0.03)
            c_p95_limit = max(1.0, c_base.p95_latency_s * 3.0)

            if series.get(caller) and c_sum["final_health_ok"] < 1.0:
                not_recovered_flags.append(f"Caller {caller} /health failed at end of window.")
            if c_sum["requests_delta"] >= 3 and c_sum["steady_error_rate"] > c_err_limit:
                not_recovered_flags.append(
                    f"Caller {caller} error rate {c_sum['steady_error_rate']:.1%} "
                    f"exceeds healthy limit {c_err_limit:.1%}."
                )
            if c_sum["requests_delta"] >= 3 and c_sum["steady_p95_latency_s"] > c_p95_limit:
                not_recovered_flags.append(
                    f"Caller {caller} p95 latency {c_sum['steady_p95_latency_s']:.3f}s "
                    f"exceeds healthy limit {c_p95_limit:.3f}s."
                )

        if not_recovered_flags:
            outcome = VerificationOutcome.NOT_RECOVERED
            reasons = not_recovered_flags
        elif len(target_snaps) < 2 or metrics_polls < 2:
            outcome = VerificationOutcome.INCONCLUSIVE
            reasons = [
                f"Insufficient metric polls for '{target_service}' "
                f"(polls={len(target_snaps)}, metrics_ok={metrics_polls})."
            ]
        elif target_summary["requests_delta"] < 3:
            outcome = VerificationOutcome.INCONCLUSIVE
            reasons = [
                f"Too little traffic observed on '{target_service}' during verification "
                f"(requests_delta={target_summary['requests_delta']:.0f}) to confirm error rate/latency."
            ]
        else:
            outcome = VerificationOutcome.RECOVERED
            reasons = [
                f"{target_service} and callers passed /health; error rate "
                f"({target_summary['steady_error_rate']:.1%}), p95 "
                f"({target_summary['steady_p95_latency_s']:.3f}s), restarts "
                f"({int(target_summary['restarts_delta'])}), and memory slope "
                f"({target_summary['memory_slope_mib_per_min']:.2f} MiB/min) are healthy."
            ]

        return VerificationReport(
            outcome=outcome,
            service=target_service,
            checked_services=checked_services,
            window_seconds=float(window_seconds if window_seconds is not None else self.window_seconds),
            samples_collected=len(target_snaps),
            baseline={
                "error_rate": t_base.error_rate,
                "p95_latency_s": t_base.p95_latency_s,
                "restart_count": float(t_base.restart_count),
                "memory_bytes": t_base.memory_bytes,
                "memory_limit_bytes": t_base.memory_limit_bytes,
            },
            observed=target_summary,
            caller_summary=caller_summary,
            reasons=reasons,
            # On not_recovered (or inconclusive), escalate to a human and NEVER auto-retry.
            escalate_to_human=(outcome != VerificationOutcome.RECOVERED),
            checked_at=datetime.now(timezone.utc),
        )
