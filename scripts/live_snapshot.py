"""Interim Phase 4 live snapshot script (outside agentic_sre/).

Records ~3 minutes (default 180s at 15s intervals) of the CURRENT running Docker
shop stack in read-only mode (NO fault injection), writes the same case format
as `cases_real/` (`metrics.json`, `logs.jsonl`, `changes.json`) by reusing helpers
from `scripts/capture_case.py`, runs the `agentic_sre` investigation pipeline
(`--llm mock` or `--llm ollama`), and POSTs the resulting `Diagnosis` to the
Phase 4 approval service (`http://127.0.0.1:8050/api/incidents`).

Limits (documented honestly):
- The Phase 3 detector computes a baseline from the first buckets of the case.
  Because this script snapshots an already-running stack without a prior quiet
  baseline, faults that rely on comparing against an earlier quiet window (such
  as `traffic_spike`) or deployments that occurred before the snapshot started
  can be harder to detect or lack change events. Phase 5 replaces this interim
  script with live Prometheus + Loki querying.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agentic_sre.graph import run_investigation
from agentic_sre.llm.base import get_llm_client
from agentic_sre.tools.fake_backend import FakeBackend
from scripts.capture_case import (
    SERVICES,
    _collect_docker_logs,
    _diff_inspect_to_changes,
    _prevent_windows_sleep,
    _redact_obj,
    _scrape_all_services,
    docker_inspect_services,
    docker_stats_memory,
)

DEFAULT_SNAPSHOTS_DIR = REPO_ROOT / "approval_service" / "data" / "snapshots"
DEFAULT_TOKEN_PATH = REPO_ROOT / "approval_service" / "data" / ".session_token"
DEFAULT_APPROVAL_URL = "http://127.0.0.1:8050"


def record_live_snapshot(
    case_id: str,
    duration_seconds: int = 180,
    step_seconds: int = 15,
    snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR,
    sleep_fn: Any = time.sleep,
    now_fn: Any = None,
) -> Path:
    """Record a read-only live snapshot of the current Docker stack in cases_real format."""
    steps = max(4, duration_seconds // max(1, step_seconds))
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    inspect_prev = docker_inspect_services()
    if inspect_prev is None:
        raise RuntimeError("docker_inspect_services() returned None; ensure Docker is running.")
    stats_0 = docker_stats_memory()
    if stats_0 is None:
        raise RuntimeError("docker_stats_memory() returned None; ensure Docker is running.")
    scraped_0 = _scrape_all_services({}, stats_0, inspect_prev)
    if not scraped_0 or scraped_0[1] is None:
        raise RuntimeError("Initial live scrape returned no data from shop services.")
    _, prev_raw = scraped_0

    metrics_by_svc: dict[str, dict[str, list[dict[str, Any]]]] = {
        svc: {
            "http_requests_total": [],
            "http_request_errors_total": [],
            "http_request_duration_seconds": [],
            "process_memory_bytes": [],
            "restart_count": [],
            "memory_limit_bytes": [],
        }
        for svc in SERVICES
    }

    start_ts = clock()
    print(
        f"[{case_id}] Recording read-only live snapshot: {steps} buckets x {step_seconds}s "
        f"(~{steps * step_seconds}s)...",
        flush=True,
    )

    with _prevent_windows_sleep():
        for idx in range(steps):
            sleep_fn(float(step_seconds))
            tick_ts = clock()
            insp = docker_inspect_services()
            if insp is None:
                raise RuntimeError("docker_inspect_services() returned None during snapshot.")
            stats = docker_stats_memory()
            if stats is None:
                raise RuntimeError("docker_stats_memory() returned None during snapshot.")
            scraped = _scrape_all_services(prev_raw, stats, insp)
            if not scraped or scraped[0] is None:
                raise RuntimeError("Live service scrape returned None during snapshot.")
            sample, prev_raw = scraped
            for svc in SERVICES:
                for m_name, val in sample[svc].items():
                    metrics_by_svc[svc][m_name].append(
                        {
                            "timestamp": tick_ts.isoformat(),
                            "value": val,
                            "labels": {"service": svc},
                        }
                    )
            print(
                f"  [{case_id}] sample {idx + 1}/{steps} @ {tick_ts.strftime('%H:%M:%S')}Z",
                flush=True,
            )

    end_ts = clock()
    inspect_end = docker_inspect_services()
    if inspect_end is None:
        raise RuntimeError("docker_inspect_services() returned None at end of snapshot.")
    changes = _diff_inspect_to_changes(inspect_prev, inspect_end, end_ts)
    logs = _collect_docker_logs(start_ts, end_ts)
    if logs is None:
        raise RuntimeError("_collect_docker_logs() returned None during snapshot.")

    # Fail clearly if every HTTP shop service returned zero memory and zero requests (stack down).
    http_services = ("frontend", "inventory", "payments", "checkout")
    has_any_telemetry = any(
        pt["value"] > 0
        for svc in http_services
        for metric_name in ("http_requests_total", "process_memory_bytes")
        for pt in metrics_by_svc[svc][metric_name]
    )
    if not has_any_telemetry:
        raise RuntimeError(
            "No live telemetry collected from shop services (frontend/inventory/payments/checkout); "
            "verify the Docker shop stack is running."
        )

    removed_words: list[str] = []
    metrics_payload = _redact_obj(
        {
            "case_id": case_id,
            "resolution_seconds": step_seconds,
            "services": metrics_by_svc,
        },
        removed_words,
    )
    logs_clean = _redact_obj(logs, removed_words)
    changes_clean = _redact_obj({"case_id": case_id, "changes": changes}, removed_words)

    case_dir = snapshots_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "metrics.json").write_text(
        json.dumps(metrics_payload, separators=(",", ":")),
        encoding="utf-8",
    )
    (case_dir / "logs.jsonl").write_text(
        "\n".join(json.dumps(entry) for entry in logs_clean) + ("\n" if logs_clean else ""),
        encoding="utf-8",
    )
    (case_dir / "changes.json").write_text(
        json.dumps(changes_clean, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"[{case_id}] Snapshot saved to {case_dir} "
        f"(logs={len(logs_clean)}, changes={len(changes_clean['changes'])}, redacted={len(removed_words)}).",
        flush=True,
    )
    return case_dir


def resolve_session_token(
    explicit_token: str | None = None,
    token_path: Path = DEFAULT_TOKEN_PATH,
) -> str:
    """Resolve the approval service per-session token from arg, env, or local token file."""
    if explicit_token:
        return explicit_token.strip()
    env_tok = os.getenv("APPROVAL_SESSION_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if token_path.exists():
        tok = token_path.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    raise RuntimeError(
        f"No session token found. Start approval_service.app first (writes {token_path}) "
        "or pass --token."
    )


def investigate_and_submit(
    case_dir: Path,
    case_id: str,
    llm_provider: str = "mock",
    model: str | None = None,
    approval_url: str = DEFAULT_APPROVAL_URL,
    token: str | None = None,
    submit: bool = True,
) -> dict[str, Any]:
    """Run agentic_sre on `case_dir` and optionally POST the Diagnosis to approval_service."""
    backend = FakeBackend(case_dir)
    client = get_llm_client(provider=llm_provider, model=model)
    final_state = run_investigation(
        backend=backend,
        case_id=case_id,
        llm_client=client,
        traces_dir=None,
        raw_log_dir=None,
    )
    diagnosis = final_state.get("diagnosis")
    if diagnosis is None:
        print(f"[{case_id}] Detector found no active incident in snapshot.")
        return {"incident_detected": False, "submitted": False}

    print(
        f"[{case_id}] Diagnosis: service={diagnosis.affected_service.value} "
        f"category={diagnosis.root_cause_category.value} "
        f"confidence={diagnosis.confidence:.3f} "
        f"rule_score={diagnosis.rule_evidence_score} "
        f"action={diagnosis.proposed_action.action.value if diagnosis.proposed_action else 'NONE'}"
    )

    if not submit:
        return {
            "incident_detected": True,
            "submitted": False,
            "diagnosis": diagnosis.model_dump(mode="json"),
        }

    resolved_token = resolve_session_token(explicit_token=token)
    resp = httpx.post(
        f"{approval_url.rstrip('/')}/api/incidents",
        headers={"X-Session-Token": resolved_token},
        json={
            "diagnosis": diagnosis.model_dump(mode="json"),
            "actor": f"system:live_snapshot:{llm_provider}",
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    created = resp.json()
    if not isinstance(created, dict) or "id" not in created:
        raise RuntimeError(f"Approval service returned unexpected payload: {created!r}")
    print(
        f"[{case_id}] Submitted to approval service: id={created['id']} "
        f"status={created['status']} action_hash={created.get('action_hash')}"
    )
    return {
        "incident_detected": True,
        "submitted": True,
        "incident": created,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record a 3-min live snapshot and submit Diagnosis")
    parser.add_argument(
        "--case-id",
        default=None,
        help="Snapshot folder ID (default: live_YYYYMMDDTHHMMSSZ)",
    )
    parser.add_argument("--duration-seconds", type=int, default=180, help="Snapshot duration (default 180s)")
    parser.add_argument("--step-seconds", type=int, default=15, help="Scrape interval (default 15s)")
    parser.add_argument(
        "--llm",
        default="mock",
        choices=["mock", "ollama"],
        help="agentic_sre coordinator LLM provider (default: mock)",
    )
    parser.add_argument("--model", default=None, help="Optional Ollama model name")
    parser.add_argument("--approval-url", default=DEFAULT_APPROVAL_URL, help="Approval service URL")
    parser.add_argument("--token", default=None, help="Optional X-Session-Token override")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_SNAPSHOTS_DIR, help="Snapshot output folder")
    parser.add_argument("--no-submit", action="store_true", help="Record & diagnose without POSTing")
    args = parser.parse_args(argv)

    case_id = args.case_id or f"live_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    case_dir = record_live_snapshot(
        case_id=case_id,
        duration_seconds=args.duration_seconds,
        step_seconds=args.step_seconds,
        snapshots_dir=args.out_dir,
    )
    result = investigate_and_submit(
        case_dir=case_dir,
        case_id=case_id,
        llm_provider=args.llm,
        model=args.model,
        approval_url=args.approval_url,
        token=args.token,
        submit=not args.no_submit,
    )
    return 0 if result["incident_detected"] or args.no_submit else 2


if __name__ == "__main__":
    raise SystemExit(main())
