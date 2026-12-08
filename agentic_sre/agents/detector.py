"""Rule-based, read-only incident detector (no LLM).

Scans metrics from a MetricsReader/ObservabilityBackend against thresholds in
`agentic_sre/config.py`, assigns an explainable anomaly score and onset timestamp
per affected service, and ranks suspects along the shop dependency chain.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from agentic_sre.config import DetectorConfig
from agentic_sre.models import Incident, MetricPoint, Service, SuspectScore
from agentic_sre.tools.interfaces import MetricsReader

_MIB = 1024.0 * 1024.0

# Call chain depth: frontend (0) -> checkout (1) -> inventory / payments (2).
_DEPENDENCY_DEPTH: dict[Service, int] = {
    Service.PAYMENTS: 2,
    Service.INVENTORY: 2,
    Service.CHECKOUT: 1,
    Service.FRONTEND: 0,
    Service.LOADGEN: 0,
}


def compute_memory_slope_mib_per_min(points: list[MetricPoint]) -> float:
    """Compute ordinary least-squares memory trend in MiB/minute using plain Python."""
    if len(points) < 2:
        return 0.0

    t0 = points[0].timestamp
    xs = [(pt.timestamp - t0).total_seconds() / 60.0 for pt in points]
    ys = [pt.value / _MIB for pt in points]

    n = float(len(points))
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n

    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0.0:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


def _score_and_rank_suspects(
    svc_onset: dict[Service, datetime],
    svc_signals: dict[Service, list[str]],
    svc_stats: dict[Service, dict[str, float]],
) -> list[SuspectScore]:
    """Compute explainable severity scores and rank suspects by onset and call-chain origin."""
    raw_scores: dict[Service, float] = {}
    for svc, signals in svc_signals.items():
        stats = svc_stats[svc]
        score = 0.0
        if "container_restarts" in signals:
            score += 3.0
            if stats["max_restarts"] >= 3:
                score += 1.0
            if stats["zero_traffic"] > 0:
                score += 1.5
        if "memory_growth" in signals:
            score += 3.0
            if stats["max_mem_pct"] >= 0.75:
                score += 1.0
        if "high_p95_latency" in signals:
            score += 2.0
            if stats["max_p95"] >= 2.0:
                score += 1.0
        if "high_error_rate" in signals:
            score += 2.0
            if stats["max_err_rate"] >= 0.50:
                score += 1.0
        if "request_rate_jump" in signals:
            score += 2.0
            if stats["max_rate_ratio"] >= 10.0:
                score += 0.5
        raw_scores[svc] = score

    # Adjust scores for call-chain propagation without an LLM.
    all_signals = {sig for sigs in svc_signals.values() for sig in sigs}
    pure_traffic_surge = all_signals == {"request_rate_jump"}
    adjusted: dict[Service, float] = dict(raw_scores)

    if pure_traffic_surge:
        for svc in adjusted:
            if svc == Service.FRONTEND:
                adjusted[svc] += 1.5
            else:
                adjusted[svc] *= 0.5
    else:
        # Check if frontend errors/latency likely propagated from a callee starting within 30s.
        if Service.FRONTEND in svc_onset:
            fe_sigs = set(svc_signals[Service.FRONTEND])
            fe_onset = svc_onset[Service.FRONTEND]
            fe_propagatable = fe_sigs.issubset({"high_error_rate", "high_p95_latency"})
            callee_active = any(
                callee in svc_onset and svc_onset[callee] <= fe_onset + timedelta(seconds=30)
                for callee in (Service.CHECKOUT, Service.INVENTORY, Service.PAYMENTS)
            )
            if fe_propagatable and callee_active:
                adjusted[Service.FRONTEND] *= 0.45

        # Check if checkout errors/latency likely propagated from inventory or payments.
        if Service.CHECKOUT in svc_onset:
            chk_sigs = set(svc_signals[Service.CHECKOUT])
            chk_onset = svc_onset[Service.CHECKOUT]
            chk_propagatable = chk_sigs.issubset({"high_error_rate", "high_p95_latency"})
            leaf_active = any(
                leaf in svc_onset
                and svc_onset[leaf] <= chk_onset + timedelta(seconds=30)
                and bool(
                    set(svc_signals[leaf])
                    & {"container_restarts", "memory_growth", "high_p95_latency"}
                )
                for leaf in (Service.INVENTORY, Service.PAYMENTS)
            )
            if chk_propagatable and leaf_active:
                adjusted[Service.CHECKOUT] *= 0.55

    first_onset = min(svc_onset.values())
    ranked = [
        SuspectScore(
            service=svc,
            score=round(adjusted[svc], 2),
            onset_at=svc_onset[svc],
            signals=svc_signals[svc],
        )
        for svc in svc_onset
    ]
    # Group onset timestamps into 30s windows relative to earliest onset so
    # simultaneous call-chain hops tie regardless of wall-clock alignment.
    ranked.sort(
        key=lambda item: (
            int((item.onset_at - first_onset).total_seconds()) // 30,
            -item.score,
            -_DEPENDENCY_DEPTH.get(item.service, 0),
            item.service.value,
        )
    )
    return ranked


def detect_incident(
    backend: MetricsReader,
    start: datetime,
    end: datetime,
    config: DetectorConfig | None = None,
    case_id: str | None = None,
) -> Incident | None:
    """Scan service metrics over [start, end] and open an Incident if thresholds trip."""
    cfg = config or DetectorConfig()
    services = backend.list_services()

    series: dict[Service, dict[str, list[MetricPoint]]] = {}
    for svc in services:
        series[svc] = {
            "requests": backend.get_metric(svc, "http_requests_total", start, end),
            "errors": backend.get_metric(svc, "http_request_errors_total", start, end),
            "latency": backend.get_metric(svc, "http_request_duration_seconds", start, end),
            "memory": backend.get_metric(svc, "process_memory_bytes", start, end),
            "restarts": backend.get_metric(svc, "restart_count", start, end),
            "mem_limit": backend.get_metric(svc, "memory_limit_bytes", start, end),
        }

    first_detected_at: datetime | None = None
    signal_first_ts: dict[str, datetime] = {}
    svc_onset: dict[Service, datetime] = {}
    svc_signals: dict[Service, list[str]] = {}
    svc_stats: dict[Service, dict[str, float]] = {}

    def _record(ts: datetime, svc: Service, signal: str) -> None:
        nonlocal first_detected_at
        if first_detected_at is None or ts < first_detected_at:
            first_detected_at = ts
        if signal not in signal_first_ts or ts < signal_first_ts[signal]:
            signal_first_ts[signal] = ts
        if svc not in svc_onset or ts < svc_onset[svc]:
            svc_onset[svc] = ts
        sigs = svc_signals.setdefault(svc, [])
        if signal not in sigs:
            sigs.append(signal)

    for svc in services:
        svc_data = series[svc]
        reqs = svc_data["requests"]
        errs = svc_data["errors"]
        lats = svc_data["latency"]
        mems = svc_data["memory"]
        restarts = svc_data["restarts"]
        limits = svc_data["mem_limit"]

        num_points = min(
            len(reqs), len(errs), len(lats), len(mems), len(restarts), len(limits)
        )
        if num_points == 0:
            continue

        baseline_count = min(cfg.baseline_buckets, max(1, num_points // 4))
        baseline_rate = sum(pt.value for pt in reqs[:baseline_count]) / baseline_count
        initial_restarts = restarts[0].value

        stats: dict[str, float] = {
            "max_err_rate": 0.0,
            "max_p95": 0.0,
            "max_restarts": 0.0,
            "max_mem_slope": 0.0,
            "max_mem_pct": 0.0,
            "max_rate_ratio": 1.0,
            "zero_traffic": 0.0,
        }

        for i in range(num_points):
            ts = reqs[i].timestamp

            # 1. Error rate over a small rolling window.
            err_start = max(0, i - cfg.error_window_buckets + 1)
            win_reqs = sum(reqs[j].value for j in range(err_start, i + 1))
            win_errs = sum(errs[j].value for j in range(err_start, i + 1))
            if win_reqs >= cfg.min_requests_for_error_rate:
                err_rate = win_errs / win_reqs
                if err_rate >= cfg.error_rate_threshold:
                    stats["max_err_rate"] = max(stats["max_err_rate"], err_rate)
                    _record(ts, svc, "high_error_rate")

            # 2. Sustained p95 latency breach over consecutive buckets.
            if i + 1 >= cfg.latency_consecutive_buckets:
                lat_start = i - cfg.latency_consecutive_buckets + 1
                win_lats = [lats[j].value for j in range(lat_start, i + 1)]
                if all(val >= cfg.p95_latency_threshold_seconds for val in win_lats):
                    stats["max_p95"] = max(stats["max_p95"], max(win_lats))
                    _record(ts, svc, "high_p95_latency")

            # 3. Container restarts during the observation window.
            restart_delta = restarts[i].value - initial_restarts
            if restart_delta >= cfg.restart_count_threshold:
                stats["max_restarts"] = max(stats["max_restarts"], restart_delta)
                if baseline_rate >= cfg.min_baseline_requests_per_bucket and reqs[i].value == 0:
                    stats["zero_traffic"] = 1.0
                _record(ts, svc, "container_restarts")

            # 4. Memory growth trend toward the container limit.
            if i + 1 >= cfg.memory_slope_buckets:
                mem_win = mems[i - cfg.memory_slope_buckets + 1 : i + 1]
                slope_mib_min = compute_memory_slope_mib_per_min(mem_win)
                limit_val = limits[i].value
                pct_limit = (mems[i].value / limit_val) if limit_val > 0 else 0.0
                if slope_mib_min >= cfg.memory_slope_mib_per_min_threshold or (
                    pct_limit >= cfg.memory_percent_limit_threshold
                    and slope_mib_min >= cfg.memory_high_usage_slope_mib_per_min
                ):
                    stats["max_mem_slope"] = max(stats["max_mem_slope"], slope_mib_min)
                    stats["max_mem_pct"] = max(stats["max_mem_pct"], pct_limit)
                    _record(ts, svc, "memory_growth")

            # 5. Request-rate surge relative to the service's own quiet baseline.
            if (
                i >= baseline_count
                and i + 1 >= cfg.rate_window_buckets
                and baseline_rate >= cfg.min_baseline_requests_per_bucket
            ):
                rate_start = i - cfg.rate_window_buckets + 1
                recent_rate = (
                    sum(reqs[j].value for j in range(rate_start, i + 1))
                    / cfg.rate_window_buckets
                )
                ratio = recent_rate / baseline_rate
                if ratio >= cfg.request_rate_jump_ratio_threshold:
                    stats["max_rate_ratio"] = max(stats["max_rate_ratio"], ratio)
                    _record(ts, svc, "request_rate_jump")

        if svc in svc_onset:
            svc_stats[svc] = stats

    if first_detected_at is None:
        return None

    signals_seen = [
        sig for sig, _ in sorted(signal_first_ts.items(), key=lambda item: item[1])
    ]
    suspect_scores = _score_and_rank_suspects(svc_onset, svc_signals, svc_stats)
    top_score = suspect_scores[0].score
    # Keep focused primary suspects (within 65% of top score), preserving rank order.
    focused_suspects = [
        item.service for item in suspect_scores if item.score >= top_score * 0.65
    ] or [suspect_scores[0].service]

    case_label = case_id or "live"
    incident_id = f"inc_{case_label}_{first_detected_at.strftime('%Y%m%dT%H%M%SZ')}"
    return Incident(
        id=incident_id,
        case_id=case_id,
        detected_at=first_detected_at,
        trigger_signals=signals_seen,
        suspected_services=focused_suspects,
        suspect_scores=suspect_scores,
    )
