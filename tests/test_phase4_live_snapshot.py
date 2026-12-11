"""Phase 4B unit tests for scripts/live_snapshot.py (mocked Docker, no Docker daemon required)."""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentic_sre.models import ActionType, Service
from approval_service.app import create_app
from approval_service.config import ApprovalSettings
from approval_service.runner import FakeRunner
from approval_service.service import ApprovalService
from scripts import live_snapshot


def test_live_snapshot_records_investigates_and_submits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")

    # Mock capture_case helpers reused by live_snapshot.py to simulate bad_deploy_5xx on frontend.
    tick_counter = {"n": 0}
    monkeypatch.setattr(live_snapshot, "docker_inspect_services", lambda: {})
    monkeypatch.setattr(live_snapshot, "docker_stats_memory", lambda: {svc: 65_000_000.0 for svc in live_snapshot.SERVICES})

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
                "timestamp": (start_ts + timedelta(milliseconds=15 + idx)).isoformat(),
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
        sleep_fn=lambda _: time.sleep(0.01),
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
    app = create_app(
        service=ApprovalService(settings=settings, runner=FakeRunner(base_compose_path=compose)),
        session_token="snap-token",
        write_token_file=False,
    )
    client = TestClient(app)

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
    assert inc["diagnosis"]["proposed_action"]["action"] == ActionType.ROLLBACK_DEPLOYMENT.value
