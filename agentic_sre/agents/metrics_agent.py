"""Read-only Metrics Agent: summarizes error rate, p95 latency, restarts, memory, and rate changes."""

from __future__ import annotations

from datetime import datetime, timedelta

from agentic_sre.agents.detector import compute_memory_slope_mib_per_min
from agentic_sre.config import DetectorConfig
from agentic_sre.models import Finding, Incident, MetricPoint, Service, Severity
from agentic_sre.tools.interfaces import MetricsReader

_MIB = 1024.0 * 1024.0


def _peak_rising_memory_slope(points: list[MetricPoint]) -> float:
    """Compute max memory slope (MiB/min) across contiguous non-OOM-reset segments."""
    if len(points) < 2:
        return 0.0

    segments: list[list[MetricPoint]] = [[points[0]]]
    for pt in points[1:]:
        prev = segments[-1][-1]
        # A sharp drop (>20%) indicates a process restart / memory reset; start a new segment.
        if prev.value > 0 and pt.value < prev.value * 0.8:
            segments.append([pt])
        else:
            segments[-1].append(pt)

    slopes = [
        compute_memory_slope_mib_per_min(seg)
        for seg in segments
        if len(seg) >= 3
    ]
    return max(slopes) if slopes else compute_memory_slope_mib_per_min(points)


def analyze_metrics(
    backend: MetricsReader,
    incident: Incident,
    start: datetime,
    end: datetime,
    config: DetectorConfig | None = None,
) -> list[Finding]:
    """Inspect all services' metrics around `incident` and return structured Findings."""
    cfg = config or DetectorConfig()
    findings: list[Finding] = []

    for svc in backend.list_services():
        reqs = backend.get_metric(svc, "http_requests_total", start, end)
        errs = backend.get_metric(svc, "http_request_errors_total", start, end)
        lats = backend.get_metric(svc, "http_request_duration_seconds", start, end)
        mems = backend.get_metric(svc, "process_memory_bytes", start, end)
        restarts = backend.get_metric(svc, "restart_count", start, end)
        limits = backend.get_metric(svc, "memory_limit_bytes", start, end)

        if not reqs:
            continue

        # Split quiet baseline (< detected_at) and active incident window (>= detected_at).
        baseline_reqs = [pt for pt in reqs if pt.timestamp < incident.detected_at]
        if not baseline_reqs:
            baseline_reqs = reqs[: max(1, len(reqs) // 4)]
        baseline_rate = sum(pt.value for pt in baseline_reqs) / len(baseline_reqs)

        active_reqs = [pt for pt in reqs if pt.timestamp >= incident.detected_at] or reqs
        active_errs = [pt for pt in errs if pt.timestamp >= incident.detected_at] or errs
        active_lats = [pt for pt in lats if pt.timestamp >= incident.detected_at] or lats
        mem_window = [
            pt for pt in mems if pt.timestamp >= incident.detected_at - timedelta(seconds=30)
        ] or mems

        total_reqs = sum(pt.value for pt in active_reqs)
        total_errs = sum(pt.value for pt in active_errs)
        error_rate = (total_errs / total_reqs) if total_reqs > 0 else 0.0
        active_rate = total_reqs / len(active_reqs)
        rate_ratio = (active_rate / baseline_rate) if baseline_rate >= cfg.min_baseline_requests_per_bucket else 1.0

        peak_p95 = max((pt.value for pt in active_lats), default=0.0)
        avg_p95 = (
            sum(pt.value for pt in active_lats) / len(active_lats) if active_lats else 0.0
        )

        restart_delta = int(restarts[-1].value - restarts[0].value) if len(restarts) >= 2 else 0

        slope_mib_min = _peak_rising_memory_slope(mem_window)
        peak_mem_bytes = max((pt.value for pt in mem_window), default=0.0)
        latest_limit = limits[-1].value if limits else 0.0
        peak_mem_pct = (peak_mem_bytes / latest_limit) if latest_limit > 0 else 0.0

        # Find earliest onset timestamp on this service from detector scores if available.
        svc_onset_iso = next(
            (s.onset_at.isoformat() for s in incident.suspect_scores if s.service == svc),
            incident.detected_at.isoformat(),
        )
        # Estimate specific onset per signal for overlapping multi-problem disambiguation.
        lat_onset = next(
            (pt.timestamp.isoformat() for pt in lats if pt.value >= cfg.p95_latency_threshold_seconds),
            svc_onset_iso,
        )
        rate_onset = next(
            (
                pt.timestamp.isoformat()
                for pt in reqs
                if baseline_rate >= cfg.min_baseline_requests_per_bucket
                and (pt.value / baseline_rate) >= cfg.request_rate_jump_ratio_threshold
            ),
            svc_onset_iso,
        )

        # Emit focused findings for every anomalous dimension observed on this service.
        if total_reqs >= cfg.min_requests_for_error_rate and error_rate >= cfg.error_rate_threshold:
            findings.append(
                Finding(
                    id=f"f_metrics_{svc.value}_error_rate",
                    source_agent="metrics_agent",
                    service=svc,
                    signal="error_rate",
                    severity=Severity.CRITICAL if error_rate >= 0.25 else Severity.WARNING,
                    detail=(
                        f"{svc.value} HTTP 5xx error rate is {error_rate * 100:.1f}% "
                        f"({int(total_errs)}/{int(total_reqs)} requests)."
                    ),
                    values={
                        "error_rate": round(error_rate, 4),
                        "total_errors": int(total_errs),
                        "total_requests": int(total_reqs),
                        "onset_at": svc_onset_iso,
                    },
                )
            )

        if peak_p95 >= cfg.p95_latency_threshold_seconds:
            findings.append(
                Finding(
                    id=f"f_metrics_{svc.value}_p95_latency",
                    source_agent="metrics_agent",
                    service=svc,
                    signal="p95_latency",
                    severity=Severity.CRITICAL if peak_p95 >= 2.0 else Severity.WARNING,
                    detail=(
                        f"{svc.value} p95 latency peaked at {peak_p95:.2f}s "
                        f"(average {avg_p95:.2f}s)."
                    ),
                    values={
                        "peak_p95_seconds": round(peak_p95, 3),
                        "avg_p95_seconds": round(avg_p95, 3),
                        "onset_at": lat_onset,
                    },
                )
            )

        if restart_delta >= cfg.restart_count_threshold:
            findings.append(
                Finding(
                    id=f"f_metrics_{svc.value}_restarts",
                    source_agent="metrics_agent",
                    service=svc,
                    signal="restart_count",
                    severity=Severity.CRITICAL,
                    detail=f"{svc.value} recorded {restart_delta} container restart(s).",
                    values={"restart_count": restart_delta, "onset_at": svc_onset_iso},
                )
            )

        if slope_mib_min >= cfg.memory_slope_mib_per_min_threshold or (
            peak_mem_pct >= cfg.memory_percent_limit_threshold
            and slope_mib_min >= cfg.memory_high_usage_slope_mib_per_min
        ):
            findings.append(
                Finding(
                    id=f"f_metrics_{svc.value}_memory_trend",
                    source_agent="metrics_agent",
                    service=svc,
                    signal="memory_trend",
                    severity=Severity.CRITICAL if peak_mem_pct >= 0.85 else Severity.WARNING,
                    detail=(
                        f"{svc.value} RSS memory climbs at {slope_mib_min:.1f} MiB/min "
                        f"and reaches {peak_mem_pct * 100:.1f}% of its {latest_limit / _MIB:.0f} MiB limit."
                    ),
                    values={
                        "slope_mib_per_min": round(slope_mib_min, 2),
                        "peak_percent_of_limit": round(peak_mem_pct * 100, 1),
                        "peak_mib": round(peak_mem_bytes / _MIB, 1),
                        "limit_mib": round(latest_limit / _MIB, 1),
                        "onset_at": svc_onset_iso,
                    },
                )
            )

        if rate_ratio >= cfg.request_rate_jump_ratio_threshold:
            findings.append(
                Finding(
                    id=f"f_metrics_{svc.value}_request_rate",
                    source_agent="metrics_agent",
                    service=svc,
                    signal="request_rate_jump",
                    severity=Severity.CRITICAL if rate_ratio >= 10.0 else Severity.WARNING,
                    detail=(
                        f"{svc.value} request rate jumped {rate_ratio:.1f}x vs baseline "
                        f"({baseline_rate:.1f} -> {active_rate:.1f} req/15s)."
                    ),
                    values={
                        "rate_ratio": round(rate_ratio, 2),
                        "baseline_per_15s": round(baseline_rate, 1),
                        "active_per_15s": round(active_rate, 1),
                        "onset_at": rate_onset,
                    },
                )
            )

        if baseline_rate >= cfg.min_baseline_requests_per_bucket and active_rate == 0.0:
            findings.append(
                Finding(
                    id=f"f_metrics_{svc.value}_zero_traffic",
                    source_agent="metrics_agent",
                    service=svc,
                    signal="zero_traffic",
                    severity=Severity.CRITICAL,
                    detail=(
                        f"{svc.value} traffic dropped from {baseline_rate:.1f} req/15s "
                        "to 0 req/15s after incident onset."
                    ),
                    values={
                        "baseline_per_15s": round(baseline_rate, 1),
                        "active_per_15s": 0.0,
                    },
                )
            )

    return findings
