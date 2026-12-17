"""CLI entrypoint for the Phase 5 Stage C read-only live monitor."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from live_monitor.config import DEFAULT_MONITOR_DATA_DIR, DEFAULT_TOKEN_PATH, MonitorConfig
from live_monitor.monitor import LiveMonitor


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m live_monitor",
        description="Read-only 15s sliding-window live monitor (Prometheus + Loki + Ollama -> Approval UI)",
    )
    parser.add_argument("--poll-interval", type=int, default=15, help="Poll interval seconds (default 15)")
    parser.add_argument("--window-minutes", type=int, default=10, help="Sliding window minutes (default 10)")
    parser.add_argument("--warmup-seconds", type=int, default=90, help="Healthy warm-up seconds (default 90)")
    parser.add_argument("--warmup-polls", type=int, default=3, help="Consecutive healthy polls to arm (default 3)")
    parser.add_argument("--cooldown-seconds", type=int, default=65, help="Post-incident cooldown seconds (default 65)")
    parser.add_argument("--prometheus-url", default="http://127.0.0.1:9090")
    parser.add_argument("--loki-url", default="http://127.0.0.1:3100")
    parser.add_argument("--approval-url", default="http://127.0.0.1:8050")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--llm", choices=["ollama", "mock"], default="ollama")
    parser.add_argument("--model", default="qwen2.5:3b")
    parser.add_argument("--token", default=None, help="Optional X-Session-Token override")
    parser.add_argument("--token-path", type=Path, default=DEFAULT_TOKEN_PATH)
    parser.add_argument("--state-path", type=Path, default=DEFAULT_MONITOR_DATA_DIR / "monitor_state.json")
    parser.add_argument("--episodes-path", type=Path, default=DEFAULT_MONITOR_DATA_DIR / "episodes.jsonl")
    parser.add_argument("--once", action="store_true", help="Run a single poll and exit")
    parser.add_argument("--max-polls", type=int, default=None, help="Stop after N polls")
    parser.add_argument(
        "--reset-state",
        action="store_true",
        help="Clear previous monitor state and start a fresh warm-up baseline",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = MonitorConfig(
        poll_interval_seconds=args.poll_interval,
        window_minutes=args.window_minutes,
        warmup_seconds=args.warmup_seconds,
        warmup_healthy_polls=args.warmup_polls,
        cooldown_seconds=args.cooldown_seconds,
        prometheus_url=args.prometheus_url,
        loki_url=args.loki_url,
        approval_url=args.approval_url,
        ollama_url=args.ollama_url,
        llm_provider=args.llm,
        llm_model=args.model,
        token_path=args.token_path,
        state_path=args.state_path,
        episodes_path=args.episodes_path,
    )
    monitor = LiveMonitor(config=cfg, token=args.token)
    if args.reset_state:
        monitor.reset_baseline()
    max_polls = 1 if args.once else args.max_polls
    try:
        monitor.run_loop(max_polls=max_polls)
    except KeyboardInterrupt:
        print("\n[live_monitor] Stopped by user.", flush=True)
    return 0
