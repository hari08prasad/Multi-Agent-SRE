"""Configuration for the Phase 5 Stage C read-only live monitor."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MONITOR_DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_TOKEN_PATH = REPO_ROOT / "approval_service" / "data" / ".session_token"


@dataclass(frozen=True)
class MonitorConfig:
    """Runtime parameters for the 15s sliding-window live monitor."""

    poll_interval_seconds: int = 15
    window_minutes: int = 10
    min_window_seconds: int = 60
    warmup_seconds: int = 90
    warmup_healthy_polls: int = 3
    cooldown_seconds: int = 65
    prometheus_url: str = os.getenv("PROMETHEUS_URL", "http://127.0.0.1:9090")
    loki_url: str = os.getenv("LOKI_URL", "http://127.0.0.1:3100")
    approval_url: str = os.getenv("APPROVAL_URL", "http://127.0.0.1:8050")
    ollama_url: str = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
    llm_provider: str = os.getenv("LLM_PROVIDER", "ollama")
    llm_model: str = os.getenv("OLLAMA_MODEL", "qwen2.5:3b")
    token_path: Path = DEFAULT_TOKEN_PATH
    state_path: Path = DEFAULT_MONITOR_DATA_DIR / "monitor_state.json"
    episodes_path: Path = DEFAULT_MONITOR_DATA_DIR / "episodes.jsonl"
    raw_log_dir: Path = REPO_ROOT / "evaluation" / "results" / "raw"
    http_timeout_seconds: float = 15.0
