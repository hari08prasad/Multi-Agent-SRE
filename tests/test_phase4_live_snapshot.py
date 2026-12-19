"""Phase 4B unit tests for scripts/live_snapshot.py (hermetic: all Docker/HTTP mocked)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentic_sre.models import ActionType, Service
from approval_service.app import create_app
from approval_service.config import ApprovalSettings
from approval_service.runner import FakeRunner
from approval_service.service import ApprovalService
from scripts import capture_case, live_snapshot


def _block_unexpected_io(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("Hermetic test must never invoke real Docker, subprocess, or network HTTP")


def test_live_snapshot_records_investigates_and_submits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")

    # Ensure BACKEND=live in .env cannot leak into live_snapshot and block real subprocess/HTTP.
    monkeypatch.setenv("BACKEND", "fake")
    monkeypatch.setattr(capture_case, "_run_cmd", _block_unexpected_io)
    monkeypatch.setattr(capture_case.httpx, "get", _block_unexpected_io)
    monkeypatch.setattr(live_snapshot.httpx, "get", _block_unexpected_io, raising=False)

    # Deterministic fake clock advancing 15s per sleep_fn call (eliminates Windows sleep jitter race).
    clock_state = {"now": datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)}

    def fake_now() -> datetime:
        return clock_state["now"]

    def fake_sleep(seconds: float) -> None:
        clock_state["now"] = clock_state["now"] + timedelta(seconds=seconds)

    tick_counter = {"n": 0}
    monkeypatch.setattr(live_snapshot, "docker_inspect_services", lambda: {})
    monkeypatch.setattr(
        live_snapshot,
        "docker_stats_memory",
        lambda: {svc: 65_000_000.0 for svc in live_snapshot.SERVICES},
    )

    def fake_scrape(prev_raw, stats, insp):  # type: ignore[no-untyped-def]
        tick_counter["n"] += 1
        n = tick_counter["n"]
        sample = {}
        for svc in live_snapshot.SERVICES:
            is_fe = svc == "frontend" and n >= 2
            sample[svc] = {
                "http_requests_total": 30.0 if svc != "loadgen" else 0.0,
                "http_request_errors_total": 21.0 if is_fe else 0.0,
                "http_request_duration_seconds": 0.06,
                "process_memory_bytes": 65_000_000.0,
                "restart_count": 0.0,
                "memory_limit_bytes": 256 * 1024 * 1024,
            }
        return sample, {"tick": n}

    monkeypatch.setattr(live_snapshot, "_scrape_all_services", fake_scrape)
    monkeypatch.setattr(
        live_snapshot,
        "_collect_docker_logs",
        lambda start_ts, end_ts: [
            {
                "timestamp": (start_ts + timedelta(seconds=20 + idx)).isoformat(),
                "service": "frontend",
                "level": "ERROR",
                "message": "Failed to process purchase request",
                "trace_id": f"t-{idx}",
                "status_code": 500,
            }
            for idx in range(5)
        ],
    )

    case_dir = live_snapshot.record_live_snapshot(
        case_id="live_test_case",
        duration_seconds=90,
        step_seconds=15,
        snapshots_dir=tmp_path / "snapshots",
        sleep_fn=fake_sleep,
        now_fn=fake_now,
    )
    assert (case_dir / "metrics.json").is_file()
    assert (case_dir / "logs.jsonl").is_file()
    assert (case_dir / "changes.json").is_file()

    # Wire a TestClient-backed ApprovalService and route httpx.post through it.
    settings = ApprovalSettings(
        db_path=tmp_path / "incidents.db",
        audit_path=tmp_path / "audit.jsonl",
        kill_switch_path=tmp_path / "kill_switch.flag",
        base_compose_path=compose,
    )
    svc = ApprovalService(settings=settings, runner=FakeRunner(base_compose_path=compose))
    app = create_app(
        service=svc,
        session_token="snap-token",
        write_token_file=False,
    )
    client = TestClient(app)

    # Auth guard: missing/invalid X-Session-Token must be rejected.
    unauth = client.post("/api/incidents", json={})
    assert unauth.status_code == 403

    def fake_httpx_post(url: str, headers: dict, json: dict, timeout: float):  # type: ignore[no-untyped-def]
        assert url.endswith("/api/incidents")
        return client.post("/api/incidents", headers=headers, json=json)

    monkeypatch.setattr(live_snapshot.httpx, "post", fake_httpx_post)

    res = live_snapshot.investigate_and_submit(
        case_dir=case_dir,
        case_id="live_test_case",
        llm_provider="mock",
        token="snap-token",
        submit=True,
    )
    assert res["incident_detected"] is True
    assert res["submitted"] is True
    inc = res["incident"]
    assert inc["diagnosis"]["affected_service"] == Service.FRONTEND.value
    assert inc["diagnosis"]["proposed_action"] is not None, (
        f"Expected proposed_action (confidence={inc['diagnosis']['confidence']})"
    )
    assert inc["diagnosis"]["proposed_action"]["action"] == ActionType.ROLLBACK_DEPLOYMENT.value
    # Audit log must record the proposal and remain hash-valid.
    ok, _msgs = svc.verify_audit_chain()
    assert ok is True
    assert any(e.event_type == "proposal" for e in svc.list_audit_entries())


def test_live_snapshot_fails_clearly_when_stack_response_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_snapshot, "docker_inspect_services", lambda: None)
    with pytest.raises(RuntimeError, match="docker_inspect_services\\(\\) returned None"):
        live_snapshot.record_live_snapshot(
            case_id="missing_stack",
            duration_seconds=60,
            step_seconds=15,
            snapshots_dir=tmp_path,
            sleep_fn=lambda _: None,
        )

    monkeypatch.setattr(live_snapshot, "docker_inspect_services", lambda: {})
    monkeypatch.setattr(live_snapshot, "docker_stats_memory", lambda: {})
    monkeypatch.setattr(
        live_snapshot,
        "_scrape_all_services",
        lambda prev_raw, stats, insp: (
            {
                svc: {
                    "http_requests_total": 0.0,
                    "http_request_errors_total": 0.0,
                    "http_request_duration_seconds": 0.0,
                    "process_memory_bytes": 0.0,
                    "restart_count": 0.0,
                    "memory_limit_bytes": 256 * 1024 * 1024,
                }
                for svc in live_snapshot.SERVICES
            },
            {"tick": 1},
        ),
    )
    monkeypatch.setattr(live_snapshot, "_collect_docker_logs", lambda *a: [])
    with pytest.raises(RuntimeError, match="No live telemetry collected"):
        live_snapshot.record_live_snapshot(
            case_id="empty_stack",
            duration_seconds=60,
            step_seconds=15,
            snapshots_dir=tmp_path,
            sleep_fn=lambda _: None,
        )
