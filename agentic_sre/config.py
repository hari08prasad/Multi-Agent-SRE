"""Central configuration and detector thresholds for Agentic SRE."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_DIR / "data"
CASES_DIR = DATA_DIR / "cases"
TRACES_DIR = DATA_DIR / "traces"
PROMPTS_DIR = PACKAGE_DIR / "llm" / "prompts"
EVALUATION_RAW_DIR = PACKAGE_DIR.parent / "evaluation" / "results" / "raw"

DEFAULT_PROMETHEUS_URL = "http://127.0.0.1:9090"
DEFAULT_LOKI_URL = "http://127.0.0.1:3100"
DEFAULT_LIVE_WINDOW_MINUTES = 10


def get_backend_mode(explicit: str | None = None) -> str:
    """Resolve active observability backend (`fake` or `live`, defaulting to `fake`)."""
    raw = (explicit if explicit is not None else os.getenv("BACKEND", "fake")).strip().lower()
    if raw not in {"fake", "live"}:
        raise ValueError(f"Invalid BACKEND '{raw}'. Expected 'fake' or 'live'.")
    return raw


@dataclass(frozen=True)
class DetectorConfig:
    """Rule-based thresholds calibrated against the healthy 15-second baseline."""

    # Minimum 5xx ratio over a rolling window before flagging an error-rate incident.
    error_rate_threshold: float = 0.05
    min_requests_for_error_rate: int = 10

    # P95 latency threshold in seconds (healthy baseline is ~0.03s - 0.14s).
    p95_latency_threshold_seconds: float = 1.0

    # Any container restart during the observation window triggers an alert.
    restart_count_threshold: int = 1

    # Memory growth alert: either fast climb (>= 20 MiB/min) or high usage + steady climb.
    memory_slope_mib_per_min_threshold: float = 20.0
    memory_percent_limit_threshold: float = 0.75
    memory_high_usage_slope_mib_per_min: float = 5.0

    # Traffic surge alert: request rate >= 3x the quiet baseline rate.
    request_rate_jump_ratio_threshold: float = 3.0
    min_baseline_requests_per_bucket: float = 5.0

    # Quiet baseline length (first 12 buckets = 3 minutes at 15s resolution).
    baseline_buckets: int = 10
    # Rolling window sizes (in 15s buckets) to smooth out isolated noise spikes.
    error_window_buckets: int = 3
    latency_consecutive_buckets: int = 2
    memory_slope_buckets: int = 5
    rate_window_buckets: int = 2


@dataclass(frozen=True)
class Settings:
    """Top-level runtime settings for Phase 3 investigation."""

    cases_dir: Path = CASES_DIR
    enabled_agents: tuple[str, ...] = ("metrics", "logs", "changes")
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    low_confidence_threshold: float = 0.6


DEFAULT_SETTINGS = Settings()
